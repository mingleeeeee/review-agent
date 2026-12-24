import json
import unittest
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from agent import core
from agent.slack import Slack, SlackError, _chunks

TZ = ZoneInfo("Asia/Tokyo")
ME = "U0EXAMPLE01"
REPO = "your-org/your-repo"
CFG_SLACK = {"remind_after_hours": 1, "re_remind_every_hours": 4, "stop_reminding_after_days": 3, "quiet_hours": [0, 8]}


class Credentials(unittest.TestCase):
    def test_env_built_from_scratch(self):
        base = {"PATH": "/bin", "HOME": "/h", "ANTHROPIC_API_KEY": "stale", "SLACK_BOT_TOKEN": "x",
                "AGENT_ANTHROPIC_API_KEY": "c", "CLAUDE_CODE_OAUTH_TOKEN": "o", "TARGET_REPO_TOKEN": "t",
                "GITHUB_TOKEN": "g", "GITHUB_ENV": "/tmp/env", "GITHUB_PATH": "/tmp/path", "GITHUB_OUTPUT": "/tmp/o",
                "ACTIONS_RUNTIME_TOKEN": "r"}
        env = core.claude_env(base, "c")
        self.assertEqual(env["ANTHROPIC_API_KEY"], "c")
        self.assertEqual(env["PATH"], "/bin")
        self.assertEqual(set(env) - {"PATH", "HOME", "ANTHROPIC_API_KEY", "DISABLE_AUTOUPDATER"}, set())

    def test_missing_agent_key(self):
        for v in (None, ""):
            with self.assertRaises(core.KeySourceError):
                core.claude_env({"PATH": "/bin"}, v)


class Classify(unittest.TestCase):
    def test_key_failures(self):
        self.assertEqual(core.classify_failure("", 401), "key_failed")
        self.assertEqual(core.classify_failure("Your credit balance is too low to access the Anthropic API"), "key_failed")
        self.assertEqual(core.classify_failure("Invalid API key · Please run /login"), "key_failed")
        self.assertEqual(core.classify_failure('{"type":"authentication_error"}'), "key_failed")
        # Real claude CLI 2.1.197 output for a bad key: result text + api_error_status 401.
        self.assertEqual(core.classify_failure("Invalid API key · Fix external API key", 401), "key_failed")
        # Workspace spend limit comes back as HTTP 400.
        self.assertEqual(core.classify_failure("You have reached your specified API usage limits", 400), "key_failed")

    def test_transient(self):
        self.assertEqual(core.classify_failure("", 429), "transient")
        self.assertEqual(core.classify_failure("", 529), "transient")
        self.assertEqual(core.classify_failure("API Error: Overloaded"), "transient")

    def test_other(self):
        self.assertEqual(core.classify_failure("max turns reached"), "other")


class Slackish(unittest.TestCase):
    def test_pr_refs(self):
        text = (f"please review https://github.com/{REPO}/pull/496 then PR #501, hold #510 and (#511). "
                "see <#C0EXAMPLE01|dev-channel> ?v=108 and other/repo#999, "
                "https://github.com/other/repo/pull/888 &#123;")
        self.assertEqual(core.pr_refs(text, REPO), {496, 501, 510, 511})

    def test_mention_state(self):
        msgs = [{"user": "UALICE", "text": f"<@{ME}> merge #496 first", "ts": "100.0"},
                {"user": ME, "text": "ok", "ts": "200.0"},
                {"user": "UALICE", "text": f"<@{ME}> one more question", "ts": "300.0"}]
        s = core.mention_state(msgs, ME)
        self.assertTrue(s["awaiting_my_reply"])
        self.assertEqual(s["last_mention_ts"], "300.0")
        s = core.mention_state(msgs + [{"user": ME, "text": "answered", "ts": "400.0"}], ME)
        self.assertFalse(s["awaiting_my_reply"])
        self.assertFalse(core.mention_state([{"user": "UX", "text": "no tag", "ts": "1.0"}], ME)["mentioned"])

    def test_should_remind(self):
        now = datetime(2026, 12, 3, 14, 0, tzinfo=TZ)
        t = {"awaiting_my_reply": True, "last_mention_ts": str((now - timedelta(hours=2)).timestamp())}
        self.assertTrue(core.should_remind(t, now, CFG_SLACK, TZ))
        self.assertFalse(core.should_remind(dict(t, last_reminded_at=(now - timedelta(hours=1)).isoformat()), now, CFG_SLACK, TZ))
        self.assertTrue(core.should_remind(dict(t, last_reminded_at=(now - timedelta(hours=5)).isoformat()), now, CFG_SLACK, TZ))
        fresh = {"awaiting_my_reply": True, "last_mention_ts": str((now - timedelta(minutes=20)).timestamp())}
        self.assertFalse(core.should_remind(fresh, now, CFG_SLACK, TZ))
        self.assertFalse(core.should_remind(t, now.replace(hour=3), CFG_SLACK, TZ))  # quiet hours
        self.assertFalse(core.should_remind(dict(t, awaiting_my_reply=False), now, CFG_SLACK, TZ))
        self.assertFalse(core.should_remind(dict(t, dead=True), now, CFG_SLACK, TZ))
        old = {"awaiting_my_reply": True, "last_mention_ts": str((now - timedelta(days=4)).timestamp())}
        self.assertFalse(core.should_remind(old, now, CFG_SLACK, TZ))  # replied elsewhere, probably

    def test_quiet_hours_wrapping_midnight(self):
        cfg = dict(CFG_SLACK, remind_after_hours=0, re_remind_every_hours=1, quiet_hours=[22, 7])
        base = datetime(2026, 12, 3, 12, 0, tzinfo=TZ)
        t = {"awaiting_my_reply": True, "last_mention_ts": str((base - timedelta(hours=20)).timestamp())}
        self.assertFalse(core.should_remind(t, base.replace(hour=23), cfg, TZ))
        self.assertFalse(core.should_remind(t, base.replace(hour=6), cfg, TZ))
        self.assertTrue(core.should_remind(t, base.replace(hour=12), cfg, TZ))

    def test_slack_escape(self):
        self.assertEqual(core.slack_escape("a|b <c> & d"), "a¦b &lt;c&gt; &amp; d")

    def test_chunks_keep_everything(self):
        text = "\n".join(f"line {i} " + "x" * 50 for i in range(300))
        parts = list(_chunks(text, 3800))
        self.assertTrue(all(len(p) <= 3800 for p in parts))
        self.assertEqual("".join(parts).replace("\n", ""), text.replace("\n", ""))

    def test_dm_only_to_me_and_reads_allowlisted(self):
        sent = []

        class Resp:
            def __init__(self, body): self.body = body
            def read(self): return json.dumps(self.body).encode()
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def opener(req, timeout):
            sent.append(req)
            return Resp({"ok": True})

        s = Slack("xoxp", "xoxb", ME, opener=opener)
        s.dm_me("hi")
        body = json.loads(sent[0].data)
        self.assertEqual(body["channel"], ME)
        self.assertIn("chat.postMessage", sent[0].full_url)
        self.assertEqual(sent[0].headers["Authorization"], "Bearer xoxb")
        with self.assertRaises(AssertionError):
            s._read("chat.postMessage", channel="C1", text="x")
        with self.assertRaises(SlackError):
            Slack("", "xoxb", ME)

    def test_bot_token_optional_and_me_must_be_a_user(self):
        s = Slack("xoxp", "", ME)                        # prepare runs without the bot token
        with self.assertRaises(SlackError):
            s.dm_me("hi")
        for bad in ("C0EXAMPLE01", "", None):
            with self.assertRaises(SlackError):
                Slack("xoxp", "xoxb", bad)

    def test_network_errors_become_slack_errors(self):
        import urllib.error
        from unittest import mock
        calls = []

        def opener(req, timeout):
            calls.append(1)
            raise urllib.error.URLError("dns")

        with mock.patch("agent.slack.time.sleep"):
            with self.assertRaises(SlackError):
                Slack("xoxp", "", ME, opener=opener).thread("C1", "1.0")
        self.assertEqual(len(calls), 4)                  # retried, then a SlackError (not a crash)


class Decide(unittest.TestCase):
    def test_pr_needs_review(self):
        pr = {"state": "OPEN", "headRefOid": "b", "updatedAt": "t2"}
        self.assertEqual(core.pr_needs_review(pr, None), "never reviewed")
        self.assertEqual(core.pr_needs_review(pr, {"last_reviewed_sha": "a"}), "new commits")
        self.assertEqual(core.pr_needs_review(pr, {"last_reviewed_sha": "b", "last_reviewed_updated_at": "t1"}),
                         "new activity (comments/reviews)")
        self.assertIsNone(core.pr_needs_review(pr, {"last_reviewed_sha": "b", "last_reviewed_updated_at": "t2"}))
        self.assertIsNone(core.pr_needs_review(dict(pr, state="MERGED"), None))
        self.assertEqual(core.pr_needs_review(pr, {"baseline_sha": "b"}), "baseline")
        self.assertEqual(core.pr_needs_review(pr, {"baseline_sha": "a"}), "never reviewed")

    def test_thread_needs_draft(self):
        self.assertTrue(core.thread_needs_draft({"awaiting_my_reply": True, "last_msg_ts": "2"}))
        self.assertFalse(core.thread_needs_draft({"awaiting_my_reply": True, "last_msg_ts": "2", "drafted_for_msg_ts": "2"}))
        self.assertTrue(core.thread_needs_draft({"awaiting_my_reply": True, "last_msg_ts": "3", "drafted_for_msg_ts": "2"}))
        self.assertFalse(core.thread_needs_draft({"awaiting_my_reply": False, "last_msg_ts": "3"}))
        self.assertFalse(core.thread_needs_draft({"awaiting_my_reply": True, "last_msg_ts": "3", "dead": True}))

    def test_budget_runs_and_dollars(self):
        rv = {"max_claude_runs_per_day": 3, "max_cost_usd_per_day": 5}
        led = {}
        self.assertEqual(core.budget_remaining_runs(led, "2026-12-03", rv), 3)
        core.charge(led, "2026-12-03", 1.5)
        self.assertEqual(core.budget_remaining_runs(led, "2026-12-03", rv), 2)
        core.charge(led, "2026-12-03", 4.0)               # dollar cap hit before the run cap
        self.assertEqual(core.budget_remaining_runs(led, "2026-12-03", rv), 0)
        self.assertEqual(led["budget"]["cost_usd"], 5.5)
        self.assertEqual(core.budget_remaining_runs(led, "2026-12-04", rv), 3)  # resets daily

    def test_batch_fits_in_dollars_left(self):
        rv = {"max_claude_runs_per_day": 24, "max_cost_usd_per_day": 40, "max_cost_usd_per_item": 8}
        led = {"budget": {"date": "d", "claude_runs": 5, "cost_usd": 23.0}}
        self.assertEqual(core.budget_remaining_runs(led, "d", rv), 2)   # $17 left → at most 2 × $8
        led["budget"]["cost_usd"] = 39.9
        self.assertEqual(core.budget_remaining_runs(led, "d", rv), 0)   # can't overshoot $40

    def test_give_up_once(self):
        led = {}
        item = {"kind": "pr", "number": 7, "pr": {"headRefOid": "abc"}}
        self.assertFalse(core.record_failure(led, item, "x", 3))
        self.assertFalse(core.record_failure(led, item, "x", 3))
        self.assertTrue(core.record_failure(led, item, "x", 3))
        self.assertFalse(core.record_failure(led, item, "x", 3))
        self.assertTrue(core.given_up(led, item))
        self.assertFalse(core.given_up(led, {"kind": "pr", "number": 7, "pr": {"headRefOid": "def"}}))  # new commit


class Parse(unittest.TestCase):
    def test_parse_and_cap_unverified_blocker(self):
        out = "analysis...\n```json\n" + json.dumps({
            "verdict": "merge_after_fixes",
            "findings": [{"severity": "blocker", "title": "x", "verified": False},
                         {"severity": "minor", "title": "y", "verified": True, "line": 3}],
            "verification": ["ran nothing", {"check": "diff", "result": "pass"}],
            "questions_for_me": "one question",
        }) + "\n```"
        r = core.parse_review_result(out)
        self.assertEqual(r["findings"][0]["severity"], "major")
        self.assertTrue(r["findings"][0]["title"].startswith("[unverified]"))
        self.assertEqual(r["verification"][0]["check"], "ran nothing")
        self.assertEqual(r["questions_for_me"], ["one question"])
        self.assertEqual(r["slack_reply_draft_en"], "")

    def test_takes_last_block(self):
        out = '```json\n{"verdict":"block"}\n```\nlater\n```json\n{"verdict":"hold"}\n```'
        self.assertEqual(core.parse_review_result(out)["verdict"], "hold")

    def test_rejects(self):
        for bad in ("no json", "```json\n{bad}\n```", '```json\n{"verdict":"ship it"}\n```',
                    '```json\n{"verdict":"hold","findings":[{"severity":"huge"}]}\n```',
                    '```json\n{"verdict":"hold","findings":["text finding"]}\n```',
                    '```json\n{"verdict":"hold","verification":"all good"}\n```'):
            with self.assertRaises(core.ResultParseError):
                core.parse_review_result(bad)

    def test_truncate(self):
        self.assertEqual(core.truncate_middle("abc", 10), "abc")
        t = core.truncate_middle("a" * 100 + "b" * 100, 50)
        self.assertTrue(t.startswith("a" * 25) and t.endswith("b" * 25) and "omitted" in t)


class CloudHandBack(unittest.TestCase):
    def test_acceptable_paths(self):
        paths = ["state/cloud_results/pr-496-abcd1234-202612031504.json",
                 "reports/prs/496/20261203-1504-abcd1234-B.md",
                 "reports/threads/C1_123.456-20261203-1504-B.md",
                 "state/ledger.json", "agent/runner.py", ".github/workflows/review-agent.yml",
                 "state/cloud_results/../ledger.json", "reports/2026-12.md", "state/cloud_results/x.sh",
                 "reports/prs/496/20261203-1504-abcd1234-A.md"]  # B may not pre-create A's report names
        self.assertEqual(core.acceptable_cloud_paths(paths), sorted(paths[:3]))

    def test_parse_cloud_result(self):
        at = "2026-12-03T15:04+09:00"
        r = core.parse_cloud_result({"reviewed_at": at, "item": {"kind": "pr", "number": 496, "head_sha": "abc", "updated_at": "t"},
                                     "result": {"verdict": "hold"}, "report": "reports/prs/496/x-B.md"})
        self.assertEqual(r["slack_drafts"], [])
        self.assertEqual(r["result"]["findings"], [])
        self.assertEqual(r["report"], "reports/prs/496/x-B.md")
        for path in ("../../etc/passwd", "reports/prs/496/../../x.md", "state/ledger.json", 5):
            r = core.parse_cloud_result({"reviewed_at": at, "item": {"kind": "thread", "key": "C:1"},
                                         "result": {"verdict": "not_a_pr"}, "report": path})
            self.assertEqual(r["report"], "")
        T = lambda **kw: {"reviewed_at": at, "item": {"kind": "thread", "key": "C:1", **kw}, "result": {"verdict": "hold"}}
        for bad in ([], "x", {"reviewed_at": at, "item": "pr", "result": {"verdict": "hold"}},
                    {"reviewed_at": at, "item": {"kind": "pr", "number": "496", "head_sha": "abc", "updated_at": "t"}, "result": {"verdict": "hold"}},
                    {"reviewed_at": at, "item": {"kind": "pr", "number": 496, "updated_at": "t"}, "result": {"verdict": "hold"}},
                    {"reviewed_at": at, "item": {"kind": "pr", "number": 496, "head_sha": "abc"}, "result": {"verdict": "hold"}},
                    {"reviewed_at": at, "item": {"kind": "thread"}, "result": {"verdict": "hold"}},
                    {"reviewed_at": at, "item": {"kind": "x"}, "result": {"verdict": "hold"}},
                    {"reviewed_at": "2026-12-03T15:04", "item": {"kind": "thread", "key": "C:1"}, "result": {"verdict": "hold"}},
                    {"item": {"kind": "thread", "key": "C:1"}, "result": {"verdict": "hold"}},
                    T(thread_last_msg_ts=[]), T(thread_last_msg_ts={"C:1": 5}), T(thread_last_msg_ts={"C:1": "x"}),
                    {"reviewed_at": at, "item": {"kind": "thread", "key": "C:1"}, "result": {"verdict": "approve"}},
                    {"reviewed_at": at, "item": {"kind": "thread", "key": "C:1"}, "result": None}):
            with self.assertRaises(core.ResultParseError):
                core.parse_cloud_result(bad)

    def test_raw_diff_only_new_regular_files(self):
        z = "\0".join([
            ":000000 100644 0000000 1111111 A", "state/cloud_results/a.json",
            ":000000 120000 0000000 2222222 A", "reports/prs/1/link-B.md",           # symlink
            ":100644 100644 3333333 4444444 M", "reports/2026-12.md",                # edit
            ":000000 160000 0000000 5555555 A", "reports/threads/sub.md",            # submodule
            ":100644 100644 6666666 7777777 R100", "x.md", "reports/threads/moved.md",  # rename
            ":000000 100755 0000000 8888888 A", "reports/threads/exec.md",           # executable
            ":000000 100644 0000000 9999999 A", ".github/workflows/x.yml", ""])
        entries = core.parse_raw_diff_z(z)
        self.assertEqual(len(entries), 7)
        ok, ignored = core.acceptable_cloud_entries(entries)
        self.assertEqual(ok, ["state/cloud_results/a.json"])
        self.assertEqual(len(ignored), 6)

    def test_cloud_result_never_rolls_back(self):
        item = {"head_sha": "new"}
        self.assertTrue(core.cloud_result_applies({}, item, "2026-12-03T10:00+09:00"))
        a_old = {"last_reviewed_sha": "old", "last_reviewed_at": "2026-12-03T09:00+09:00", "reviewed_by": "A"}
        self.assertTrue(core.cloud_result_applies(a_old, item, "2026-12-03T10:00+09:00"))
        self.assertFalse(core.cloud_result_applies(a_old, {"head_sha": "older"}, "2026-12-03T08:00+09:00"))
        a_same = {**a_old, "last_reviewed_sha": "new"}
        self.assertFalse(core.cloud_result_applies(a_same, item, "2026-12-03T10:00+09:00"))  # A's review wins a tie on SHA
        b_same = {**a_same, "reviewed_by": "B"}
        self.assertTrue(core.cloud_result_applies(b_same, item, "2026-12-03T10:00+09:00"))
        self.assertFalse(core.cloud_result_applies(b_same, item, "2026-12-03T08:00+09:00"))
        # Different commits are ordered by the PR's updatedAt, not by when the review finished:
        a_new = {"last_reviewed_sha": "S1", "last_reviewed_at": "2026-12-03T10:00+09:00", "reviewed_by": "A",
                 "last_reviewed_updated_at": "2026-12-03T00:50:00Z"}
        slow_b = {"head_sha": "S0", "updated_at": "2026-12-03T00:40:00Z"}
        self.assertFalse(core.cloud_result_applies(a_new, slow_b, "2026-12-03T11:00+09:00"))
        self.assertTrue(core.cloud_result_applies(a_new, {"head_sha": "S2", "updated_at": "2026-12-03T01:10:00Z"},
                                                  "2026-12-03T09:00+09:00"))
        self.assertEqual(core.later_ts("100.5", "99.9"), "100.5")
        self.assertEqual(core.later_ts(None, "99.9"), "99.9")
        self.assertEqual(core.later_ts("99.9", "100.0"), "100.0")

    def test_prune(self):
        now = 2_000_000_000.0
        led = {"failures": {"pr-1@a": {"count": 1}, "pr-2@b": {"count": 3, "given_up": True}},
               "threads": {"old": {"last_msg_ts": str(now - 40 * 86400)},
                           "old-waiting": {"last_msg_ts": str(now - 40 * 86400), "awaiting_my_reply": True},
                           "old-dead": {"last_msg_ts": str(now - 40 * 86400), "awaiting_my_reply": True, "dead": True},
                           "new": {"last_msg_ts": str(now - 86400)}}}
        led["failures"]["pr-3@c"] = {"count": 3, "given_up": True, "last_at": now - 3600}  # hidden by an outage
        self.assertEqual(core.prune_ledger(led, {"pr-2@b"}, now), 3)
        self.assertEqual(sorted(led["failures"]), ["pr-2@b", "pr-3@c"])  # candidate, or failed recently → kept
        self.assertEqual(core.prune_ledger(led, set(), now + 8 * 86400), 2)  # gone for a week → dropped
        self.assertEqual(sorted(led["threads"]), ["new", "old-waiting"])

    def test_fill_template_single_pass(self):
        out = core.fill_template("{{A}} | {{B}} | {{C}}", {"A": "diff adds {{B}}", "B": "secret"})
        self.assertEqual(out, "diff adds {{B}} | secret | {{C}}")


if __name__ == "__main__":
    unittest.main()


class ChangedTestFiles(unittest.TestCase):
    def test_only_plain_test_paths_pass(self):
        paths = ["tests/test_a.py", "tests/sub/test_b.py", "services/test_c.py", "app/x.py", "tests/conftest.py",
                 "tests/../x/test_d.py", "tests/test_e.py; rm -rf /", "tests/test $(id).py", "other/test_f.py",
                 "tests/test_a.py"]
        self.assertEqual(core.changed_test_files(paths), "services/test_c.py tests/sub/test_b.py tests/test_a.py")
        self.assertEqual(core.changed_test_files([]), "")
        self.assertEqual(len(core.changed_test_files([f"tests/test_{i}.py" for i in range(100)]).split()), 40)


LOG_528 = """head=d92e9171a027bdbc5ab0a4cd9fdfa30e9ee36bcf
## pip install
## pytest: test files this PR touches: tests/test_tf_default_tags.py
...                                                                      [100%]
3 passed in 0.21s
pr_tests_exit=0
## pytest: full suite (failures named as they happen; exit code at end)
============================= test session starts ==============================
tests/test_1109_ai.py::test_enroll_checks_key_domain_and_contract FAILED [  2%]
tests/test_b1_proof_of_fix.py::test_export_and_assertions FAILED         [ 12%]
exit=124
"""


LOG_NO_SUITE = """head=d92e9171a027bdbc5ab0a4cd9fdfa30e9ee36bcf
## pip install
## pytest: test files this PR touches: tests/test_tf_default_tags.py
3 passed in 0.21s
pr_tests_exit=0
"""


class TestsJobCost(unittest.TestCase):
    """The tests job is billed by the minute: it must never run the full suite again, nor use
    GitHub-hosted minutes."""

    def _tests_job(self):
        import pathlib
        wf = (pathlib.Path(__file__).resolve().parent.parent / ".github/workflows/review-agent.yml").read_text(encoding="utf-8")
        start = wf.index("\n  tests:\n")
        end = wf.index("\n  review:\n")
        return wf[start:end]

    def test_no_full_suite_and_short_timeouts(self):
        job = self._tests_job()
        self.assertNotIn("pytest tests services", job)
        self.assertNotIn("## pytest: full suite", job)
        self.assertIn("timeout-minutes: 15", job)
        self.assertIn("timeout 780 docker run", job)              # pip 420s + pytest 300s fit inside
        self.assertIn("docker pull", job.split("timeout 780 docker run")[0])   # pull is outside the timed run
        self.assertIn("timeout 420 pip install", job)
        self.assertIn("$files", job)                                     # the PR's own test files still run
        self.assertIn("runs-on: ephemeral-ubuntu-latest", job)       # not GitHub-hosted
        self.assertNotIn("ubuntu-latest\n", job.replace("ephemeral-ubuntu-latest", ""))

    def test_review_does_not_wait_on_tests_forever(self):
        import pathlib
        wf = (pathlib.Path(__file__).resolve().parent.parent / ".github/workflows/review-agent.yml").read_text(encoding="utf-8")
        review = wf[wf.index("\n  review:\n"):]
        self.assertIn("needs: [triage]\n", review)                       # not blocked by a queued tests job
        self.assertIn("python -m agent.runner wait-tests", review)
        self.assertEqual(review.count("TESTS_MATRIX: ${{ needs.triage.outputs.tests_matrix }}"), 2)
        self.assertLess(review.index("wait-tests"), review.index("download-artifact"))
        self.assertIn("python -m agent.runner cancel-left-tests", review)
        self.assertGreater(review.index("cancel-left-tests"), review.index("save-state.sh review"))
        self.assertIn("actions: write", review)

    def test_log_without_full_suite(self):
        t = core.summarize_test_log(LOG_NO_SUITE, "d92e9171a027bdbc5ab0a4cd9fdfa30e9ee36bcf")
        self.assertEqual(t["pr"]["exit"], 0)
        self.assertIsNone(t["suite"])
        lines = core._tests_lines(t)
        self.assertEqual(len(lines), 2)
        self.assertIn("This PR's tests", lines[0])
        self.assertTrue(lines[1].startswith("➖ *Full suite:* not run here"))
        self.assertNotIn("❌", "\n".join(lines))                         # no false "suite failed"
        # A stray exit= line from the PR's own output does not invent a suite result.
        t = core.summarize_test_log(LOG_NO_SUITE + "exit=1\n", "d92e9171a027bdbc5ab0a4cd9fdfa30e9ee36bcf")
        self.assertIsNone(t["suite"])


class SlackLayout(unittest.TestCase):
    def test_test_log_summary(self):
        t = core.summarize_test_log(LOG_528, "d92e9171a027bdbc5ab0a4cd9fdfa30e9ee36bcf")
        self.assertEqual(t["pr"], {"exit": 0, "totals": "3 passed in 0.21s", "files": ["tests/test_tf_default_tags.py"]})
        self.assertEqual(t["suite"]["exit"], 124)
        self.assertEqual(t["suite"]["failed"], ["tests/test_1109_ai.py::test_enroll_checks_key_domain_and_contract",
                                                "tests/test_b1_proof_of_fix.py::test_export_and_assertions"])
        self.assertIsNone(core.summarize_test_log(LOG_528, "other"))      # stale log never shown
        junk = LOG_528.replace("pr_tests_exit=0", "pr_tests_exit=oops").replace("exit=124", "exit=²")
        t = core.summarize_test_log(junk + "pr_tests_exit=\nexit=\n", "d92e9171a027bdbc5ab0a4cd9fdfa30e9ee36bcf")
        self.assertIsNone(t["pr"]["exit"])                                 # the PR's own output can't break it
        self.assertIsNone(t["suite"]["exit"])

    def test_blocks_are_complete_and_within_slack_limits(self):
        item = {"kind": "pr", "number": 528, "reason": "new commits",
                "pr": {"url": "https://github.com/o/r/pull/528", "title": "infra: tags <&>", "author": {"login": "ming"},
                       "headRefOid": "d92e9171a027bdbc5ab0a4cd9fdfa30e9ee36bcf"}}
        long = "x" * 5000
        res = {"verdict": "merge_after_fixes", "slack_context_summary": "", "questions_for_me": ["ok?"],
               "needs_local_verification": ["terraform plan"], "github_review_draft": "LGTM ```x``` " + long,
               "verification": [{"check": f"c{i}", "result": "pass" if i else "fail", "evidence": long} for i in range(40)],
               "findings": [{"severity": s, "title": f"t{i}", "file": "a.py", "line": i, "evidence": long,
                             "suggested_fix": "fix", "verified": i % 2 == 0} for i, s in
                            enumerate(["nit", "major", "minor", "blocker"] * 5)]}
        blocks, fallback = core.review_blocks(item, res, 0.27, (0.8, 3.1), "Dec 2026",
                                              core.summarize_test_log(LOG_528, item["pr"]["headRefOid"]),
                                              "https://github.com/x/report.md", "https://github.com/x/runs/1")
        flat = json.dumps(blocks, ensure_ascii=False)
        self.assertLessEqual(len(blocks), 50)
        for b in blocks:
            self.assertLessEqual(len(b.get("text", {}).get("text", "")), 3000)
        self.assertEqual(blocks[0]["text"]["text"], "🟡 PR #528 · Merge after fixes")
        self.assertIn("<https://github.com/o/r/pull/528|#528 infra: tags &lt;&amp;&gt;>", flat)
        self.assertIn("$0.27* this review · $0.80 this PR · $3.10 in Dec 2026", flat)
        self.assertIn("<https://github.com/x/report.md|Full report>", flat)
        self.assertLess(flat.index("🔴 *t3*"), flat.index("🟡 *t2*"))     # most severe first
        self.assertNotIn("⚪ *t0*", flat)                                 # only the 12 most severe are shown
        self.assertIn("and 8 more in the full report", flat)
        self.assertIn("3 passed in 0.21s", flat)
        self.assertIn("timed out", flat)
        self.assertIn("ʼʼʼx", flat)                                        # can't close the code block early
        self.assertTrue(fallback.startswith("🟡 PR #528"))

    def test_local_report_path_is_plain_text_not_a_broken_link(self):
        item = {"kind": "pr", "number": 738, "reason": "manual request",
                "pr": {"url": "https://github.com/o/r/pull/738", "title": "t", "author": {"login": "ming"},
                       "headRefOid": "47b929ff008e" + "0" * 28}}
        res = {"verdict": "merge_ok", "slack_context_summary": "", "questions_for_me": [], "needs_local_verification": [],
               "github_review_draft": "", "verification": [], "findings": []}
        local = "reports/prs/738/a.md (on the review PC, not in the repo)"
        blocks, _ = core.review_blocks(item, res, 0.29, (0.29, 1.0), "Dec 2026", None, local, "")
        flat = json.dumps(blocks, ensure_ascii=False)
        self.assertIn("Full report: `reports/prs/738/a.md (on the review PC, not in the repo)`", flat)
        self.assertNotIn("|Full report>", flat)                          # no <path|...> that Slack shows as raw text
        blocks, _ = core.review_blocks(item, res, 0.29, (0.29, 1.0), "Dec 2026", None, "a`b<c>.md", "")
        self.assertIn("Full report: `aʼb&lt;c&gt;.md`", json.dumps(blocks, ensure_ascii=False))  # can't end the span
        blocks, _ = core.review_blocks(item, res, 0.29, (0.29, 1.0), "Dec 2026", None, "HTTPS://x/r.md", "")
        self.assertIn("<HTTPS://x/r.md|Full report>", json.dumps(blocks, ensure_ascii=False))
        for empty in ("", None):
            blocks, _ = core.review_blocks(item, res, 0.29, (0.29, 1.0), "Dec 2026", None, empty, "")
            self.assertNotIn("Full report", json.dumps(blocks, ensure_ascii=False))

    def test_record_cost(self):
        led = {}
        self.assertEqual(core.record_cost(led, "2026-12", "pr-1", 0.25), (0.25, 0.25))
        self.assertEqual(core.record_cost(led, "2026-12", "pr-2", None), (0.0, 0.25))
        self.assertEqual(core.record_cost(led, "2026-12", "pr-1", 0.5), (0.75, 0.75))


class Webhook(unittest.TestCase):
    URL = "https://hooks.slack.com/services/T/B/secret"

    def test_posts_blocks_and_never_leaks_the_url(self):
        from agent.slack import Notifier, NoSlack, post_webhook
        import urllib.error
        sent = []

        class Resp:
            def __init__(self, body): self.body = body
            def read(self): return self.body
            def __enter__(self): return self
            def __exit__(self, *a): return False

        def ok(req, timeout):
            sent.append(json.loads(req.data))
            return Resp(b"ok")
        Notifier(NoSlack(), self.URL, ok).dm_me("hi", blocks=[{"type": "divider"}])
        self.assertEqual(sent[0]["blocks"], [{"type": "divider"}])
        self.assertEqual(sent[0]["text"], "hi")

        def gone(req, timeout):
            raise urllib.error.HTTPError(self.URL, 404, "no_service", {}, None)
        with self.assertRaises(SlackError) as cm:
            Notifier(NoSlack(), self.URL, gone).dm_me("hi")
        self.assertNotIn("secret", str(cm.exception))
        with self.assertRaises(SlackError):
            post_webhook("https://evil.example/hook", "hi", ok)

    def test_hardening(self):
        from agent.slack import Notifier, NoSlack, Slack, post_webhook
        import urllib.error
        calls = []

        class Resp:
            def read(self): return b"ok"
            def __enter__(self): return self
            def __exit__(self, *a): return False

        # A pasted line break or space: rejected up front, and the message never shows the path.
        for bad in (self.URL + "\n", self.URL.replace("secret", "sec ret"), "https://hooks.slack.com/x"):
            with self.assertRaises(SlackError) as cm:
                post_webhook(bad, "hi", lambda r, timeout: Resp())
            self.assertNotIn("sec", str(cm.exception).replace("check", ""))
        # Any other exception (with the path in it) becomes a bare type name.
        def boom(req, timeout):
            raise ValueError("URL can't contain control characters. '/services/T/B/secret'")
        with self.assertRaises(SlackError) as cm:
            post_webhook(self.URL, "hi", boom)
        self.assertEqual(str(cm.exception), "webhook: ValueError")
        # Slack rejects the blocks → the text version is still delivered.
        def picky(req, timeout):
            body = json.loads(req.data)
            calls.append(body)
            if "blocks" in body:
                raise urllib.error.HTTPError("u", 400, "bad", {}, None)
            return Resp()
        post_webhook(self.URL, "<!channel> hi <@U1>", picky, blocks=[{"type": "nope"}])
        self.assertEqual(len(calls), 2)
        self.assertNotIn("blocks", calls[1])
        self.assertEqual(calls[1]["text"], "&lt;!channel> hi &lt;@U1>")     # never pings the channel
        # Webhook down but the DM works → no error (the caller would otherwise retry forever).
        class DM(Slack):
            def __init__(self): self.sent = []
            def dm_me(self, text, blocks=None): self.sent.append(text)
        dm = DM()
        Notifier(dm, self.URL, boom).dm_me("x")
        self.assertEqual(dm.sent, ["x"])
