"""End-to-end runner tests with fake Slack / GitHub / git / Claude (no network)."""
import json
import re
import os
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from agent import runner
from agent.slack import SlackError

ME = "U0EXAMPLE01"
REAL_SLACK_CLIENT = runner.slack_client
CH = "C0EXAMPLE01"


class FakeSlack:
    def __init__(self, threads):
        self.threads = threads  # ts -> [messages]
        self.dms = []
        self.me = ME
        self.fail_dm = False
        self.dead = set()
        self.blocks = []

    def recent_threads(self, channel, oldest):
        return [{"ts": ts, "latest_reply": msgs[-1]["ts"]} for ts, msgs in self.threads.items()]

    def search_mentions(self, after):
        return []

    def thread(self, channel, ts):
        if ts in self.dead:
            raise SlackError("conversations.replies: thread_not_found")
        return self.threads[ts]

    def permalink(self, channel, ts):
        return f"https://slack/{channel}/{ts}"

    def dm_me(self, text, blocks=None):
        if self.fail_dm:
            raise SlackError("chat.postMessage: ratelimited")
        self.dms.append(text)
        self.blocks.append(blocks)


def pr(n, sha="aaa", updated="t1"):
    return {"number": n, "title": f"PR {n} | fix <x>", "author": {"login": "alice"}, "url": f"https://gh/pr/{n}",
            "headRefOid": sha * 4, "baseRefName": "main", "updatedAt": updated, "state": "OPEN"}


REVIEW = {
    "verdict": "hold", "slack_context_summary": "author says hold until green",
    "findings": [{"severity": "major", "title": "migration 41 collides", "file": "app/db.py", "line": 3,
                  "evidence": "both add 041", "suggested_fix": "renumber", "verified": True}],
    "questions_for_me": ["OK to renumber?"],
    "slack_reply_draft_en": "Looks fine, holding as you asked. Migration 41 collides with #501 though.",
}
REVIEW_OUT = "done\n```json\n" + json.dumps(REVIEW) + "\n```"
OK = {"status": "ok", "result": REVIEW_OUT, "cost": 1.25}


class RunnerE2E(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        (self.tmp / "prompts").mkdir()
        root = Path(runner.__file__).resolve().parent.parent
        for f in ("config.json", "REVIEW_PLAYBOOK.md", "prompts/review.md"):
            (self.tmp / f).write_text((root / f).read_text(encoding="utf-8"), encoding="utf-8")
        cfg = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        cfg["review"]["settle_minutes"] = 0   # most tests push and expect a review at once
        cfg["review"]["auto_skip_authors"] = []   # tests that need it turn it on
        (self.tmp / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        for name, rel in (("ROOT", ""), ("LEDGER", "state/ledger.json"), ("QUEUE", "state/queue.json"),
                          ("STATE_TESTS", "state/tests"), ("CLOUD_RESULTS", "state/cloud_results"),
                          ("WORK", "work"), ("TEST_DIR", "work/tests"), ("ITEMS", "work/items"),
                          ("REPORTS", "reports"), ("TARGET", "target")):
            mock.patch.object(runner, name, self.tmp / rel if rel else self.tmp).start()
        env = {"GITHUB_EVENT_NAME": "schedule", "AGENT_ANTHROPIC_API_KEY": "c", "TARGET_REPO_TOKEN": "t",
               "SLACK_BOT_TOKEN": "xoxb", "GITHUB_OUTPUT": str(self.tmp / "out.txt")}
        mock.patch.dict(os.environ, env, clear=False).start()
        os.environ.pop("GITHUB_ACTIONS", None)
        (self.tmp / "state").mkdir()
        (self.tmp / "state/ledger.json").write_text(json.dumps(
            {"version": 1, "threads": {}, "prs": {}, "budget": {}, "key_status": {}, "baseline_query": "is:open draft:false"}))
        now = time.time()
        self.t1 = f"{now - 7200:.6f}"
        self.slack = FakeSlack({self.t1: [
            {"user": "UALICE", "text": f"<@{ME}> please review #496, merge it before #501", "ts": self.t1}]})
        mock.patch.object(runner, "slack_client", return_value=self.slack).start()
        self.prs = {496: pr(496), 501: pr(501, "ddd"), 777: pr(777, "bbb")}
        mock.patch.object(runner.github, "search_prs",
                          side_effect=lambda repo, q, env: [self.prs[777]] if "draft:false" in q else []).start()
        mock.patch.object(runner.github, "pr_files",
                          return_value=["app/db.py", "tests/test_db.py", "tests/../etc/test_x.py", "docs/test_a.md"]).start()
        mock.patch.object(runner.github, "view_pr", side_effect=lambda repo, n, env, strict=False: self.prs.get(n)).start()
        # git side of prepare
        mock.patch.object(runner, "fetch_pr").start()
        mock.patch.object(runner, "snapshot", side_effect=lambda sha, dest: dest.mkdir(parents=True, exist_ok=True)).start()
        mock.patch.object(runner, "git", side_effect=lambda *a, **k: "diff --git a/app/db.py b/app/db.py\n+041" if "--stat" not in a else " app/db.py | 1 +").start()
        mock.patch.object(runner.core, "should_remind", return_value=False).start()

    def tearDown(self):
        mock.patch.stopall()

    # helpers
    def ledger(self):
        return json.loads((self.tmp / "state/ledger.json").read_text(encoding="utf-8"))

    def queue(self):
        return json.loads((self.tmp / "state/queue.json").read_text(encoding="utf-8"))

    def month(self):
        files = list((self.tmp / "reports").glob("*.md"))
        return files[0].read_text(encoding="utf-8") if files else ""

    def review(self, results):
        """prepare → infer (fake claude) → finish. `results` is a list or a function(item_dir) → result."""
        prompts = []

        def fake(cfg, prompt, env, item_dir, cwd):
            prompts.append((item_dir.name, prompt, env, cwd))
            return results(item_dir) if callable(results) else results.pop(0)

        runner.prepare()
        with mock.patch.object(runner, "call_claude", side_effect=fake):
            runner.infer()
        runner.finish()
        return prompts

    # tests
    def test_full_cycle_and_idle(self):
        self.assertEqual(runner.triage(), 0)
        q = self.queue()
        self.assertEqual([w["number"] for w in q], [496, 501, 777])  # thread PRs first, then my own PR
        self.assertEqual([r["draft"] for r in q[0]["thread_refs"]], [True])
        self.assertEqual([r["draft"] for r in q[1]["thread_refs"]], [False])  # one draft per thread
        out = (self.tmp / "out.txt").read_text()
        self.assertIn("has_work=true", out)
        self.assertIn('"pr": 496', out)
        self.assertIn('"sha": "' + "aaa" * 4, out)
        self.assertIn('"tests": "tests/test_db.py"', out)       # only the PR's real test files, nothing odd

        art = self.tmp / "work/tests/test-496"
        art.mkdir(parents=True)
        (art / "test-496.txt").write_text("head=" + "aaa" * 4 + "\n1 failed, 20 passed\nexit=1")
        (self.tmp / "state/tests").mkdir(parents=True)
        (self.tmp / "state/tests/777.txt").write_text("head=stale\n20 passed")
        prompts = self.review(lambda d: OK)
        self.assertEqual([p[0] for p in prompts], ["pr-496", "pr-501", "pr-777"])
        p496, p501, p777 = (p[1] for p in prompts)
        self.assertIn("merge it before #501", p496)          # Slack context reached Claude
        self.assertIn("1 failed, 20 passed", p496)            # isolated test output reached Claude
        self.assertIn("write `slack_reply_draft_en`", p496)
        self.assertIn("do not draft one", p501)
        self.assertIn("different commit", p777)               # stale log not trusted
        self.assertIn("diff.patch", p496)
        self.assertTrue((self.tmp / "work/items/pr-496/diff.patch").exists())
        self.assertTrue((self.tmp / "state/tests/496.txt").exists())  # shared with agent B
        review_dms = [d for d in self.slack.dms if d.startswith("🔍")]
        self.assertEqual(len(review_dms), 3)
        self.assertIn("PR 496 ¦ fix &lt;x&gt;", review_dms[0])  # title escaped inside <url|title>
        self.assertIn("You haven't replied", review_dms[0])
        led = self.ledger()
        self.assertEqual(led["prs"]["496"]["last_reviewed_sha"], "aaa" * 4)
        self.assertEqual(led["budget"]["claude_runs"], 3)
        self.assertEqual(led["budget"]["cost_usd"], 3.75)
        thread = next(iter(led["threads"].values()))
        self.assertEqual(thread["drafted_for_msg_ts"], self.t1)
        self.assertIn("pr-496 → hold", self.month())
        self.assertIn("(prs/496/", self.month())               # link relative to reports/

        # Nothing changed → nothing queued, no new report lines, no work.
        before = self.month()
        runner.triage()
        self.assertEqual(self.queue(), [])
        self.assertEqual(self.month(), before)
        self.assertIn("has_work=false", (self.tmp / "out.txt").read_text().splitlines()[-2])

        # New commit → re-review; new message in the thread → a light thread item, not a code re-review.
        self.prs[777] = pr(777, "ccc", "t2")
        self.slack.threads[self.t1].append({"user": "UALICE", "text": "any news?", "ts": f"{time.time():.6f}"})
        runner.triage()
        self.assertEqual([(core_id(w), w["reason"]) for w in self.queue()],
                         [("thread", "reply draft needed"), ("pr-777", "new commits")])
        self.assertEqual(self.queue()[0]["pr_context"][0]["verdict"], "hold")

    def test_infer_env_and_command(self):
        runner.triage()
        runner.prepare()
        calls = []
        with mock.patch.object(runner.subprocess, "run",
                               side_effect=lambda cmd, **kw: calls.append((cmd, kw)) or
                               subprocess.CompletedProcess(cmd, 0, json.dumps({"result": REVIEW_OUT, "total_cost_usd": 0.5}), "")):
            os.environ["SLACK_USER_TOKEN"] = "xoxp"
            runner.infer()
        cmd, kw = calls[0]
        self.assertEqual(set(kw["env"]) - {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "SHELL"},
                         {"ANTHROPIC_API_KEY", "DISABLE_AUTOUPDATER"})
        cwd, home = Path(kw["cwd"]), Path(kw["env"]["HOME"])
        self.assertNotIn(self.tmp, [cwd, *cwd.parents])                     # outside the checkout
        self.assertEqual(list(cwd.iterdir()), [])                           # empty cwd: no project config
        self.assertEqual(list(home.iterdir()), [])                          # empty HOME: no user config
        self.assertNotIn("--bare", cmd)                                     # --bare drops Grep/Glob
        self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "user")
        self.assertEqual(cmd[cmd.index("--tools") + 1: cmd.index("--allowedTools")], ["Read", "Grep", "Glob"])
        allowed = cmd[cmd.index("--allowedTools") + 1: cmd.index("--disallowedTools")]
        item = (self.tmp / "work/items/pr-496").resolve().as_posix()
        self.assertEqual(allowed, [f"{t}(/{item}/**)" for t in ("Read", "Grep", "Glob")])  # all scoped
        self.assertIn("Bash", cmd[cmd.index("--disallowedTools") + 1:])
        self.assertEqual(cmd[cmd.index("--max-budget-usd") + 1], "8")
        self.assertEqual(json.loads((self.tmp / "work/items/pr-496/claude.json").read_text())["status"], "ok")

    def test_agent_key_failure_pauses_notifies_once_and_recovers_only_on_success(self):
        runner.triage()
        fail = {"status": "key_failed", "error": "Invalid API key", "cost": 0}
        prompts = self.review(lambda d: fail)
        self.assertEqual(len(prompts), 1)                     # stops after the first key failure
        key_dms = [d for d in self.slack.dms if "primary* Anthropic API key failed" in d]
        self.assertEqual(len(key_dms), 1)
        self.assertIn("review-agent-cloud", key_dms[0])
        self.assertIn("Nothing switches", key_dms[0])
        self.assertEqual(self.ledger()["key_status"]["primary"]["status"], "key_failed")
        self.assertEqual(self.ledger()["budget"]["claude_runs"], 0)   # failed probes are free
        # While down: one probe per run, tests still run for the top PRs (B uses the logs), no repeat DM.
        runner.triage()
        matrix = json.loads((self.tmp / "out.txt").read_text().splitlines()[-1].split("=", 1)[1])
        self.assertEqual([m["pr"] for m in matrix], [496, 501, 777])
        prompts = self.review(lambda d: fail)
        self.assertEqual(len(prompts), 1)
        self.assertEqual(len([d for d in self.slack.dms if "key failed" in d]), 1)
        # Recovery is declared only after a real successful call.
        self.review(lambda d: OK)
        self.assertTrue(any("works again" in d for d in self.slack.dms))
        self.assertEqual(self.ledger()["key_status"]["primary"]["status"], "ok")

    def test_missing_agent_key_counts_as_failure(self):
        runner.triage()
        runner.prepare()
        os.environ.pop("AGENT_ANTHROPIC_API_KEY")
        runner.infer()
        runner.finish()
        self.assertEqual(self.ledger()["key_status"]["primary"]["status"], "key_failed")

    def test_failures_are_charged_and_given_up(self):
        runner.triage()
        bad = {"status": "other", "error": "error_max_turns", "subtype": "error_max_turns", "cost": 2.0}
        for _ in range(3):
            self.review(lambda d: bad if d.name == "pr-777" else OK)
            runner.triage()
        led = self.ledger()
        self.assertTrue(led["failures"]["pr-777@" + "bbb" * 4]["given_up"])
        self.assertEqual(len([d for d in self.slack.dms if d.startswith("🛑")]), 1)
        self.assertNotIn(777, [w.get("number") for w in self.queue()])  # given up at this SHA
        self.assertGreaterEqual(led["budget"]["cost_usd"], 6.0)         # failed runs still cost money

    def test_budget_exhausted_stops_work_and_logs_once(self):
        runner.triage()
        led = self.ledger()
        led["budget"] = {"date": runner.today(runner.ZoneInfo("Asia/Tokyo")), "claude_runs": runner.load_cfg()["review"]["max_claude_runs_per_day"], "cost_usd": 10}
        runner.save_ledger(led)
        runner.triage()
        runner.triage()
        self.assertIn("has_work=false", (self.tmp / "out.txt").read_text())
        self.assertEqual(self.month().count("Daily budget used up"), 1)

    def test_dead_thread_and_slack_errors_dont_crash_triage(self):
        runner.triage()
        self.slack.dead.add(self.t1)
        self.slack.threads[self.t1].append({"user": "UALICE", "text": "x", "ts": f"{time.time():.6f}"})
        with mock.patch.object(self.slack, "recent_threads", side_effect=SlackError("conversations.history: ratelimited")):
            self.assertEqual(runner.triage(), 0)
        t = next(iter(self.ledger()["threads"].values()))
        self.assertTrue(t["dead"])
        self.assertIn("stopped tracking", self.month())
        runner.triage()
        self.assertEqual(self.month().count("stopped tracking"), 1)

    def test_github_error_doesnt_crash_triage(self):
        with mock.patch.object(runner.github, "search_prs", side_effect=RuntimeError("gh: bad credentials")):
            self.assertEqual(runner.triage(), 0)
        self.assertIn("GitHub search 'watch' failed", self.month())
        self.assertEqual([w["number"] for w in self.queue()], [496, 501])  # thread PRs still found

    def test_dm_failure_keeps_ledger(self):
        runner.triage()
        self.slack.fail_dm = True
        self.review(lambda d: OK)
        self.assertEqual(self.ledger()["prs"]["496"]["last_reviewed_sha"], "aaa" * 4)
        self.assertIn("DM failed", self.month())
        self.slack.fail_dm = False
        runner.triage()
        self.assertEqual(self.queue(), [])                    # no re-review because a DM failed

    def test_cloud_result_ingested_and_not_requeued(self):
        runner.triage()
        item = self.queue()[0]
        key = item["thread_refs"][0]["key"]
        res_dir = self.tmp / "state/cloud_results"
        res_dir.mkdir(parents=True)
        (res_dir / "pr-496-aaaaaaaa-202612031504.json").write_text(json.dumps({
            "agent": "B", "reviewed_at": "2026-12-03T15:04+09:00",
            "item": {"kind": "pr", "number": 496, "head_sha": item["pr"]["headRefOid"],
                     "updated_at": item["pr"]["updatedAt"], "title": "PR 496", "url": "https://gh/pr/496",
                     "author": "alice", "thread_last_msg_ts": {key: item["thread_refs"][0]["last_msg_ts"]}},
            "result": REVIEW, "slack_drafts": ["https://slack/thread"],
            "report": "reports/prs/496/20261203-1504-aaaaaaaa-B.md"}))
        (res_dir / "garbage.json").write_text('{"item": {"kind": "pr"}}')
        runner.triage()
        led = self.ledger()
        self.assertEqual(led["prs"]["496"]["reviewed_by"], "B")
        self.assertEqual(led["threads"][key]["drafted_for_msg_ts"], item["thread_refs"][0]["last_msg_ts"])
        self.assertEqual([w["number"] for w in self.queue()], [501, 777])  # 496 not queued again
        self.assertTrue((res_dir / "ingested/pr-496-aaaaaaaa-202612031504.json").exists())
        self.assertTrue((res_dir / "ingested/rejected-garbage.json").exists())
        self.assertTrue(any(d.startswith("☁️ Agent B") and "https://slack/thread" in d for d in self.slack.dms))
        self.assertIn("B reviewed PR #496 → hold", self.month())
        self.assertIn("Rejected B result garbage.json", self.month())


    # --- round-2 regressions -------------------------------------------------
    def test_key_dm_retried_when_slack_fails(self):
        runner.triage()
        self.slack.fail_dm = True
        self.review(lambda d: {"status": "key_failed", "error": "Invalid API key", "cost": 0})
        self.assertIs(self.ledger()["key_status"]["primary"]["notified"], False)
        self.slack.fail_dm = False
        runner.triage()
        runner.triage()
        self.assertEqual(len([d for d in self.slack.dms if "key failed" in d]), 1)   # sent once, on retry
        self.assertIs(self.ledger()["key_status"]["primary"]["notified"], True)

    def test_errors_logged_once_until_they_change(self):
        with mock.patch.object(runner.github, "search_prs", side_effect=RuntimeError("gh: bad credentials")):
            runner.triage()
            runner.triage()
        self.assertEqual(self.month().count("GitHub search 'watch' failed"), 1)
        runner.triage()
        self.assertIn("Recovered: GitHub search 'watch' failed", self.month())

    def test_one_broken_thread_doesnt_stop_others(self):
        t2 = f"{time.time() - 3600:.6f}"
        self.slack.threads[t2] = [{"user": "UALICE", "text": f"<@{ME}> look at #777", "ts": t2}]
        real = self.slack.thread
        self.slack.thread = lambda ch, ts: (_ for _ in ()).throw(KeyError("ts")) if ts == self.t1 else real(ch, ts)
        self.assertEqual(runner.triage(), 0)
        self.assertEqual([t["ts"] for t in self.ledger()["threads"].values()], [t2])

    def test_given_up_pr_doesnt_hold_the_thread_draft(self):
        runner.triage()
        led = self.ledger()
        led["failures"] = {"pr-496@" + "aaa" * 4: {"count": 3, "given_up": True}}
        led["queue"] = []
        runner.save_ledger(led)
        runner.triage()
        q = self.queue()
        self.assertEqual([w["number"] for w in q], [501, 777])
        self.assertEqual([r["draft"] for r in q[0]["thread_refs"]], [True])    # 501 drafts the reply now
        self.assertIn("pr-496@" + "aaa" * 4, self.ledger()["failures"])        # kept: still a candidate

    def test_github_outage_doesnt_reset_give_up(self):
        runner.triage()
        bad = {"status": "other", "error": "error_max_turns", "cost": 2.0}
        for _ in range(3):
            self.review(lambda d: bad if d.name == "pr-777" else OK)
            runner.triage()
        with mock.patch.object(runner.github, "search_prs", side_effect=RuntimeError("gh: 502")):
            runner.triage()                                              # 777 invisible for an hour
        runner.triage()
        self.assertNotIn(777, [w.get("number") for w in self.queue()])  # still given up, not re-billed
        self.assertEqual(len([d for d in self.slack.dms if d.startswith("🛑")]), 1)

    def test_report_name_taken_gets_a_suffix(self):
        (self.tmp / "reports/prs/496").mkdir(parents=True)
        (self.tmp / "reports/prs/496/x-A.md").write_text("squatted")
        self.assertEqual(runner.write_report("reports/prs/496/x-A.md", "mine", unique=True), "reports/prs/496/x-A-2.md")
        self.assertEqual((self.tmp / "reports/prs/496/x-A.md").read_text(), "squatted")

    def _cloud_file(self, name, sha, reviewed_at, updated="t1"):
        d = self.tmp / "state/cloud_results"
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_text(json.dumps({
            "agent": "B", "reviewed_at": reviewed_at,
            "item": {"kind": "pr", "number": 496, "head_sha": sha, "updated_at": updated},
            "result": {**REVIEW, "verdict": "block"}, "slack_drafts": [], "report": "../../etc/passwd"}))
        return d / name

    def test_older_cloud_result_never_rolls_back_the_ledger(self):
        runner.triage()
        self.review(lambda d: OK)                                   # A reviews 496 @aaa now
        self._cloud_file("old.json", "zzz" * 4, "2026-01-01T00:00+09:00")
        runner.triage()
        led = self.ledger()
        self.assertEqual(led["prs"]["496"]["last_reviewed_sha"], "aaa" * 4)
        self.assertEqual(led["prs"]["496"]["reviewed_by"], "A")
        self.assertIn("not newer than the ledger", self.month())

    def test_cloud_result_report_path_is_sanitised_and_symlinks_rejected(self):
        runner.triage()
        f = self._cloud_file("ok.json", "aaa" * 4, "2099-01-01T00:00+09:00")
        target = self.tmp / "secret.json"
        target.write_text("{}")
        os.symlink(target, self.tmp / "state/cloud_results/link.json")
        runner.triage()
        self.assertEqual(self.ledger()["prs"]["496"]["report"], "")       # "../../etc/passwd" dropped
        self.assertFalse((self.tmp / "state/cloud_results/link.json").exists())
        self.assertTrue(target.exists())                                  # the link's target untouched
        self.assertIn("Rejected B result link.json", self.month())
        self.assertFalse(f.exists())

    def test_write_report_refuses_links(self):
        outside = Path(tempfile.mkdtemp())
        (self.tmp / "reports/prs").mkdir(parents=True)
        os.symlink(outside, self.tmp / "reports/prs/496")
        with self.assertRaises(ValueError):
            runner.write_report("reports/prs/496/x.md", "hi")
        os.symlink(outside / "f.md", self.tmp / "reports/y.md")
        with self.assertRaises(FileExistsError):
            runner.write_report("reports/y.md", "hi")
        self.assertEqual(list(outside.iterdir()), [])
        with self.assertRaises(ValueError):
            runner.write_report("reports/../x.md", "hi")

    def test_test_logs_published_for_all_prs(self):
        for n in (496, 777):
            d = self.tmp / f"work/tests/test-{n}"
            d.mkdir(parents=True)
            (d / f"test-{n}.txt").write_text(f"head=x{n}")
        bad = self.tmp / "work/tests/test-1"
        bad.mkdir()
        (bad / "test-2.txt").write_text("head=spoof")                   # name doesn't match its artifact
        self.assertEqual(runner.publish_test_logs(), [496, 777])
        self.assertFalse((self.tmp / "state/tests/2.txt").exists())


    def test_manual_pr_reviews_only_that_pr(self):
        runner.triage()
        self.review(lambda d: OK)
        # Unchanged since its review, yet asked for by hand → queued alone, at the top.
        with mock.patch.dict(os.environ, {"MANUAL_PR": "#496"}):
            runner.triage()
        self.assertEqual([(w["number"], w["reason"]) for w in self.queue()], [(496, "manual request")])
        self.assertIn("Manual review requested for #496", self.month())
        # A given-up PR can still be asked for by hand; other changed PRs wait for a normal run.
        led = self.ledger()
        led["failures"] = {"pr-777@" + "bbb" * 4: {"count": 3, "given_up": True, "last_at": time.time()}}
        (self.tmp / "state/ledger.json").write_text(json.dumps(led), encoding="utf-8")
        self.prs[501] = pr(501, "eee", "t9")
        with mock.patch.dict(os.environ, {"MANUAL_PR": "777"}):
            runner.triage()
        self.assertEqual([(w["number"], w["reason"]) for w in self.queue()], [(777, "manual request")])
        prompts = self.review(lambda d: OK)
        self.assertEqual([p[0] for p in prompts], ["pr-777"])
        # Not a PR (or junk input) → nothing queued, and it says so.
        for bad in ("999", "abc", "1; rm -rf /"):
            with mock.patch.dict(os.environ, {"MANUAL_PR": bad}):
                self.assertEqual(runner.manual_pr() is None, bad != "999")
        with mock.patch.dict(os.environ, {"MANUAL_PR": "999"}):
            runner.triage()
        self.assertEqual(self.queue(), [])                    # other changed PRs (#501) not reviewed either
        self.assertIn("Manual review of #999 skipped", self.month())
        # The token can't read the repo (e.g. awaiting org approval) → the real error, and still nothing else runs.
        def no_access(repo, n, env, strict=False):
            raise runner.github.GitHubError("gh pr view 528: Could not resolve to a Repository")
        with mock.patch.object(runner.github, "view_pr", side_effect=no_access),              mock.patch.dict(os.environ, {"MANUAL_PR": "528"}):
            runner.triage()
        self.assertEqual(self.queue(), [])
        self.assertIn("has_work=false", (self.tmp / "out.txt").read_text().splitlines()[-2])
        self.assertIn("Manual review of #528 failed: GitHub said: gh pr view 528: Could not resolve", self.month())

    def set_review_cfg(self, **kw):
        cfg = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        cfg["review"].update(kw)
        (self.tmp / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        return cfg

    def test_manual_prs_parses_a_list_and_rejects_junk(self):
        for raw, want in (("643", [643]), ("#643", [643]), ("643,660 #655", [643, 660, 655]),
                          (" 660 , 643,660 ", [660, 643]), ("", []), ("643,abc", []), ("643;rm", []),
                          ("0", []), ("643,0", []), ("12345678", [])):
            with mock.patch.dict(os.environ, {"MANUAL_PR": raw}):
                self.assertEqual(runner.manual_prs(), want, raw)
                self.assertEqual(runner.manual_pr(), want[0] if want else None, raw)

    def test_manual_batch_reviews_every_listed_pr_in_one_run(self):
        # Six PRs by an author whose auto-review is paused: more than max_items_per_run (4).
        self.set_review_cfg(auto_skip_authors=["me"], max_cost_usd_per_day=200)
        nums = [601, 602, 603, 604, 605, 606]
        for i, n in enumerate(nums):
            self.prs[n] = dict(pr(n, f"f{i}f", "t9"), author={"login": "me"})
        with mock.patch.dict(os.environ, {"MANUAL_PR": ",".join(map(str, nums))}):
            runner.triage()
        self.assertEqual([w["number"] for w in self.queue()], nums)           # only the listed PRs
        out = (self.tmp / "out.txt").read_text()
        self.assertIn("has_work=true", out)
        matrix = json.loads(out.split("tests_matrix=")[-1].splitlines()[0])
        self.assertEqual([m["pr"] for m in matrix], nums)                     # tests for all six, not just 4
        prompts = self.review(lambda d: OK)
        self.assertEqual(sorted(p[0] for p in prompts), [f"pr-{n}" for n in nums])  # one run reviews all six
        led = self.ledger()
        for n in nums:
            self.assertEqual(led["prs"][str(n)]["last_reviewed_sha"], self.prs[n]["headRefOid"])

    def test_no_tests_job_for_a_pr_without_test_files(self):
        self.set_review_cfg(max_cost_usd_per_day=200)
        self.prs[621] = pr(621, "a1a", "t9")
        self.prs[622] = pr(622, "b2b", "t9")
        files = {621: ["app/db.py", "tests/test_db.py"], 622: ["app/db.py", "docs/test_a.md"]}
        with mock.patch.object(runner.github, "pr_files", side_effect=lambda repo, n, env: files[n]), \
             mock.patch.dict(os.environ, {"MANUAL_PR": "621,622"}):
            runner.triage()
        out = (self.tmp / "out.txt").read_text()
        self.assertIn("has_work=true", out)                                   # both are still reviewed
        matrix = json.loads(out.split("tests_matrix=")[-1].splitlines()[0])
        self.assertEqual(matrix, [{"pr": 621, "sha": self.prs[621]["headRefOid"], "tests": "tests/test_db.py"}])
        self.assertEqual([w["number"] for w in self.queue()], [621, 622])
        # The prompt says why there is no log, without claiming the tests failed.
        self.assertIn("touches no test files", runner.test_log_for(622, self.prs[622]["headRefOid"]))

    def test_manual_batch_is_capped_and_says_what_waits(self):
        self.set_review_cfg(max_manual_items_per_run=5, max_cost_usd_per_day=200)
        nums = list(range(611, 618))
        for i, n in enumerate(nums):
            self.prs[n] = pr(n, f"c{i}c", "t9")
        with mock.patch.dict(os.environ, {"MANUAL_PR": " ".join(map(str, nums))}):
            runner.triage()
        prompts = self.review(lambda d: OK)
        self.assertEqual(sorted(p[0] for p in prompts), [f"pr-{n}" for n in nums[:5]])
        self.assertIn("2 manual PR(s) over this run's limit are kept and reviewed first by the next runs "
                      "as the daily budget allows: #616, #617", self.month())
        self.assertEqual(self.ledger()["manual_wait"], [616, 617])

    def test_manual_batch_leftovers_are_reviewed_by_the_next_scheduled_run(self):
        """One dispatch: what the budget could not fit today is reviewed by later runs, even for a paused author."""
        self.set_review_cfg(auto_skip_authors=["me"], max_cost_usd_per_day=24)  # $24 / $8 per item: 3 today
        nums = [621, 622, 623, 624, 625]
        for i, n in enumerate(nums):
            self.prs[n] = dict(pr(n, f"m{i}m", "t9"), author={"login": "me"})
        with mock.patch.dict(os.environ, {"MANUAL_PR": ",".join(map(str, nums))}):
            runner.triage()
        self.assertEqual(sorted(p[0] for p in self.review(lambda d: OK)), [f"pr-{n}" for n in nums[:3]])
        self.assertEqual(self.ledger()["manual_wait"], [624, 625])
        runner.triage()                                    # a scheduled scan, no input
        q = [w.get("number") for w in self.queue()]
        self.assertEqual(q[:2], [624, 625])                # first in line, ahead of normal work
        reviewed = [p[0] for p in self.review(lambda d: OK)]
        self.assertIn("pr-624", reviewed)
        self.assertIn("pr-625", reviewed)
        self.assertEqual(self.ledger()["manual_wait"], [])
        runner.triage()                                    # nothing left: not reviewed again
        self.assertNotIn(624, [w.get("number") for w in self.queue()])
        self.assertEqual(self.month().count("over this run's limit"), 1)  # logged once, not every scan

    def test_manual_leftovers_wait_through_a_used_up_budget(self):
        cfg = self.set_review_cfg(auto_skip_authors=["me"], max_cost_usd_per_day=40)
        self.prs[631] = dict(pr(631, "n1n", "t9"), author={"login": "me"})
        led = self.ledger()
        tz = runner.ZoneInfo(cfg["timezone"])
        led["budget"] = {"date": runner.today(tz), "claude_runs": 5, "cost_usd": 39.0}
        (self.tmp / "state/ledger.json").write_text(json.dumps(led))
        with mock.patch.dict(os.environ, {"MANUAL_PR": "631"}):
            runner.triage()
        self.assertIn("has_work=false", (self.tmp / "out.txt").read_text())
        self.assertEqual(self.ledger()["manual_wait"], [631])
        runner.triage()                                    # still today: still waiting, nothing spent
        self.assertEqual(self.ledger()["manual_wait"], [631])
        led = self.ledger()
        led["budget"] = {}                                 # the next day
        (self.tmp / "state/ledger.json").write_text(json.dumps(led))
        runner.triage()
        self.assertEqual([p[0] for p in self.review(lambda d: OK)][:1], ["pr-631"])
        self.assertEqual(self.ledger()["manual_wait"], [])

    def test_carried_pr_that_closed_drops_out_and_an_unreadable_one_is_kept(self):
        led = self.ledger()
        led["manual_wait"] = [641, 642]
        (self.tmp / "state/ledger.json").write_text(json.dumps(led))
        self.prs[641] = dict(pr(641, "o1o"), state="MERGED")

        def view(repo, n, env, strict=False):
            if n == 642:
                raise RuntimeError("HTTP 502")
            return self.prs.get(n)
        runner.github.view_pr.side_effect = view
        runner.triage()
        self.assertEqual(self.ledger()["manual_wait"], [642])
        self.assertEqual(self.slack.dms, [])               # no alert for a carried PR
        self.assertNotIn("Queued pr-641", self.month())

    def test_batch_size_keeps_the_scan_limit_and_the_daily_budget(self):
        cfg = self.set_review_cfg(max_cost_usd_per_day=200)
        led = self.ledger()
        tz = runner.ZoneInfo(cfg["timezone"])
        self.assertEqual(runner.batch_size(led, cfg, tz), 4)                  # a normal scan: 4
        self.assertEqual(runner.batch_size(led, cfg, tz, manual=2), 4)
        self.assertEqual(runner.batch_size(led, cfg, tz, manual=9), 9)
        self.assertEqual(runner.batch_size(led, cfg, tz, manual=40), 12)      # max_manual_items_per_run
        led["budget"] = {"date": runner.today(tz), "claude_runs": 57, "cost_usd": 1.0}
        self.assertEqual(runner.batch_size(led, cfg, tz, manual=9), 3)        # 60 runs a day still holds
        cfg["review"]["max_cost_usd_per_day"] = 40
        led["budget"] = {}
        self.assertEqual(runner.batch_size(led, cfg, tz, manual=9), 5)        # $40 / $8 per item still holds
        led["key_status"] = {"primary": {"status": "key_failed"}}
        self.assertEqual(runner.batch_size(led, cfg, tz, manual=9), 1)        # one probe while the key is down

    def test_no_slack_secrets_means_pr_only_mode(self):
        from agent.slack import NoSlack, Slack
        with mock.patch.dict(os.environ, {"SLACK_USER_TOKEN": "", "SLACK_BOT_TOKEN": ""}):
            self.assertIsInstance(self._real_client(), NoSlack)
        with mock.patch.dict(os.environ, {"SLACK_USER_TOKEN": "xoxp", "SLACK_BOT_TOKEN": "xoxb"}):
            self.assertIsInstance(self._real_client(), Slack)
        mock.patch.object(runner, "slack_client", return_value=NoSlack()).start()
        with mock.patch.dict(os.environ, {"MANUAL_PR": "777"}):
            self.assertEqual(runner.triage(), 0)
        self.assertEqual([w["number"] for w in self.queue()], [777])
        self.review(lambda d: OK)
        self.assertEqual(self.ledger()["prs"]["777"]["last_reviewed_sha"], "bbb" * 4)
        self.assertTrue(list((self.tmp / "reports/prs/777").glob("*-A.md")))

    def test_auto_review_baselines_open_prs_then_reviews_pushes_only(self):
        (self.tmp / "state/ledger.json").unlink()                 # first run with auto-review on
        runner.triage()
        self.assertNotIn(777, [w.get("number") for w in self.queue()])
        self.assertIn("Auto-review on (is:open draft:false): 1 open PR(s) recorded", self.month())
        self.assertEqual(self.ledger()["prs"]["777"]["baseline_sha"], "bbb" * 4)
        self.prs[777] = pr(777, "bbb", "t5")                      # a comment only → no review
        runner.triage()
        self.assertNotIn(777, [w.get("number") for w in self.queue()])
        self.prs[777] = pr(777, "ccc", "t6")                      # a push → review
        runner.triage()
        self.assertIn((777, "never reviewed"), [(w.get("number"), w["reason"]) for w in self.queue()])
        self.prs[888] = pr(888, "eee")                             # a new PR → review
        runner.github.search_prs.side_effect = lambda repo, q, env: [self.prs[777], self.prs[888]] if "draft:false" in q else []
        runner.triage()
        self.assertIn(888, [w.get("number") for w in self.queue()])

    def test_review_comments_alone_dont_rereview_my_pr(self):
        runner.triage()
        self.review(lambda d: OK)
        self.prs[777] = pr(777, "bbb", "t2")
        runner.triage()
        self.assertEqual(self.queue(), [])

    def test_costs_recorded_and_review_posted_as_blocks(self):
        runner.triage()
        bad = {"status": "other", "error": "error_max_turns", "subtype": "error_max_turns", "cost": 0.5}
        self.review(lambda d: bad if d.name == "pr-501" else OK)
        led = self.ledger()
        from datetime import datetime
        from zoneinfo import ZoneInfo
        month = datetime.now(ZoneInfo("Asia/Tokyo")).strftime("%Y-%m")
        self.assertEqual(led["costs"]["items"]["pr-496"], 1.25)
        self.assertEqual(led["costs"]["items"]["pr-501"], 0.5)
        self.assertEqual(led["costs"]["months"][month], 3.0)
        rows = (self.tmp / "reports/costs.csv").read_text().splitlines()
        self.assertEqual(rows[0], "time_jst,item,commit,status,verdict,cost_usd,run")
        self.assertEqual(sorted(r.split(",")[1] + ":" + r.split(",")[3] for r in rows[1:]),
                         ["pr-496:ok", "pr-501:other", "pr-777:ok"])
        blocks = next(b for b in self.slack.blocks if b)
        flat = json.dumps(blocks, ensure_ascii=False)
        self.assertEqual(blocks[0]["type"], "header")
        self.assertIn("PR #496", blocks[0]["text"]["text"])
        self.assertIn("<https://gh/pr/496|#496 PR 496 ¦ fix &lt;x&gt;>", flat)   # PR link, title escaped
        self.assertIn("$1.25* this review", flat)
        self.assertIn("migration 41 collides", flat)
        self.assertIn("Evidence:", flat)
        self.assertTrue(all(len(b.get("text", {}).get("text", "")) <= 3000 for b in blocks))
        self.assertIn("Claude failed", "\n".join(self.slack.dms))   # failures are announced too

    def test_slack_thread_brings_in_a_baselined_pr_and_tests_are_reused(self):
        led = self.ledger() if (self.tmp / "state/ledger.json").exists() else {}
        led["prs"] = {"496": {"baseline_sha": "aaa" * 4}, "777": {"baseline_sha": "bbb" * 4}}
        (self.tmp / "state/ledger.json").write_text(json.dumps(led))
        (self.tmp / "state/tests").mkdir(parents=True)
        (self.tmp / "state/tests/496.txt").write_text("head=" + "aaa" * 4 + "\n3 passed")
        runner.triage()
        q = {w.get("number"): w["reason"] for w in self.queue()}
        self.assertEqual(q.get(496), "never reviewed")                 # asked about in Slack → reviewed
        self.assertNotIn(777, q)                                        # mine, unchanged → not
        out = (self.tmp / "out.txt").read_text()
        self.assertNotIn('"pr": 496', out)                              # its log for this commit is reused
        self.assertIn('"pr": 501', out)

    def test_webhook_from_env_and_csv_row_for_unparseable_result(self):
        from agent.slack import Notifier
        with mock.patch.dict(os.environ, {"SLACK_USER_TOKEN": "", "SLACK_BOT_TOKEN": "",
                                          "SLACK_WEBHOOK_URL": "https://hooks.slack.com/services/T/B/x"}):
            self.assertIsInstance(self._real_client(), Notifier)
        runner.triage()
        self.review(lambda d: {"status": "ok", "result": "no json here", "cost": 0.4} if d.name == "pr-777" else OK)
        rows = (self.tmp / "reports/costs.csv").read_text().splitlines()[1:]
        self.assertIn("pr-777,bbbbbbbbbbbb,parse_error,,0.4000", "\n".join(rows))
        self.assertEqual(len(rows), 3)

    def test_everyones_prs_drafts_skipped_and_search_change_rebaselines(self):
        # Switching from "my PRs" to "everyone's": PRs not seen before are recorded, not reviewed.
        led = self.ledger()
        led["baseline_query"] = "is:open author:@me"
        led["prs"] = {"777": {"last_reviewed_sha": "bbb" * 4, "last_reviewed_updated_at": "t1"}}
        (self.tmp / "state/ledger.json").write_text(json.dumps(led))
        other = dict(pr(900, "fff"), author={"login": "alice"})
        draft = dict(pr(901, "999"), isDraft=True)
        runner.github.search_prs.side_effect = lambda repo, q, env: [self.prs[777], other, draft] if "draft:false" in q else []
        runner.triage()
        q = [w.get("number") for w in self.queue()]
        self.assertNotIn(900, q)
        self.assertEqual(self.ledger()["prs"]["900"]["baseline_sha"], "fff" * 4)
        self.assertEqual(self.ledger()["baseline_query"], "is:open draft:false")
        # Someone else pushes → reviewed; a draft (even with a push) → never, unless asked by hand.
        other["headRefOid"] = "ggg" * 4
        draft["headRefOid"] = "888" * 4
        runner.triage()
        q = [w.get("number") for w in self.queue()]
        self.assertIn(900, q)
        self.assertNotIn(901, q)
        with mock.patch.dict(os.environ, {"MANUAL_PR": "901"}):
            runner.github.view_pr.side_effect = lambda repo, n, env, strict=False: draft if n == 901 else None
            runner.triage()
        self.assertEqual([w.get("number") for w in self.queue()], [901])

    def _set_settle(self, minutes):
        cfg = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        cfg["review"]["settle_minutes"] = minutes
        (self.tmp / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    @staticmethod
    def _iso(ago_min):
        return datetime.fromtimestamp(time.time() - ago_min * 60, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def test_push_waits_until_head_is_settled_manual_doesnt(self):
        self._set_settle(30)
        led = self.ledger()
        led["prs"] = {"777": {"last_reviewed_sha": "aaa" * 4, "last_reviewed_updated_at": "t0"}}
        (self.tmp / "state/ledger.json").write_text(json.dumps(led))
        self.prs[777] = pr(777, "bbb", self._iso(10))              # pushed 10 min ago
        runner.triage()
        self.assertNotIn(777, [w.get("number") for w in self.queue()])
        self.assertEqual(self.ledger()["head_seen"]["777"]["sha"], "bbb" * 4)
        self.prs[777] = pr(777, "ccc", self._iso(5))               # pushed again: the clock restarts
        runner.triage()
        self.assertNotIn(777, [w.get("number") for w in self.queue()])
        led = self.ledger()                                          # 31 min later, no further push
        led["head_seen"]["777"]["at"] -= 26 * 60
        (self.tmp / "state/ledger.json").write_text(json.dumps(led))
        runner.triage()
        self.assertIn((777, "new commits"), [(w.get("number"), w["reason"]) for w in self.queue()])
        self.prs[777] = pr(777, "ddd", self._iso(1))               # by hand: no waiting
        with mock.patch.dict(os.environ, {"MANUAL_PR": "777"}):
            runner.triage()
        self.assertEqual([w.get("number") for w in self.queue()], [777])

    def test_auto_skip_author_is_reviewed_only_by_hand(self):
        cfg = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        cfg["review"]["auto_skip_authors"] = ["maintainer-login"]
        (self.tmp / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        led = self.ledger()
        led["prs"] = {}
        (self.tmp / "state/ledger.json").write_text(json.dumps(led))
        mine = dict(pr(900, "fff"), author={"login": "maintainer-login"})
        theirs = pr(901, "eee")
        runner.github.search_prs.side_effect = lambda repo, q, env: [mine, theirs] if "draft:false" in q else []
        runner.github.view_pr.side_effect = lambda repo, n, env, strict=False: {900: mine, 901: theirs}.get(n)
        runner.triage()
        q = [w.get("number") for w in self.queue()]
        self.assertNotIn(900, q)
        self.assertIn(901, q)
        with mock.patch.dict(os.environ, {"MANUAL_PR": "900"}):
            runner.triage()
        self.assertEqual([w.get("number") for w in self.queue()], [900])

    def test_settle_exempt_author_is_reviewed_without_waiting(self):
        self._set_settle(30)
        cfg = json.loads((self.tmp / "config.json").read_text(encoding="utf-8"))
        cfg["review"]["settle_exempt_authors"] = ["maintainer-login"]
        (self.tmp / "config.json").write_text(json.dumps(cfg), encoding="utf-8")
        led = self.ledger()
        led["prs"] = {}
        (self.tmp / "state/ledger.json").write_text(json.dumps(led))
        mine = dict(pr(900, "fff", self._iso(1)), author={"login": "maintainer-login"})
        theirs = pr(901, "eee", self._iso(1))                       # alice: still waits
        runner.github.search_prs.side_effect = lambda repo, q, env: [mine, theirs] if "draft:false" in q else []
        runner.triage()
        q = [w.get("number") for w in self.queue()]
        self.assertIn(900, q)
        self.assertNotIn(901, q)

    def test_old_head_seen_for_the_first_time_is_settled_already(self):
        self._set_settle(30)
        self.prs[777] = pr(777, "bbb", self._iso(120))             # pushed 2 h ago, never reviewed
        led = self.ledger()
        led["prs"] = {}
        (self.tmp / "state/ledger.json").write_text(json.dumps(led))
        runner.triage()
        self.assertIn((777, "never reviewed"), [(w.get("number"), w["reason"]) for w in self.queue()])

    def test_baseline_skips_prs_updated_in_the_last_day(self):
        (self.tmp / "state/ledger.json").unlink()
        fresh, stale = pr(900, "fff", self._iso(60)), pr(901, "eee", self._iso(60 * 30))
        runner.github.search_prs.side_effect = lambda repo, q, env: [fresh, stale] if "draft:false" in q else []
        runner.triage()
        q = [w.get("number") for w in self.queue()]
        self.assertIn(900, q)
        self.assertNotIn(901, q)
        self.assertNotIn("900", self.ledger()["prs"])
        self.assertEqual(self.ledger()["prs"]["901"]["baseline_sha"], "eee" * 4)
        self.assertIn("1 open PR(s) recorded", self.month())

    def _real_client(self):
        return REAL_SLACK_CLIENT(runner.load_cfg())


REAL_GIT = runner.git


class CloudBranchIngest(unittest.TestCase):
    """Real git: B's branch with a good result, a symlink, an edit to an existing file and a stray path."""

    def sh(self, *args, cwd):
        subprocess.run(args, cwd=cwd, check=True, capture_output=True)

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        origin, a, b = self.tmp / "origin.git", self.tmp / "a", self.tmp / "b"
        self.sh("git", "init", "-q", "--bare", "-b", "main", str(origin), cwd=self.tmp)
        self.sh("git", "clone", "-q", str(origin), str(a), cwd=self.tmp)
        for repo in (a,):
            self.sh("git", "config", "user.email", "t@t", cwd=repo)
            self.sh("git", "config", "user.name", "t", cwd=repo)
        (a / "reports").mkdir()
        (a / "reports/2026-12.md").write_text("A's log\n")
        (a / "config.json").write_text("{}")
        self.sh("git", "add", ".", cwd=a)
        self.sh("git", "commit", "-qm", "init", cwd=a)
        self.sh("git", "push", "-q", "origin", "main", cwd=a)
        self.sh("git", "clone", "-q", str(origin), str(b), cwd=self.tmp)
        self.sh("git", "config", "user.email", "t@t", cwd=b)
        self.sh("git", "config", "user.name", "t", cwd=b)
        self.sh("git", "checkout", "-qb", "claude/review-20261203-1500", cwd=b)
        (b / "state/cloud_results").mkdir(parents=True)
        (b / "state/cloud_results/pr-496-x.json").write_text("{}")
        (b / "reports/prs/496").mkdir(parents=True)
        (b / "reports/prs/496/r-B.md").write_text("report")
        os.symlink("/etc/passwd", b / "reports/prs/496/evil-B.md")
        (b / "reports/2026-12.md").write_text("rewritten by B\n")
        (b / ".github").mkdir()
        (b / ".github/x.yml").write_text("on: push")
        self.sh("git", "add", ".", cwd=b)
        self.sh("git", "commit", "-qm", "b", cwd=b)
        self.sh("git", "push", "-q", "origin", "claude/review-20261203-1500", cwd=b)
        self.sh("git", "checkout", "-qb", "claude/other", cwd=b)
        self.sh("git", "push", "-q", "origin", "claude/other", cwd=b)
        # An orphan branch (no merge base) that sorts first must not block the good one.
        self.sh("git", "checkout", "-q", "--orphan", "claude/review-0000", cwd=b)
        self.sh("git", "commit", "-qm", "orphan", cwd=b)
        self.sh("git", "push", "-q", "origin", "claude/review-0000", cwd=b)
        self.a, self.origin = a, origin
        for name, rel in (("ROOT", ""), ("CLOUD_RESULTS", "state/cloud_results"), ("REPORTS", "reports")):
            mock.patch.object(runner, name, a / rel if rel else a).start()

    def tearDown(self):
        mock.patch.stopall()

    def branches(self):
        out = subprocess.run(["git", "--git-dir", str(self.origin), "branch", "--list", "claude/*"],
                             capture_output=True, text=True).stdout
        return sorted(l.strip() for l in out.splitlines())

    def test_only_new_regular_result_files_are_taken(self):
        run = runner.Run("triage", runner.ZoneInfo("Asia/Tokyo"))
        ledger = {}
        runner.ingest_cloud_branches(ledger, run)
        a = self.a
        self.assertTrue((a / "state/cloud_results/pr-496-x.json").is_file())
        self.assertTrue((a / "reports/prs/496/r-B.md").is_file())
        self.assertFalse(os.path.lexists(a / "reports/prs/496/evil-B.md"))     # symlink not taken
        self.assertEqual((a / "reports/2026-12.md").read_text(), "A's log\n")  # edit not taken
        self.assertFalse((a / ".github/x.yml").exists())                       # stray path not taken
        text = "\n".join(run.lines)
        self.assertIn("Ignored 3 file(s)", text)
        self.assertIn("Could not take B's branch claude/review-0000", text)
        # Branch kept until the ledger that recorded it has been saved; deleted on the next run.
        self.assertEqual(self.branches(), ["claude/other", "claude/review-0000", "claude/review-20261203-1500"])
        self.assertIn("claude/review-20261203-1500", ledger["cloud_branches"])
        runner.ingest_cloud_branches(ledger, runner.Run("triage", runner.ZoneInfo("Asia/Tokyo")))
        self.assertEqual(self.branches(), ["claude/other"])                    # non-review branch untouched
        runner.ingest_cloud_branches(ledger, runner.Run("triage", runner.ZoneInfo("Asia/Tokyo")))
        self.assertEqual(ledger["cloud_branches"], {})


def core_id(item):
    return "thread" if item["kind"] == "thread" else f"pr-{item['number']}"


if __name__ == "__main__":
    unittest.main()


class TestsWait(unittest.TestCase):
    """The review job waits for this run's tests jobs at most a bounded time, then frees the group."""
    ENV = {"GITHUB_REPOSITORY": "o/review-agent", "GITHUB_RUN_ID": "42", "GITHUB_TOKEN": "t"}

    class Resp:
        def __init__(self, body=b"{}"):
            self.body = body
        def read(self):
            return self.body
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False

    def opener(self, states, calls):
        """states: list of job lists returned by successive GETs (the last one repeats)."""
        def op(req, timeout):
            calls.append((req.get_method(), req.full_url))
            if req.get_method() == "POST":
                return self.Resp()
            jobs = states[min(len([c for c in calls if c[0] == "GET"]) - 1, len(states) - 1)]
            if jobs == "boom":
                raise OSError("network down")
            return self.Resp(json.dumps({"jobs": jobs}).encode())
        return op

    def clock(self):
        t = {"now": 0.0}
        def sleep(s):
            t["now"] += s
        return (lambda: t["now"]), sleep

    def test_returns_when_tests_are_done(self):
        calls = []
        clock, sleep = self.clock()
        states = [[{"name": "tests (#5)", "status": "queued"}, {"name": "review", "status": "in_progress"}],
                  [{"name": "tests (#5)", "status": "completed"}, {"name": "review", "status": "in_progress"}]]
        self.assertEqual(runner.wait_tests(self.ENV, self.opener(states, calls), sleep, clock, 1500, 30), 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][1], "https://api.github.com/repos/o/review-agent/actions/runs/42/jobs?per_page=100")
        self.assertEqual(clock(), 30)

    def test_gives_up_at_the_deadline_and_never_fails(self):
        calls = []
        clock, sleep = self.clock()
        states = [[{"name": "tests (#5)", "status": "queued"}]]               # no runner ever picks it up
        self.assertEqual(runner.wait_tests(self.ENV, self.opener(states, calls), sleep, clock, 1500, 30), 0)
        self.assertEqual(clock(), 1500)
        self.assertEqual(len(calls), 51)
        calls.clear()
        clock, sleep = self.clock()                                          # API down the whole time
        self.assertEqual(runner.wait_tests(self.ENV, self.opener(["boom"], calls), sleep, clock, 90, 30), 0)
        self.assertEqual(clock(), 90)

    def test_waits_for_fetch_and_for_tests_legs_not_created_yet(self):
        calls = []
        clock, sleep = self.clock()
        env = dict(self.ENV, TESTS_MATRIX='[{"pr": 5}, {"pr": 6}]')
        states = [[{"name": "fetch (5, aaa)", "status": "in_progress"}, {"name": "review", "status": "in_progress"}],
                  [{"name": "fetch (5, aaa)", "status": "completed"}, {"name": "fetch (6, bbb)", "status": "completed"},
                   {"name": "tests (#5)", "status": "completed"}],                       # #6 not created yet
                  [{"name": "tests (#5)", "status": "completed"}, {"name": "tests (#6)", "status": "completed"}]]
        self.assertEqual(runner.wait_tests(env, self.opener(states, calls), sleep, clock, 1800, 30), 0)
        self.assertEqual(len(calls), 3)
        self.assertEqual(clock(), 60)
        # Cancel sees the same gaps: an open fetch, or a leg not created yet, keeps the run from freeing itself.
        for jobs in (states[0], states[1]):
            calls.clear()
            runner.cancel_left_tests(env, self.opener([jobs], calls))
            self.assertEqual(calls[-1][0], "POST")
        self.assertEqual(runner._expected_tests({"TESTS_MATRIX": "junk"}), 0)

    def test_no_tests_jobs_means_no_wait(self):
        calls = []
        clock, sleep = self.clock()
        states = [[{"name": "triage", "status": "completed"}, {"name": "review", "status": "in_progress"}]]
        self.assertEqual(runner.wait_tests(self.ENV, self.opener(states, calls), sleep, clock), 0)
        self.assertEqual(clock(), 0)

    def test_cancel_only_when_a_tests_job_is_left(self):
        calls = []
        runner.cancel_left_tests(self.ENV, self.opener([[{"name": "tests (#5)", "status": "completed"}]], calls))
        self.assertEqual([c[0] for c in calls], ["GET"])                     # nothing left: no cancel
        calls.clear()
        runner.cancel_left_tests(self.ENV, self.opener([[{"name": "tests (#5)", "status": "queued"}]], calls))
        self.assertEqual(calls[-1], ("POST", "https://api.github.com/repos/o/review-agent/actions/runs/42/cancel"))
        calls.clear()
        self.assertEqual(runner.cancel_left_tests(self.ENV, self.opener(["boom"], calls)), 0)   # never raises

    def test_phases_are_wired(self):
        self.assertIs(runner.PHASES["wait-tests"], runner.wait_tests)
        self.assertIs(runner.PHASES["cancel-left-tests"], runner.cancel_left_tests)


class LocalRun(unittest.TestCase):
    """The local (Docker on the PC) path: fetch-src, the target clone, and the files the image needs."""
    ROOT = Path(runner.__file__).resolve().parent.parent
    SHA = "a" * 40

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        mock.patch.object(runner, "TARGET", self.tmp / "target").start()
        mock.patch.object(runner, "SRC_DIR", self.tmp / "work" / "src").start()
        self.calls = []

    def tearDown(self):
        mock.patch.stopall()

    def fake_git(self, fail_pr=None, missing=False):
        def git(*args, cwd=None, check=True, auth=False, timeout=300):
            self.calls.append((args, auth))
            if fail_pr and any(f"pull/{fail_pr}/" in a for a in args):
                raise RuntimeError("git fetch: couldn't find remote ref")
            if args[:2] == ("cat-file", "-t"):
                return "" if missing else "commit\n"
            return ""
        return mock.patch.object(runner, "git", side_effect=git)

    def test_tests_legs_keeps_only_well_formed_legs(self):
        good = {"pr": 7, "sha": self.SHA, "tests": "tests/test_a.py"}
        raw = json.dumps([good, {"pr": "7", "sha": self.SHA}, {"pr": True, "sha": self.SHA}, {"pr": 0, "sha": self.SHA},
                          {"pr": 8, "sha": "abc"}, {"pr": 9, "sha": "A" * 40}, {"pr": 10, "sha": self.SHA + "; rm -rf /"}, "x"])
        self.assertEqual(runner.tests_legs(raw), [good])
        self.assertEqual(runner.tests_legs("not json"), [])
        self.assertEqual(runner.tests_legs('{"pr": 7}'), [])
        self.assertEqual(runner.tests_legs(None), [])

    def test_ensure_target_inits_once_without_cloning(self):
        url = "https://github.com/your-org/your-repo.git"
        origin = {"url": ""}

        def git(*args, cwd=None, check=True, auth=False, timeout=300):
            self.calls.append(args)
            if args[:2] == ("remote", "add"):
                origin["url"] = args[3]
            return origin["url"] + "\n" if args[:2] == ("remote", "get-url") else ""
        with mock.patch.object(runner, "git", side_effect=git):
            runner.ensure_target("your-org/your-repo")
            (self.tmp / "target" / ".git").mkdir()
            runner.ensure_target("your-org/your-repo")
        self.assertEqual(self.calls.count(("init", "--quiet")), 1)
        self.assertEqual(self.calls.count(("remote", "add", "origin", url)), 1)
        self.assertEqual(self.calls[-1], ("remote", "get-url", "origin"))   # second call: nothing to fix

    def test_ensure_target_repairs_a_repo_left_without_origin(self):
        (self.tmp / "target" / ".git").mkdir(parents=True)   # init ran, then the run was killed
        with self.fake_git():
            runner.ensure_target("your-org/your-repo")
        self.assertNotIn(("init", "--quiet"), [c[0] for c in self.calls])
        self.assertIn(("remote", "add", "origin", "https://github.com/your-org/your-repo.git"), [c[0] for c in self.calls])

    def test_local_runs_say_where_the_report_is_and_dont_send_you_to_agent_b(self):
        with mock.patch.dict(os.environ, {"REVIEW_AGENT_LOCAL": "1"}):
            os.environ.pop("GITHUB_REPOSITORY", None)
            self.assertEqual(runner.repo_link("reports/prs/5/a.md"), "reports/prs/5/a.md (on the review PC, not in the repo)")
            slack = FakeSlack({})
            runner.note_key_status({"key_status": {}}, slack, runner.Run("finish", timezone.utc), "key_failed", "401", timezone.utc, 2)
            msg = slack.dms[-1]
        self.assertIn("local-secret.ps1", msg)
        self.assertNotIn(runner.CLOUD_TASK_NAME, msg)
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "your-org/review-agent", "REVIEW_AGENT_LOCAL": "1"}):
            self.assertTrue(runner.repo_link("reports/x.md").startswith("https://github.com/"))

    def test_fetch_src_archives_each_head_and_one_bad_pr_doesnt_stop_the_others(self):
        other = "b" * 40
        env = {"TESTS_MATRIX": json.dumps([{"pr": 5, "sha": self.SHA, "tests": "t"}, {"pr": 6, "sha": other, "tests": "t"}])}
        with self.fake_git(fail_pr=5), mock.patch.dict(os.environ, env):
            self.assertEqual(runner.fetch_src(), 0)
        archives = [c[0] for c in self.calls if c[0][0] == "archive"]
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0][-1], other)
        self.assertTrue(archives[0][3].endswith("6.tgz"))
        fetches = [c for c in self.calls if c[0][0] == "fetch"]
        self.assertTrue(fetches and all(auth for _, auth in fetches))   # only fetches carry the token
        self.assertFalse(any(auth for a, auth in self.calls if a[0] != "fetch"))

    def test_fetch_src_fetches_the_sha_when_the_pr_ref_moved(self):
        env = {"TESTS_MATRIX": json.dumps([{"pr": 5, "sha": self.SHA, "tests": "t"}])}
        with self.fake_git(missing=True), mock.patch.dict(os.environ, env):
            runner.fetch_src()
        self.assertIn(("fetch", "--quiet", "origin", self.SHA), [c[0] for c in self.calls])

    def test_fetch_src_without_legs_does_nothing(self):
        with self.fake_git(), mock.patch.dict(os.environ, {"TESTS_MATRIX": "[]"}):
            self.assertEqual(runner.fetch_src(), 0)
        self.assertEqual(self.calls, [])

    def test_phase_is_wired(self):
        self.assertIs(runner.PHASES["fetch-src"], runner.fetch_src)

    def test_image_has_what_the_runner_reads_and_the_same_claude_cli(self):
        docker = (self.ROOT / "deploy" / "local.Dockerfile").read_text(encoding="utf-8")
        for path in ("agent/", "prompts/", "config.json", "REVIEW_PLAYBOOK.md"):
            self.assertIn(path, docker)
        wf = (self.ROOT / ".github" / "workflows" / "review-agent.yml").read_text(encoding="utf-8")
        pin = re.search(r"@anthropic-ai/claude-code@([\d.]+)", wf).group(1)
        self.assertIn(f"@anthropic-ai/claude-code@{pin}", docker)
        ignore = (self.ROOT / ".dockerignore").read_text(encoding="utf-8").split()
        self.assertEqual(ignore[0], "*")   # nothing else (state, reports, .git) goes into the build context

    def test_pr_tests_script_runs_only_the_prs_own_test_files(self):
        sh = (self.ROOT / "scripts" / "pr-tests.sh").read_text(encoding="utf-8")
        self.assertIn('for f in $TESTS; do [ -f "$f" ]', sh)
        self.assertNotIn("full suite", sh)
        self.assertNotIn("head=", sh.replace("head=<sha>", ""))   # the head line comes from local-run.ps1 only

    def test_powershell_side(self):
        """scripts/local-run.ps1, with docker faked (tests/local_run.Tests.ps1). Needs PowerShell on Windows."""
        import shutil as sh
        pwsh = sh.which("pwsh") or sh.which("powershell")
        if not pwsh or os.name != "nt":
            self.skipTest("PowerShell on Windows not available here")
        p = subprocess.run([pwsh, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File",
                            str(self.ROOT / "tests" / "local_run.Tests.ps1")], capture_output=True, text=True, timeout=300)
        self.assertEqual(p.returncode, 0, p.stdout[-3000:] + p.stderr[-3000:])
