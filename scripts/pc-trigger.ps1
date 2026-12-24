# Fallback trigger for review-agent while GitHub's own schedule doesn't fire.
# A Windows scheduled task runs this every 15 minutes (see README, "PC fallback trigger").
# It starts a normal review-agent run (same as the cron) unless one is already queued or running,
# so slow runs never pile up. Works only while this PC is on and `gh` is signed in.
param([string]$Gh = 'gh')

$repo = 'your-org/review-agent'
$log = Join-Path $env:LOCALAPPDATA 'review-agent\trigger.log'
New-Item -ItemType Directory -Force (Split-Path $log) | Out-Null
function Write-TriggerLog([string]$m) { "$(Get-Date -Format s) $m" | Add-Content -Path $log -Encoding utf8 }

try {
    # Filter in PowerShell: Windows PowerShell 5.1 strips double quotes inside native arguments (--jq).
    $json = & $Gh run list --repo $repo --workflow review-agent.yml --limit 20 --json status 2>&1
    if ($LASTEXITCODE -ne 0) { throw "gh run list failed: $json" }
    $active = @(($json | Out-String | ConvertFrom-Json) | Where-Object { $_.status -ne 'completed' }).Count
    if ([int]$active -gt 0) {
        Write-TriggerLog "skip: $active run(s) queued or running"
    } else {
        $out = & $Gh workflow run review-agent.yml --repo $repo 2>&1
        if ($LASTEXITCODE -ne 0) { throw "gh workflow run failed: $out" }
        Write-TriggerLog "started: $out"
    }
} catch {
    Write-TriggerLog "error: $_"
}

# Keep the log small.
if ((Get-Item $log).Length -gt 200KB) {
    $tail = Get-Content $log -Tail 500
    Set-Content -Path $log -Value $tail -Encoding utf8
}
