# Tests for scripts/local-run.ps1 with docker and git faked (nothing is built, pulled or run).
# Run: pwsh -NoProfile -File tests/local_run.Tests.ps1   (also from tests/test_runner.py on Windows).
# Exits 1 if any check failed.
$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Path
. (Join-Path $here '..\scripts\local-run.ps1')

$script:failed = 0
function Check([bool]$Cond, [string]$What) {
    if ($Cond) { Write-Host "ok   $What" } else { Write-Host "FAIL $What"; $script:failed++ }
}

$psExe = (Get-Process -Id $PID).Path

# --- the process helper (real processes) -------------------------------------------------------------------
$args1 = @('plain', 'with space', 'quo"te', 'trail\', 'C:\a b\c\', '', 'x\"y')
$echoScript = Join-Path ([IO.Path]::GetTempPath()) "ra-echo-$PID.ps1"
'foreach ($a in $args) { "[" + $a + "]" }' | Set-Content -LiteralPath $echoScript
$echo = Invoke-RaProcess $psExe (@('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $echoScript) + $args1) 60
Remove-Item -LiteralPath $echoScript
Check (($echo.Out -join '|') -eq (($args1 | ForEach-Object { "[$_]" }) -join '|')) "arguments reach the program unchanged: $($echo.Out -join '|')"
$slow = Invoke-RaProcess $psExe @('-NoProfile', '-Command', 'Start-Sleep 30') 2
Check ($slow.Code -eq 124 -and ($slow.Out -join ' ').Contains('killed after 2s')) 'a hung program is killed at its time limit'
$mix = Invoke-RaProcess $psExe @('-NoProfile', '-Command', '[Console]::Out.Write("out-no-newline"); [Console]::Error.WriteLine("err-line")') 60
Check ($mix.Out -contains 'out-no-newline' -and $mix.Out -contains 'err-line') "stdout and stderr stay on separate lines: $($mix.Out -join '|')"
$env:RA_TEST_VAR = 'inherited'
$inh = Invoke-RaProcess $psExe @('-NoProfile', '-Command', '$env:RA_TEST_VAR; exit 3') 60
Remove-Item env:RA_TEST_VAR
Check ($inh.Code -eq 3 -and $inh.Out -contains 'inherited') 'exit code and environment pass through'
$flood = Invoke-RaProcess $psExe @('-NoProfile', '-Command', '$l = "x" * 1000; for ($i = 0; $i -lt 20000; $i++) { [Console]::Out.WriteLine($l) }; "LAST"') 120 5000
Check ((($flood.Out -join "`n").Length -lt 7000) -and $flood.Out[-1] -eq 'LAST' -and $flood.Out[0] -eq '(earlier output cut)') "a 20 MB flood keeps only the last 5000 chars ($(($flood.Out -join "`n").Length))"
$treeScript = Join-Path ([IO.Path]::GetTempPath()) "ra-tree-$PID.ps1"
"Start-Process -FilePath '$psExe' -ArgumentList '-NoProfile','-Command','Set-Content -LiteralPath ''$treeScript.pid'' -Value `$PID; Start-Sleep 60' -WindowStyle Hidden; Start-Sleep 60" | Set-Content -LiteralPath $treeScript
$tree = Invoke-RaProcess $psExe @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File', $treeScript) 4
Start-Sleep 1
$childPid = [int](Get-Content -LiteralPath "$treeScript.pid")
Check ($tree.Code -eq 124 -and -not (Get-Process -Id $childPid -ErrorAction SilentlyContinue)) 'a killed program takes its child processes with it'
Remove-Item -LiteralPath $treeScript, "$treeScript.pid" -ErrorAction SilentlyContinue

# --- fixtures ----------------------------------------------------------------------------------------------
function New-Fixture([string]$Matrix = '[]', [string]$HasWork = 'true', [int]$TriageExit = 0, [int]$InferExit = 0,
                     [int]$DisconnectExit = 0, [string[]]$TestOut = @('## pytest', 'pr_tests_exit=0'), [string[]]$Leftover = @(), [string]$LocalImage = '') {
    $root = Join-Path ([IO.Path]::GetTempPath()) ("ra-test-" + [guid]::NewGuid().ToString('N'))
    $paths = Get-RaPaths $root
    foreach ($d in @($paths.Repo, $paths.Secrets, (Join-Path $paths.Repo '.git'), (Join-Path $paths.Repo 'state'))) {
        New-Item -ItemType Directory -Force $d | Out-Null
    }
    '{"seeded": true}' | Set-Content -LiteralPath (Join-Path $paths.Repo 'state\ledger.json')
    $script:fx = @{ Calls = [Collections.ArrayList]::new(); Env = [Collections.ArrayList]::new(); Timeouts = @{}; MaxChars = @{}
                    Matrix = $Matrix; HasWork = $HasWork; TriageExit = $TriageExit; InferExit = $InferExit
                    DisconnectExit = $DisconnectExit; TestOut = $TestOut; Leftover = $Leftover; LocalImage = $LocalImage; Paths = $paths }
    return $paths
}

function Set-FakeSecrets($Paths) {
    foreach ($k in @('TARGET_REPO_TOKEN', 'SLACK_WEBHOOK_URL', 'AGENT_ANTHROPIC_API_KEY')) {
        ConvertTo-SecureString "value-of-$k" -AsPlainText -Force | Export-Clixml -LiteralPath (Join-Path $Paths.Secrets "$k.xml")
    }
}

# Fakes: record every call, its time limit, and the env vars present when it was made.
function Invoke-Git([string[]]$GitArgs, [int]$TimeoutSec = 300) {
    [void]$script:fx.Calls.Add('git ' + ($GitArgs -join ' ')); @{ Code = 0; Out = @('abc123def456') }
}
function Invoke-Docker([string[]]$DockerArgs, [int]$TimeoutSec = 300, [int]$MaxChars = 200000) {
    $line = 'docker ' + ($DockerArgs -join ' ')
    $script:fx.MaxChars[$line] = $MaxChars
    [void]$script:fx.Calls.Add($line)
    $script:fx.Timeouts[$line] = $TimeoutSec
    $present = @('TARGET_REPO_TOKEN', 'SLACK_WEBHOOK_URL', 'AGENT_ANTHROPIC_API_KEY', 'TESTS', 'TESTS_MATRIX', 'MANUAL_PR',
                 'GITHUB_OUTPUT', 'REVIEW_AGENT_LOCAL') | Where-Object { Test-Path "env:$_" }
    [void]$script:fx.Env.Add(@{ Call = $line; Env = @($present) })
    $last = $DockerArgs[-1]
    if ($DockerArgs[0] -eq 'run' -and $last -eq 'triage') {
        [IO.File]::WriteAllText((Join-Path $script:fx.Paths.Work 'triage.out'), "has_work=$($script:fx.HasWork)`ntests_matrix=$($script:fx.Matrix)`n")
        return @{ Code = $script:fx.TriageExit; Out = @('triaged') }
    }
    if ($DockerArgs[0] -eq 'run' -and $last -eq 'fetch-src') {
        New-Item -ItemType Directory -Force (Join-Path $script:fx.Paths.Work 'src') | Out-Null
        foreach ($leg in (ConvertFrom-Json $script:fx.Matrix)) {
            if ($leg.pr -ne 99) { 'tgz' | Set-Content -LiteralPath (Join-Path $script:fx.Paths.Work "src\$($leg.pr).tgz") }
        }
        return @{ Code = 0; Out = @() }
    }
    if ($DockerArgs[0] -eq 'run' -and $last -eq 'infer') { return @{ Code = $script:fx.InferExit; Out = @() } }
    if ($DockerArgs[0] -eq 'network') { return @{ Code = $script:fx.DisconnectExit; Out = @('no such network') } }
    if ($DockerArgs[0] -eq 'exec' -and $DockerArgs[2] -eq 'tail') { return @{ Code = 0; Out = $script:fx.TestOut } }
    if ($DockerArgs[0] -eq 'ps') { return @{ Code = 0; Out = $(if ($DockerArgs[-1] -eq 'label=review-agent-local=1') { $script:fx.Leftover } else { @() }) } }
    if ($DockerArgs[0] -eq 'image' -and $DockerArgs[1] -eq 'ls') { return @{ Code = 0; Out = @('review-agent-local:abc123def456', 'review-agent-local:old') } }
    if ($DockerArgs[0] -eq 'image' -and $DockerArgs[1] -eq 'inspect' -and $DockerArgs[2] -eq $script:fx.LocalImage) { return @{ Code = 0; Out = @('ok') } }
    if ($DockerArgs[0] -eq 'image' -and $DockerArgs[1] -eq 'inspect') { return @{ Code = 1; Out = @() } }
    return @{ Code = 0; Out = @() }
}
function Get-Runs { @($script:fx.Calls | Where-Object { $_ -like 'docker run *' }) }
function Get-Steps { (@(Get-Runs) | ForEach-Object { ($_ -split ' ')[-1] }) -join ',' }
function Get-RunFor([string]$Phase) { @(Get-Runs | Where-Object { $_ -like "* $Phase" })[0] }
function Get-EnvFor([string]$Like) { (@($script:fx.Env | Where-Object { $_.Call -like $Like })[0].Env) -join ',' }
function Get-Index([string]$Like) { $i = 0; foreach ($c in $script:fx.Calls) { if ($c -like $Like) { return $i }; $i++ }; return -1 }
function Get-LastIndex([string]$Like) { $r = -1; $i = 0; foreach ($c in $script:fx.Calls) { if ($c -like $Like) { $r = $i }; $i++ }; return $r }

# --- a full run with two PRs to test (one whose head can't be fetched) -------------------------------------
$sha = 'c' * 40
$matrix = '[{"pr":5,"sha":"' + $sha + '","tests":"tests/test_a.py tests/test_b.py"},{"pr":99,"sha":"' + ('d' * 40) + '","tests":"tests/test_c.py"}]'
# the PR's own output tries to forge the head line of the log
$paths = New-Fixture -Matrix $matrix -TestOut @("head=$('e' * 40)", 'pr_tests_exit=0') -Leftover @('0123456789ab')
Set-FakeSecrets $paths
Invoke-RaMain $paths.Root ''

Check ((Get-Steps) -eq 'triage,fetch-src,1200,prepare,infer,finish') "phases run in order: $(Get-Steps)"
Check ((Get-EnvFor '* triage') -eq 'TARGET_REPO_TOKEN,SLACK_WEBHOOK_URL,GITHUB_OUTPUT,REVIEW_AGENT_LOCAL') "triage gets the GitHub token + webhook only: $(Get-EnvFor '* triage')"
Check ((Get-EnvFor 'docker run * fetch-src') -eq 'TARGET_REPO_TOKEN,TESTS_MATRIX,REVIEW_AGENT_LOCAL') 'fetch-src gets the GitHub token only'
Check ((Get-EnvFor 'docker run * prepare') -eq 'TARGET_REPO_TOKEN,REVIEW_AGENT_LOCAL') 'prepare gets the GitHub token only'
Check ((Get-EnvFor 'docker run * infer') -eq 'AGENT_ANTHROPIC_API_KEY,REVIEW_AGENT_LOCAL') 'infer gets the API key only'
Check ((Get-EnvFor 'docker run * finish') -eq 'SLACK_WEBHOOK_URL,REVIEW_AGENT_LOCAL') 'finish gets the webhook only'
Check ((Get-EnvFor 'docker run -d *') -eq 'TESTS') "the PR's tests container gets no secret: $(Get-EnvFor 'docker run -d *')"
Check (-not ($script:fx.Env | Where-Object { $_.Call -like 'docker exec *' -and $_.Env.Count -gt 0 })) 'nothing is in the environment while PR code runs'
Check (-not ($script:fx.Calls -join "`n").Contains('value-of-')) 'no secret value on any command line'
Check (-not (Get-Runs | Where-Object { $_ -match '-e [A-Z_]+=' })) 'env vars go in by name only (-e NAME)'
foreach ($k in @('TARGET_REPO_TOKEN', 'SLACK_WEBHOOK_URL', 'AGENT_ANTHROPIC_API_KEY', 'TESTS', 'TESTS_MATRIX', 'GITHUB_OUTPUT', 'REVIEW_AGENT_LOCAL')) {
    Check (-not (Test-Path "env:$k")) "$k is gone from this process afterwards"
}
$t = Get-RunFor '1200'
Check ($t -like 'docker run -d --name pr-tests-5 --label review-agent-local=1 --cap-drop ALL --security-opt no-new-privileges *') 'the tests container has no capabilities and no privilege gain'
Check ($t -like '*--memory 6g*' -and $t -like '*--pids-limit*' -and $t -like '*--log-opt max-size=1m*' -and $t -like '*--tmpfs /out:size=64m*') 'the tests container has resource and output limits'
Check ($t -like "*-v $(Join-Path $paths.Work 'src\5.tgz'):/in/src.tgz:ro*") "only that PR's archive is mounted, read-only"
Check ($t -notlike '*/app/*' -and $t -notlike '*review-agent-target*') 'no state, work or target folder is mounted into the tests'
$iInstall = Get-Index 'docker exec pr-tests-5 bash -c *install*'
$iOff = Get-Index 'docker network disconnect bridge pr-tests-5'
$iTest = Get-Index 'docker exec pr-tests-5 bash -c *pr-tests.sh test*'
Check ($iInstall -ge 0 -and $iInstall -lt $iOff -and $iOff -lt $iTest) "pip install, then the network is cut, then the PR's tests ($iInstall,$iOff,$iTest)"
Check ((Get-Index 'docker exec pr-tests-5 tail -c 60000 /out/log') -gt $iTest) 'only the last 60 KB of output is read back'
Check ($script:fx.MaxChars['docker exec pr-tests-5 tail -c 60000 /out/log'] -eq 70000) 'and the host keeps at most 70 KB of it'
Check (@($script:fx.Calls | Where-Object { $_ -like 'docker exec pr-tests-5 bash -c *' -and $_ -notlike '*-c exec </dev/null >/dev/null 2>&1; timeout *' }).Count -eq 0) 'nothing in the container keeps the exec pipe'
Check (@(Get-Runs | Where-Object { $_ -notlike '* --label review-agent-local=1 *' }).Count -eq 0) 'every container carries the review-agent-local label'
Check ((Get-Content -LiteralPath $paths.Log -Raw).Contains('tests #5: install exit=0 test exit=0')) 'exit codes of the tests steps are logged'
Check ((Get-LastIndex 'docker rm -f pr-tests-5') -gt $iTest) 'the tests container is removed afterwards'
Check ((Get-Index 'docker pull -q python:3.12') -lt (Get-Index 'docker run -d *')) 'the tests image is pulled before, quietly'
Check (@(Get-Runs | Where-Object { $_ -like '*pr-tests-99*' }).Count -eq 0) 'a PR whose head could not be fetched gets no tests container'
$log = [IO.File]::ReadAllText((Join-Path $paths.Work 'tests\test-5\test-5.txt'))
Check ($log.StartsWith("head=$sha`n")) 'the test log starts with the head line written by the script'
Check ($log.Contains("head=$('e' * 40)") -and $log.IndexOf("head=$sha") -eq 0) "the PR's forged head line is only content after it"
$infer = Get-RunFor 'infer'
Check ($infer -like '* -v *data\work:/app/work *review-agent-local:abc123def456 infer' -and ([regex]::Matches($infer, ' -v ')).Count -eq 1) "infer sees only the work folder: $infer"
Check ((Get-RunFor 'prepare') -like '*review-agent-target:/app/target*') 'prepare uses the target volume'
Check ($script:fx.Timeouts[$infer] -eq 10800 -and $script:fx.Timeouts[(Get-RunFor 'triage')] -eq 1800) 'every phase has a time limit'
Check (-not ($script:fx.Timeouts.Values | Where-Object { $_ -le 0 -or $_ -gt 10800 })) 'every docker call has a time limit'
Check ([IO.File]::ReadAllText((Join-Path $paths.State 'ledger.json')).Contains('seeded')) 'first run starts from the repo state'
Check (@($script:fx.Calls | Where-Object { $_ -like 'docker build *' }).Count -eq 1) 'the image is built for a new commit'
Check (@($script:fx.Calls | Where-Object { $_ -eq 'docker rmi review-agent-local:old' }).Count -eq 1) 'older images are removed'
Check (@($script:fx.Calls | Where-Object { $_ -eq 'docker rmi review-agent-local:abc123def456' }).Count -eq 0) 'the new image is kept'
Check (-not ($script:fx.Calls | Where-Object { $_ -like 'git *pull*' })) 'a scheduled run never pulls new code'
Check ((Get-Index 'docker rm -f 0123456789ab') -ge 0 -and (Get-Index 'docker rm -f 0123456789ab') -lt (Get-Index 'docker run *')) 'containers a killed run left are removed first'

# --- tests-image.txt: a local image with the packages installed ------------------------------------------------
$paths = New-Fixture -Matrix $matrix -LocalImage 'my-tests:1'
Set-FakeSecrets $paths
"my-tests:1`n" | Set-Content -LiteralPath (Join-Path $paths.Root 'tests-image.txt')
Invoke-RaMain $paths.Root ''
Check ((Get-RunFor '1200') -like '* my-tests:1 sleep 1200') "the PR's tests run in the image of tests-image.txt: $(Get-RunFor '1200')"
Check ((Get-RunFor '1200') -like '*--cap-drop ALL --security-opt no-new-privileges *' -and (Get-EnvFor 'docker run -d *') -eq 'TESTS') 'with the same limits and no secret'
Check ((Get-Index 'docker pull *') -eq -1) 'a local image is never pulled'
Check ((Get-Index 'docker network disconnect bridge pr-tests-5') -lt (Get-Index 'docker exec pr-tests-5 bash -c *pr-tests.sh test*')) 'the network is still cut before the tests'
foreach ($bad in @('not-here:1', '--privileged x:1', '')) {
    $paths = New-Fixture -Matrix $matrix
    Set-FakeSecrets $paths
    "$bad`n" | Set-Content -LiteralPath (Join-Path $paths.Root 'tests-image.txt')
    Invoke-RaMain $paths.Root ''
    Check ((Get-RunFor '1200') -like '* python:3.12 sleep 1200' -and (Get-Index 'docker pull -q python:3.12') -ge 0) "'$bad' falls back to python:3.12"
}

# --- -Update pulls ------------------------------------------------------------------------------------------
$paths = New-Fixture -HasWork 'false'
Set-FakeSecrets $paths
Invoke-RaMain $paths.Root '' -Update
Check (@($script:fx.Calls | Where-Object { $_ -like 'git * pull -q --ff-only origin main' }).Count -eq 1) '-Update pulls main'

# --- network can't be cut: the PR's tests don't run -------------------------------------------------------
$paths = New-Fixture -Matrix $matrix -DisconnectExit 1
Set-FakeSecrets $paths
Invoke-RaMain $paths.Root ''
Check ((Get-Index 'docker exec pr-tests-5 bash -c *pr-tests.sh test*') -eq -1) "no tests run while the container is still online"
Check ([IO.File]::ReadAllText((Join-Path $paths.Work 'tests\test-5\test-5.txt')).Contains('could not be taken off the network')) 'the log says why'

# --- no work: stops after triage -------------------------------------------------------------------------------
$paths = New-Fixture -HasWork 'false'
Set-FakeSecrets $paths
Invoke-RaMain $paths.Root '643, 660'
Check ((Get-Runs).Count -eq 1) 'nothing after triage when there is no work'
Check ((Get-EnvFor '* triage') -like '*MANUAL_PR*') 'a manual PR list goes to triage'

# --- no PR with tests: no fetch-src, no tests container ----------------------------------------------------------
$paths = New-Fixture -Matrix '[]'
Set-FakeSecrets $paths
Invoke-RaMain $paths.Root ''
Check ((Get-Steps) -eq 'triage,prepare,infer,finish') 'no fetch or tests without test files'

# --- infer fails: finish still runs ---------------------------------------------------------------------------------
$paths = New-Fixture -InferExit 124
Set-FakeSecrets $paths
Invoke-RaMain $paths.Root ''
Check (@(Get-Runs)[-1] -like '* finish') 'finish runs after a failed or killed infer'
Check ((Get-LastIndex 'docker rm -f review-agent-infer') -gt (Get-Index 'docker run * infer')) 'a killed phase container is removed'

# --- triage fails: nothing else runs ----------------------------------------------------------------------------------
$paths = New-Fixture -TriageExit 1
Set-FakeSecrets $paths
Invoke-RaMain $paths.Root ''
Check ((Get-Runs).Count -eq 1) 'nothing runs after a failed triage'

# --- no GitHub token: nothing runs -------------------------------------------------------------------------------------
$paths = New-Fixture
Invoke-RaMain $paths.Root ''
Check ((Get-Runs).Count -eq 0) 'no container without the GitHub token'
Check ([IO.File]::ReadAllText($paths.Log).Contains('TARGET_REPO_TOKEN is not set')) 'the log says which secret is missing'

# --- one run at a time; a manual request waits ---------------------------------------------------------------------------
$paths = New-Fixture
Set-FakeSecrets $paths
$held = Enter-RaLock $paths.Lock
try {
    Invoke-RaMain $paths.Root ''
    Check ((Get-Runs).Count -eq 0) 'a scheduled run is skipped while one is going'
    Check ([IO.File]::ReadAllText($paths.Log).Contains('a run is already going')) 'the skip is logged'
    Invoke-RaMain $paths.Root '643' -WaitSec 1
    Check ((Get-Runs).Count -eq 0 -and [IO.File]::ReadAllText($paths.Log).Contains('manual 643 not run')) 'a manual request that waited too long says so'
} finally { $held.Dispose() }
$job = Start-Job -ScriptBlock { param($p) $h = [IO.File]::Open($p, 'OpenOrCreate', 'ReadWrite', 'None'); Start-Sleep 3; $h.Dispose() } -ArgumentList $paths.Lock
Start-Sleep 1
Invoke-RaMain $paths.Root '643' -WaitSec 30
Receive-Job $job -Wait -AutoRemoveJob | Out-Null
Check ((Get-Runs).Count -gt 0 -and [IO.File]::ReadAllText($paths.Log).Contains('waiting for the running run')) 'a manual request runs once the other run ends'

# --- secrets round-trip through DPAPI ---------------------------------------------------------------------------------
Check ((Read-RaSecret $paths.Secrets 'AGENT_ANTHROPIC_API_KEY') -eq 'value-of-AGENT_ANTHROPIC_API_KEY') 'a stored secret reads back'
Check ($null -eq (Read-RaSecret $paths.Secrets 'NOPE')) 'a missing secret reads as nothing'
Check (-not [IO.File]::ReadAllText((Join-Path $paths.Secrets 'TARGET_REPO_TOKEN.xml')).Contains('value-of-')) 'secret files are encrypted'

# --- Docker not running ------------------------------------------------------------------------------------------------
$paths = New-Fixture
Set-FakeSecrets $paths
function Invoke-Docker([string[]]$DockerArgs, [int]$TimeoutSec = 300) { [void]$script:fx.Calls.Add('docker ' + ($DockerArgs -join ' ')); @{ Code = 124; Out = @('(killed after 60s)') } }
Invoke-RaMain $paths.Root ''
Check ((Get-Runs).Count -eq 0 -and [IO.File]::ReadAllText($paths.Log).Contains('Docker is not running')) 'Docker down or hung: skip and log'

if ($script:failed) { Write-Host "$script:failed check(s) failed"; exit 1 }
Write-Host 'all checks passed'
exit 0
