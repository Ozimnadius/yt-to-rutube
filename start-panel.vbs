Option Explicit

Dim fso, shell, rootDir, pywPath, errMsg
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

rootDir = fso.GetParentFolderName(WScript.ScriptFullName)
pywPath = rootDir & "\.venv\Scripts\pythonw.exe"

If Not fso.FileExists(pywPath) Then
    errMsg = ChrW(1053) & ChrW(1077) & " " & ChrW(1085) & ChrW(1072) & ChrW(1081) & ChrW(1076) & ChrW(1077) & ChrW(1085) & ChrW(1086) & " " & _
             ChrW(1074) & ChrW(1080) & ChrW(1088) & ChrW(1090) & ChrW(1091) & ChrW(1072) & ChrW(1083) & ChrW(1100) & ChrW(1085) & ChrW(1086) & ChrW(1077) & " " & _
             ChrW(1086) & ChrW(1082) & ChrW(1088) & ChrW(1091) & ChrW(1078) & ChrW(1077) & ChrW(1085) & ChrW(1080) & ChrW(1077) & " Python (.venv)." & vbCrLf & _
             ChrW(1042) & ChrW(1099) & ChrW(1087) & ChrW(1086) & ChrW(1083) & ChrW(1085) & ChrW(1080) & ChrW(1090) & ChrW(1077) & " " & _
             ChrW(1091) & ChrW(1089) & ChrW(1090) & ChrW(1072) & ChrW(1085) & ChrW(1086) & ChrW(1074) & ChrW(1082) & ChrW(1091) & " " & _
             ChrW(1087) & ChrW(1086) & " README.md." & vbCrLf & pywPath
    MsgBox errMsg, 16, "yt-to-rutube"
    WScript.Quit 1
End If

shell.CurrentDirectory = rootDir
shell.Run """" & pywPath & """ -m yt2rutube tray", 0, False
