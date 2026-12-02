# Registers the NoteDawg live watcher to start at logon and (optionally)
# starts it now. Uses the per-user HKCU Run key because schtasks /SC ONLOGON
# requires elevation on this machine (verified 2026-08-31) and the Run key
# does not. Safe to rerun; it updates in place.
#
#   powershell -ExecutionPolicy Bypass -File register-live-watcher.ps1 -Start

param([string]$Pythonw, [switch]$Start)

$ErrorActionPreference = "Stop"

if (-not $Pythonw) {
    $Pythonw = (Get-Command pythonw.exe -ErrorAction Stop).Source
}
$worker = Join-Path (Split-Path $PSScriptRoot -Parent) "worker\notedawg_worker.py"
$name = "NoteDawgLiveWatcher"

if (-not (Test-Path $pythonw)) { Write-Error "pythonw not found at $pythonw"; exit 1 }
if (-not (Test-Path $worker)) { Write-Error "worker script not found at $worker"; exit 1 }
$cmd = '"{0}" "{1}" live-watch' -f $Pythonw, $worker
$runKey = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run"
Set-ItemProperty -Path $runKey -Name $name -Value $cmd
Write-Host "Registered '$name' in HKCU Run (starts at every logon)."
Write-Host "  runs: $cmd"
Write-Host "  log:  $env:USERPROFILE\.notedawg\live-watch.log"

if ($Start) {
    $running = Get-CimInstance Win32_Process -Filter "Name = 'pythonw.exe'" |
        Where-Object { $_.CommandLine -match "live-watch" }
    if ($running) {
        Write-Host "Already running (pid $($running.ProcessId))."
    } else {
        Start-Process -FilePath $pythonw -ArgumentList "`"$worker`" live-watch" -WindowStyle Hidden
        Write-Host "Started the watcher now (pythonw, background)."
    }
}
