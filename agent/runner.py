"""Agent A (dedicated API key): run by scripts/local-run.ps1 in Docker on the maintainer's PC (since 2026-12-12),
or by the GitHub workflow (disabled: its runner time cost too much).

Each phase is its own container (locally) or workflow step, so each holds only the secrets it needs:

    python -m agent.runner triage    Slack read, GitHub read, bot DM     no LLM
    python -m agent.runner prepare   Slack read, GitHub read             builds prompts + source snapshots
    python -m agent.runner infer     Anthropic API key ONLY          runs `claude -p` (Read/Grep/Glob only) per item
    python -m agent.runner finish    Slack bot DM                        reports, ledger, DMs
    python -m agent.runner fetch-src GitHub read                         local only: archives each PR head to test

Shared state (also read by agent B, the manual claude.ai cloud agent):
    state/ledger.json        machine state (threads, PRs, budget, key status, failures)
    state/queue.json         what still needs a review, with PR head SHAs and thread refs
    state/tests/<pr>.txt     latest isolated test log per PR (first line: head=<sha>)
    state/cloud_results/     B's results, ingested by the next triage
    reports/                 timestamped human-readable history
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from . import core, github
from .slack import NoSlack, Notifier, Slack, SlackError

ROOT = Path(__file__).resolve().parent.parent
LEDGER = ROOT / "state" / "ledger.json"
QUEUE = ROOT / "state" / "queue.json"
STATE_TESTS = ROOT / "state" / "tests"
CLOUD_RESULTS = ROOT / "state" / "cloud_results"
WORK = ROOT / "work"
TEST_DIR = WORK / "tests"          # downloaded artifacts: tests/test-<n>/test-<n>.txt
ITEMS = WORK / "items"             # per-item prompt, diff, source snapshot, claude output
REPORTS = ROOT / "reports"
TARGET = ROOT / "target"           # clone of the target repo (never executed, never a claude cwd)

CLOUD_TASK_NAME = "review-agent-cloud"
DEAD_THREAD_ERRORS = ("thread_not_found", "channel_not_found", "not_in_channel", "message_not_found")


# ---------------------------------------------------------------------------
def load_cfg() -> dict:
    return json.loads((ROOT / "config.json").read_text(encoding="utf-8"))


def load_ledger() -> dict:
    if LEDGER.exists():
        return json.loads(LEDGER.read_text(encoding="utf-8"))
    return {"version": 1, "threads": {}, "prs": {}, "budget": {}, "key_status": {}}


def write_json(path: Path, data) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def save_ledger(ledger: dict) -> None:
    write_json(LEDGER, ledger)


def today(tz) -> str:
    return datetime.now(tz).strftime("%Y-%m-%d")


class Run:
    """Collects what happened in this phase; appended to the monthly report only if something did."""

    def __init__(self, phase: str, tz):
        self.tz = tz
        self.started = datetime.now(tz)
        self.phase = phase
        self.lines: list[str] = []
        self.event = os.environ.get("GITHUB_EVENT_NAME", "local")
        self.run_url = ""
        if os.environ.get("GITHUB_RUN_ID"):
            self.run_url = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                            f"{os.environ.get('GITHUB_REPOSITORY')}/actions/runs/{os.environ['GITHUB_RUN_ID']}")

    def add(self, line: str) -> None:
        print(line)
        self.lines.append(line)

    def flush(self) -> None:
        if not self.lines:
            return
        REPORTS.mkdir(parents=True, exist_ok=True)
        path = REPORTS / f"{self.started:%Y-%m}.md"
        if path.is_symlink():
            path.unlink()  # never append through a link someone committed
        head = f"\n## {self.started:%Y-%m-%d %H:%M} {self.started.tzname()} · A/{self.phase} · {self.event}"
        if self.run_url:
            head += f" · [run]({self.run_url})"
        with path.open("a", encoding="utf-8") as f:
            f.write(head + "\n" + "".join(f"- {l}\n" for l in self.lines))
        self.lines = []


def is_local() -> bool:
    """Run by scripts/local-run.ps1 on the PC: state and reports stay on that PC, not in this repo."""
    return os.environ.get("REVIEW_AGENT_LOCAL") == "1"


def repo_link(path: str) -> str:
    repo = os.environ.get("GITHUB_REPOSITORY")
    if repo:
        return f"https://github.com/{repo}/blob/main/{path}"
    return f"{path} (on the review PC, not in the repo)" if is_local() else path


def report_link(rel: str) -> str:
    """Markdown link from the monthly report (which lives in reports/) to a file under reports/."""
    return f"[{rel}]({rel.removeprefix('reports/')})"


def write_report(rel: str, text: str, unique: bool = False) -> str:
    """Create a new file under reports/ without following symlinks (B can add files to this repo).
    unique=True: if the name is taken, use name-2.md, name-3.md, … Returns the path actually written."""
    if not rel.startswith("reports/") or ".." in Path(rel).parts:
        raise ValueError(f"refusing to write outside reports/: {rel}")
    path = ROOT / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    reports = REPORTS.resolve()
    parent = path.parent.resolve()
    if parent != reports and reports not in parent.parents:
        raise ValueError(f"refusing to write through a link: {rel}")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    stem = rel.removesuffix(".md")
    for i in range(1, 50 if unique else 2):
        cand = rel if i == 1 else f"{stem}-{i}.md"
        try:
            fd = os.open(ROOT / cand, flags, 0o644)
        except FileExistsError:
            if not unique:
                raise
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        return cand
    raise FileExistsError(rel)


def gh_env() -> dict:
    env = {k: v for k, v in os.environ.items() if not k.startswith(core._SCRUB_PREFIXES)}
    env["GH_TOKEN"] = os.environ.get("TARGET_REPO_TOKEN", "")
    return env


def slack_client(cfg: dict) -> Slack | NoSlack | Notifier:
    """No Slack tokens → manual PR-only mode (no scanning). SLACK_WEBHOOK_URL, if set, gets a copy of
    every message (review results, key status, give-ups, failures) in its channel."""
    if not os.environ.get("SLACK_USER_TOKEN") and not os.environ.get("SLACK_BOT_TOKEN"):
        client = NoSlack()
    else:
        client = Slack(os.environ.get("SLACK_USER_TOKEN", ""), os.environ.get("SLACK_BOT_TOKEN", ""),
                       cfg["slack"]["me_user_id"])
    hook = os.environ.get("SLACK_WEBHOOK_URL", "").strip()
    return Notifier(client, hook) if hook else client


def alert(slack, run: Run, text: str) -> None:
    """Log a problem in the report and tell the maintainer (webhook channel / DM), so a manual run never
    ends silently."""
    run.add(text)
    try:
        slack.dm_me(text + ("\n" + run.run_url if run.run_url else ""))
    except SlackError as e:
        print(f"alert not sent: {e}")


def set_output(name: str, value: str) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"{name}={value}\n")


def git(*args: str, cwd: Path | None = None, check: bool = True, auth: bool = False, timeout: int = 300) -> str:
    cmd = ["git", "-C", str(cwd or ROOT)]
    if auth:
        token = os.environ.get("TARGET_REPO_TOKEN", "")
        hdr = "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{token}".encode()).decode()
        cmd += ["-c", f"http.https://github.com/.extraheader={hdr}"]
    p = subprocess.run([*cmd, *args], capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout)
    if check and p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args[:2])}: {p.stderr.strip()[:300]}")
    return p.stdout


def batch_size(ledger: dict, cfg: dict, tz, manual: int = 0) -> int:
    """How many queued items this run reviews. A manual batch (`-f pr=1,2,3`) takes every PR asked for,
    up to `max_manual_items_per_run`, so one dispatch reviews them all; the daily budget still applies."""
    cap = cfg["review"]["max_items_per_run"]
    if manual:
        cap = max(cap, min(manual, cfg["review"].get("max_manual_items_per_run", MAX_MANUAL_PRS)))
    n = min(cap, core.budget_remaining_runs(ledger, today(tz), cfg["review"]))
    if ledger.get("key_status", {}).get("primary", {}).get("status") == "key_failed":
        n = min(n, 1)  # one probe per run while the key is down; it costs nothing if it fails
    return n


# ---------------------------------------------------------------------------
# Agent B hand-back
# ---------------------------------------------------------------------------
def ingest_cloud_branches(ledger: dict, run: Run) -> None:
    """Take new result/report files from B's claude/review-* branches into main.

    Only newly added regular files on the allowlisted paths are taken (never symlinks, never edits to
    existing files). A branch is deleted on the run *after* its tip was recorded in the ledger, i.e.
    only once main (with that ledger) has been pushed, so a failed push can't lose B's work.
    """
    seen = ledger.setdefault("cloud_branches", {})
    git("fetch", "--quiet", "--prune", "origin", "+refs/heads/claude/review-*:refs/remotes/origin/claude/review-*")
    live = git("for-each-ref", "--format=%(refname:short) %(objectname)", "refs/remotes/origin/claude/").split("\n")
    live = dict(l.split(" ", 1) for l in live if " " in l)
    for name in [b for b in seen if f"origin/{b}" not in live]:
        del seen[name]  # already gone
    for ref, tip in sorted(live.items()):
        branch = ref.removeprefix("origin/")
        if not branch.startswith("claude/review-"):
            continue
        if seen.get(branch) == tip:
            git("push", "--quiet", "origin", "--delete", branch, check=False)
            continue
        try:
            fresh, ok, ignored = _take_branch_files(ref, branch)
        except Exception as e:  # one bad branch (e.g. no merge base) never blocks the others
            run.add(f"⚠️ Could not take B's branch {branch}, skipped (it will be deleted next run): {str(e)[:200]}")
            seen[branch] = tip
            continue
        if ignored:
            run.add(f"⚠️ Ignored {len(ignored)} file(s) from {branch} (only new result/report files are taken): "
                    f"{', '.join(ignored[:5])}")
        seen[branch] = tip
        run.add(f"☁️ Took {len(fresh)} file(s) from B's branch {branch}"
                + (f" ({len(ok) - len(fresh)} already here)" if len(ok) > len(fresh) else ""))


def _take_branch_files(ref: str, branch: str) -> tuple[list[str], list[str], list[str]]:
    entries = core.parse_raw_diff_z(git("diff", "--raw", "-z", "--no-renames", f"HEAD...{ref}"))
    ok, ignored = core.acceptable_cloud_entries(entries)
    fresh = [p for p in ok if not os.path.lexists(ROOT / p)
             and not (p.endswith(".json") and (CLOUD_RESULTS / "ingested" / Path(p).name).exists())]
    if fresh:
        git("checkout", ref, "--", *fresh)
        for p in fresh:
            if (ROOT / p).is_symlink():  # belt and braces: mode 100644 can't be a link, but check anyway
                (ROOT / p).unlink()
                raise RuntimeError(f"{p} from {branch} is a symlink")
    return fresh, ok, ignored


def ingest_cloud_results(ledger: dict, slack: Slack, run: Run, tz) -> None:
    if not CLOUD_RESULTS.exists() or CLOUD_RESULTS.is_symlink():
        return
    done = CLOUD_RESULTS / "ingested"
    for f in sorted(CLOUD_RESULTS.glob("*.json")):
        done.mkdir(parents=True, exist_ok=True)
        try:
            if f.is_symlink():
                raise core.ResultParseError("is a symlink")
            data = core.parse_cloud_result(json.loads(f.read_text(encoding="utf-8")))
        except Exception as e:  # one bad file never stops triage
            run.add(f"⚠️ Rejected B result {f.name}: {str(e)[:200]}")
            if f.is_symlink():
                f.unlink()
            else:
                shutil.move(str(f), str(done / f"rejected-{f.name}"))
            continue
        shutil.move(str(f), str(done / f.name))  # before anything that can fail: never ingested twice
        item, res = data["item"], data["result"]
        sc = core.severity_counts(res["findings"])
        label = f"PR #{item['number']}" if item["kind"] == "pr" else f"thread {item['key']}"
        if item["kind"] == "pr":
            n = item["number"]
            lp = ledger["prs"].get(str(n), {})
            if core.cloud_result_applies(lp, item, data["reviewed_at"]):
                ledger["prs"][str(n)] = {
                    **{k: lp.get(k) for k in ("title", "url", "author") if lp.get(k)},
                    **{k: item[k] for k in ("title", "url", "author") if isinstance(item.get(k), str)},
                    "last_reviewed_sha": item["head_sha"],
                    "last_reviewed_updated_at": item["updated_at"],
                    "last_reviewed_at": data["reviewed_at"],
                    "verdict": res["verdict"], "last_findings": res["findings"],
                    "report": data["report"], "reviewed_by": "B",
                }
            else:
                run.add(f"☁️ B's result for PR #{n} @{item['head_sha'][:8]} is not newer than the ledger's "
                        f"({lp.get('reviewed_by')} @{(lp.get('last_reviewed_sha') or '')[:8]}); kept the ledger's")
        for key, msg_ts in item["thread_last_msg_ts"].items():
            if key in ledger["threads"]:
                t = ledger["threads"][key]
                t["drafted_for_msg_ts"] = core.later_ts(t.get("drafted_for_msg_ts"), msg_ts)
        drafts = ", ".join(data["slack_drafts"]) or "none"
        try:
            slack.dm_me(f"☁️ Agent B (your cloud) reviewed {label} → *{res['verdict']}* · "
                        f"B{sc['blocker']} M{sc['major']} m{sc['minor']} n{sc['nit']}\n"
                        f"Slack drafts created: {drafts}\nReport: {repo_link(data['report']) if data['report'] else '-'}")
        except SlackError as e:
            run.add(f"⚠️ DM failed for B's {label}: {e}")
        run.add(f"☁️ B reviewed {label} → {res['verdict']} (B{sc['blocker']} M{sc['major']} m{sc['minor']} n{sc['nit']}), "
                f"drafts: {drafts}" + (f", report {report_link(data['report'])}" if data["report"] else ""))


# ---------------------------------------------------------------------------
# triage (no LLM)
# ---------------------------------------------------------------------------
def triage() -> int:
    cfg = load_cfg()
    tz = ZoneInfo(cfg["timezone"])
    run = Run("triage", tz)
    ledger = load_ledger()
    slack = slack_client(cfg)
    repo = cfg["target_repo"]
    me = cfg["slack"]["me_user_id"]
    now = datetime.now(tz)
    window = time.time() - cfg["slack"]["lookback_days_first_run"] * 86400
    try:
        _triage(cfg, tz, run, ledger, slack, repo, me, now, window)
    finally:
        save_ledger(ledger)
        run.flush()
    return 0


def _triage(cfg, tz, run, ledger, slack, repo, me, now, window) -> None:
    # 0. Agent B's results first, so nothing it already reviewed is queued again.
    if os.environ.get("GITHUB_ACTIONS") == "true":
        try:
            ingest_cloud_branches(ledger, run)
            note_error(ledger, run, "cloud_branches", None)
        except Exception as e:
            note_error(ledger, run, "cloud_branches", f"Could not read B's branches: {e}")
    ingest_cloud_results(ledger, slack, run, tz)
    retry_key_dm(ledger, slack, run)

    # 1. Candidate threads: watched channels + search for mentions anywhere.
    candidates: set[tuple[str, str]] = set()
    for ch in cfg["slack"]["watch_channels"]:
        try:
            for m in slack.recent_threads(ch, window):
                candidates.add((ch, m.get("thread_ts") or m["ts"]))
            note_error(ledger, run, f"channel:{ch}", None)
        except SlackError as e:
            note_error(ledger, run, f"channel:{ch}", f"Could not scan channel {ch}: {e}")
    if cfg["slack"].get("use_search"):
        try:
            candidates.update(slack.search_mentions(window))
            note_error(ledger, run, "search", None)
        except SlackError as e:
            note_error(ledger, run, "search", f"Slack search failed ({e}); watched channels still scanned")
    for t in ledger["threads"].values():
        if t.get("awaiting_my_reply") and not t.get("dead"):
            candidates.add((t["channel"], t["ts"]))

    # 2. Refresh thread state (one bad thread never stops the run).
    for ch, ts in sorted(candidates):
        try:
            refresh_thread(ledger, run, slack, ch, ts, me, repo, now)
        except Exception as e:
            print(f"skip thread {ch}:{ts}: {type(e).__name__}: {e}")

    _triage_rest(cfg, tz, run, ledger, slack, repo, now)


def note_error(ledger: dict, run: Run, source: str, msg: str | None) -> None:
    """Report an error only when it starts or changes, and once when it clears (no hourly spam)."""
    errs = ledger.setdefault("errors", {})
    if msg is None:
        if source in errs:
            run.add(f"✅ Recovered: {errs.pop(source)[:120]}")
        return
    if errs.get(source) != msg:
        errs[source] = msg
        run.add(f"⚠️ {msg}")


def refresh_thread(ledger, run, slack, ch, ts, me, repo, now) -> None:
    key = f"{ch}:{ts}"
    prev = ledger["threads"].get(key)
    try:
        msgs = slack.thread(ch, ts)
    except SlackError as e:
        if prev and any(code in str(e) for code in DEAD_THREAD_ERRORS) and not prev.get("dead"):
            prev.update({"dead": True, "awaiting_my_reply": False})
            run.add(f"🪦 Thread no longer readable, stopped tracking: {prev.get('url', key)} ({e})")
        elif not prev or not prev.get("dead"):
            print(f"skip thread {key}: {e}")
        return
    if not msgs:
        return
    state = core.mention_state(msgs, me)
    if not state["mentioned"] and not prev:
        return  # not my business
    last_msg_ts = msgs[-1]["ts"]
    if prev and prev.get("last_msg_ts") == last_msg_ts:
        return  # nothing new
    t = prev or {"channel": ch, "ts": ts, "first_seen": now.isoformat(timespec="minutes")}
    text = "\n".join(m.get("text") or "" for m in msgs)
    t.update(state)
    t["last_msg_ts"] = last_msg_ts
    t["prs"] = sorted(core.pr_refs(text, repo))
    if not t.get("url"):
        t["url"] = slack.permalink(ch, ts)
    if prev and prev.get("awaiting_my_reply") and not state["awaiting_my_reply"]:
        run.add(f"✅ You replied in {t['url']}")
        t.pop("last_reminded_at", None)
    elif state["awaiting_my_reply"] and (not prev or prev.get("last_mention_ts") != state["last_mention_ts"]):
        run.add(f"📣 New mention awaiting your reply: {t['url']} (PRs: {t['prs'] or '-'})")
    ledger["threads"][key] = t


def _triage_rest(cfg, tz, run, ledger, slack, repo, now) -> None:
    # 3. Reminders (no LLM). Saved right away so a later failure can't cause a repeat.
    for t in ledger["threads"].values():
        if core.should_remind(t, now, cfg["slack"], tz):
            hours = int((now - core.ts_to_dt(t["last_mention_ts"], tz)).total_seconds() // 3600)
            try:
                slack.dm_me(f"⏰ Reminder: you were mentioned {hours}h ago and haven't replied.\n{t['url']}"
                            + (f"\nPRs: {', '.join('#' + str(n) for n in t['prs'])}" if t.get("prs") else ""))
            except SlackError as e:
                note_error(ledger, run, "reminder_dm", f"Reminder DM failed: {e}")
                continue
            note_error(ledger, run, "reminder_dm", None)
            t["last_reminded_at"] = now.isoformat(timespec="minutes")
            run.add(f"⏰ Reminded about {t['url']} ({hours}h unanswered)")
    save_ledger(ledger)

    # 4. PRs: every open non-draft PR (watch), review-requested, and those referenced in threads awaiting me.
    env = gh_env()
    prs: dict[int, dict] = {}
    sources: dict[int, set[str]] = {}
    watch_q = cfg["github"].get("watch_prs_search") or cfg["github"].get("own_prs_search")
    for label, q in (("watch", watch_q), ("review-requested", cfg["github"].get("review_requested_search"))):
        if not q:
            continue
        try:
            found = github.search_prs(repo, q, env)
            for pr in found:
                prs[pr["number"]] = pr
                sources.setdefault(pr["number"], set()).add(label)
            note_error(ledger, run, f"gh:{label}", None)
            if label == "watch" and ledger.get("baseline_query") != q:
                # First run with this search: PRs already open are recorded, not reviewed; the next
                # push to any of them (or a new / newly ready PR) is what triggers a review. PRs
                # updated in the last day are still being worked on, so they are reviewed anyway.
                n_base = 0
                for pr in found:
                    t = core.gh_time(pr.get("updatedAt"))
                    if t and time.time() - t < BASELINE_SKIP_RECENT_HOURS * 3600:
                        continue
                    if str(pr["number"]) not in ledger["prs"]:
                        ledger["prs"][str(pr["number"])] = {"title": pr["title"], "url": pr["url"],
                                                            "baseline_sha": pr["headRefOid"]}
                        n_base += 1
                ledger["baseline_query"] = q
                ledger.pop("own_baseline_done", None)
                run.add(f"📌 Auto-review on ({q}): {n_base} open PR(s) recorded as they are; new pushes get reviewed")
        except Exception as e:
            note_error(ledger, run, f"gh:{label}", f"GitHub search '{label}' failed: {str(e)[:200]}")
    thread_for_pr: dict[int, list[str]] = {}
    for key, t in ledger["threads"].items():
        if t.get("dead"):
            continue
        for n in t.get("prs", []):
            thread_for_pr.setdefault(n, []).append(key)
            if t.get("awaiting_my_reply") and n not in prs:
                try:
                    pr = github.view_pr(repo, n, env)
                except Exception as e:
                    print(f"GitHub view #{n} failed: {e}")
                    pr = None
                if pr:
                    prs[n] = pr
            if n in prs:
                sources.setdefault(n, set()).add("slack")

    # 5. PRs asked for by hand (workflow_dispatch input `pr`, one number or a list such as "643,660 655"):
    # reviewed now, at the top of the queue, even if not mine, nothing changed, or given up on.
    # A list is one run: every PR in it is reviewed in this run, so a batch costs one dispatch.
    # PRs a manual batch could not fit (daily budget, batch cap) are kept in the ledger (manual_wait) and reviewed
    # first by later runs, scheduled scans included, as the budget allows: a batch still costs one dispatch.
    manual = manual_prs()
    carried = [n for n in ledger.get("manual_wait", []) if n not in manual]
    forced: set[int] = set()
    unread: list[int] = []  # carried PRs GitHub could not show this time: kept for the next run
    for m in manual + carried:
        try:
            pr = prs.get(m) or github.view_pr(repo, m, env, strict=True)
            if pr and (pr.get("state") or "OPEN").upper() == "OPEN":
                forced.add(m)
                prs[m] = pr
                sources.setdefault(m, set()).add("manual")
                if m in manual:
                    run.add(f"🙋 Manual review requested for #{m}")
            elif m in manual:
                alert(slack, run, f"🙋 Manual review of #{m} skipped: PR is {(pr or {}).get('state', 'missing')}")
        except Exception as e:
            if m not in manual:
                unread.append(m)
                continue
            # Usually the token: not yet approved by the org, expired, or not scoped to the repo.
            alert(slack, run, f"🙋 Manual review of #{m} failed: GitHub said: {str(e)[:300]} "
                    f"(check that TARGET_REPO_TOKEN is approved, unexpired and can read {repo})")

    now = time.time()
    core.note_head_seen(ledger, prs, now)
    items = build_queue(ledger, prs, sources, thread_for_pr, forced, now=now,
                        settle_minutes=cfg["review"].get("settle_minutes", 0),
                        settle_exempt=set(cfg["review"].get("settle_exempt_authors", [])),
                        skip_authors=set(cfg["review"].get("auto_skip_authors", [])))
    if manual:
        # A manual run reviews only the PRs that were asked for (nothing at all if none could be read);
        # everything else waits for a normal run.
        items = [i for i in items if i["kind"] == "pr" and i["number"] in forced]
    write_json(QUEUE, items)
    n_batch = batch_size(ledger, cfg, tz, manual=len(forced))
    batch = items[:n_batch]
    if items and n_batch == 0:
        b = ledger["budget"]
        if not b.get("notified"):
            b["notified"] = True
            run.add(f"💸 Daily budget used up ({b['claude_runs']} runs, ${b['cost_usd']:.2f}); {len(items)} item(s) wait for tomorrow")
    waiting = [i["number"] for i in items[n_batch:] if i["kind"] == "pr" and i["number"] in forced]
    if waiting and [n for n in waiting if n not in carried]:
        run.add(f"🙋 {len(waiting)} manual PR(s) over this run's limit are kept and reviewed first by the next runs "
                f"as the daily budget allows: " + ", ".join(f"#{n}" for n in waiting))
    ledger["manual_wait"] = waiting + unread  # a closed or merged PR simply drops out
    set_output("has_work", "true" if batch else "false")
    # Tests run for the top PRs even while the key is down (A probes 1 item), so B finds fresh logs.
    top = items[: max(n_batch, cfg["review"]["max_items_per_run"])] if batch else []
    matrix = []
    for i in top:
        if i["kind"] != "pr" or has_test_log(i["number"], i["pr"]["headRefOid"]):
            continue  # a saved log for this exact commit is reused (no re-run every 15 min while queued)
        try:
            tests = core.changed_test_files(github.pr_files(repo, i["number"], env))
        except Exception as e:
            print(f"GitHub diff --name-only #{i['number']} failed: {e}")
            tests = ""
        if not tests:
            # Nothing of the PR's own to run: no runner is started for it. The full suite is not run here
            # (it costs ~25 runner-minutes per head; your-repo runs it once before merge).
            continue
        matrix.append({"pr": i["number"], "sha": i["pr"]["headRefOid"], "tests": tests})
    set_output("tests_matrix", json.dumps(matrix))
    # Log only queue changes, so a stuck queue doesn't spam the report hourly.
    labels = [f"{core.item_id(it)}@{core.item_version(it)[:12]}:{it['reason']}" for it in items]
    prev_queue = set(ledger.get("queue", []))
    for q, it in zip(labels, items):
        if q not in prev_queue:
            run.add(f"🗂️ Queued {core.item_id(it)}: {it['reason']}")
    ledger["queue"] = labels


BASELINE_SKIP_RECENT_HOURS = 24


def has_test_log(n: int, sha: str) -> bool:
    f = STATE_TESTS / f"{n}.txt"
    try:
        return f.is_file() and not f.is_symlink() and f.read_text(encoding="utf-8", errors="replace").startswith(f"head={sha}\n")
    except OSError:
        return False


MAX_MANUAL_PRS = 12   # default cap of one manual batch (config review.max_manual_items_per_run)


def manual_prs() -> list[int]:
    """The PR numbers from the workflow_dispatch input (env MANUAL_PR): one number or a list separated by
    commas or spaces ("643,660 #655"), in the order given, without repeats. Any token that is not a PR
    number rejects the whole input (empty list), so junk never turns into a partial batch."""
    raw = (os.environ.get("MANUAL_PR") or "").strip()
    out: list[int] = []
    for tok in [t for t in re.split(r"[\s,]+", raw) if t]:
        v = tok[1:] if tok.startswith("#") else tok
        if not re.fullmatch(r"\d{1,7}", v) or int(v) == 0:
            return []
        if int(v) not in out:
            out.append(int(v))
    return out


def manual_pr() -> int | None:
    """The first manually requested PR number, or None."""
    prs = manual_prs()
    return prs[0] if prs else None


def build_queue(ledger: dict, prs: dict, sources: dict, thread_for_pr: dict, forced: int | set[int] | None = None,
                now: float | None = None, settle_minutes: float = 0,
                settle_exempt: set[str] | frozenset = frozenset(),
                skip_authors: set[str] | frozenset = frozenset()) -> list[dict]:
    """Each thread gets a reply draft from exactly one item; other items see it as context.
    Given-up items are dropped *before* drafts are assigned, so they can't hold a thread's draft.
    `forced` (the PRs asked for by hand: one number or a set) is always queued first and is never dropped
    as given up. A pushed PR waits until its head is `settle_minutes` old (manual requests and PRs by
    `settle_exempt` authors don't wait). PRs by `skip_authors` are reviewed only when asked for by hand."""
    forced = {forced} if isinstance(forced, int) else set(forced or ())

    def ref(k: str, draft: bool) -> dict:
        t = ledger["threads"][k]
        return {"key": k, "channel": t["channel"], "ts": t["ts"], "url": t.get("url"),
                "last_msg_ts": t.get("last_msg_ts"), "awaiting_my_reply": t.get("awaiting_my_reply"), "draft": draft}

    candidates_pr = []
    for n, pr in prs.items():
        reason = core.pr_needs_review(pr, ledger["prs"].get(str(n)))
        if (pr.get("author") or {}).get("login") in skip_authors and n not in forced:
            continue  # auto-review paused for this author; `-f pr=<n>` still reviews it
        if pr.get("isDraft") and n not in forced:
            continue  # drafts are never reviewed automatically (only when asked for by hand)
        if reason == "baseline":
            # unchanged since auto-review started: only a Slack thread asking about it brings it in
            reason = "never reviewed" if "slack" in sources.get(n, ()) else None
        if reason and reason.startswith("new activity") and "slack" not in sources.get(n, ()):
            reason = None  # comments alone don't re-run a review of my own PRs; a push does
        if (reason in ("never reviewed", "new commits") and n not in forced
                and (pr.get("author") or {}).get("login") not in settle_exempt
                and core.settling(ledger, pr, now if now is not None else time.time(), settle_minutes)):
            print(f"#{n}: head {pr['headRefOid'][:8]} is under {settle_minutes} min old, waiting for further pushes")
            continue
        if n in forced:
            reason = f"manual request ({reason})" if reason else "manual request"
        if not reason:
            continue
        threads = thread_for_pr.get(n, [])
        awaited = any(ledger["threads"][k].get("awaiting_my_reply") for k in threads)
        prio = -1 if n in forced else 0 if awaited else 1 if "review-requested" in sources.get(n, ()) else 2
        candidates_pr.append((prio, n, pr, reason, threads))
    candidates_pr.sort(key=lambda c: (c[0], c[1]))

    items, drafting, versions = [], set(), set()
    for prio, n, pr, reason, threads in candidates_pr:
        item = {"kind": "pr", "number": n, "reason": reason, "thread_refs": [],
                "sources": sorted(sources.get(n, ())), "pr": pr, "prio": prio}
        versions.add(f"{core.item_id(item)}@{core.item_version(item)}")
        if n not in forced and core.given_up(ledger, item):
            continue
        for k in threads:
            draft = core.thread_needs_draft(ledger["threads"][k]) and k not in drafting
            drafting.update([k] if draft else [])
            item["thread_refs"].append(ref(k, draft))
        items.append(item)
    # Threads still needing a draft whose PRs don't need a code review: a light thread item,
    # with the last review of each referenced PR as context (no re-review, no tests).
    for key, t in sorted(ledger["threads"].items()):
        if key in drafting or not core.thread_needs_draft(t):
            continue
        ctx = [{"number": n, **{k: ledger["prs"][str(n)].get(k) for k in ("title", "url", "verdict", "last_findings", "report")}}
               for n in t.get("prs", []) if str(n) in ledger["prs"]]
        item = {"kind": "thread", "key": key, "reason": "reply draft needed",
                "thread_refs": [ref(key, True)], "pr_context": ctx, "prio": 0}
        versions.add(f"{core.item_id(item)}@{core.item_version(item)}")
        if not core.given_up(ledger, item):
            items.append(item)
    core.prune_ledger(ledger, versions, time.time())
    items.sort(key=lambda i: (i["prio"], i["kind"] != "thread", i.get("number", 0)))
    return items


# ---------------------------------------------------------------------------
# prepare (no LLM, no Anthropic key): prompts, diffs and source snapshots
# ---------------------------------------------------------------------------
def snapshot(sha: str, dest: Path) -> None:
    """Extract the tree at `sha` into dest (no .git, nothing executed)."""
    data = subprocess.run(["git", "-C", str(TARGET), "archive", "--format=tar", sha],
                          capture_output=True, check=True, timeout=300).stdout
    dest.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(dest, filter="data")


def ensure_target(repo: str) -> None:
    """Make TARGET a git repo whose origin is the target repo. The workflow checks it out in full; locally it
    starts empty and fetch_pr / fetch_src fetch only the refs a review needs (no full clone)."""
    url = f"https://github.com/{repo}.git"
    if not (TARGET / ".git").exists():
        TARGET.mkdir(parents=True, exist_ok=True)
        git("init", "--quiet", cwd=TARGET)
    # Every time: a run killed between init and remote add must not leave a repo without origin for good.
    if git("remote", "get-url", "origin", cwd=TARGET, check=False).strip() != url:
        git("remote", "remove", "origin", cwd=TARGET, check=False)
        git("remote", "add", "origin", url, cwd=TARGET)


def fetch_pr(n: int, sha: str, base: str) -> None:
    git("fetch", "--quiet", "origin", f"+pull/{n}/head:refs/pr/{n}", f"+refs/heads/{base}:refs/remotes/origin/{base}",
        cwd=TARGET, auth=True)
    if git("cat-file", "-t", sha, cwd=TARGET, check=False).strip() != "commit":
        git("fetch", "--quiet", "origin", sha, cwd=TARGET, auth=True)


def publish_test_logs() -> list[int]:
    """Copy every downloaded test log (test-<n>/test-<n>.txt, bound to its PR by the artifact name) into
    state/tests for agent B, including PRs A won't review this run (e.g. while the key is down)."""
    done = []
    for art in sorted(TEST_DIR.glob("test-*/test-*.txt")) if TEST_DIR.exists() else []:
        m = re.fullmatch(r"test-(\d+)", art.parent.name)
        if not m or art.name != f"test-{m.group(1)}.txt" or art.is_symlink():
            continue
        STATE_TESTS.mkdir(parents=True, exist_ok=True)
        dest = STATE_TESTS / f"{m.group(1)}.txt"
        if dest.is_symlink():
            dest.unlink()
        shutil.copyfile(art, dest)
        done.append(int(m.group(1)))
    return done


def test_log_for(n: int, sha: str) -> str:
    f = STATE_TESTS / f"{n}.txt"
    if not f.exists():
        return "(no test log for this commit: the PR touches no test files, or its tests did not run)"
    text = f.read_text(encoding="utf-8", errors="replace")
    first = text.splitlines()[0] if text else ""
    if first != f"head={sha}":
        return (f"(latest test log is for a different commit: {first!r}; treat tests as not run for this "
                "commit: it may touch no test files, or its tests did not run)")
    return text


def build_prompt(cfg: dict, item: dict, ledger: dict, slack: Slack, item_dir: Path, diff: str, stat: str) -> str:
    template = (ROOT / "prompts" / "review.md").read_text(encoding="utf-8")
    playbook = (ROOT / "REVIEW_PLAYBOOK.md").read_text(encoding="utf-8")
    tz = ZoneInfo(cfg["timezone"])
    threads_txt, policy = [], []
    for r in item.get("thread_refs", []):
        try:
            msgs = slack.thread(r["channel"], r["ts"])
        except SlackError as e:
            threads_txt.append(f"### Thread {r.get('url') or r['key']}: could not read ({e})")
            continue
        lines = [f"[{datetime.fromtimestamp(float(m['ts']), tz):%m-%d %H:%M}] "
                 f"{'ME' if m.get('user') == cfg['slack']['me_user_id'] else m.get('user', '?')}: {m.get('text', '')}"
                 for m in msgs]
        threads_txt.append(f"### Thread {r.get('url') or r['key']} (awaiting my reply: {r.get('awaiting_my_reply')})\n"
                           + "\n".join(lines))
        policy.append(f"- {r.get('url') or r['key']}: " + ("write `slack_reply_draft_en` for this thread."
                      if r.get("draft") else "context only — another item drafts this reply; do not draft one."))
    if not any(r.get("draft") for r in item.get("thread_refs", [])):
        policy.append("- Leave `slack_reply_draft_en` empty.")
    if item["kind"] == "pr":
        lp = ledger["prs"].get(str(item["number"]), {})
        tests = test_log_for(item["number"], item["pr"]["headRefOid"])
        meta = json.dumps(item["pr"], ensure_ascii=False, indent=1)
        prev = json.dumps(lp.get("last_findings", []), ensure_ascii=False, indent=1)
        where = (f"The PR's files at its head commit are under `{item_dir / 'src'}`; the full diff against "
                 f"`{item['pr']['baseRefName']}` is `{item_dir / 'diff.patch'}`. Read both with Read/Grep/Glob.\n\n"
                 f"Diffstat:\n```\n{stat}\n```\n\nDiff (may be truncated; the file is complete):\n```diff\n"
                 f"{core.truncate_middle(diff, cfg['review']['inline_diff_chars'])}\n```")
    else:
        tests = "(no code review for this item)"
        meta = json.dumps(item.get("pr_context", []), ensure_ascii=False, indent=1)
        prev = "[]"
        where = "Thread-only item: no code to read. Use the last review of each referenced PR above as context."
    budget = cfg["review"]["prompt_char_budget"]
    # One pass: a "{{...}}" inside the diff, PR body or Slack text is never expanded.
    return core.fill_template(template, {
        "PLAYBOOK": playbook,
        "REASON": item["reason"],
        "PR_META": meta,
        "WHERE": where,
        "PREVIOUS_FINDINGS": core.truncate_middle(prev, 8000),
        "TEST_OUTPUT": core.truncate_middle(tests, 15000),
        "DRAFT_POLICY": "\n".join(policy),
        "SLACK_THREADS": core.truncate_middle("\n\n".join(threads_txt) or "(no Slack thread)", budget // 2),
    })


def prepare() -> int:
    cfg = load_cfg()
    tz = ZoneInfo(cfg["timezone"])
    run = Run("prepare", tz)
    ledger = load_ledger()
    slack = slack_client(cfg)
    items = json.loads(QUEUE.read_text(encoding="utf-8")) if QUEUE.exists() else []
    if ITEMS.exists():
        shutil.rmtree(ITEMS)
    logs = publish_test_logs()
    if logs:
        print(f"test logs saved for PRs {logs}")
    ready = []
    if any(i.get("kind") == "pr" for i in items):
        try:
            ensure_target(cfg["target_repo"])
        except Exception as e:
            print(f"could not set up {TARGET}: {e}")   # each PR item then fails (and is charged) on its own
    manual = sum(1 for i in items if i.get("prio") == -1)   # PRs asked for by hand are queued with prio -1
    for item in items[: batch_size(ledger, cfg, tz, manual=manual)]:
        iid = core.item_id(item)
        d = ITEMS / iid
        try:
            diff = stat = ""
            if item["kind"] == "pr":
                sha, base = item["pr"]["headRefOid"], item["pr"]["baseRefName"]
                fetch_pr(item["number"], sha, base)
                diff = git("diff", f"origin/{base}...{sha}", cwd=TARGET)
                stat = git("diff", "--stat", f"origin/{base}...{sha}", cwd=TARGET)
                snapshot(sha, d / "src")
                (d / "diff.patch").write_text(diff, encoding="utf-8")
            d.mkdir(parents=True, exist_ok=True)
            (d / "prompt.md").write_text(build_prompt(cfg, item, ledger, slack, d, diff, stat), encoding="utf-8")
            write_json(d / "item.json", item)
            ready.append(iid)
        except Exception as e:
            run.add(f"⚠️ {iid}: could not prepare ({str(e)[:200]})")
            if core.record_failure(ledger, item, f"prepare: {e}", cfg["review"]["give_up_after_failures"]):
                run.add(f"🛑 Gave up on {iid} after {cfg['review']['give_up_after_failures']} failures")
    write_json(ITEMS / "index.json", ready)
    save_ledger(ledger)
    run.flush()
    return 0


# ---------------------------------------------------------------------------
# infer: the only phase with the Anthropic key; it has no Slack/GitHub secrets
# ---------------------------------------------------------------------------
def claude_cmd(cfg: dict, item_dir: Path) -> list[str]:
    """Read-only review of one item directory.

    --tools limits the built-in tool set to Read/Grep/Glob; the allow rules scope all three to the item
    directory (anything else would need a permission prompt, which -p can't answer, so it's denied).
    --setting-sources user + an empty HOME + a neutral cwd: no project/PR settings, hooks, skills or
    CLAUDE.md are loaded (verified with a PR that ships a SessionStart hook)."""
    d = item_dir.resolve().as_posix()
    scope = f"/{d}/**"                      # "//abs/path/**" = absolute-path pattern
    return ["claude", "-p", "--setting-sources", "user", "--strict-mcp-config", "--no-session-persistence",
            "--model", cfg["review"]["model"], "--output-format", "json",
            "--max-turns", str(cfg["review"]["max_turns"]),
            "--max-budget-usd", str(cfg["review"]["max_cost_usd_per_item"]),
            "--add-dir", d,
            "--tools", "Read", "Grep", "Glob",
            "--allowedTools", f"Read({scope})", f"Grep({scope})", f"Glob({scope})",
            "--disallowedTools", "Bash", "Edit", "Write", "NotebookEdit", "WebFetch", "WebSearch", "Task", "Agent",
            "Read(//proc/**)", "Read(//sys/**)", "Grep(//proc/**)", "Grep(//sys/**)"]  # belt and braces


def infer() -> int:
    cfg = load_cfg()
    ids = json.loads((ITEMS / "index.json").read_text(encoding="utf-8")) if (ITEMS / "index.json").exists() else []
    try:
        env = core.claude_env(dict(os.environ), os.environ.get("AGENT_ANTHROPIC_API_KEY"))
    except core.KeySourceError as e:
        for iid in ids:
            write_json(ITEMS / iid / "claude.json", {"status": "key_failed", "error": str(e)})
        return 0
    # Outside the checkout: an empty cwd and an empty HOME, so no project or user settings, hooks,
    # skills or CLAUDE.md exist for the CLI to pick up.
    base = Path(tempfile.mkdtemp(prefix="review-claude-", dir=os.environ.get("RUNNER_TEMP") or None))
    cwd, home = base / "cwd", base / "home"
    cwd.mkdir()
    home.mkdir()
    env["HOME"] = str(home)
    stop = None
    for iid in ids:
        d = ITEMS / iid
        if stop:
            write_json(d / "claude.json", {"status": "skipped", "error": f"stopped after {stop}"})
            continue
        result = call_claude(cfg, (d / "prompt.md").read_text(encoding="utf-8"), env, d, cwd)
        write_json(d / "claude.json", result)
        if result["status"] in ("key_failed", "transient"):
            stop = result["status"]
    return 0


def call_claude(cfg: dict, prompt: str, env: dict, item_dir: Path, cwd: Path) -> dict:
    try:
        p = subprocess.run(claude_cmd(cfg, item_dir), input=prompt, cwd=cwd, env=env, capture_output=True, text=True,
                           timeout=cfg["review"]["claude_timeout_seconds"])
    except subprocess.TimeoutExpired:
        return {"status": "other", "error": f"claude timed out after {cfg['review']['claude_timeout_seconds']}s"}
    except FileNotFoundError:
        return {"status": "other", "error": "claude CLI not installed"}
    try:
        out = json.loads(p.stdout)
    except json.JSONDecodeError:
        out = {"is_error": True, "result": p.stdout[-2000:]}
    cost = out.get("total_cost_usd")
    if p.returncode != 0 or out.get("is_error"):
        blob = f"{out.get('result', '')}\n{p.stderr[-2000:]}"
        return {"status": core.classify_failure(blob, out.get("api_error_status")), "error": blob.strip()[:500],
                "cost": cost, "subtype": out.get("subtype")}
    return {"status": "ok", "result": out.get("result", ""), "cost": cost, "turns": out.get("num_turns")}


# ---------------------------------------------------------------------------
# finish: reports, ledger, DMs (Slack bot), saved after every item
# ---------------------------------------------------------------------------
def note_key_status(ledger: dict, slack: Slack, run: Run, status: str, detail: str, tz, queued: int) -> None:
    """DM only on a state change. 'ok' is declared only after a real Claude call succeeded."""
    ks = ledger.setdefault("key_status", {})
    prev = ks.get("primary", {}).get("status", "ok")
    now = datetime.now(tz).isoformat(timespec="minutes")
    if status == "key_failed" and prev != "key_failed":
        msg = ("🔑 The *primary* Anthropic API key failed. Agent A paused its reviews; triage, reminders and tests keep running.\n"
               f"Reason: {detail[:200]}\nQueued items: {queued}\n"
               + ("Nothing switches to your own account automatically. Store a working key on the review PC "
                  "(scripts\\local-secret.ps1 -Name AGENT_ANTHROPIC_API_KEY); the queued items are reviewed on the next run."
                  if is_local() else
                  "Nothing switches to your own account automatically. If you want reviews now on your own subscription:\n"
                  f"claude.ai/code → Scheduled → *{CLOUD_TASK_NAME}* → Run now (or turn its schedule on). "
                  "It works from the same queue and writes back to the same ledger."))
        ks["primary"] = {"status": "key_failed", "since": now, "detail": detail[:300], "dm": msg, "notified": False}
        run.add(f"🔑❌ Primary key failed: {detail[:200]}")
    elif status == "ok" and prev == "key_failed":
        msg = f"🔑 The dedicated API key works again; agent A resumed. If you turned on *{CLOUD_TASK_NAME}*'s schedule, you can turn it off."
        ks["primary"] = {"status": "ok", "since": now, "dm": msg, "notified": False}
        run.add("🔑✅ Primary key works again")
    retry_key_dm(ledger, slack, run)


def retry_key_dm(ledger: dict, slack: Slack, run: Run) -> None:
    """Send the pending key-status DM; if Slack fails it stays pending and triage retries it next hour."""
    c = ledger.get("key_status", {}).get("primary", {})
    if c.get("notified") is not False or not c.get("dm"):
        return
    try:
        slack.dm_me(c["dm"])
    except SlackError as e:
        note_error(ledger, run, "key_dm", f"Key-status DM failed (will retry): {e}")
        return
    note_error(ledger, run, "key_dm", None)
    c["notified"] = True
    c.pop("dm", None)


def render_review(item: dict, res: dict, cost: float | None, tz, agent: str = "A") -> str:
    when = datetime.now(tz)
    sc = core.severity_counts(res["findings"])
    title = f"PR #{item['number']}" if item["kind"] == "pr" else f"Thread {item['key']}"
    md = [f"# {title} — {res['verdict']}",
          f"_{when:%Y-%m-%d %H:%M %Z} · agent {agent} · reason: {item['reason']} · cost ${cost or 0:.2f}_", ""]
    if item["kind"] == "pr":
        md += [f"[{item['pr']['title']}]({item['pr']['url']}) by {item['pr']['author'].get('login')} · head `{item['pr']['headRefOid'][:8]}`", ""]
    md += ["## Slack context / author's plan", res["slack_context_summary"] or "-", "",
           f"## Findings (B{sc['blocker']} M{sc['major']} m{sc['minor']} n{sc['nit']})"]
    for f in res["findings"]:
        md.append(f"- **[{f['severity']}]** {f['title']} — `{f['file']}:{f.get('line', '')}`"
                  f"{'' if f['verified'] else ' _(unverified)_'}\n  - Evidence: {f['evidence']}\n  - Fix: {f['suggested_fix']}")
    md += ["", "## Verification"] + [f"- {v.get('check')}: {v.get('result')} — {v.get('evidence', '')}" for v in res["verification"]]
    if res["previous_findings_status"]:
        md += ["", "## Previous findings"] + [f"- {p.get('title')}: {p.get('status')}" for p in res["previous_findings_status"]]
    if res["needs_local_verification"]:
        md += ["", "## Needs local verification"] + [f"- {x}" for x in res["needs_local_verification"]]
    if res["questions_for_me"]:
        md += ["", "## Questions waiting on the maintainer"] + [f"- {x}" for x in res["questions_for_me"]]
    md += ["", "## Slack reply draft (EN)", "```", res["slack_reply_draft_en"] or "(none)", "```",
           "", "## GitHub review draft", "```", res["github_review_draft"] or "(none)", "```", ""]
    return "\n".join(md)


def finish() -> int:
    cfg = load_cfg()
    tz = ZoneInfo(cfg["timezone"])
    run = Run("review", tz)
    ledger = load_ledger()
    slack = slack_client(cfg)
    ids = json.loads((ITEMS / "index.json").read_text(encoding="utf-8")) if (ITEMS / "index.json").exists() else []
    queued = len(json.loads(QUEUE.read_text(encoding="utf-8"))) if QUEUE.exists() else 0
    give_up = cfg["review"]["give_up_after_failures"]
    for iid in ids:
        try:
            item = json.loads((ITEMS / iid / "item.json").read_text(encoding="utf-8"))
            out = json.loads((ITEMS / iid / "claude.json").read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            run.add(f"⚠️ {iid}: no Claude output ({e})")
            continue
        try:
            finish_item(cfg, tz, run, ledger, slack, item, out, queued, give_up)
        except Exception as e:  # never lose the ledger because of one item
            run.add(f"⚠️ {iid}: finishing failed ({str(e)[:200]})")
        save_ledger(ledger)
    save_ledger(ledger)
    run.flush()
    return 0


COSTS_CSV = "reports/costs.csv"


def log_cost(tz, run: Run, item: dict, status: str, verdict: str, cost: float | None) -> None:
    """One row per Claude call in reports/costs.csv (JST time, item, commit, outcome, USD, run link)."""
    path = ROOT / COSTS_CSV
    new = not path.exists()
    if path.is_symlink():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    sha = item["pr"]["headRefOid"][:12] if item["kind"] == "pr" else core.item_version(item)[:12]
    with open(path, "a", encoding="utf-8", newline="") as f:
        if new:
            f.write("time_jst,item,commit,status,verdict,cost_usd,run\n")
        f.write(f"{datetime.now(tz):%Y-%m-%d %H:%M},{core.item_id(item)},{sha},{status},{verdict},"
                f"{(cost or 0):.4f},{run.run_url}\n")


def finish_item(cfg, tz, run, ledger, slack, item, out, queued, give_up) -> None:
    iid = core.item_id(item)
    status = out["status"]
    totals = (0.0, 0.0)
    charged = status in ("ok", "other") or (out.get("cost") or 0) > 0
    if charged:
        core.charge(ledger, today(tz), out.get("cost"))  # failed runs that burned tokens count too
        totals = core.record_cost(ledger, datetime.now(tz).strftime("%Y-%m"), iid, out.get("cost"))
    row = {"status": status, "verdict": ""}
    try:
        _finish_item(cfg, tz, run, ledger, slack, item, out, queued, give_up, totals, row)
    finally:
        if charged:  # exactly one costs.csv row per charged call, whatever happened after
            log_cost(tz, run, item, row["status"], row["verdict"], out.get("cost"))


def _finish_item(cfg, tz, run, ledger, slack, item, out, queued, give_up, totals, row) -> None:
    iid = core.item_id(item)
    status = out["status"]
    if status == "skipped":
        return
    if status == "key_failed":
        note_key_status(ledger, slack, run, "key_failed", out.get("error", ""), tz, queued)
        return
    if status == "transient":
        run.add(f"⚠️ {iid}: API {out.get('error', '')[:160]} — will retry next run")
        return
    if status != "ok":
        alert(slack, run, f"⚠️ {iid}: Claude failed ({out.get('subtype') or ''} {out.get('error', '')[:160]}); cost ${out.get('cost') or 0:.2f}")
        if core.record_failure(ledger, item, out.get("error", ""), give_up):
            gave_up(slack, run, item, out.get("error", ""), give_up)
        return
    note_key_status(ledger, slack, run, "ok", "", tz, queued)
    try:
        res = core.parse_review_result(out.get("result", ""))
    except core.ResultParseError as e:
        row["status"] = "parse_error"
        run.add(f"⚠️ {iid}: unparseable result ({e}); cost ${out.get('cost') or 0:.2f}")
        if core.record_failure(ledger, item, f"parse: {e}", give_up):
            gave_up(slack, run, item, str(e), give_up)
        return

    stamp = datetime.now(tz).strftime("%Y%m%d-%H%M")
    if item["kind"] == "pr":
        rel = f"reports/prs/{item['number']}/{stamp}-{item['pr']['headRefOid'][:8]}-A.md"
    else:
        rel = f"reports/threads/{item['key'].replace(':', '_')}-{stamp}-A.md"
    row["verdict"] = res["verdict"]
    rel = write_report(rel, render_review(item, res, out.get("cost"), tz), unique=True)

    if item["kind"] == "pr":
        ledger["prs"][str(item["number"])] = {
            "title": item["pr"]["title"], "url": item["pr"]["url"], "author": item["pr"]["author"].get("login"),
            "last_reviewed_sha": item["pr"]["headRefOid"], "last_reviewed_updated_at": item["pr"]["updatedAt"],
            "last_reviewed_at": datetime.now(tz).isoformat(timespec="minutes"),
            "verdict": res["verdict"], "last_findings": res["findings"], "report": rel, "reviewed_by": "A",
        }
    for r in item.get("thread_refs", []):
        if r.get("draft") and r["key"] in ledger["threads"]:
            ledger["threads"][r["key"]]["drafted_for_msg_ts"] = r.get("last_msg_ts")
    save_ledger(ledger)  # before the DM: a DM failure must not cause a re-review

    sc = core.severity_counts(res["findings"])
    if item["kind"] == "pr":
        head = (f"*PR #{item['number']}* <{item['pr']['url']}|{core.slack_escape(item['pr']['title'])}> "
                f"by {item['pr']['author'].get('login')}")
    else:
        head = f"*Thread* {item['thread_refs'][0].get('url')}"
    msg = [f"🔍 {head}\nVerdict: *{res['verdict']}* · B{sc['blocker']} M{sc['major']} m{sc['minor']} n{sc['nit']} · {item['reason']}"]
    for r in item.get("thread_refs", []):
        if r.get("awaiting_my_reply"):
            msg.append(f"💬 You haven't replied: {r.get('url')}")
    if res["questions_for_me"]:
        msg.append("❓ Waiting on you:\n" + "\n".join(f"• {q}" for q in res["questions_for_me"]))
    top = [f for f in res["findings"] if f["severity"] in ("blocker", "major", "minor")][:5]
    if top:
        msg.append("Top findings:\n" + "\n".join(f"• [{f['severity']}] {f['title']} — `{f['file']}:{f.get('line', '')}`" for f in top))
    if res["slack_reply_draft_en"]:
        msg.append("Draft reply (copy, edit, send yourself):\n```" + res["slack_reply_draft_en"] + "```")
    msg.append(f"Full report: {repo_link(rel)}")
    blocks = None
    try:
        tests = None
        if item["kind"] == "pr":
            log = STATE_TESTS / f"{item['number']}.txt"
            if log.is_file() and not log.is_symlink():
                tests = core.summarize_test_log(log.read_text(encoding="utf-8", errors="replace"), item["pr"]["headRefOid"])
        blocks, _ = core.review_blocks(item, res, out.get("cost"), totals, datetime.now(tz).strftime("%b %Y"),
                                       tests, repo_link(rel), run.run_url)
    except Exception as e:  # the layout is a nicety: never lose the post because of it
        print(f"Slack layout failed, posting text: {type(e).__name__}: {e}")
    try:
        slack.dm_me("\n\n".join(msg), blocks=blocks)
    except SlackError as e:
        run.add(f"⚠️ {iid}: DM failed ({e}); the report is saved")
    run.add(f"🔍 {iid} → {res['verdict']} (B{sc['blocker']} M{sc['major']} m{sc['minor']} n{sc['nit']}), "
            f"${out.get('cost') or 0:.2f}, report {report_link(rel)}")


def gave_up(slack: Slack, run: Run, item: dict, reason: str, n: int) -> None:
    iid = core.item_id(item)
    run.add(f"🛑 Gave up on {iid} after {n} failed attempts: {reason[:160]}")
    try:
        slack.dm_me(f"🛑 Review agent gave up on {iid} at {core.item_version(item)[:12]} after {n} failed attempts.\n"
                    f"Last error: {reason[:300]}\nIt will try again when the PR or thread changes.")
    except SlackError as e:
        run.add(f"⚠️ Give-up DM failed: {e}")


# ---------------------------------------------------------------------------
# Tests jobs: bounded wait, so a runner outage never stalls the single concurrency group
# ---------------------------------------------------------------------------
TESTS_WAIT_SECONDS = 30 * 60   # fetch takes ~1 min a PR; a tests job at most 15 min once it starts
TESTS_POLL_SECONDS = 30


def _run_jobs(env, opener) -> list[dict]:
    import urllib.request
    api = env.get("GITHUB_API_URL", "https://api.github.com")
    req = urllib.request.Request(
        f"{api}/repos/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}/jobs?per_page=100",
        headers={"Authorization": f"Bearer {env['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"})
    with opener(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8")).get("jobs", [])


def _expected_tests(env) -> int:
    """How many tests legs triage asked for (its tests_matrix output)."""
    try:
        return len(json.loads(env.get("TESTS_MATRIX") or "[]"))
    except (ValueError, TypeError):
        return 0


def _open_tests_jobs(jobs: list[dict], expected: int = 0) -> list[str]:
    """What is still to come before the test logs are all uploaded: open fetch/tests jobs, plus tests legs
    not created yet (they appear only once fetch is done, so an empty list early on is not 'done')."""
    names = [j.get("name", "") for j in jobs]
    left = [j.get("name", "") for j in jobs
            if j.get("name", "").startswith(("fetch", "tests")) and j.get("status") != "completed"]
    missing = expected - sum(1 for n in names if n.startswith("tests"))
    return left + ([f"{missing} tests job(s) not created yet"] if missing > 0 else [])


def wait_tests(env=None, opener=None, sleep=time.sleep, clock=time.monotonic,
               max_wait: float = TESTS_WAIT_SECONDS, poll: float = TESTS_POLL_SECONDS) -> int:
    """Wait until this run's fetch and tests jobs are done (every leg in TESTS_MATRIX), at most max_wait. Never fails the job: on time-out the
    review goes ahead with whatever test logs exist (a PR without one is reviewed as 'tests not run')."""
    import urllib.request
    env = os.environ if env is None else env
    opener = opener or urllib.request.urlopen
    start = clock()
    expected = _expected_tests(env)
    left: list[str] = []
    while True:
        try:
            left = _open_tests_jobs(_run_jobs(env, opener), expected)
            if not left:
                print("tests jobs done")
                return 0
        except Exception as e:  # the API is a nicety here: keep trying until the deadline
            print(f"could not read this run's jobs: {type(e).__name__}: {str(e)[:200]}")
        if clock() - start >= max_wait:
            print(f"gave up waiting after {int(max_wait)}s; still open: {', '.join(left) or 'unknown'}; "
                  "reviewing without their logs")
            return 0
        sleep(poll)


def cancel_left_tests(env=None, opener=None) -> int:
    """Last step of the review job: if a tests job is still queued (e.g. no runner picked it up), cancel this
    run, so it does not hold the concurrency group for up to 24 hours. State is already saved by then."""
    import urllib.request
    env = os.environ if env is None else env
    opener = opener or urllib.request.urlopen
    try:
        left = _open_tests_jobs(_run_jobs(env, opener), _expected_tests(env))
        if not left:
            return 0
        api = env.get("GITHUB_API_URL", "https://api.github.com")
        req = urllib.request.Request(
            f"{api}/repos/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}/cancel", method="POST",
            headers={"Authorization": f"Bearer {env['GITHUB_TOKEN']}", "Accept": "application/vnd.github+json"})
        with opener(req, timeout=30):
            pass
        print(f"cancelled this run: tests job(s) still open: {', '.join(left)}")
    except Exception as e:
        print(f"could not check or cancel leftover tests jobs: {type(e).__name__}: {str(e)[:200]}")
    return 0


# ---------------------------------------------------------------------------
# fetch-src (local runs only): the workflow's fetch job. Archives each PR head (exact SHA) for its tests
# container, without executing anything. Holds only the read-only GitHub token.
# ---------------------------------------------------------------------------
SRC_DIR = WORK / "src"   # <pr>.tgz, read by the tests container (scripts/pr-tests.sh)


def tests_legs(raw: str | None) -> list[dict]:
    """The triage tests matrix (JSON), keeping only well-formed legs: a PR number and a full commit SHA."""
    try:
        legs = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    out = []
    for leg in legs if isinstance(legs, list) else []:
        if (isinstance(leg, dict) and isinstance(leg.get("pr"), int) and not isinstance(leg.get("pr"), bool)
                and leg["pr"] > 0 and isinstance(leg.get("sha"), str) and re.fullmatch(r"[0-9a-f]{40}", leg["sha"])):
            out.append(leg)
    return out


def fetch_src() -> int:
    """Write work/src/<pr>.tgz for every leg of TESTS_MATRIX. A PR whose head can't be fetched (it moved, or
    GitHub failed) gets no archive, so its tests don't run; the others still do. Never fails the run."""
    cfg = load_cfg()
    legs = tests_legs(os.environ.get("TESTS_MATRIX"))
    if not legs:
        return 0
    if SRC_DIR.exists():
        shutil.rmtree(SRC_DIR)
    SRC_DIR.mkdir(parents=True)
    try:
        ensure_target(cfg["target_repo"])
    except Exception as e:
        print(f"could not set up {TARGET}: {e}")
        return 0
    for leg in legs:
        n, sha = leg["pr"], leg["sha"]
        try:
            git("fetch", "--quiet", "origin", f"+pull/{n}/head:refs/pr/{n}", cwd=TARGET, auth=True)
            if git("cat-file", "-t", sha, cwd=TARGET, check=False).strip() != "commit":
                git("fetch", "--quiet", "origin", sha, cwd=TARGET, auth=True)
            git("archive", "--format=tar.gz", "-o", str((SRC_DIR / f"{n}.tgz").resolve()), sha, cwd=TARGET)
            print(f"archived #{n} at {sha[:12]}")
        except Exception as e:
            print(f"#{n}: commit {sha[:12]} not archived, its tests won't run ({str(e)[:200]})")
    return 0


PHASES = {"triage": triage, "prepare": prepare, "infer": infer, "finish": finish,
          "wait-tests": wait_tests, "cancel-left-tests": cancel_left_tests, "fetch-src": fetch_src}

if __name__ == "__main__":
    phase = sys.argv[1] if len(sys.argv) > 1 else ""
    sys.exit(PHASES.get(phase, lambda: print(__doc__) or 2)())
