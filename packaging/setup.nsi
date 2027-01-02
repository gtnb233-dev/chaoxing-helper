Unicode true
!include "MUI2.nsh"
!include "x64.nsh"
!include "FileFunc.nsh"

!define APP "ChaoxingDesktop-Graphite-Full"
!define EXE "${APP}.exe"
!define REGKEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\${APP}-r3"
!define WVKEY "Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
!define SHORTCUT_NAME "超星学习控制台 Graphite 完整版 (r3)"

Name "超星学习控制台 · Graphite 完整版"
OutFile "release\ChaoxingDesktop-Graphite-Full-Setup-r3-x64.exe"
InstallDir "$LOCALAPPDATA\Programs\${APP}-r3"
RequestExecutionLevel user
SetCompressor lzma

VIProductVersion "1.0.3.0"
VIAddVersionKey /LANG=2052 "ProductName" "超星学习控制台 · Graphite 完整版"
VIAddVersionKey /LANG=2052 "FileDescription" "超星学习控制台 Windows x64 完整安装程序（含便携浏览器桥接层）"
VIAddVersionKey /LANG=2052 "FileVersion" "1.0.3.0"
VIAddVersionKey /LANG=2052 "ProductVersion" "1.0.3.0"
VIAddVersionKey /LANG=2052 "LegalCopyright" "See LICENSE.txt"

Var Unregistered
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "SimpChinese"

Function .onInit
  SetShellVarContext current
  SetRegView 32
  StrCpy $Unregistered "0"
  ${GetParameters} $0
  ClearErrors
  ${GetOptions} $0 "/NOREGISTER" $1
  IfErrors +2
  StrCpy $Unregistered "1"
  ${IfNot} ${IsNativeAMD64}
    MessageBox MB_ICONSTOP|MB_OK "此安装包需要 Windows x64 系统。" /SD IDOK
    SetErrorLevel 2
    Quit
  ${EndIf}
  ${If} $Unregistered == "0"
    ReadRegStr $0 HKCU "${REGKEY}" "InstallLocation"
    ${If} $0 != ""
      MessageBox MB_ICONSTOP|MB_OK "此版本已安装，现有安装不会被覆盖。" /SD IDOK
      SetErrorLevel 3
      Quit
    ${EndIf}
  ${EndIf}
FunctionEnd

Function DetectWebView
  ClearErrors
  ReadRegStr $2 HKCU "${WVKEY}" "pv"
  ${If} $2 == ""
  ${OrIf} $2 == "0.0.0.0"
    ClearErrors
    ReadRegStr $2 HKLM "${WVKEY}" "pv"
  ${EndIf}
FunctionEnd

Section "Main"
  IfFileExists "$INSTDIR\*.*" refuse_target
  Call DetectWebView
  ${If} $2 == ""
  ${OrIf} $2 == "0.0.0.0"
    InitPluginsDir
    SetOutPath "$PLUGINSDIR"
    SetCompress off
    File /oname=MicrosoftEdgeWebView2RuntimeInstallerX64.exe "WebView2\MicrosoftEdgeWebView2RuntimeInstallerX64.exe"
    SetCompress auto
    ClearErrors
    ExecWait '"$PLUGINSDIR\MicrosoftEdgeWebView2RuntimeInstallerX64.exe" /silent /install' $3
    Call DetectWebView
    ${If} $2 == ""
    ${OrIf} $2 == "0.0.0.0"
      MessageBox MB_ICONSTOP|MB_OK "WebView2 安装未完成（返回码 $3），应用未安装。" /SD IDOK
      SetErrorLevel 4
      Abort
    ${EndIf}
  ${EndIf}

  IfFileExists "$INSTDIR\*.*" refuse_target
  SetOverwrite off
  ClearErrors

  SetOutPath "$INSTDIR"
  File "staging\${EXE}"
  File "staging\Start.cmd"
  File "staging\cx.cmd"
  File "staging\config.ini"
  File "staging\main.py"
  File "staging\cli_menu.py"
  File "staging\LICENSE.txt"
  File "staging\使用说明.txt"

  SetOutPath "$INSTDIR\api"
  File /r "staging\api\*.*"

  SetOutPath "$INSTDIR\resource"
  File /r "staging\resource\*.*"

  SetOutPath "$INSTDIR\runtime"
  File /r "staging\runtime\*.*"

  SetOutPath "$INSTDIR\bank"
  File "staging\bank\answers.json"
  File "staging\bank\exam_answers.json"
  File "staging\bank\quiz_answers.json"

  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\Uninstall.exe"
  IfErrors install_error

  ${If} $Unregistered == "0"
    WriteRegStr HKCU "${REGKEY}" "DisplayName" "超星学习控制台 · Graphite 完整版 (1.0.3)"
    WriteRegStr HKCU "${REGKEY}" "DisplayVersion" "1.0.3.0"
    WriteRegStr HKCU "${REGKEY}" "DisplayIcon" "$INSTDIR\${EXE}"
    WriteRegStr HKCU "${REGKEY}" "InstallLocation" "$INSTDIR"
    WriteRegStr HKCU "${REGKEY}" "UninstallString" '"$INSTDIR\Uninstall.exe"'
    WriteRegDWORD HKCU "${REGKEY}" "NoModify" 1
    WriteRegDWORD HKCU "${REGKEY}" "NoRepair" 1
    CreateShortCut "$SMPROGRAMS\${SHORTCUT_NAME}.lnk" "$INSTDIR\${EXE}"
    IfErrors install_error
  ${EndIf}
  Goto done

  refuse_target:
    MessageBox MB_ICONSTOP|MB_OK "目标目录已存在，请选择尚未创建的新目录，不会覆盖已有文件。" /SD IDOK
    SetErrorLevel 3
    Abort
  install_error:
    MessageBox MB_ICONSTOP|MB_OK "安装未完成，请检查磁盘空间和目录权限。" /SD IDOK
    SetErrorLevel 5
    Abort
  done:
SectionEnd

Section "Uninstall"
  SetShellVarContext current
  SetRegView 32
  ReadRegStr $0 HKCU "${REGKEY}" "InstallLocation"
  Delete "$INSTDIR\${EXE}"
  IfFileExists "$INSTDIR\${EXE}" still_running
  Delete "$INSTDIR\Start.cmd"
  Delete "$INSTDIR\cx.cmd"
  Delete "$INSTDIR\main.py"
  Delete "$INSTDIR\cli_menu.py"
  Delete "$INSTDIR\LICENSE.txt"
  Delete "$INSTDIR\使用说明.txt"
  RMDir /r "$INSTDIR\api"
  RMDir /r "$INSTDIR\resource"
  RMDir /r "$INSTDIR\runtime"
  ${If} $0 == $INSTDIR
    Delete "$SMPROGRAMS\${SHORTCUT_NAME}.lnk"
    DeleteRegKey HKCU "${REGKEY}"
  ${EndIf}
  Delete "$INSTDIR\Uninstall.exe"
  RMDir "$INSTDIR"
  Goto un_done
  still_running:
    MessageBox MB_ICONSTOP|MB_OK "请先关闭超星学习控制台后再卸载。" /SD IDOK
    SetErrorLevel 6
    Abort
  un_done:
SectionEnd
