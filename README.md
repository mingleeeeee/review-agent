# review-agent

An unattended pull request reviewer built on Claude Code. It reads the diff and the surrounding code, runs the PR's own
tests in a throwaway container, and writes a report with a verdict, findings (`file:line` + evidence + fix) and a
GitHub review draft. It never merges, approves or comments on PRs.

Its companion, [implement-agent](https://github.com/mingleeeeee/implement-agent), writes the code and uses these
reviews to fix its own pull requests.

Highlights:
- **Least privilege**: the container with the Claude key has no GitHub token, and PR code runs with no secrets.
- **Read-only**: the GitHub token cannot write, and Claude gets only Read, Grep and Glob.
- **Evidence rules**: every finding needs a file, a line and concrete evidence (`REVIEW_PLAYBOOK.md`).
- **Bounded cost**: limits per review and per day, with every call in a cost ledger.

This is a cleaned-up copy of a tool made for one private repository: names, IDs and project rules were replaced with
placeholders, and no real reviews are included. Set `target_repo` in `config.json` and adapt the playbook before use.

- **Automatic**: every 15 minutes it checks every open, non-draft PR in your-repo, whoever wrote it
  (`watch_prs_search` in `config.json`). A push to a PR, a new PR, or a draft marked ready is reviewed once
  the new head has gone 30 minutes without another push (`settle_minutes`: half of all re-pushes come within
  30 minutes, so this skips paying for commits that are replaced right away; PRs by `settle_exempt_authors` are
  reviewed on the next run without waiting). PRs by `auto_skip_authors` are never reviewed automatically,
  only with `-f pr=<n>`. Drafts and comments alone are not reviewed. When a search starts, PRs updated in the last 24 hours are reviewed; older ones are recorded
  as they are (`baseline_sha`), so only later pushes trigger. It never changes code: the GitHub token is
  read-only.
- **On request**: `gh workflow run ... -f pr=<n>` reviews any PR now (see below).
- **Slack**: the full review (verdict, PR link, findings with evidence and fix, tests, checks, things to check
  locally, GitHub review draft, cost) is posted to the channel of `SLACK_WEBHOOK_URL`, as are failures.
- **Costs**: every Claude call is a row in `reports/costs.csv`; per-PR and per-month totals are in
  `state/ledger.json` (`costs`) and on each Slack post.

All text it writes is in English.

## Runs on the maintainer's PC in Docker (since 2026-12-12)

The GitHub workflow is optional and manual here. The same phases run
in Docker on the maintainer's PC, billed to the same key. Every 15 minutes the Windows task
`review-agent-trigger` runs `scripts/local-run.ps1`. The script:

- builds the image `review-agent-local:<commit>` from `deploy/local.Dockerfile` in the clone
  `%USERPROFILE%\review-agent-local\repo`. Scheduled runs never pull: several people can push to this repo's
  `main`, and new code reaches the PC only when someone there runs `scripts\local-run.ps1 -Update`;
- runs each phase in its own container with only the secrets that phase needs (the table at the top of the
  script). The PR's tests run in a throwaway `python:3.12` container (`scripts/pr-tests.sh`) with no secrets,
  no capabilities, and only that PR's archive. pip install has the network, and it already runs code the PR
  controls (its build files), so a PR can reach the LAN and `host.docker.internal` from this PC. The
  container is taken off the network before the PR's test files run. Output is capped. Every docker call has
  a time limit (a 12-PR manual batch can take up to about 8 hours, hence the 10-hour task limit);
- can run the PR's tests in an image of this PC that already has your-repo's packages: write its name
  (for example `your-repo-dev:latest`) into `%USERPROFILE%\review-agent-local\tests-image.txt`. pip install then
  has almost nothing to download (2 seconds instead of up to the 8-minute limit, after which no test ran).
  Without the file, or when that image is gone, it uses `python:3.12`. Limits and isolation are the same. Put no
  secret in that image;
- keeps `state/` and `reports/` in `%USERPROFILE%\review-agent-local\data` (they are no longer committed here)
  and the your-repo git data in the Docker volume `review-agent-target`;
- logs to `%USERPROFILE%\review-agent-local\local-run.log`, runs one at a time (a manual `-Pr` waits up to an
  hour for a running run), and skips when Docker is not running.

PR code now runs on this PC, inside the container described above, not on a throwaway VM. The Slack post
holds the full review; its "Full report" path is on the PC. Agent B reads the state in this repo, which
local runs no longer update, so it is not a fallback for local runs.

Secrets are DPAPI-encrypted files, so only that Windows user can read them. Enter each one yourself:
```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\local-secret.ps1 -Name AGENT_ANTHROPIC_API_KEY
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\local-secret.ps1 -Name TARGET_REPO_TOKEN
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\local-secret.ps1 -Name SLACK_WEBHOOK_URL
```
Review PRs now: `scripts\local-run.ps1 -Pr 643,660`. The scheduled task:
```powershell
$script = "$env:USERPROFILE\review-agent-local\repo\scripts\local-run.ps1"
$action = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$script`""
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 10) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Set-ScheduledTask -TaskName 'review-agent-trigger' -Action $action -Settings $settings
```
Pause it with `Disable-ScheduledTask -TaskName review-agent-trigger`.

The sections below, from "Quick setup" to "PC fallback trigger", describe the optional GitHub workflow.

## Quick setup
Three secrets, all created and pasted by you:

1. **Anthropic API key** → `AGENT_ANTHROPIC_API_KEY`
   ```powershell
   gh secret set AGENT_ANTHROPIC_API_KEY --repo your-org/review-agent
   ```
2. **Read-only GitHub token** for your-repo (a workflow here can't read another private repo without one):
   https://github.com/settings/personal-access-tokens/new → Resource owner `your-org` → Only select repositories:
   `your-repo` → Contents: Read-only, Pull requests: Read-only → Generate → `TARGET_REPO_TOKEN`
   ```powershell
   gh secret set TARGET_REPO_TOKEN --repo your-org/review-agent
   ```
3. **Slack Incoming Webhook** for the channel that receives the reviews → `SLACK_WEBHOOK_URL`
   (copy the URL first; it is piped from the clipboard, so it never appears in a command line or file)
   ```powershell
   Get-Clipboard -Raw | ForEach-Object Trim | gh secret set SLACK_WEBHOOK_URL --repo your-org/review-agent
   ```
4. Turn the workflow on:
   ```powershell
   gh workflow enable review-agent.yml --repo your-org/review-agent
   ```

Recommended: a monthly spend limit in the Anthropic Console for the workspace that holds the key.

## Asking for a review
```powershell
gh workflow run review-agent.yml --repo your-org/review-agent -f pr=123
```
The run reviews only that PR, even if it has no new commits. The report lands in
`reports/prs/123/<time>-<sha>-A.md`, with a line in `reports/YYYY-MM.md` linking to the Actions run.

Per review: at most USD 8 and 60 turns; at most 60 reviews and USD 40 per day (`review` in `config.json`).

## Where it runs

The triage, fetch and review jobs run on two self-hosted runners (label `review-agent`) on the team VPS,
deployed as the Docker Compose stack `review-agent` from `deploy/vps-stack.compose.yaml`. They cost no Actions
minutes. They never run PR code and get no Docker socket or host paths, because the VPS also hosts other
services. The tests job, which runs PR code, runs on an ephemeral-VM runner provider (a fresh VM per job, never the VPS).

To add or re-register a runner, put a fresh registration token in the Stack's `RUNNER_TOKEN`
(`gh api -X POST repos/your-org/review-agent/actions/runners/registration-token --jq .token`) and
redeploy; a runner that is already registered keeps its registration in its volume.

## PC fallback trigger

GitHub's `schedule` event is best effort: it can be late or skipped, and after this workflow's cron was
added it did not fire at all. Until it does, a Windows scheduled task on the maintainer's PC starts a run
every 15 minutes with `scripts/pc-trigger.ps1`. The script skips when a review-agent run is already
queued or running, so slow runs don't pile up, and logs to `%LOCALAPPDATA%\review-agent\trigger.log`.
It works only while that PC is on. All runs share one concurrency group, so GitHub runs one at a time
and keeps at most one pending (no runner time is spent waiting), and both triggers can stay on together.

```powershell
$script = "$PWD\scripts\pc-trigger.ps1"; $gh = (Get-Command gh).Source
$action = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$script`" -Gh `"$gh`""
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 15)
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 5) -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'review-agent-trigger' -Action $action -Trigger $trigger -Settings $settings
```

Remove it with `Unregister-ScheduledTask -TaskName review-agent-trigger -Confirm:$false`.

## How a run works
```
triage   (GitHub read)                 resolve the PR → state/queue.json
fetch    (GitHub read-only)            archive the PR at its exact SHA, without running it
tests    (no secrets, permissions: {}) pip install + the PR's own test files in a throwaway container
                                       (only for PRs that touch test files; no full suite; on an ephemeral-VM runner provider, not GitHub-hosted)
prepare  (GitHub read)                 build the prompt, diff and source snapshot
infer    (Anthropic API key only)  claude -p (Opus 5.5) with an empty cwd and HOME; only Read/Grep/Glob, scoped to the item
finish   (no key)                      write the report and update the ledger
```
If the key fails (401/402/403, low credit, usage limit), the run records it and stops. It never falls back to any
personal credential.

## Optional: Slack watcher mode
Add `SLACK_USER_TOKEN` and `SLACK_BOT_TOKEN` and put the hourly schedule back in the workflow
(`schedule: [{ cron: "7 * * * *" }]`). The agent then also watches Slack threads that mention the maintainer and
the maintainer's own PRs, reviews whatever changed, DMs the results, drafts Slack replies and sends reply reminders.
Without the Slack secrets it runs in PR-only mode and prints would-be DMs to the Actions log.

Slack app manifest (https://api.slack.com/apps → Create New App → From a manifest):
```yaml
display_information:
  name: Review Agent
features:
  app_home:
    messages_tab_enabled: true
    messages_tab_read_only_enabled: true
  bot_user:
    display_name: review-agent
oauth_config:
  scopes:
    user: [search:read, channels:history, groups:history, im:history, mpim:history]
    bot: [chat:write, im:write]
settings:
  org_deploy_enabled: false
  socket_mode_enabled: false
```
`xoxp-…` → `SLACK_USER_TOKEN`, `xoxb-…` → `SLACK_BOT_TOKEN`.

Agent B (personal fallback, off by default) is a claude.ai/code scheduled task `review-agent-cloud` using the
prompt below the divider in `cloud/PROMPT.md`; it runs only when started by hand and hands results back on
`claude/review-*` branches.

## Records
- `reports/YYYY-MM.md`: timeline (JST) of every run that did something
- `reports/costs.csv`: one row per Claude call (time, PR, commit, outcome, USD, run link)
- `reports/prs/<PR>/<time>-<sha>-A.md` (or `-B.md`): each review in full
- `state/ledger.json`: ledger; `state/queue.json`: queue; `state/tests/<PR>.txt`: latest test log

## Local tests
```powershell
docker run --rm -v "${PWD}:/src:ro" python:3.12 sh -c "cp -r /src /app && cd /app && git config --global user.email t@t && git config --global user.name t && git config --global init.defaultBranch main && python -m unittest discover -s tests -t ."
```
