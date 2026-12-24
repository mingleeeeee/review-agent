<#
Stores one secret for scripts/local-run.ps1, encrypted with Windows DPAPI: only this Windows user on this PC
can read it back. Run it yourself and paste the value at the prompt (it is not shown and not logged):

  powershell -NoProfile -ExecutionPolicy Bypass -File scripts\local-secret.ps1 -Name AGENT_ANTHROPIC_API_KEY

Names: AGENT_ANTHROPIC_API_KEY (the API key), TARGET_REPO_TOKEN (fine-grained, read-only on
your-org/your-repo: Contents, Pull requests, Metadata), SLACK_WEBHOOK_URL (#claude-review-agent).
-Remove deletes a stored secret.
#>
param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('AGENT_ANTHROPIC_API_KEY', 'TARGET_REPO_TOKEN', 'SLACK_WEBHOOK_URL')]
    [string]$Name,
    [string]$Root = (Join-Path $env:USERPROFILE 'review-agent-local'),
    [switch]$Remove
)
$dir = Join-Path $Root 'secrets'
$file = Join-Path $dir "$Name.xml"
if ($Remove) {
    Remove-Item -LiteralPath $file -ErrorAction SilentlyContinue
    Write-Host "$Name removed"
    return
}
New-Item -ItemType Directory -Force $dir | Out-Null
$value = Read-Host -AsSecureString -Prompt "Paste $Name"
if ($value.Length -eq 0) { Write-Host 'Nothing entered; nothing saved.'; return }
$value | Export-Clixml -LiteralPath $file
Write-Host "$Name saved to $file (DPAPI, this Windows user only)"
