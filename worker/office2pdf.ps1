# office2pdf.ps1 - convert one Office document to PDF with the installed Office
# COM automation (Word / Excel / PowerPoint). Used by the NoteDawg worker to
# render browser previews of class files. LibreOffice is not installed on this
# laptop; PowerPoint/Word/Excel are (verified 2026-08-28).
#
#   powershell -NoProfile -ExecutionPolicy Bypass -File office2pdf.ps1 -InputFile x.docx -OutputFile x.pdf

param(
    [Parameter(Mandatory = $true)][string]$InputFile,
    [Parameter(Mandatory = $true)][string]$OutputFile
)

$ErrorActionPreference = "Stop"

if (-not (Test-Path $InputFile)) {
    Write-Error "input not found: $InputFile"
    exit 1
}
$InputFile = (Resolve-Path $InputFile).Path
$outDir = Split-Path $OutputFile -Parent
if ($outDir -and -not (Test-Path $outDir)) {
    New-Item -ItemType Directory -Force $outDir | Out-Null
}

$ext = [System.IO.Path]::GetExtension($InputFile).ToLower()
$app = $null

try {
    switch -Regex ($ext) {
        '\.(doc|docx|odt|rtf|txt)$' {
            $app = New-Object -ComObject Word.Application
            $app.Visible = $false
            $app.DisplayAlerts = 0
            $doc = $app.Documents.Open($InputFile, $false, $true)   # confirm, readonly
            $doc.SaveAs([ref]$OutputFile, [ref]17)                  # wdFormatPDF
            $doc.Close([ref]0)
        }
        '\.(xls|xlsx|ods|csv)$' {
            $app = New-Object -ComObject Excel.Application
            $app.Visible = $false
            $app.DisplayAlerts = $false
            $wb = $app.Workbooks.Open($InputFile, 0, $true)          # readonly
            $wb.ExportAsFixedFormat(0, $OutputFile)                  # xlTypePDF
            $wb.Close($false)
        }
        '\.(ppt|pptx|odp)$' {
            $app = New-Object -ComObject PowerPoint.Application
            $pres = $app.Presentations.Open($InputFile, $true, $true, $false)
            $pres.SaveAs($OutputFile, 32)                            # ppSaveAsPDF
            $pres.Close()
        }
        default {
            Write-Error "no converter for $ext"
            exit 2
        }
    }
    Write-Output $OutputFile
    exit 0
} finally {
    if ($app) {
        try { $app.Quit() } catch {}
        try { [System.Runtime.Interopservices.Marshal]::ReleaseComObject($app) | Out-Null } catch {}
        [System.GC]::Collect()
        [System.GC]::WaitForPendingFinalizers()
    }
}
