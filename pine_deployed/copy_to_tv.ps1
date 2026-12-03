# Puts the Pine scripts of one market on the clipboard, one after the other, for pasting into TradingView.
#
#   powershell -ExecutionPolicy Bypass -File copy_to_tv.ps1 NQ        (NQ ES GC CL YM NKD RTY SI)
#
# For each script: the code is copied -> in TradingView's Pine Editor: Open > New strategy, Ctrl+A, Ctrl+V,
# Ctrl+S (keep the name it suggests), "Add to chart" -> back here, press Enter for the next one.
param([Parameter(Mandatory = $true)][string]$Market)

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$rows = Import-Csv (Join-Path $here "index.csv") | Where-Object { $_.market -eq $Market.ToUpper() }
if (-not $rows) { Write-Host "No scripts for market '$Market' in index.csv"; exit 1 }

$n = @($rows).Count
$i = 0
foreach ($r in $rows) {
    $i++
    $path = Join-Path $here $r.pine_file
    Get-Content -LiteralPath $path -Raw -Encoding UTF8 | Set-Clipboard
    Write-Host ""
    Write-Host ("[{0}/{1}] COPIED: {2}" -f $i, $n, $r.card_name) -ForegroundColor Green
    Write-Host "  TradingView: Pine Editor > Open > New strategy, Ctrl+A, Ctrl+V, Ctrl+S, Add to chart"
    if ($i -lt $n) { Read-Host "  Press Enter for the next script" | Out-Null }
}
Write-Host ""
Write-Host "Done - all $n $($Market.ToUpper()) scripts were copied. Save the layout (Ctrl+S on the chart)." -ForegroundColor Cyan
