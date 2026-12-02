' NoteDawg launcher: the app in its own native window (no tabs, no address bar).
'
' Chrome FIRST, Edge as fallback (changed 2026-09-01).
'
' Both browsers use the same Chromium app-window pattern, so this is a one-word
' change in behaviour, but it matters: in Edge the DAWG OFFICE editor iframe is
' constructed and then never boots. Verified from the app's own breadcrumbs,
' which reach "editor-constructed" and stop with no onAppReady and no onError.
' The identical build, config and Document Server work first time in Chrome on
' the same machine, and a plain test page embedding the same editor cross-origin
' works in Edge too, so the fault is narrow and still unexplained. Until it is
' understood, ship the browser that works.
'
' Each browser keeps its own profile dir, so the login persists per browser and
' switching does not log Pat out of the other one.
'
' The earlier pywebview shell hung during WebView2 init on this machine (window
' created, never shown - see FAILURE-LOG 2026-08-30); this pattern is the
' reliable one in Pat's fleet.

Option Explicit

Dim shell, fso, url, browser, dataDir, cmd, profileName

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")

url = shell.Environment("PROCESS")("NOTEDAWG_URL")
If Len(url) = 0 Then url = "http://127.0.0.1:8090/"

browser = ""
profileName = ""

' Chrome first: the editor demonstrably works here.
If fso.FileExists("C:\Program Files\Google\Chrome\Application\chrome.exe") Then
    browser = "C:\Program Files\Google\Chrome\Application\chrome.exe"
    profileName = "NoteDawgApp-Chrome"
ElseIf fso.FileExists("C:\Program Files (x86)\Google\Chrome\Application\chrome.exe") Then
    browser = "C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"
    profileName = "NoteDawgApp-Chrome"
ElseIf fso.FileExists(shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Google\Chrome\Application\chrome.exe") Then
    browser = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\Google\Chrome\Application\chrome.exe"
    profileName = "NoteDawgApp-Chrome"
ElseIf fso.FileExists("C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe") Then
    browser = "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
    profileName = "NoteDawgApp"
ElseIf fso.FileExists("C:\Program Files\Microsoft\Edge\Application\msedge.exe") Then
    browser = "C:\Program Files\Microsoft\Edge\Application\msedge.exe"
    profileName = "NoteDawgApp"
End If

If browser = "" Then
    MsgBox "Neither Chrome nor Edge was found. NoteDawg needs one for its app window." & vbCrLf & _
           "Opening in the default browser instead.", vbExclamation, "NoteDawg"
    shell.Run url, 1, False
Else
    dataDir = shell.ExpandEnvironmentStrings("%LOCALAPPDATA%") & "\" & profileName
    cmd = """" & browser & """ --app=""" & url & """" & _
          " --window-size=1380,920" & _
          " --user-data-dir=""" & dataDir & """" & _
          " --no-first-run --no-default-browser-check"
    shell.Run cmd, 1, False
End If
