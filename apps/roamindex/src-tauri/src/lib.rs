//! RoamIndex desktop shell.
//!
//! Starts the RoamEngine local API (`python -m roamengine serve`) as a child process, reads its one-line
//! `{"event":"ready","port":..,"token":..}` handshake, and hands port + token to the UI. The UI talks to the engine
//! over 127.0.0.1 only; it never imports engine internals (architecture doc, stage 7).
//! The engine exits when this process does: it watches its stdin, which we hold open.
//!
//! Python: an empty `python` in the config means the managed runtime. On first launch (or after an update) the
//! installer's `resources/runtime` (uv, wheels, pinned requirements; see tools/prepare_runtime.py) sets up Python,
//! PyTorch (CUDA when an NVIDIA GPU is present) and the engine, once.
//!
//! Everything the app writes goes in one folder, `data` beside the installed program (see `data_dir`): the
//! runtime, the models, the library, logs, temp files and the WebView's storage. So the drive picked in the
//! installer is the one that fills up, not C:. Older versions used per-user folders; `migrate` moves those.

use serde::{Deserialize, Serialize};
use std::io::{BufRead, BufReader, Write};
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::{Arc, Mutex};
use tauri::{AppHandle, Manager, State};

#[cfg(windows)]
use std::os::windows::process::CommandExt;

const CREATE_NO_WINDOW: u32 = 0x0800_0000;

#[derive(Clone, Serialize, Deserialize, Default)]
pub struct AppConfig {
    pub python: String, // empty: the managed runtime
    pub library: String,
}

#[derive(Clone, Serialize, Default)]
pub struct EngineInfo {
    pub status: String, // setup | starting | ready | failed | stopped
    pub port: Option<u16>,
    pub token: Option<String>,
    pub library: String,
    pub python: String,
    pub error: Option<String>,
    pub log: Option<String>,
    pub setup_step: Option<u32>,
    pub setup_total: Option<u32>,
    pub setup_label: Option<String>,
}

struct Inner {
    info: EngineInfo,
    child: Option<Child>,
    generation: u64,
}

#[derive(Clone)]
pub struct EngineState(Arc<Mutex<Inner>>);

/// Development defaults (debug builds only, so no local path is compiled into a release): the repository's venv and
/// the index already built in it, if there is one.
#[cfg(debug_assertions)]
fn default_config(app: &AppHandle) -> AppConfig {
    let mut repo = PathBuf::from(env!("CARGO_MANIFEST_DIR"));
    for _ in 0..3 {
        repo.pop();
    }
    let python = std::env::var("ROAM_PYTHON").unwrap_or_else(|_| {
        let p = repo.join(".venv").join("Scripts").join("python.exe");
        if p.exists() { p.to_string_lossy().into_owned() } else { String::new() }
    });
    let library = std::env::var("ROAM_LIBRARY").unwrap_or_else(|_| {
        let existing = repo.join("out").join("archive355");
        if existing.join("manifest.sqlite").exists() {
            return existing.to_string_lossy().into_owned();
        }
        default_library(app)
    });
    AppConfig { python, library }
}

#[cfg(not(debug_assertions))]
fn default_config(app: &AppHandle) -> AppConfig {
    AppConfig {
        python: std::env::var("ROAM_PYTHON").unwrap_or_default(),
        library: std::env::var("ROAM_LIBRARY").unwrap_or_else(|_| default_library(app)),
    }
}

fn default_library(app: &AppHandle) -> String {
    path_str(&data_dir(app).join("library"))
}

// ---------------------------------------------------------------- where the app keeps its data

/// Marks a folder as Backthen's own: the uninstaller removes a data folder only when this file is in it.
const DATA_MARKER: &str = "backthen-data.txt";
static DATA_DIR: std::sync::OnceLock<PathBuf> = std::sync::OnceLock::new();

/// `data` beside the installed program (`backthen-data` if a `data` folder of someone else's is already there).
/// When the install folder can't be written, for example under Program Files, the per-user local app data folder.
fn data_dir(app: &AppHandle) -> PathBuf {
    DATA_DIR
        .get_or_init(|| {
            let exe_dir = std::env::current_exe().ok().and_then(|e| e.parent().map(Path::to_path_buf));
            if let Some(dir) = exe_dir {
                let mut d = dir.join("data");
                let foreign = d.exists()
                    && !d.join(DATA_MARKER).exists()
                    && std::fs::read_dir(&d).map(|mut r| r.next().is_some()).unwrap_or(false);
                if foreign {
                    d = dir.join("backthen-data");
                }
                if writable(&d) {
                    let _ = std::fs::write(
                        d.join(DATA_MARKER),
                        "Backthen's data: its Python runtime, search and face models, your photo index (library), \
                         logs and temp files.\r\nYour photos are not in here. Uninstalling Backthen removes the \
                         runtime; tick \"Delete the application data\" to remove the rest too.\r\n",
                    );
                    return d;
                }
            }
            app.path().app_local_data_dir().unwrap_or_else(|_| PathBuf::from("data"))
        })
        .clone()
}

fn writable(d: &Path) -> bool {
    if std::fs::create_dir_all(d).is_err() {
        return false;
    }
    let probe = d.join(".write-test");
    let ok = std::fs::write(&probe, b"ok").is_ok();
    let _ = std::fs::remove_file(&probe);
    ok
}

fn config_path(app: &AppHandle) -> Option<PathBuf> {
    Some(data_dir(app).join("config.json"))
}

/// Copy a folder tree (used when a rename can't cross drives).
fn copy_tree(src: &Path, dst: &Path) -> std::io::Result<()> {
    if src.is_dir() {
        std::fs::create_dir_all(dst)?;
        for e in std::fs::read_dir(src)? {
            let e = e?;
            copy_tree(&e.path(), &dst.join(e.file_name()))?;
        }
        Ok(())
    } else {
        std::fs::copy(src, dst).map(|_| ())
    }
}

/// Move `src` to `dst` (which must not exist): a rename on the same drive, else a full copy and only then a delete
/// of the original, so a failure halfway leaves the original in place.
fn relocate(src: &Path, dst: &Path) -> std::io::Result<()> {
    if let Some(p) = dst.parent() {
        std::fs::create_dir_all(p)?;
    }
    if std::fs::rename(src, dst).is_ok() {
        return Ok(());
    }
    if let Err(e) = copy_tree(src, dst) {
        let _ = std::fs::remove_dir_all(dst);
        return Err(e);
    }
    let _ = std::fs::remove_dir_all(src);
    Ok(())
}

/// Folders that versions up to 0.1.2 used: (local app data, roaming app data, the old face model folder).
fn legacy_dirs(app: &AppHandle) -> (Option<PathBuf>, Option<PathBuf>, Option<PathBuf>) {
    let local = app.path().app_local_data_dir().ok();
    let roaming = app.path().app_data_dir().ok();
    let models = std::env::var_os("LOCALAPPDATA").map(|d| PathBuf::from(d).join("Backthen").join("models"));
    (local, roaming, models)
}

/// The WebView's storage (theme, recent searches): moved before the window is created, while it is not in use.
fn migrate_webview(app: &AppHandle) {
    let data = data_dir(app);
    if let (Some(local), _, _) = legacy_dirs(app) {
        let (old, new) = (local.join("EBWebView"), data.join("webview").join("EBWebView"));
        if local != data && old.exists() && !new.exists() {
            let _ = relocate(&old, &new);
        }
    }
}

/// Move what older versions left in per-user folders on C: into the data folder. Runs at every start; each step
/// acts only when the old folder exists and the new one doesn't, so its work is done once. `say` shows progress.
fn migrate(app: &AppHandle, say: &dyn Fn(&str)) {
    let data = data_dir(app);
    let mut log = log_path(app, "migrate.log")
        .and_then(|p| std::fs::OpenOptions::new().create(true).append(true).open(p).ok());
    let mut note = |m: String| {
        if let Some(f) = log.as_mut() {
            let _ = writeln!(f, "{m}");
        }
    };
    let (local, roaming, old_models) = legacy_dirs(app);

    // settings and the library (the library moves only from the old default place; one the user chose stays)
    if let Some(roaming) = roaming.as_ref().filter(|r| **r != data) {
        let old_cfg = roaming.join("config.json");
        let old_lib = roaming.join("library");
        let new_cfg = data.join("config.json");
        let new_lib = data.join("library");
        if old_cfg.exists() && !new_cfg.exists() {
            if let Some(c) = std::fs::read_to_string(&old_cfg).ok().and_then(|s| serde_json::from_str::<AppConfig>(&s).ok()) {
                if !c.library.is_empty() && Path::new(&c.library) != old_lib {
                    let _ = save_config(app, &c);
                }
            }
            let _ = std::fs::remove_file(&old_cfg);
            note("moved the settings".into());
        }
        let empty = |d: &Path| std::fs::read_dir(d).map(|mut r| r.next().is_none()).unwrap_or(true);
        if old_lib.join("manifest.sqlite").exists() && empty(&new_lib) && !new_cfg.exists() {
            say("Moving your photo index to the install folder");
            let _ = std::fs::remove_dir(&new_lib);
            match relocate(&old_lib, &new_lib) {
                Ok(()) => note(format!("moved the library to {}", new_lib.display())),
                Err(e) => {
                    let _ = save_config(app, &AppConfig { python: String::new(), library: path_str(&old_lib) });
                    note(format!("could not move the library ({e}); it stays at {}", old_lib.display()));
                }
            }
        }
        let _ = std::fs::remove_dir(roaming); // only if it is empty now
    }

    // face models (on the same drive as the default install folder, so usually a rename)
    if let Some(old) = old_models.filter(|o| o.exists() && *o != data.join("models")) {
        let new = data.join("models");
        let res = if new.exists() {
            std::fs::read_dir(&old)
                .map(|rd| {
                    for e in rd.flatten() {
                        let t = new.join(e.file_name());
                        if !t.exists() {
                            let _ = relocate(&e.path(), &t);
                        }
                    }
                })
                .and_then(|_| std::fs::remove_dir(&old))
        } else {
            relocate(&old, &new)
        };
        note(format!("face models: {res:?}"));
    }

    // the old runtime (rebuilt for each version anyway; about 5 GB on C:), its logs, and the Python launcher that
    // the setup tool put in ~/.local/bin pointing into that runtime
    if let Some(local) = local.filter(|l| *l != data) {
        let rt = local.join("runtime");
        if rt.join("ready.json").exists() || rt.join("venv").exists() {
            say("Removing the old runtime from C:");
            let res = std::fs::remove_dir_all(&rt);
            note(format!("removed the old runtime: {res:?}"));
        }
        let _ = std::fs::remove_dir_all(local.join("logs"));
        let _ = std::fs::remove_dir(&local);
        if let Some(bin) = std::env::var_os("USERPROFILE").map(|h| PathBuf::from(h).join(".local").join("bin")) {
            let needle = path_str(&rt.join("python")).to_lowercase().into_bytes();
            for e in std::fs::read_dir(&bin).into_iter().flatten().flatten() {
                let name = e.file_name().to_string_lossy().to_lowercase();
                if !(name.starts_with("python") && name.ends_with(".exe")) {
                    continue;
                }
                let ours = std::fs::read(e.path())
                    .map(|b| b.to_ascii_lowercase().windows(needle.len()).any(|w| w == needle.as_slice()))
                    .unwrap_or(false);
                if ours {
                    let _ = std::fs::remove_file(e.path());
                    note(format!("removed the launcher {}", e.path().display()));
                }
            }
        }
    }
}

fn load_config(app: &AppHandle) -> AppConfig {
    if let Some(p) = config_path(app) {
        if let Ok(s) = std::fs::read_to_string(&p) {
            if let Ok(c) = serde_json::from_str::<AppConfig>(&s) {
                if !c.library.is_empty() {
                    return c;
                }
            }
        }
    }
    default_config(app)
}

fn save_config(app: &AppHandle, cfg: &AppConfig) -> Result<(), String> {
    let p = config_path(app).ok_or("no config directory")?;
    if let Some(d) = p.parent() {
        std::fs::create_dir_all(d).map_err(|e| e.to_string())?;
    }
    std::fs::write(&p, serde_json::to_string_pretty(cfg).map_err(|e| e.to_string())?).map_err(|e| e.to_string())
}

fn log_path(app: &AppHandle, name: &str) -> Option<PathBuf> {
    let d = data_dir(app).join("logs");
    std::fs::create_dir_all(&d).ok()?;
    Some(d.join(name))
}

fn stop_child(g: &mut Inner) {
    if let Some(mut c) = g.child.take() {
        let _ = c.kill();
        let _ = c.wait();
    }
}

// ---------------------------------------------------------------- managed runtime (first-launch setup)

struct Runtime {
    res: PathBuf, // bundled: uv.exe, wheels/, requirements.txt, torch.json
    dir: PathBuf, // installed: python/, venv/, cache/, ready.json
    tmp: PathBuf,
}

impl Runtime {
    fn new(app: &AppHandle) -> Result<Self, String> {
        let res = app.path().resource_dir().map_err(|e| e.to_string())?.join("resources").join("runtime");
        let data = data_dir(app);
        Ok(Runtime { res, dir: data.join("runtime"), tmp: data.join("tmp") })
    }
    fn python(&self) -> PathBuf {
        self.dir.join("venv").join("Scripts").join("python.exe")
    }
    fn marker(&self) -> PathBuf {
        self.dir.join("ready.json")
    }
    /// Set up for this app version already?
    fn ready(&self, version: &str) -> bool {
        std::fs::read_to_string(self.marker())
            .ok()
            .and_then(|s| serde_json::from_str::<serde_json::Value>(&s).ok())
            .map(|v| v.get("version").and_then(|x| x.as_str()) == Some(version) && self.python().exists())
            .unwrap_or(false)
    }
    fn uv(&self, log: &mut Option<std::fs::File>, args: &[&str]) -> Result<(), String> {
        let uv = self.res.join("uv.exe");
        if let Some(f) = log.as_mut() {
            let _ = writeln!(f, "\n$ uv {}", args.join(" "));
        }
        let mut cmd = Command::new(&uv);
        cmd.args(args)
            .env("UV_PYTHON_INSTALL_DIR", self.dir.join("python"))
            .env("UV_CACHE_DIR", self.dir.join("cache"))
            .env("UV_PYTHON_PREFERENCE", "only-managed")
            .env("UV_NO_PROGRESS", "1")
            .env("UV_LINK_MODE", "copy")
            .env("TMP", &self.tmp)
            .env("TEMP", &self.tmp)
            .stdin(Stdio::null());
        match log.as_ref().and_then(|f| f.try_clone().ok().zip(f.try_clone().ok())) {
            Some((a, b)) => cmd.stdout(Stdio::from(a)).stderr(Stdio::from(b)),
            None => cmd.stdout(Stdio::null()).stderr(Stdio::null()),
        };
        #[cfg(windows)]
        cmd.creation_flags(CREATE_NO_WINDOW);
        let st = cmd.status().map_err(|e| format!("could not run the setup tool ({}): {e}", uv.display()))?;
        if st.success() { Ok(()) } else { Err(format!("`uv {}` failed ({st})", args.first().unwrap_or(&""))) }
    }
}

fn has_nvidia_gpu() -> bool {
    let mut cmd = Command::new("nvidia-smi");
    cmd.arg("-L").stdin(Stdio::null()).stderr(Stdio::null());
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    cmd.output().map(|o| o.status.success() && String::from_utf8_lossy(&o.stdout).contains("GPU")).unwrap_or(false)
}

fn path_str(p: &Path) -> String {
    p.to_string_lossy().into_owned()
}

/// The one-time setup. `step(k, label)` reports progress; returns the venv's python on success.
fn setup_runtime(rt: &Runtime, version: &str, log: Option<PathBuf>, step: &dyn Fn(u32, &str)) -> Result<PathBuf, String> {
    std::fs::create_dir_all(&rt.dir).map_err(|e| format!("cannot create {}: {e}", rt.dir.display()))?;
    let _ = std::fs::create_dir_all(&rt.tmp);
    let _ = std::fs::remove_file(rt.marker());
    let mut lf = log.and_then(|p| std::fs::File::create(p).ok());
    let torch: serde_json::Value = std::fs::read_to_string(rt.res.join("torch.json"))
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok())
        .ok_or("the installer's runtime files are missing; please reinstall Backthen")?;
    let s = |k: &str| torch.get(k).and_then(|v| v.as_str()).unwrap_or("").to_string();
    let gpu = has_nvidia_gpu();
    let venv = rt.dir.join("venv");
    let py = rt.python();
    let py_s = path_str(&py);

    step(1, "Downloading Python");
    // private: no launcher in ~/.local/bin, no registry entry
    rt.uv(&mut lf, &["python", "install", "--no-bin", "--no-registry", &s("python")])?;
    step(2, "Preparing a private Python environment");
    rt.uv(&mut lf, &["venv", "--clear", "--python", &s("python"), &path_str(&venv)])?;
    step(3, if gpu { "Downloading PyTorch with NVIDIA GPU support (about 2.5 GB)" } else { "Downloading PyTorch (about 200 MB)" });
    let index = if gpu { s("cuda_index") } else { s("cpu_index") };
    let tv = format!("torch=={}", s("torch"));
    let vv = format!("torchvision=={}", s("torchvision"));
    rt.uv(&mut lf, &["pip", "install", "--python", &py_s, &tv, &vv, "--index-url", "https://pypi.org/simple",
                     "--extra-index-url", &index, "--index-strategy", "first-index"])?;
    step(4, "Installing Backthen's search engine");
    let wheels: Vec<String> = std::fs::read_dir(rt.res.join("wheels"))
        .map_err(|e| e.to_string())?
        .filter_map(|e| e.ok().map(|e| e.path()))
        .filter(|p| p.extension().map(|x| x == "whl").unwrap_or(false))
        .map(|p| path_str(&p))
        .collect();
    let req = path_str(&rt.res.join("requirements.txt"));
    let mut args: Vec<&str> = vec!["pip", "install", "--python", &py_s, "-r", &req];
    args.extend(wheels.iter().map(|w| w.as_str()));
    rt.uv(&mut lf, &args)?;
    std::fs::write(rt.marker(), serde_json::json!({ "version": version, "gpu": gpu }).to_string())
        .map_err(|e| e.to_string())?;
    let _ = std::fs::remove_dir_all(rt.dir.join("cache")); // downloads only (installed by copy): ~2.5 GB with CUDA
    Ok(py)
}

// ---------------------------------------------------------------- engine process

/// Start the engine with this config: runs the one-time setup first when the managed runtime is not ready.
fn start(app: &AppHandle, state: &EngineState, cfg: AppConfig) {
    if !cfg.python.is_empty() {
        spawn_engine(state, &cfg, &data_dir(app), log_path(app, "engine.log"));
        return;
    }
    let version = app.package_info().version.to_string();
    let rt = match Runtime::new(app) {
        Ok(r) => r,
        Err(e) => return fail(state, cfg, format!("no folder for the engine runtime: {e}")),
    };
    if rt.ready(&version) {
        let cfg = AppConfig { python: path_str(&rt.python()), library: cfg.library };
        spawn_engine(state, &cfg, &data_dir(app), log_path(app, "engine.log"));
        return;
    }
    let gen = {
        let mut g = state.0.lock().unwrap();
        stop_child(&mut g);
        g.generation += 1;
        let setup_log = log_path(app, "setup.log");
        g.info = EngineInfo {
            status: "setup".into(),
            library: cfg.library.clone(),
            log: setup_log.as_ref().map(|p| path_str(p)),
            setup_step: Some(0),
            setup_total: Some(4),
            setup_label: Some("Getting ready".into()),
            ..Default::default()
        };
        g.generation
    };
    let (st, app2) = (state.clone(), app.clone());
    std::thread::spawn(move || {
        let report = |k: u32, label: &str| {
            let mut g = st.0.lock().unwrap();
            if g.generation == gen {
                g.info.setup_step = Some(k);
                g.info.setup_label = Some(label.into());
            }
        };
        let res = setup_runtime(&rt, &version, log_path(&app2, "setup.log"), &report);
        if st.0.lock().unwrap().generation != gen {
            return; // restarted meanwhile
        }
        match res {
            Ok(py) => spawn_engine(&st, &AppConfig { python: path_str(&py), library: cfg.library }, &data_dir(&app2),
                                   log_path(&app2, "engine.log")),
            Err(e) => {
                let mut g = st.0.lock().unwrap();
                g.info.status = "failed".into();
                g.info.error = Some(format!("First-time setup did not finish: {e}. Check the internet connection and try again."));
            }
        }
    });
}

fn fail(state: &EngineState, cfg: AppConfig, error: String) {
    let mut g = state.0.lock().unwrap();
    stop_child(&mut g);
    g.generation += 1;
    g.info = EngineInfo { status: "failed".into(), library: cfg.library, error: Some(error), ..Default::default() };
}

fn spawn_engine(state: &EngineState, cfg: &AppConfig, data: &Path, log: Option<PathBuf>) {
    let mut g = state.0.lock().unwrap();
    stop_child(&mut g);
    g.generation += 1;
    let gen = g.generation;
    g.info = EngineInfo {
        status: "starting".into(),
        library: cfg.library.clone(),
        python: cfg.python.clone(),
        log: log.as_ref().map(|p| path_str(p)),
        ..Default::default()
    };
    let _ = std::fs::create_dir_all(data.join("tmp"));
    if let Err(e) = std::fs::create_dir_all(&cfg.library) {
        g.info.status = "failed".into();
        g.info.error = Some(format!("cannot create the library folder: {e}"));
        return;
    }
    let stderr = log
        .as_ref()
        .and_then(|p| std::fs::File::create(p).ok())
        .map(Stdio::from)
        .unwrap_or_else(Stdio::null);
    let mut cmd = Command::new(&cfg.python);
    cmd.args(["-m", "roamengine", "serve", "--library", &cfg.library, "--exit-with-parent"])
        .env("PYTHONUNBUFFERED", "1")
        // models and temp files in the data folder too (the indexing worker inherits these)
        .env("HF_HOME", data.join("models").join("huggingface"))
        .env("ROAM_MODELS", data.join("models"))
        .env("TMP", data.join("tmp"))
        .env("TEMP", data.join("tmp"))
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(stderr);
    #[cfg(windows)]
    cmd.creation_flags(CREATE_NO_WINDOW);
    let mut child = match cmd.spawn() {
        Ok(c) => c,
        Err(e) => {
            g.info.status = "failed".into();
            g.info.error = Some(format!("could not start Python ({}): {e}", cfg.python));
            return;
        }
    };
    let stdout = child.stdout.take();
    g.child = Some(child);
    drop(g);

    let st = state.clone();
    std::thread::spawn(move || {
        if let Some(out) = stdout {
            for line in BufReader::new(out).lines() {
                let Ok(line) = line else { break };
                let Ok(v) = serde_json::from_str::<serde_json::Value>(&line) else { continue };
                if v.get("event").and_then(|e| e.as_str()) == Some("ready") {
                    let mut g = st.0.lock().unwrap();
                    if g.generation == gen {
                        g.info.status = "ready".into();
                        g.info.port = v.get("port").and_then(|p| p.as_u64()).map(|p| p as u16);
                        g.info.token = v.get("token").and_then(|t| t.as_str()).map(String::from);
                    }
                }
            }
        }
        // stdout closed: the engine exited
        let mut g = st.0.lock().unwrap();
        if g.generation == gen && g.info.status != "stopped" {
            let code = g
                .child
                .as_mut()
                .and_then(|c| c.wait().ok())
                .map(|s| s.to_string())
                .unwrap_or_else(|| "unknown status".into());
            g.info.status = "failed".into();
            g.info.port = None;
            g.info.error = Some(format!("the engine exited ({code}); details are in the engine log"));
        }
    });
}

#[tauri::command]
fn engine_info(state: State<'_, EngineState>) -> EngineInfo {
    state.0.lock().unwrap().info.clone()
}

#[tauri::command]
fn get_config(app: AppHandle) -> AppConfig {
    load_config(&app)
}

#[tauri::command]
fn set_config(app: AppHandle, state: State<'_, EngineState>, python: String, library: String) -> Result<EngineInfo, String> {
    let cfg = AppConfig { python: python.trim().into(), library: library.trim().into() };
    if cfg.library.is_empty() {
        return Err("A library folder is required".into());
    }
    save_config(&app, &cfg)?;
    start(&app, state.inner(), cfg);
    Ok(state.0.lock().unwrap().info.clone())
}

#[tauri::command]
fn restart_engine(app: AppHandle, state: State<'_, EngineState>) -> EngineInfo {
    start(&app, state.inner(), load_config(&app));
    state.0.lock().unwrap().info.clone()
}

pub fn run() {
    let state = EngineState(Arc::new(Mutex::new(Inner { info: EngineInfo::default(), child: None, generation: 0 })));
    let on_exit = state.clone();
    tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .manage(state)
        .setup(|app| {
            let handle = app.handle().clone();
            // the window is made here, not from the config, so its storage can go in the data folder
            migrate_webview(&handle);
            if let Some(wc) = app.config().app.windows.iter().find(|w| w.label == "main") {
                tauri::WebviewWindowBuilder::from_config(&handle, wc)?
                    .data_directory(data_dir(&handle).join("webview"))
                    .build()?;
            }
            let st = app.state::<EngineState>().inner().clone();
            std::thread::spawn(move || {
                let say = |label: &str| {
                    let mut g = st.0.lock().unwrap();
                    g.info = EngineInfo {
                        status: "setup".into(),
                        setup_step: Some(1),
                        setup_total: Some(1),
                        setup_label: Some(label.into()),
                        ..Default::default()
                    };
                };
                migrate(&handle, &say);
                let cfg = load_config(&handle);
                start(&handle, &st, cfg);
            });
            Ok(())
        })
        .invoke_handler(tauri::generate_handler![engine_info, get_config, set_config, restart_engine])
        .build(tauri::generate_context!())
        .expect("error while building RoamIndex")
        .run(move |_app, event| {
            if let tauri::RunEvent::Exit = event {
                let mut g = on_exit.0.lock().unwrap();
                g.info.status = "stopped".into();
                stop_child(&mut g);
            }
        });
}
