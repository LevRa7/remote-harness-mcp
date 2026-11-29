' ==============================================================================
'  Remote Harness MCP - run a node script with no console window at all
'
'  WHY THIS FILE EXISTS
'  Task Scheduler starts a task inside the interactive session, and the task has
'  no console of its own. When the action is powershell.exe, Windows therefore
'  allocates a NEW console for it and only then applies "-WindowStyle Hidden":
'  the window is created, drawn and hidden again, which the user sees as a black
'  window that appears and disappears. The watchdog task fires every five minutes,
'  so that flash is the most noticeable thing this project does on a desktop.
'
'  wscript.exe is a GUI host: it never allocates a console. WshShell.Run with a
'  window style of 0 passes SW_HIDE in the child's STARTUPINFO, so cmd.exe (and
'  therefore PowerShell) is created hidden from the very first moment - nothing is
'  ever drawn. This is the same mechanism the logon launcher
'  (rhm-agent.vbs) uses, which is why a node starts without a window.
'
'  USAGE - the two scheduled tasks use exactly this. The script path is relative
'  to the payload (the directory that holds core\, ops\ and install.ps1), which
'  this file finds from its own location:
'
'     wscript.exe run-hidden.vbs "ops\windows\agent-watchdog.ps1" -Quiet
'     wscript.exe run-hidden.vbs "ops\update.ps1" -Quiet
'
'  Output goes to <ConfigDir>\<script name>.out.log: a window that never appears
'  also never shows an error.
'
'  ASCII only, and no BOM: wscript.exe reads a .vbs with the ANSI code page.
' ==============================================================================
Option Explicit

Dim shell, fso, payload, relScript, normScript, scriptPath, logDir, logPath
Dim command, index, arg, extra, quote, psExe

Function IsAllowedScript(normPath)
    Select Case normPath
        Case "ops\windows\agent-watchdog.ps1", "ops\update.ps1", "ops\doctor.ps1", "ops\windows\rhm-tray.ps1"
            IsAllowedScript = True
        Case Else
            IsAllowedScript = False
    End Select
End Function

Function IsSafeArg(value)
    Dim i, ch, forbidden
    forbidden = "&|<>^%;""'`$()!" & Chr(10) & Chr(13)
    For i = 1 To Len(value)
        ch = Mid(value, i, 1)
        If InStr(1, forbidden, ch, vbBinaryCompare) > 0 Then
            IsSafeArg = False
            Exit Function
        End If
    Next
    IsSafeArg = True
End Function

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

If WScript.Arguments.Count < 1 Then
    WScript.Quit 2
End If

relScript = Trim(WScript.Arguments(0))
normScript = LCase(Replace(relScript, "/", "\"))

' Reject traversal, drive-qualified, UNC, or unapproved scripts
If InStr(1, normScript, "..", vbBinaryCompare) > 0 _
   Or InStr(1, normScript, ":", vbBinaryCompare) > 0 _
   Or Left(normScript, 1) = "\" _
   Or Not IsAllowedScript(normScript) Then
    WScript.Quit 2
End If

' <payload>\ops\windows\run-hidden.vbs -> three levels up is <payload>
payload = fso.GetParentFolderName(fso.GetParentFolderName(fso.GetParentFolderName(WScript.ScriptFullName)))
scriptPath = payload & "\" & normScript

quote = Chr(34)
extra = ""
For index = 1 To WScript.Arguments.Count - 1
    arg = WScript.Arguments(index)
    If Not IsSafeArg(arg) Then
        WScript.Quit 2
    End If
    If InStr(1, arg, " ", vbBinaryCompare) > 0 Then
        extra = extra & " " & quote & arg & quote
    Else
        extra = extra & " " & arg
    End If
Next

logDir = shell.ExpandEnvironmentStrings("%USERPROFILE%") & "\.config\remote-harness-mcp"
If Not fso.FolderExists(logDir) Then
    logDir = payload
End If
logPath = logDir & "\" & fso.GetFileName(scriptPath) & ".out.log"

psExe = shell.ExpandEnvironmentStrings("%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe")
command = "cmd.exe /c " & quote & quote & psExe & quote _
        & " -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -NonInteractive -File " _
        & quote & scriptPath & quote & extra _
        & " >> " & quote & logPath & quote & " 2>&1" & quote

' 0 = the child window is never shown, False = do not wait for it
shell.Run command, 0, False
WScript.Quit 0
