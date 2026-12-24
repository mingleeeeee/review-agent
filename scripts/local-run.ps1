<#
Runs review-agent on this PC in Docker (no GitHub Actions minutes). The Windows task review-agent-trigger
starts it every 15 minutes. Manual: local-run.ps1 -Pr 643,660 (reviews those PRs now, no settle wait; waits up
to an hour if a run is going). local-run.ps1 -Update pulls main into the clone first.

Each phase runs in its own container and gets only the secrets it needs, as the workflow's steps did:
  triage      read-only GitHub token + Slack webhook      no LLM
  fetch-src   read-only GitHub token                      archives each PR head (nothing executed)
  tests       NO secrets (python:3.12, one PR's archive)  pip install with network, then the PR's own test
                                                          files with the network cut; no capabilities
              pip install already runs code the PR controls (its build files) WITH the network, so a PR can
              reach the LAN and host.docker.internal from this PC; the network cut only covers the test step.
  prepare     read-only GitHub token                      prompts + source snapshots
  infer       Anthropic API key ONLY                  claude -p, Read/Grep/Glob only
  finish      Slack webhook                               reports, ledger, Slack post
Secrets are DPAPI-encrypted files (scripts/local-secret.ps1); a value is put in this process's environment
only while its container starts (docker run -e NAME), so it never appears on a command line or in a log.

The code that runs is the clone's current commit. Scheduled runs never pull: a push to review-agent main
(several people can push there) reaches this PC only when someone runs -Update here.

Layout under -Root (default %USERPROFILE%\review-agent-local):
  repo\      clone of your-org/review-agent (the image is built from it)
  data\      state\ and reports\ (kept between runs), work\ (this run only)
  secrets\   <NAME>.xml
  local-run.log
  tests-image.txt   optional: a local image to run the PRs' tests in (see Get-RaTestsImage)
Works in Windows PowerShell 5.1 and PowerShell 7.
#>
param(
    [string]$Pr = '',
    [string]$Root = (Join-Path $env:USERPROFILE 'review-agent-local'),
    [switch]$Update
)

$RepoUrl = 'https://github.com/your-org/review-agent.git'
$TargetVolume = 'review-agent-target'
$TestsImage = 'python:3.12'
$PhaseSecrets = @{
    'triage'    = @('TARGET_REPO_TOKEN', 'SLACK_WEBHOOK_URL')
    'fetch-src' = @('TARGET_REPO_TOKEN')
    'prepare'   = @('TARGET_REPO_TOKEN')
    'infer'     = @('AGENT_ANTHROPIC_API_KEY')
    'finish'    = @('SLACK_WEBHOOK_URL')
}
# Folders each phase sees (target = the Docker volume with the your-repo git data).
$PhaseMounts = @{
    'triage'    = @('state', 'reports', 'work')
    'fetch-src' = @('work', 'target')
    'prepare'   = @('state', 'reports', 'work', 'target')
    'infer'     = @('work')
    'finish'    = @('state', 'reports', 'work')
}
# Seconds before a phase's docker call is killed. infer reviews up to 12 PRs (12 min each at most).
$PhaseTimeout = @{ 'triage' = 1800; 'fetch-src' = 1800; 'prepare' = 1800; 'infer' = 10800; 'finish' = 1800 }

function Get-RaPaths([string]$Root) {
    $data = Join-Path $Root 'data'
    [pscustomobject]@{
        Root = $Root; Repo = (Join-Path $Root 'repo'); Data = $data; Secrets = (Join-Path $Root 'secrets')
        State = (Join-Path $data 'state'); Reports = (Join-Path $data 'reports'); Work = (Join-Path $data 'work')
        Log = (Join-Path $Root 'local-run.log'); Lock = (Join-Path $Root 'local-run.lock')
    }
}

function Write-RaLog([string]$Path, [string]$Message) {
    $line = "$(Get-Date -Format s) $Message"
    Write-Host $line
    [IO.File]::AppendAllText($Path, $line + "`n", [Text.UTF8Encoding]::new($false))
}

# One argument quoted for a Windows command line (the rules CommandLineToArgvW reads back).
function ConvertTo-RaArg([string]$Arg) {
    if ($Arg -ne '' -and $Arg -notmatch '[\s"]') { return $Arg }
    $sb = [Text.StringBuilder]::new('"')
    $bs = 0
    foreach ($c in $Arg.ToCharArray()) {
        if ($c -eq '\') { $bs++; continue }
        if ($c -eq '"') { [void]$sb.Append('\' * (2 * $bs + 1)).Append('"') }
        else { [void]$sb.Append('\' * $bs).Append($c) }
        $bs = 0
    }
    [void]$sb.Append('\' * (2 * $bs)).Append('"')
    return $sb.ToString()
}

# Drains a stream to the end but keeps only its last MaxChars characters, so a flood of output (e.g. from a
# PR's code) costs no memory here and never blocks the child on a full pipe.
if (-not ('RaTailReader' -as [type])) {
    Add-Type -TypeDefinition @"
using System;
using System.IO;
using System.Text;
using System.Threading.Tasks;
public static class RaTailReader {
    public static Task<string> Start(StreamReader reader, int maxChars) {
        return Task.Factory.StartNew(() => {
            var sb = new StringBuilder();
            var buf = new char[8192];
            bool cut = false;
            int n;
            try {
                while ((n = reader.Read(buf, 0, buf.Length)) > 0) {
                    sb.Append(buf, 0, n);
                    if (sb.Length > 2 * maxChars) { sb.Remove(0, sb.Length - maxChars); cut = true; }
                }
            } catch (Exception ex) {
                sb.Append("\n(output read failed: " + ex.GetType().Name + ")");   // keep what was read
            }
            if (sb.Length > maxChars) { sb.Remove(0, sb.Length - maxChars); cut = true; }
            return (cut ? "(earlier output cut)\n" : "") + sb.ToString();
        }, TaskCreationOptions.LongRunning);
    }
}
"@
}

# Runs a program with a time limit; on timeout it and its child processes (e.g. docker-buildx) are killed
# and Code is 124. Keeps at most the last MaxChars of stdout and of stderr. Returns @{ Code; Out }.
# The child inherits this process's environment (that is how a secret reaches `docker run -e NAME`).
function Invoke-RaProcess([string]$Exe, [string[]]$ArgList, [int]$TimeoutSec, [int]$MaxChars = 200000) {
    $psi = [Diagnostics.ProcessStartInfo]::new($Exe)
    $psi.Arguments = (@($ArgList) | ForEach-Object { ConvertTo-RaArg $_ }) -join ' '
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.StandardOutputEncoding = [Text.UTF8Encoding]::new($false)
    $psi.StandardErrorEncoding = [Text.UTF8Encoding]::new($false)
    $p = [Diagnostics.Process]::Start($psi)
    $o = [RaTailReader]::Start($p.StandardOutput, $MaxChars)
    $e = [RaTailReader]::Start($p.StandardError, $MaxChars)
    if ($p.WaitForExit($TimeoutSec * 1000)) {
        $p.WaitForExit()
        $code = $p.ExitCode
    } else {
        $prev = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'   # "process not found" (it just ended) must not stop the run
        try { & "$env:SystemRoot\System32\taskkill.exe" /T /F /PID $p.Id 2>&1 | Out-Null } catch { }
        finally { $ErrorActionPreference = $prev }
        try { $p.Kill() } catch { }
        [void]$p.WaitForExit(10000)
        $code = 124
    }
    $text = ''
    if ($o.Wait(10000)) { $text += $o.Result }
    if ($e.Wait(10000)) { $text += "`n" + $e.Result }
    $lines = @($text -split "`r?`n" | Where-Object { $_ -ne '' })
    if ($code -eq 124) { $lines += "(killed after ${TimeoutSec}s)" }
    $p.Dispose()
    return @{ Code = $code; Out = $lines }
}

# Replaced by the tests.
function Invoke-Docker([string[]]$DockerArgs, [int]$TimeoutSec = 300, [int]$MaxChars = 200000) {
    if (-not $script:DockerExe) {
        $cmd = Get-Command docker -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $cmd) { return @{ Code = 127; Out = @('docker not found') } }
        $script:DockerExe = $cmd.Source
    }
    return Invoke-RaProcess $script:DockerExe $DockerArgs $TimeoutSec $MaxChars
}

function Invoke-Git([string[]]$GitArgs, [int]$TimeoutSec = 300) {
    if (-not $script:GitExe) {
        $cmd = Get-Command git -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
        if (-not $cmd) { return @{ Code = 127; Out = @('git not found') } }
        $script:GitExe = $cmd.Source
    }
    return Invoke-RaProcess $script:GitExe $GitArgs $TimeoutSec
}

function Read-RaSecret([string]$Dir, [string]$Name) {
    $f = Join-Path $Dir "$Name.xml"
    if (-not (Test-Path -LiteralPath $f)) { return $null }
    $secure = Import-Clixml -LiteralPath $f
    return [Net.NetworkCredential]::new('', $secure).Password
}

# One run at a time: an exclusive handle on the lock file, released when this process ends (even if killed).
function Enter-RaLock([string]$Path) {
    try {
        return [IO.File]::Open($Path, [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    } catch [IO.IOException] {
        return $null
    }
}

function Get-RaMountArgs($Paths, [string[]]$Names) {
    $a = @()
    foreach ($n in $Names) {
        if ($n -eq 'target') { $a += @('-v', "${TargetVolume}:/app/target") }
        else { $a += @('-v', "$(Join-Path $Paths.Data $n):/app/$n") }
    }
    return $a
}

# Removes containers a killed run left behind (one of them could still hold a secret or write into work/).
function Clear-RaContainers($Paths) {
    foreach ($f in @('label=review-agent-local=1')) {
        $ids = Invoke-Docker @('ps', '-aq', '--filter', $f) 60
        foreach ($id in $ids.Out) {
            if ($id -match '^[0-9a-f]{6,64}$') {
                Invoke-Docker @('rm', '-f', $id) 60 | Out-Null
                Write-RaLog $Paths.Log "removed a leftover container $id"
            }
        }
    }
}

# Runs one phase container. Secrets go in by name only (-e NAME); the values live in this process's
# environment just for the docker call and are removed right after, whatever happens.
function Invoke-RaPhase($Paths, [string]$Image, [string]$Phase, [hashtable]$Secrets, [hashtable]$Env = @{}) {
    $name = "review-agent-$Phase"
    Invoke-Docker @('rm', '-f', $name) 60 | Out-Null
    $a = @('run', '--rm', '--name', $name, '--label', 'review-agent-local=1') + (Get-RaMountArgs $Paths $PhaseMounts[$Phase])
    $vars = @{ REVIEW_AGENT_LOCAL = '1' }
    foreach ($k in $Env.Keys) { $vars[$k] = $Env[$k] }
    foreach ($k in $PhaseSecrets[$Phase]) { $vars[$k] = $Secrets[$k] }
    $set = @()
    try {
        foreach ($k in $vars.Keys) {
            if ($vars[$k]) { Set-Item -Path "env:$k" -Value $vars[$k]; $set += $k; $a += @('-e', $k) }
        }
        $r = Invoke-Docker ($a + @($Image, $Phase)) $PhaseTimeout[$Phase]
    } finally {
        foreach ($k in $set) { Remove-Item -Path "env:$k" -ErrorAction SilentlyContinue }
    }
    if ($r.Code -eq 124) { Invoke-Docker @('rm', '-f', $name) 60 | Out-Null }
    foreach ($l in $r.Out) { Write-RaLog $Paths.Log "  [$Phase] $l" }
    Write-RaLog $Paths.Log "$Phase exit=$($r.Code)"
    return $r.Code
}

# key=value lines that triage wrote through GITHUB_OUTPUT.
function Read-RaOutputs([string]$Path) {
    $o = @{}
    if (Test-Path -LiteralPath $Path) {
        foreach ($l in [IO.File]::ReadAllLines($Path)) {
            $i = $l.IndexOf('=')
            if ($i -gt 0) { $o[$l.Substring(0, $i)] = $l.Substring($i + 1) }
        }
    }
    return $o
}

# Runs one PR's own test files in a throwaway container: no secrets, no capabilities, only that PR's archive.
# pip install runs with the network on; the container is then taken off the network before the PR's tests
# run. Output is capped (written to a 64 MB tmpfs, last 60 KB read back). Writes
# work/tests/test-<pr>/test-<pr>.txt; its first line (head=<sha>) comes from here, never from the PR's code.
function Invoke-RaTests($Paths, $Leg, [string]$Image = $TestsImage) {
    $n = [int]$Leg.pr
    $src = Join-Path $Paths.Work "src\$n.tgz"
    if (-not (Test-Path -LiteralPath $src)) {
        Write-RaLog $Paths.Log "tests #${n}: no archive (its head could not be fetched), skipped"
        return
    }
    $name = "pr-tests-$n"
    $body = @()
    $install = $null
    $test = $null
    Invoke-Docker @('rm', '-f', $name) 60 | Out-Null
    $env:TESTS = [string]$Leg.tests
    try {
        $start = Invoke-Docker @('run', '-d', '--name', $name, '--label', 'review-agent-local=1', '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
            '--memory', '6g', '--cpus', '4', '--pids-limit', '4096', '--log-driver', 'local', '--log-opt', 'max-size=1m',
            '--tmpfs', '/out:size=64m', '-e', 'TESTS', '-v', "${src}:/in/src.tgz:ro",
            '-v', "$(Join-Path $Paths.Repo 'scripts\pr-tests.sh'):/pr-tests.sh:ro",
            $Image, 'sleep', '1200') 120
    } finally {
        Remove-Item env:TESTS -ErrorAction SilentlyContinue
    }
    try {
        if ($start.Code -ne 0) {
            $body = @('## the tests container did not start') + @($start.Out | Select-Object -Last 5)
        } else {
            # `exec … >/dev/null` first: no process in the container keeps the exec pipe to write to it.
            $install = Invoke-Docker @('exec', $name, 'bash', '-c', 'exec </dev/null >/dev/null 2>&1; timeout 480 bash /pr-tests.sh install >> /out/log 2>&1') 540
            $off = Invoke-Docker @('network', 'disconnect', 'bridge', $name) 60
            if ($off.Code -ne 0) {
                $body = @('## tests not run: the container could not be taken off the network') + @($off.Out | Select-Object -Last 3)
            } else {
                $test = Invoke-Docker @('exec', $name, 'bash', '-c', 'exec </dev/null >/dev/null 2>&1; timeout 330 bash /pr-tests.sh test >> /out/log 2>&1') 390
                # the PR could replace `tail` (install runs as root), so the host caps what it keeps as well
                $body = @((Invoke-RaTail $name) )
            }
            if ($install.Code -eq 124) { $body += '(pip install was killed after 540s)' }
        }
    } finally {
        Invoke-Docker @('rm', '-f', $name) 60 | Out-Null
    }
    $dir = Join-Path $Paths.Work "tests\test-$n"
    New-Item -ItemType Directory -Force $dir | Out-Null
    $text = "head=$($Leg.sha)`n" + (($body | ForEach-Object { $_ }) -join "`n") + "`n"
    [IO.File]::WriteAllText((Join-Path $dir "test-$n.txt"), $text, [Text.UTF8Encoding]::new($false))
    Write-RaLog $Paths.Log "tests #${n}: install exit=$(if ($install) { $install.Code } else { '-' }) test exit=$(if ($test) { $test.Code } else { '-' })"
}

# The last 60 KB of a tests container's log; never more than about 70 KB reaches this process.
function Invoke-RaTail([string]$Name) {
    return (Invoke-Docker @('exec', $Name, 'tail', '-c', '60000', '/out/log') 60 70000).Out
}

# First run: start from the state and reports the GitHub runs left in the repo, so PRs already
# reviewed there are not reviewed again.
function Initialize-RaData($Paths) {
    foreach ($d in @($Paths.Data, $Paths.Reports, $Paths.Work)) { New-Item -ItemType Directory -Force $d | Out-Null }
    if (-not (Test-Path -LiteralPath (Join-Path $Paths.State 'ledger.json'))) {
        New-Item -ItemType Directory -Force $Paths.State | Out-Null
        foreach ($d in @('state', 'reports')) {
            $from = Join-Path $Paths.Repo $d
            if (Test-Path -LiteralPath $from) {
                Copy-Item -Path (Join-Path $from '*') -Destination (Join-Path $Paths.Data $d) -Recurse -Force
            }
        }
    }
    # work/ holds only this run's files
    Get-ChildItem -LiteralPath $Paths.Work -Force | Remove-Item -Recurse -Force
}

# The image the PRs' tests run in. Default: python:3.12, pulled here so that the pull's progress never lands in a test log.
# <Root>\tests-image.txt may name an image of this PC that has the target repo's packages installed already: pip install then
# has (almost) nothing to download. It is never pulled; when it is not there the default is used. No secrets belong in it.
function Get-RaTestsImage($Paths) {
    $file = Join-Path $Paths.Root 'tests-image.txt'
    if (Test-Path -LiteralPath $file) {
        $own = "$(@([IO.File]::ReadAllLines($file))[0])".Trim()
        if ($own -match '^[a-z0-9][a-z0-9._/-]*:[A-Za-z0-9._-]+$' -and
            (Invoke-Docker @('image', 'inspect', $own, '--format', 'ok') 60).Code -eq 0) { return $own }
        Write-RaLog $Paths.Log "tests image '$own' of tests-image.txt is not on this PC, using $TestsImage"
    }
    Invoke-Docker @('pull', '-q', $TestsImage) 900 | Out-Null
    return $TestsImage
}

# The image is built from the clone's HEAD and tagged with it, so a new commit means a new image.
function Get-RaImage($Paths) {
    $head = Invoke-Git @('-C', $Paths.Repo, 'rev-parse', '--short=12', 'HEAD') 60
    if ($head.Code -ne 0) { throw "git rev-parse failed: $($head.Out -join ' ')" }
    $tag = "review-agent-local:$($head.Out[0].Trim())"
    if ((Invoke-Docker @('image', 'inspect', $tag, '--format', 'ok') 60).Code -ne 0) {
        Write-RaLog $Paths.Log "building $tag"
        $b = Invoke-Docker @('build', '-q', '-f', (Join-Path $Paths.Repo 'deploy\local.Dockerfile'), '-t', $tag, $Paths.Repo) 1800
        if ($b.Code -ne 0) { throw "docker build failed: $(($b.Out | Select-Object -Last 15) -join ' | ')" }
        # drop images of older commits (layers they share with the new one stay)
        $old = Invoke-Docker @('image', 'ls', 'review-agent-local', '--format', '{{.Repository}}:{{.Tag}}') 60
        foreach ($t in $old.Out) { if ($t -and $t -ne $tag) { Invoke-Docker @('rmi', $t) 120 | Out-Null } }
    }
    return $tag
}

function Invoke-RaRun($Paths, [string]$Pr, [switch]$Update) {
    if ((Invoke-Docker @('info', '--format', '{{.ServerVersion}}') 60).Code -ne 0) {
        Write-RaLog $Paths.Log 'skip: Docker is not running'
        return
    }
    Clear-RaContainers $Paths
    if (-not (Test-Path -LiteralPath (Join-Path $Paths.Repo '.git'))) {
        $c = Invoke-Git @('clone', '-q', '--branch', 'main', $RepoUrl, $Paths.Repo) 600
        if ($c.Code -ne 0) { throw "git clone failed: $($c.Out -join ' ')" }
    } elseif ($Update) {
        $p = Invoke-Git @('-C', $Paths.Repo, 'pull', '-q', '--ff-only', 'origin', 'main') 300
        if ($p.Code -ne 0) { throw "git pull failed: $($p.Out -join ' ')" }
    }
    $image = Get-RaImage $Paths
    Initialize-RaData $Paths

    $secrets = @{}
    foreach ($k in @('TARGET_REPO_TOKEN', 'SLACK_WEBHOOK_URL', 'AGENT_ANTHROPIC_API_KEY')) {
        $secrets[$k] = Read-RaSecret $Paths.Secrets $k
    }
    if (-not $secrets['TARGET_REPO_TOKEN']) {
        Write-RaLog $Paths.Log 'skip: secret TARGET_REPO_TOKEN is not set (run scripts\local-secret.ps1)'
        return
    }

    $triageEnv = @{ GITHUB_OUTPUT = '/app/work/triage.out'; MANUAL_PR = $Pr }
    if ((Invoke-RaPhase $Paths $image 'triage' $secrets $triageEnv) -ne 0) { return }
    $o = Read-RaOutputs (Join-Path $Paths.Work 'triage.out')
    if ($o['has_work'] -ne 'true') { return }

    $matrix = if ($o['tests_matrix']) { $o['tests_matrix'] } else { '[]' }
    $legs = @()
    foreach ($leg in (ConvertFrom-Json $matrix)) { $legs += $leg }   # 5.1 returns a JSON array as one object
    if ($legs.Count -gt 0) {
        Invoke-RaPhase $Paths $image 'fetch-src' $secrets @{ TESTS_MATRIX = $matrix } | Out-Null
        $testsIn = Get-RaTestsImage $Paths
        foreach ($leg in $legs) { Invoke-RaTests $Paths $leg $testsIn }
    }
    try {
        if ((Invoke-RaPhase $Paths $image 'prepare' $secrets) -eq 0) {
            Invoke-RaPhase $Paths $image 'infer' $secrets | Out-Null
        }
    } finally {
        # like the workflow's `if: always()`: reports, ledger and the Slack post even if a phase failed
        Invoke-RaPhase $Paths $image 'finish' $secrets | Out-Null
    }
}

function Invoke-RaMain([string]$Root, [string]$Pr, [switch]$Update, [int]$WaitSec = 3600) {
    $paths = Get-RaPaths $Root
    New-Item -ItemType Directory -Force $paths.Root | Out-Null
    $lock = Enter-RaLock $paths.Lock
    if (-not $lock -and $Pr) {
        # a manual request waits for the running run instead of being dropped
        Write-RaLog $paths.Log "waiting for the running run before reviewing $Pr"
        $until = (Get-Date).AddSeconds($WaitSec)
        while (-not $lock -and (Get-Date) -lt $until) {
            Start-Sleep -Seconds ([Math]::Min(20, [Math]::Max(1, $WaitSec)))
            $lock = Enter-RaLock $paths.Lock
        }
    }
    if (-not $lock) {
        Write-RaLog $paths.Log "skip: a run is already going$(if ($Pr) { " (manual $Pr not run)" })"
        return
    }
    try {
        Write-RaLog $paths.Log "start$(if ($Pr) { " (manual: $Pr)" })"
        Invoke-RaRun $paths $Pr -Update:$Update
        Write-RaLog $paths.Log 'done'
    } catch {
        Write-RaLog $paths.Log "error: $_"
    } finally {
        $lock.Dispose()
        if ((Get-Item -LiteralPath $paths.Log).Length -gt 2MB) {
            $tail = Get-Content -LiteralPath $paths.Log -Tail 5000 -Encoding utf8
            [IO.File]::WriteAllLines($paths.Log, [string[]]$tail, [Text.UTF8Encoding]::new($false))
        }
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    Invoke-RaMain $Root $Pr -Update:$Update
}
