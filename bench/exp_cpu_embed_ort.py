"""Would ONNX Runtime or OpenVINO run the image model faster on the CPU than PyTorch? (public photos, aggregates only)

usage:
  python bench/exp_cpu_embed_ort.py export WORK_DIR [--photos DIR] [--n 1000]
      PyTorch side: model inputs exactly as the pipeline makes them, the fp32 reference embeddings (torch, batch 64,
      default threads) and the visual tower exported to ONNX (fixed batch 64), all into WORK_DIR (on D:).
  python bench/exp_cpu_embed_ort.py run WORK_DIR [--pylib DIR] [--speed-batches 8] [--out FILE]
      Runtime side, in a process that never imports torch: images/s and the same quality checks as
      bench/exp_cpu_embed.py for ONNX Runtime (CPU), OpenVINO (CPU and every GPU it lists, e.g. an Intel integrated
      GPU) and, with the onnxruntime-directml build in --pylib, DirectML on each display adapter (--dml-devices).
      --pylib: a pip --target folder holding onnxruntime / openvino, so the project's venv is left as it is.
      --only: comma list of ort-cpu, ov-cpu, ov-gpu, dml (default: all that are installed).
"""
import argparse
import json
import os
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "packages", "roam-ingest", "src"))
BATCH = 64


def export(work, photos, n):
    import numpy as np
    import torch
    sys.path.insert(0, HERE)
    import exp_cpu_embed as E
    os.makedirs(work, exist_ok=True)
    X = E.load_inputs(photos, n)
    np.save(os.path.join(work, "inputs.npy"), X)
    visual = E.load_visual()
    ref = E.Runner(visual).encode_all(X)
    np.save(os.path.join(work, "ref.npy"), ref)
    with torch.no_grad():
        torch.onnx.export(visual, torch.from_numpy(np.ascontiguousarray(X[:BATCH])),
                          os.path.join(work, "visual_b64.onnx"), input_names=["image"], output_names=["features"],
                          opset_version=17, dynamo=False)
    print(json.dumps(dict(exported=True, n=len(X), onnx_mb=round(os.path.getsize(os.path.join(work, "visual_b64.onnx")) / 2**20))))


def run(work, speed_batches, out, pylib, only=None, dml_devices=(0, 1)):
    if pylib:
        sys.path.insert(0, pylib)
        os.environ["PATH"] = pylib + os.pathsep + os.environ.get("PATH", "")
    import numpy as np
    from roamingest.system import set_power
    sys.path.insert(0, HERE)
    set_power("off")
    X = np.load(os.path.join(work, "inputs.npy"))
    ref = np.load(os.path.join(work, "ref.npy"))
    onnx_path = os.path.join(work, "visual_b64.onnx")

    def norm16(e):
        e = e.astype(np.float32)
        return (e / np.linalg.norm(e, axis=1, keepdims=True)).astype(np.float16)

    def encode_all(f):
        outs = []
        for i in range(0, len(X), BATCH):
            chunk = X[i:i + BATCH]
            pad = np.zeros((BATCH, *X.shape[1:]), dtype=np.float32)
            pad[:len(chunk)] = chunk
            outs.append(norm16(f(pad))[:len(chunk)])
        return np.concatenate(outs).astype(np.float32)

    def speed(f):
        xs = [np.ascontiguousarray(X[(i * BATCH) % (len(X) - BATCH):(i * BATCH) % (len(X) - BATCH) + BATCH])
              for i in range(speed_batches + 2)]
        for x in xs[:2]:
            f(x)
        ts = []
        for x in xs[2:]:
            t = time.perf_counter()
            norm16(f(x))
            ts.append(time.perf_counter() - t)
        med = statistics.median(ts)
        return dict(img_s=round(BATCH / med, 1), img_s_mean=round(BATCH * len(ts) / sum(ts), 1), batch_s=round(med, 3))

    def quality(e):
        c = (ref * e).sum(1) / np.linalg.norm(ref, axis=1) / np.linalg.norm(e, axis=1)
        nn_a = np.argsort(-(ref @ ref.T), axis=1)[:, 1:11]
        nn_b = np.argsort(-(e @ e.T), axis=1)[:, 1:11]
        return dict(cos_min=round(float(c.min()), 5), cos_mean=round(float(c.mean()), 5),
                    top10_overlap=round(float(np.mean([len(set(x) & set(y)) / 10 for x, y in zip(nn_a, nn_b)])), 4),
                    same_top1=round(float(np.mean(nn_a[:, 0] == nn_b[:, 0])), 4))

    def rec(**kw):
        print(json.dumps(kw), flush=True)
        if out:
            with open(out, "a") as fh:
                fh.write(json.dumps(kw) + "\n")

    want = lambda k: only is None or k in only                # noqa: E731
    try:
        import onnxruntime as ort
        if want("dml") and "DmlExecutionProvider" in ort.get_available_providers():
            for dev in dml_devices:
                so = ort.SessionOptions()
                so.enable_mem_pattern = False                  # required by DirectML
                so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
                try:
                    sess = ort.InferenceSession(onnx_path, so, providers=[("DmlExecutionProvider", {"device_id": dev})])
                except Exception as e:  # noqa: BLE001
                    rec(runtime="onnxruntime-directml", device_id=dev, skipped=str(e)[:100])
                    continue
                f = lambda x: sess.run(None, {"image": x})[0]      # noqa: E731
                rec(runtime="onnxruntime-directml", version=ort.__version__, device="DML", device_id=dev, n=len(X),
                    **speed(f), **quality(encode_all(f)))
                del sess
        for threads in ((0, 6, 10, 16) if want("ort-cpu") else ()):
            so = ort.SessionOptions()
            so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            so.intra_op_num_threads = threads
            sess = ort.InferenceSession(onnx_path, so, providers=["CPUExecutionProvider"])
            f = lambda x: sess.run(None, {"image": x})[0]      # noqa: E731
            rec(runtime="onnxruntime", version=ort.__version__, device="CPU", threads=threads or "default", n=len(X),
                **speed(f), **quality(encode_all(f)))
            del sess
    except ImportError as e:
        rec(runtime="onnxruntime", skipped=str(e)[:100])
    try:
        import openvino as ov
        core = ov.Core()
        model = core.read_model(onnx_path)
        devs = [d for d in core.available_devices if (d == "CPU" and want("ov-cpu")) or (d.startswith("GPU") and want("ov-gpu"))]
        for device in devs:
            for hint in ("LATENCY", "THROUGHPUT"):
                cm = core.compile_model(model, device, {"PERFORMANCE_HINT": hint})
                req = cm.create_infer_request()
                f = lambda x: req.infer({0: x})[cm.output(0)]       # noqa: E731
                rec(runtime="openvino", version=ov.__version__, device=device,
                    device_name=core.get_property(device, "FULL_DEVICE_NAME"), hint=hint,
                    precision=str(cm.get_property("INFERENCE_PRECISION_HINT")), n=len(X), **speed(f),
                    **quality(encode_all(f)))
                del req, cm
    except ImportError as e:
        rec(runtime="openvino", skipped=str(e)[:100])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["export", "run"])
    ap.add_argument("work")
    ap.add_argument("--photos", default="D:/roam_eval_public/media/flickr")
    ap.add_argument("--n", type=int, default=1000)
    ap.add_argument("--speed-batches", type=int, default=8)
    ap.add_argument("--pylib", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--only", default=None)
    ap.add_argument("--dml-devices", default="0,1")
    a = ap.parse_args()
    if a.mode == "export":
        export(a.work, a.photos, a.n)
    else:
        run(a.work, a.speed_batches, a.out, a.pylib, a.only.split(",") if a.only else None,
            [int(d) for d in a.dml_devices.split(",")])


if __name__ == "__main__":
    main()
