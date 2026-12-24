; Backthen keeps everything it writes in a data folder inside the install folder: "data", or "backthen-data" when a
; "data" folder of someone else's was already there. The app marks it with backthen-data.txt.
; On uninstall (not on an update): the Python runtime and temp files go, since the next install rebuilds them anyway.
; The models, the photo index and the settings go only when "Delete the application data" is ticked.
; A folder without the marker is never touched.

!macro NSIS_HOOK_POSTUNINSTALL
  ${If} $UpdateMode <> 1
  ${AndIf} $INSTDIR != ""
    ${If} ${FileExists} "$INSTDIR\data\backthen-data.txt"
      RMDir /r "$INSTDIR\data\runtime"
      RMDir /r "$INSTDIR\data\tmp"
      ${If} $DeleteAppDataCheckboxState = 1
        RMDir /r "$INSTDIR\data"
      ${EndIf}
    ${EndIf}
    ${If} ${FileExists} "$INSTDIR\backthen-data\backthen-data.txt"
      RMDir /r "$INSTDIR\backthen-data\runtime"
      RMDir /r "$INSTDIR\backthen-data\tmp"
      ${If} $DeleteAppDataCheckboxState = 1
        RMDir /r "$INSTDIR\backthen-data"
      ${EndIf}
    ${EndIf}
    RMDir "$INSTDIR"
  ${EndIf}
!macroend
