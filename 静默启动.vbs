' Silent launcher: start the dedup server without any visible window.
' Used by the Startup shortcut; logs go to logs\server.log next to this file.
Option Explicit
Dim fso, sh, dir, py, logDir, logFile, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

dir = fso.GetParentFolderName(WScript.ScriptFullName)
py = sh.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Programs\Python\Python314\python.exe"
If Not fso.FileExists(py) Then py = "python"

logDir = dir & "\logs"
If Not fso.FolderExists(logDir) Then fso.CreateFolder logDir
logFile = logDir & "\server.log"

cmd = "cmd /c cd /d """ & dir & """ && set PYTHONUTF8=1&& """ & py & """ server.py >> """ & logFile & """ 2>&1"
sh.Run cmd, 0, False
