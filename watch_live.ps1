param(
    [int]$IntervalSec = 60,
    [string]$AlertFile = "runtime/alerts.log"
)
$ErrorActionPreference = "SilentlyContinue"
while ($true) {
    $state = & python -c "from paperdesk.lockfile import DeskLock; l=DeskLock(); print('running' if not l.acquire() else 'stopped'); l.release()" 2>$null
    if ($state -ne "running") {
        $msg = "$(Get-Date -Format s) ALERT engine not running (lock free)"
        Add-Content -Path $AlertFile -Value $msg
        Write-Host $msg -ForegroundColor Red
    }
    if (Test-Path "runtime/desk.log") {
        $tail = Get-Content "runtime/desk.log" -Tail 50
        if ($tail -match "-2015") {
            $msg = "$(Get-Date -Format s) ALERT API key rejected (-2015) - IP whitelist or permission"
            Add-Content -Path $AlertFile -Value $msg
            Write-Host $msg -ForegroundColor Red
        }
        if ($tail -match "401/403") {
            $msg = "$(Get-Date -Format s) ALERT API key/permission rejected (401/403) - check IP whitelist"
            Add-Content -Path $AlertFile -Value $msg
            Write-Host $msg -ForegroundColor Red
        }
        if ($tail -match "equity_floor") {
            $msg = "$(Get-Date -Format s) ALERT equity floor hit - no new trades"
            Add-Content -Path $AlertFile -Value $msg
            Write-Host $msg -ForegroundColor Yellow
        }
    }
    Start-Sleep -Seconds $IntervalSec
}
