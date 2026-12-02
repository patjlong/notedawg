# ppt2pdf.ps1 - convert one .ppt/.pptx to PDF via PowerPoint COM automation.
# Windows PowerShell 5.1. PowerPoint lives at
#   C:\Program Files\Microsoft Office\root\Office16\POWERPNT.EXE
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File ppt2pdf.ps1 `
#       -InputFile "C:\path\deck.pptx" -OutputFile "C:\path\deck.pdf"
# Prints the output path on success and exits 0. Exits 1 on any failure.
# try/finally guarantees PowerPoint never leaks as a zombie process.

param(
    [Parameter(Mandatory = $true)][string]$InputFile,
    [Parameter(Mandatory = $true)][string]$OutputFile
)

$ok = $false
$failReason = $null
$ppt = $null
$pres = $null

try {
    $ErrorActionPreference = "Stop"

    $resolved = Resolve-Path -LiteralPath $InputFile
    $InputFile = $resolved.Path
    $ext = [System.IO.Path]::GetExtension($InputFile).ToLowerInvariant()
    if ($ext -ne ".ppt" -and $ext -ne ".pptx") {
        throw "Unsupported input '$InputFile' (need .ppt or .pptx)"
    }

    if (-not [System.IO.Path]::IsPathRooted($OutputFile)) {
        $OutputFile = Join-Path -Path (Get-Location).Path -ChildPath $OutputFile
    }
    $outDir = Split-Path -Parent $OutputFile
    if ($outDir -and -not (Test-Path -LiteralPath $outDir)) {
        New-Item -ItemType Directory -Force -Path $outDir | Out-Null
    }
    if (Test-Path -LiteralPath $OutputFile) {
        Remove-Item -LiteralPath $OutputFile -Force -Confirm:$false
    }

    $ppt = New-Object -ComObject PowerPoint.Application
    # Open(FileName, ReadOnly, Untitled, WithWindow). PowerShell booleans
    # marshal to msoTrue/msoFalse, so WithWindow:$false keeps it headless.
    $pres = $ppt.Presentations.Open($InputFile, $true, $true, $false)
    $pres.SaveAs($OutputFile, 32)   # 32 = ppSaveAsPDF

    if (-not (Test-Path -LiteralPath $OutputFile)) {
        throw "PowerPoint reported success but '$OutputFile' was not written"
    }
    $ok = $true
}
catch {
    $failReason = $_.Exception.Message
}
finally {
    if ($null -ne $pres) {
        try { $pres.Close() } catch {}
        try { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($pres) } catch {}
        $pres = $null
    }
    if ($null -ne $ppt) {
        try { $ppt.Quit() } catch {}
        try { [void][System.Runtime.InteropServices.Marshal]::ReleaseComObject($ppt) } catch {}
        $ppt = $null
    }
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
    [GC]::Collect()
    [GC]::WaitForPendingFinalizers()
}

if ($ok) {
    Write-Output $OutputFile
    exit 0
}
else {
    [Console]::Error.WriteLine("ppt2pdf failed: $failReason")
    exit 1
}
