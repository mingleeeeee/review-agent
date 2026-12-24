"""Pure decision logic for the review agent (no network, no subprocess).

Everything here is unit-tested in tests/test_core.py. IO lives in slack.py,
github.py and runner.py.
"""
from __future__ import annotations

import json
import re
import time
from datetime import datetime, timedelta

# ---------------------------------------------------------------------------
# Credentials. Agent A (GitHub Actions) only ever uses the API key.
# The personal fallback is a separate agent (B, claude.ai cloud) that a human
# turns on by hand; nothing in this code path can reach personal credentials.
# ---------------------------------------------------------------------------
class KeySourceError(Exception):
    pass


_SCRUB_PREFIXES = ("ANTHROPIC", "CLAUDE_CODE_OAUTH", "SLACK_", "TARGET_REPO_TOKEN", "GITHUB_TOKEN", "GH_TOKEN")
_INFER_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "SHELL")


def claude_env(base: dict, agent_key: str | None) -> dict:
    """Environment for the claude subprocess, built from scratch: the API key and plain process basics.

    No Slack/GitHub tokens and no GITHUB_ENV/GITHUB_OUTPUT/GITHUB_PATH (which a tool could write into).
    """
    if not agent_key:
        raise KeySourceError("AGENT_ANTHROPIC_API_KEY is not configured")
    env = {k: base[k] for k in _INFER_KEEP if k in base}
    env["ANTHROPIC_API_KEY"] = agent_key
    env["DISABLE_AUTOUPDATER"] = "1"
    return env


# ---------------------------------------------------------------------------
# Error classification for API / CLI failures.
# ---------------------------------------------------------------------------
_KEY_FAIL = re.compile(
    r"invalid x-api-key|invalid api key|authentication_error|"
    r"credit balance is too low|billing|insufficient.{0,20}(credit|fund|quota)|"
    r"usage limits?|spend(ing)? limit|"
    r"permission_error|organization.{0,40}disabled|api key.{0,30}(revoked|disabled)",
    re.I,
)
_TRANSIENT = re.compile(r"rate.?limit|overloaded|\b429\b|\b529\b|\b5\d\d\b|timed? ?out|connection (reset|refused)", re.I)


def classify_failure(text: str, http_status: int | None = None) -> str:
    """'key_failed' (needs a human), 'transient' (retry next run) or 'other'."""
    if http_status in (401, 402, 403):
        return "key_failed"
    if _KEY_FAIL.search(text or ""):
        return "key_failed"
    if http_status in (408, 429) or (http_status and http_status >= 500):
        return "transient"
    if _TRANSIENT.search(text or ""):
        return "transient"
    return "other"


# ---------------------------------------------------------------------------
# Slack thread helpers.
# ---------------------------------------------------------------------------
def pr_refs(text: str, repo: str) -> set[int]:
    """PR numbers referenced in Slack text: URLs to this repo, or a bare 'PR #123' / '#123'
    (not 'other/repo#123', not inside a URL)."""
    text = text or ""
    nums: set[int] = set()
    for m in re.finditer(rf"github\.com/{re.escape(repo)}/pull/(\d+)", text):
        nums.add(int(m.group(1)))
    for m in re.finditer(r"(?<![\w/#&])#(\d{2,5})\b", text):
        nums.add(int(m.group(1)))
    return nums


def mention_state(messages: list[dict], me: str) -> dict:
    """Has `me` been mentioned in the thread, and did `me` reply after the latest mention?"""
    tag = f"<@{me}>"
    last_mention = None
    last_my_reply = None
    for msg in messages:
        if msg.get("user") == me:
            last_my_reply = msg["ts"]
        elif tag in (msg.get("text") or ""):
            last_mention = msg["ts"]
    replied = bool(last_mention and last_my_reply and float(last_my_reply) > float(last_mention))
    return {
        "mentioned": last_mention is not None,
        "last_mention_ts": last_mention,
        "last_my_reply_ts": last_my_reply,
        "awaiting_my_reply": bool(last_mention) and not replied,
    }


def ts_to_dt(ts: str, tz) -> datetime:
    return datetime.fromtimestamp(float(ts), tz)


def in_quiet_hours(now: datetime, cfg: dict) -> bool:
    start, end = cfg.get("quiet_hours", [0, 0])
    if start == end:
        return False
    return start <= now.hour < end if start < end else (now.hour >= start or now.hour < end)


def should_remind(thread: dict, now: datetime, cfg: dict, tz) -> bool:
    """Reminder for an unanswered mention: after remind_after_hours, then every re_remind_every_hours,
    never during quiet hours, and not after stop_reminding_after_days (the reply may have happened
    outside the thread, e.g. in the channel or a DM)."""
    if thread.get("dead") or not thread.get("awaiting_my_reply") or not thread.get("last_mention_ts"):
        return False
    if in_quiet_hours(now, cfg):
        return False
    age = now - ts_to_dt(thread["last_mention_ts"], tz)
    if age < timedelta(hours=cfg["remind_after_hours"]):
        return False
    if age > timedelta(days=cfg.get("stop_reminding_after_days", 3)):
        return False
    last = thread.get("last_reminded_at")
    if last and now - datetime.fromisoformat(last) < timedelta(hours=cfg["re_remind_every_hours"]):
        return False
    return True


def slack_escape(text: str) -> str:
    """Escape text placed inside Slack mrkdwn link syntax <url|text>."""
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "¦")


# ---------------------------------------------------------------------------
# Deciding what needs an (expensive) Claude review.
# ---------------------------------------------------------------------------
_TEST_FILE = re.compile(r"(tests|services)/(?:[A-Za-z0-9_.-]+/)*test_[A-Za-z0-9_]+\.py")


def changed_test_files(paths: list[str], limit: int = 40) -> str:
    """The PR's own test files, space-separated, for the tests job to run first. Only plain
    tests/**/test_*.py or services/**/test_*.py paths pass, so the string is safe to word-split."""
    out = [p for p in paths if _TEST_FILE.fullmatch(p) and ".." not in p.split("/")]
    return " ".join(sorted(set(out))[:limit])


def pr_needs_review(pr: dict, ledger_pr: dict | None) -> str | None:
    """Return a reason string if the PR needs a (re)review, else None."""
    if pr.get("state") and pr["state"].upper() != "OPEN":
        return None
    if not ledger_pr or not ledger_pr.get("last_reviewed_sha"):
        if ledger_pr and ledger_pr.get("baseline_sha") == pr.get("headRefOid"):
            return "baseline"  # open before auto-review started, not pushed since (build_queue decides)
        return "never reviewed"
    if pr.get("headRefOid") != ledger_pr.get("last_reviewed_sha"):
        return "new commits"
    if pr.get("updatedAt") and pr["updatedAt"] != ledger_pr.get("last_reviewed_updated_at"):
        return "new activity (comments/reviews)"
    return None


def gh_time(s) -> float | None:
    """GitHub's ISO time ("2026-12-03T16:50:33Z") as a Unix timestamp, or None."""
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def note_head_seen(ledger: dict, prs: dict, now: float, keep_days: int = 30) -> None:
    """Remember when each PR's current head appeared. updatedAt is never earlier than the push that
    produced the head, so min(now, updatedAt) is a safe stand-in for the push time."""
    seen = ledger.setdefault("head_seen", {})
    for n, pr in prs.items():
        sha = pr.get("headRefOid")
        if sha and seen.get(str(n), {}).get("sha") != sha:
            t = gh_time(pr.get("updatedAt"))
            seen[str(n)] = {"sha": sha, "at": min(now, t) if t else now}
    for k in [k for k, v in seen.items() if now - v.get("at", 0) > keep_days * 86400]:
        del seen[k]


def settling(ledger: dict, pr: dict, now: float, minutes: float) -> bool:
    """True while the PR's head is younger than `minutes`: authors often push again within half an
    hour, so the review waits for the last of those pushes instead of paying for each one."""
    s = ledger.get("head_seen", {}).get(str(pr.get("number")))
    return bool(minutes) and bool(s) and s.get("sha") == pr.get("headRefOid") and now - s["at"] < minutes * 60


def thread_needs_draft(thread: dict) -> bool:
    """A reply draft is needed when I'm awaited and no draft exists for the latest message."""
    return (not thread.get("dead") and bool(thread.get("awaiting_my_reply"))
            and thread.get("drafted_for_msg_ts") != thread.get("last_msg_ts"))


def item_id(item: dict) -> str:
    return f"pr-{item['number']}" if item["kind"] == "pr" else "thread-" + item["key"].replace(":", "_")


def item_version(item: dict) -> str:
    """What a review of this item is pinned to (head SHA for a PR, latest message for a thread)."""
    if item["kind"] == "pr":
        return item["pr"]["headRefOid"]
    return item["thread_refs"][0].get("last_msg_ts") or ""


# ---------------------------------------------------------------------------
# Failures: give up on an item after N non-transient failures at the same version.
# ---------------------------------------------------------------------------
def record_failure(ledger: dict, item: dict, reason: str, give_up_after: int, now_epoch: float | None = None) -> bool:
    """Count a failure; return True exactly once, when the item is given up."""
    key = f"{item_id(item)}@{item_version(item)}"
    f = ledger.setdefault("failures", {}).setdefault(key, {"count": 0})
    f["count"] += 1
    f["last_reason"] = reason[:200]
    f["last_at"] = now_epoch if now_epoch is not None else time.time()
    if f["count"] >= give_up_after and not f.get("given_up"):
        f["given_up"] = True
        return True
    return False


def given_up(ledger: dict, item: dict) -> bool:
    return bool(ledger.get("failures", {}).get(f"{item_id(item)}@{item_version(item)}", {}).get("given_up"))


def prune_ledger(ledger: dict, queued_ids: set[str], now_epoch: float, keep_days: int = 30,
                 failure_days: int = 7) -> int:
    """Keep the ledger small: drop failure records for items that haven't been a candidate at that
    version for failure_days (a GitHub outage that hides a PR for an hour must not reset its give-up),
    and threads silent for keep_days that aren't waiting on me. Returns how many entries were removed."""
    removed = 0
    fails = ledger.get("failures", {})
    for key, f in list(fails.items()):
        if key in queued_ids:
            f["last_seen"] = now_epoch
    stale = now_epoch - failure_days * 86400
    for key in [k for k, f in fails.items()
                if k not in queued_ids and max(_float(f.get("last_seen")), _float(f.get("last_at"))) < stale]:
        del fails[key]
        removed += 1
    cutoff = now_epoch - keep_days * 86400
    threads = ledger.get("threads", {})
    for key in [k for k, t in threads.items()
                if (t.get("dead") or not t.get("awaiting_my_reply")) and _float(t.get("last_msg_ts")) < cutoff]:
        del threads[key]
        removed += 1
    return removed


def _float(v) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


# ---------------------------------------------------------------------------
# Parsing Claude's structured result.
# ---------------------------------------------------------------------------
VERDICTS = ("merge_ok", "merge_after_fixes", "hold", "block", "not_a_pr", "needs_human")
SEVERITIES = ("blocker", "major", "minor", "nit")


class ResultParseError(Exception):
    pass


def parse_review_result(text: str) -> dict:
    blocks = re.findall(r"```json\s*(\{.*?\})\s*```", text or "", re.S)
    if not blocks:
        raise ResultParseError("no ```json block in Claude output")
    try:
        data = json.loads(blocks[-1])
    except json.JSONDecodeError as e:
        raise ResultParseError(f"invalid JSON: {e}") from e
    return normalize_review(data)


def _str_list(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v] if v.strip() else []
    if not isinstance(v, list):
        raise ResultParseError(f"expected a list, got {type(v).__name__}")
    return [x if isinstance(x, str) else json.dumps(x, ensure_ascii=False) for x in v]


def normalize_review(data) -> dict:
    """Validate and coerce Claude's JSON into a shape the renderer can rely on."""
    if not isinstance(data, dict):
        raise ResultParseError("review is not an object")
    if data.get("verdict") not in VERDICTS:
        raise ResultParseError(f"bad verdict: {data.get('verdict')!r}")
    findings = data.get("findings") or []
    if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
        raise ResultParseError("findings must be a list of objects")
    for f in findings:
        if f.get("severity") not in SEVERITIES:
            raise ResultParseError(f"bad severity: {f.get('severity')!r}")
        for k in ("title", "file", "evidence", "suggested_fix"):
            f[k] = "" if f.get(k) is None else str(f[k])
        f["verified"] = f.get("verified") is True
        # An unverified finding may never be presented as a blocker.
        if not f["verified"] and f["severity"] == "blocker":
            f["severity"] = "major"
            f["title"] = "[unverified] " + f["title"]
    data["findings"] = findings
    ver = data.get("verification") or []
    if not isinstance(ver, list):
        raise ResultParseError("verification must be a list")
    data["verification"] = [v if isinstance(v, dict) else {"check": str(v), "result": "", "evidence": ""} for v in ver]
    prev = data.get("previous_findings_status") or []
    data["previous_findings_status"] = [p for p in prev if isinstance(p, dict)] if isinstance(prev, list) else []
    data["questions_for_me"] = _str_list(data.get("questions_for_me"))
    data["needs_local_verification"] = _str_list(data.get("needs_local_verification"))
    for k in ("slack_reply_draft_en", "github_review_draft", "slack_context_summary"):
        data[k] = "" if data.get(k) is None else str(data[k])
    return data


# ---------------------------------------------------------------------------
# Agent B (cloud) hand-back: it pushes a claude/* branch; we only take new
# result/report files from it, never code or state edits.
# ---------------------------------------------------------------------------
# B's reports must end in -B.md, so B can never pre-create (and so block) a file name A will write.
_CLOUD_OK = re.compile(r"^(state/cloud_results/[A-Za-z0-9._-]+\.json|reports/(prs/\d+|threads)/[A-Za-z0-9._-]+-B\.md)$")


def acceptable_cloud_paths(paths: list[str]) -> list[str]:
    return sorted(p for p in paths if _CLOUD_OK.match(p) and ".." not in p)


def parse_raw_diff_z(raw: str) -> list[tuple[str, str, str]]:
    """Parse `git diff --raw -z` into (status, new_mode, path). Renames/copies keep the destination path."""
    out, parts, i = [], raw.split("\0"), 0
    while i < len(parts) and parts[i].startswith(":"):
        meta = parts[i][1:].split()
        status = meta[4] if len(meta) > 4 else "?"
        n_paths = 2 if status[:1] in ("R", "C") else 1
        paths = parts[i + 1: i + 1 + n_paths]
        out.append((status[:1], meta[1] if len(meta) > 1 else "", paths[-1] if paths else ""))
        i += 1 + n_paths
    return out


def acceptable_cloud_entries(entries: list[tuple[str, str, str]]) -> tuple[list[str], list[str]]:
    """Only newly added *regular* files (mode 100644) on the allowlisted paths; never symlinks or submodules."""
    ok = acceptable_cloud_paths([p for st, mode, p in entries if st == "A" and mode == "100644"])
    ignored = sorted({p for _, _, p in entries} - set(ok))
    return ok, ignored


def _iso(s) -> datetime | None:
    try:
        d = datetime.fromisoformat(s)
        return d if d.tzinfo else None
    except (TypeError, ValueError):
        return None


def cloud_result_applies(lp: dict, item: dict, reviewed_at: str) -> bool:
    """Should B's PR result replace the ledger entry? Never roll back to an older review."""
    if not lp or not lp.get("last_reviewed_sha"):
        return True
    mine, theirs = _iso(lp.get("last_reviewed_at")), _iso(reviewed_at)
    if lp.get("last_reviewed_sha") == item["head_sha"]:
        return lp.get("reviewed_by") != "A" and (mine is None or theirs >= mine)
    # Different commits: order by the PR's state (GitHub updatedAt), not by when the review finished,
    # so a slow B review of an older head can't replace A's review of a newer one.
    mine_u, theirs_u = _iso(lp.get("last_reviewed_updated_at")), _iso(item.get("updated_at"))
    if mine_u and theirs_u:
        return theirs_u > mine_u
    return mine is None or theirs > mine


def later_ts(a: str | None, b: str | None) -> str | None:
    """The later of two Slack timestamps (as strings), so draft markers only move forward."""
    if not a:
        return b
    if not b:
        return a
    return a if _float(a) >= _float(b) else b


def parse_cloud_result(data) -> dict:
    """Validate a state/cloud_results/*.json file written by agent B."""
    if not isinstance(data, dict):
        raise ResultParseError("cloud result is not an object")
    item = data.get("item") if isinstance(data.get("item"), dict) else {}
    if _iso(data.get("reviewed_at")) is None:
        raise ResultParseError("cloud result: reviewed_at must be an ISO time with a UTC offset")
    if item.get("kind") == "pr":
        if not isinstance(item.get("number"), int) or not isinstance(item.get("head_sha"), str) or not item["head_sha"]:
            raise ResultParseError("cloud result: pr item needs number and head_sha")
        if not isinstance(item.get("updated_at"), str) or not item["updated_at"]:
            raise ResultParseError("cloud result: pr item needs updated_at")
    elif item.get("kind") == "thread":
        if not isinstance(item.get("key"), str) or not item["key"]:
            raise ResultParseError("cloud result: thread item needs key")
    else:
        raise ResultParseError(f"cloud result: bad item kind {item.get('kind')!r}")
    tlm = item.setdefault("thread_last_msg_ts", {})
    if not isinstance(tlm, dict) or not all(isinstance(v, str) and _float(v) > 0 for v in tlm.values()):
        raise ResultParseError("cloud result: thread_last_msg_ts must map thread keys to Slack ts strings")
    data["item"] = item
    data["result"] = normalize_review(data.get("result"))
    data["slack_drafts"] = _str_list(data.get("slack_drafts"))
    report = data.get("report")
    data["report"] = report if isinstance(report, str) and report.startswith("reports/") and acceptable_cloud_paths([report]) else ""
    return data


def severity_counts(findings: list[dict]) -> dict:
    out = {s: 0 for s in SEVERITIES}
    for f in findings:
        out[f["severity"]] += 1
    return out


def fill_template(template: str, values: dict[str, str]) -> str:
    """Single-pass {{NAME}} substitution: placeholders inside substituted (PR-controlled) text stay literal."""
    return re.sub(r"\{\{([A-Z_]+)\}\}", lambda m: values.get(m.group(1), m.group(0)), template)


def truncate_middle(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + f"\n\n...[{len(text) - limit} chars omitted]...\n\n" + text[-half:]


# ---------------------------------------------------------------------------
# Budget: runs and dollars per day (JST date), charged on every call that reports a cost.
# ---------------------------------------------------------------------------
def _budget(ledger: dict, today: str) -> dict:
    b = ledger.setdefault("budget", {})
    if b.get("date") != today:
        b.clear()
        b.update({"date": today, "claude_runs": 0, "cost_usd": 0.0})
    return b


def budget_remaining_runs(ledger: dict, today: str, cfg_review: dict) -> int:
    """Runs still allowed today. With a per-item cap, only as many runs as fit in the dollars left
    (each run can cost up to max_cost_usd_per_item), so a batch can't overshoot the daily cap."""
    b = _budget(ledger, today)
    left = cfg_review.get("max_cost_usd_per_day", float("inf")) - b["cost_usd"]
    if left <= 0:
        return 0
    n = max(0, cfg_review["max_claude_runs_per_day"] - b["claude_runs"])
    per_item = cfg_review.get("max_cost_usd_per_item")
    if per_item:
        n = min(n, int(left // per_item))
    return n


def charge(ledger: dict, today: str, cost_usd: float | None) -> None:
    b = _budget(ledger, today)
    b["claude_runs"] += 1
    b["cost_usd"] = round(b["cost_usd"] + (cost_usd or 0.0), 4)


# ---------------------------------------------------------------------------
# Costs
# ---------------------------------------------------------------------------
def record_cost(ledger: dict, month: str, item_key: str, cost_usd: float | None) -> tuple[float, float]:
    """Add a Claude call's cost to the running totals. Returns (this item's total, this month's total)."""
    c = ledger.setdefault("costs", {"months": {}, "items": {}})
    add = round(cost_usd or 0.0, 4)
    c["months"][month] = round(c["months"].get(month, 0.0) + add, 4)
    c["items"][item_key] = round(c["items"].get(item_key, 0.0) + add, 4)
    return c["items"][item_key], c["months"][month]


# ---------------------------------------------------------------------------
# Test log → short summary (for Slack)
# ---------------------------------------------------------------------------
_PYTEST_TOTALS = re.compile(r"\b\d+ (?:passed|failed|errors?|skipped)\b.*?(?: in [\d.]+s)?")


def summarize_test_log(text: str, sha: str) -> dict | None:
    """{'pr': None|{'exit', 'totals', 'files'}, 'suite': None|{'exit', 'totals', 'failed'}} or None if the
    log is missing or for another commit. 'suite' is None when the log has no full-suite section (the tests
    job no longer runs it: your-repo runs the full suite once before merge)."""
    lines = (text or "").splitlines()
    if not lines or lines[0].strip() != f"head={sha}":
        return None
    out: dict = {"pr": None, "suite": None}
    section = None
    for line in lines[1:]:
        s = line.strip()
        if s.startswith("## pytest: test files this PR touches:"):
            section = "pr"
            out["pr"] = {"exit": None, "totals": "", "files": s.split(":", 2)[-1].split()}
        elif s.startswith("## pytest: full suite"):
            section = "suite"
            out["suite"] = {"exit": None, "totals": "", "failed": []}
        elif re.fullmatch(r"pr_tests_exit=-?[0-9]{1,4}", s) and out["pr"] is not None:
            out["pr"]["exit"] = int(s.split("=", 1)[1])
        elif re.fullmatch(r"exit=-?[0-9]{1,4}", s) and out["suite"] is not None:
            out["suite"]["exit"] = int(s[5:])
        elif section and _PYTEST_TOTALS.search(s) and ("passed" in s or "failed" in s):
            target = out["pr"] if section == "pr" else out["suite"]
            target["totals"] = s.strip("= ").strip()
        elif section == "suite":
            m = re.match(r"^(?:FAILED|ERROR) (\S+)|^(\S+::\S+) (?:FAILED|ERROR)\b", s)
            name = m and (m.group(1) or m.group(2))
            if name and name not in out["suite"]["failed"]:
                out["suite"]["failed"].append(name)
    return out


# ---------------------------------------------------------------------------
# Slack Block Kit rendering of a review (webhook channel)
# ---------------------------------------------------------------------------
VERDICT_LOOK = {
    "merge_ok": ("🟢", "Ready to merge"), "merge_after_fixes": ("🟡", "Merge after fixes"),
    "hold": ("⏸️", "Hold"), "block": ("🔴", "Do not merge"),
    "needs_human": ("🙋", "Needs you"), "not_a_pr": ("💬", "Thread"),
}
SEV_LOOK = {"blocker": "🔴", "major": "🟠", "minor": "🟡", "nit": "⚪"}
CHECK_LOOK = {"pass": "✅", "fail": "❌", "n/a": "➖"}
_SECTION_MAX = 2900  # Slack: 3000 chars per section text


def _esc(text) -> str:
    return (str(text or "")).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _quote(text: str) -> str:
    """Escaped text that stays inside a Slack '> ' quote across line breaks."""
    return "\n> ".join(_esc(line) for line in str(text).splitlines() if line.strip())


def _cut(text: str, n: int) -> str:
    return text if len(text) <= n else text[: n - 1].rstrip() + "…"


def _sections(title: str, lines: list[str]) -> list[dict]:
    """A titled list, split over as many sections as Slack's 3000-char limit needs."""
    blocks, buf = [], f"*{title}*"
    for line in lines:
        line = _cut(line, _SECTION_MAX - len(title) - 10)
        if len(buf) + 1 + len(line) > _SECTION_MAX:
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": buf}})
            buf = ""
        buf = f"{buf}\n{line}" if buf else line
    if buf:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": buf}})
    return blocks


def _tests_lines(tests: dict | None) -> list[str]:
    if tests is None:
        return ["➖ No test log for this commit"]
    out = []
    pr = tests["pr"]
    if pr is None:
        out.append("➖ This PR touches no test files")
    else:
        mark = "✅" if pr["exit"] == 0 else "⏱️" if pr["exit"] == 124 else "❌"
        names = ", ".join(f"`{_esc(f)}`" for f in pr["files"][:6])
        out.append(f"{mark} *This PR's tests:* {_esc(pr['totals']) or 'no summary'} — {names}")
    s = tests["suite"]
    if s is None:
        out.append("➖ *Full suite:* not run here (it runs once before merge, via the `run-tests` label)")
        return out
    if s["exit"] == 124:
        head = "⏱️ *Full suite:* timed out" + (f" ({_esc(s['totals'])})" if s["totals"] else "")
    elif s["exit"] == 0:
        head = f"✅ *Full suite:* {_esc(s['totals']) or 'passed'}"
    else:
        head = "❌ *Full suite:* " + (_esc(s["totals"]) or f"exit {s['exit']}")
    if s["failed"]:
        shown = ", ".join(f"`{_esc(n.split('::')[-1])}`" for n in s["failed"][:8])
        more = f" +{len(s['failed']) - 8} more" if len(s["failed"]) > 8 else ""
        head += f"\n      {len(s['failed'])} failing: {shown}{more}"
    out.append(head)
    return out


def review_blocks(item: dict, res: dict, cost: float | None, totals: tuple[float, float], month_label: str,
                  tests: dict | None, report_url: str, run_url: str) -> tuple[list[dict], str]:
    """The full review as Slack blocks (header, PR link, cost, findings with evidence and fix, tests,
    checks, local checks, questions, GitHub review draft). Returns (blocks, fallback text)."""
    emoji, label = VERDICT_LOOK.get(res["verdict"], ("🔍", res["verdict"]))
    if item["kind"] == "pr":
        pr = item["pr"]
        title_line = f"PR #{item['number']} · {label}"
        author = _esc(pr["author"].get("login") or "unknown")
        intro = (f"*<{pr['url']}|#{item['number']} {slack_escape(pr['title'])}>*\n"
                 f"👤 *{author}*  ·  `{pr['headRefOid'][:8]}`  ·  {_esc(item['reason'])}")
        fallback = f"{emoji} PR #{item['number']} by {author} · {label}: {pr['title']}"
    else:
        url = item["thread_refs"][0].get("url")
        title_line, intro = f"Thread · {label}", f"*<{url}|Slack thread>* · {_esc(item['reason'])}"
        fallback = f"{emoji} Thread {label}"
    item_total, month_total = totals
    report_url = report_url or ""
    if report_url.lower().startswith(("https://", "http://")):
        report = f"<{report_url}|Full report>"
    else:                                                  # local run: a path on the review PC, not a URL
        report = f"Full report: `{_esc(report_url.replace('`', 'ʼ'))}`" if report_url else ""
    links = " · ".join(x for x in (report,
                                   f"<{run_url}|Actions run>" if run_url else "") if x)
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": _cut(f"{emoji} {title_line}", 150), "emoji": True}},
        {"type": "section", "text": {"type": "mrkdwn", "text": intro}},
        {"type": "context", "elements": [{"type": "mrkdwn", "text":
            f"💰 *${cost or 0:.2f}* this review · ${item_total:.2f} this PR · ${month_total:.2f} in {month_label}"
            + (f"  |  {links}" if links else "")}]},
        {"type": "divider"},
    ]
    if res.get("slack_context_summary"):
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Context*\n" + _cut(_esc(res["slack_context_summary"]), _SECTION_MAX)}})

    sc = severity_counts(res["findings"])
    counts = "  ".join(f"{SEV_LOOK[k]} {sc[k]} {k}" for k in ("blocker", "major", "minor", "nit"))
    if res["findings"]:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*Findings*   {counts}"}})
        order = {"blocker": 0, "major": 1, "minor": 2, "nit": 3}
        findings = sorted(res["findings"], key=lambda f: order[f["severity"]])
        for f in findings[:12]:
            loc = f"`{_esc(f['file'])}:{f.get('line') or ''}`".replace(":`", "`") if f["file"] else ""
            txt = (f"{SEV_LOOK[f['severity']]} *{_esc(f['title'])}*" + ("" if f["verified"] else "  _(unverified)_")
                   + (f"\n{loc}" if loc else "")
                   + (f"\n> *Evidence:* {_quote(_cut(f['evidence'], 900))}" if f["evidence"] else "")
                   + (f"\n> *Fix:* {_quote(_cut(f['suggested_fix'], 600))}" if f["suggested_fix"] else ""))
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": _cut(txt, _SECTION_MAX)}})
        if len(findings) > 12:
            blocks.append({"type": "context", "elements": [{"type": "mrkdwn", "text": f"…and {len(findings) - 12} more in the full report"}]})
    else:
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": "*Findings*\n✅ No problems found"}})

    blocks.append({"type": "divider"})
    blocks += _sections("Tests", _tests_lines(tests))
    if res["verification"]:
        tally = {}
        for v in res["verification"]:
            tally[v.get("result") or "n/a"] = tally.get(v.get("result") or "n/a", 0) + 1
        head = "Checks   " + "  ".join(f"{CHECK_LOOK.get(k, '•')} {n} {k}" for k, n in sorted(tally.items()))
        lines = []
        for v in res["verification"]:
            mark = CHECK_LOOK.get(v.get("result"), "•")
            line = f"{mark} {_esc(v.get('check'))}"
            if v.get("result") == "fail" and v.get("evidence"):
                line += f"\n      _{_esc(_cut(str(v['evidence']), 400))}_"
            lines.append(line)
        blocks += _sections(head, lines)
    if res["needs_local_verification"]:
        blocks += _sections("Check locally", [f"• {_esc(x)}" for x in res["needs_local_verification"]])
    if res["questions_for_me"]:
        blocks += _sections("Waiting on you", [f"• {_esc(q)}" for q in res["questions_for_me"]])
    if res.get("github_review_draft"):
        draft = _cut(_esc(res["github_review_draft"].replace("```", "ʼʼʼ")), _SECTION_MAX - 60)
        blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": f"*GitHub review draft* (copy into the PR)\n```{draft}```"}})
    return blocks[:50], fallback
