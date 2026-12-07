; NSIS hooks for the Owlet Dashboard installer.
;
; The app bundles a sidecar (owlet-server.exe, a two-process PyInstaller
; bundle) that runs alongside the main exe. Tauri's built-in "close the running
; app" step only knows about the main exe and runs *after* these hooks. The
; main app has a watchdog that restarts the sidecar as soon as it dies, so
; killing only the sidecar lets it be respawned, and the later force-close of
; the main app leaves that new sidecar running and locking owlet-server.exe
; ("Error opening file for writing", "Unable to uninstall!").
;
; So stop the main app first, then the sidecar, then re-check. Processes are
; found and stopped with Windows Restart Manager by file path, the same API
; Tauri's own step uses. Not taskkill: it fails on some accounts (Windows
; Sandbox: "The user name or password is incorrect") and then nothing stops.

!include LogicLib.nsh
!include FileFunc.nsh

; Force-stop every process running the file at `path`.
!macro OWLET_RM_STOP path
  !insertmacro RestartManager_StartSession $R0
  ${If} $R0 != ""
    !insertmacro RestartManager_RegisterFile $R0 "${path}"
    System::Call 'RSTRTMGR::RmShutdown(p R0, i ${RmForceShutdown}, p 0) i .r0'
    !insertmacro RestartManager_EndSession $R0
  ${EndIf}
!macroend

; Sets `out` to 1 if any process is running the file at `path`, else 0.
!macro OWLET_RM_RUNNING path out
  StrCpy ${out} 0
  !insertmacro RestartManager_StartSession $R0
  ${If} $R0 != ""
    !insertmacro RestartManager_RegisterFile $R0 "${path}"
    System::Call 'RSTRTMGR::RmGetList(p R0, *i .r1, *i .r2, p 0, *i .r3) i .r0'
    ${IfThen} $0 = 234 ${|} StrCpy ${out} 1 ${|} ; ERROR_MORE_DATA: something is running
    !insertmacro RestartManager_EndSession $R0
  ${EndIf}
!macroend

!macro OWLET_STOP_PROCESSES
  !define OWLET_ID ${__LINE__}
  StrCpy $R9 0
  owlet_stop_${OWLET_ID}:
    !insertmacro OWLET_RM_STOP "$INSTDIR\owlet-dashboard-desktop.exe"
    !insertmacro OWLET_RM_STOP "$INSTDIR\owlet-server.exe"
    Sleep 500
    IntOp $R9 $R9 + 1
    !insertmacro OWLET_RM_RUNNING "$INSTDIR\owlet-server.exe" $R8
    ${If} $R8 = 1
    ${AndIf} $R9 < 5
      Goto owlet_stop_${OWLET_ID}
    ${EndIf}
  !undef OWLET_ID
!macroend

!macro NSIS_HOOK_PREINSTALL
  !insertmacro OWLET_STOP_PROCESSES
!macroend

!macro NSIS_HOOK_PREUNINSTALL
  !insertmacro OWLET_STOP_PROCESSES
!macroend

; Upgrades: the "Already installed" page runs the *previously installed*
; uninstaller before any hook above. Versions up to 0.3.0 shipped the buggy
; hook, so their uninstaller fails while the app is running. Stop the app when
; setup opens, before that page. This app is a monitor, so never stop it
; silently in interactive mode: ask, and let Cancel quit setup with the app
; still running. Passive (/P) runs proceed without asking. Silent (/S) runs
; skip GUI init and the reinstall page; the PREINSTALL hook covers them.
; This file is included before the template declares $PassiveMode, so read
; the /P switch from the command line directly.
!define MUI_CUSTOMFUNCTION_GUIINIT OwletStopBeforeSetup
Function OwletStopBeforeSetup
  !insertmacro OWLET_RM_RUNNING "$INSTDIR\owlet-dashboard-desktop.exe" $R7
  !insertmacro OWLET_RM_RUNNING "$INSTDIR\owlet-server.exe" $R8
  ${If} $R7 = 0
  ${AndIf} $R8 = 0
    Return
  ${EndIf}
  ${GetParameters} $1
  ClearErrors
  ${GetOptions} $1 "/P" $2
  ${If} ${Errors}
  ${AndIf} $R7 = 1
    MessageBox MB_OKCANCEL|MB_ICONEXCLAMATION "Owlet Dashboard is running and needs to close so it can be updated.$\r$\n$\r$\nMonitoring and alerts stop until the app opens again after setup.$\r$\n$\r$\nClick OK to close it and continue, or Cancel to quit setup and keep it running." IDOK owlet_stop
    Quit
  ${EndIf}
  owlet_stop:
  !insertmacro OWLET_STOP_PROCESSES
FunctionEnd
