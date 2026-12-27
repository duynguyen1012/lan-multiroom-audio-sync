Option Explicit
Dim fso, shell, dir, pyw, marker, trayPy, bat
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
dir = fso.GetParentFolderName(WScript.ScriptFullName)
pyw = dir & "\.venv\Scripts\pythonw.exe"
marker = dir & "\.venv\.deps_v2_installed"
trayPy = dir & "\tray_app.py"
bat = dir & "\start_tray.bat"
shell.CurrentDirectory = dir
If fso.FileExists(pyw) And fso.FileExists(marker) Then
    shell.Run Chr(34) & pyw & Chr(34) & " " & Chr(34) & trayPy & Chr(34), 0, False
Else
    shell.Run Chr(34) & bat & Chr(34), 1, False
End If
