Set WshShell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
appDir = fso.GetParentFolderName(WScript.ScriptFullName)
pythonwExe = appDir & "\.venv\Scripts\pythonw.exe"
scriptPath = appDir & "\desktop_app.py"
WshShell.CurrentDirectory = appDir
WshShell.Run """" & pythonwExe & """ """ & scriptPath & """", 0, False
