import datetime
import importlib.util
import json
import os
import tempfile
import time
import threading
import unittest
from unittest import mock
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")

spec = importlib.util.spec_from_file_location("daemon", os.path.join(HERE, "..", "daemon", "ai-usage-daemon.py"))
daemon = importlib.util.module_from_spec(spec)
spec.loader.exec_module(daemon)


class FakeProc:
    def __init__(self, returncode, stdout=b"", stderr=b""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class ConfigTests(unittest.TestCase):
    def test_defaults_when_missing(self):
        cfg = daemon.load_config(os.path.join(tempfile.mkdtemp(), "nope.json"))
        self.assertEqual(cfg["openrouter"]["interval"], 60)
        self.assertTrue(cfg["claude"]["enabled"])

    def test_merge(self):
        path = os.path.join(tempfile.mkdtemp(), "config.json")
        with open(path, "w") as fh:
            json.dump({"openrouter": {"key_ref": "op://V/I/F"}, "claude": {"enabled": False}}, fh)
        cfg = daemon.load_config(path)
        self.assertEqual(cfg["openrouter"]["key_ref"], "op://V/I/F")
        self.assertEqual(cfg["openrouter"]["interval"], 60)
        self.assertFalse(cfg["claude"]["enabled"])

    def test_example_config_is_valid(self):
        cfg = daemon.load_config(os.path.join(HERE, "..", "config.example.json"))
        self.assertTrue(cfg["openrouter"]["key_ref"].startswith("op://"))


class SecretTests(unittest.TestCase):
    def test_unconfigured_and_bad_shape(self):
        with self.assertRaises(daemon.SourceError) as ctx:
            daemon.resolve_secret("")
        self.assertIn("No 1Password reference", str(ctx.exception))
        for ref in ("sk-or-v1-abc", "op://Vault/Item"):
            with self.assertRaises(daemon.SourceError):
                daemon.resolve_secret(ref)

    def test_success(self):
        with mock.patch.object(daemon, "find_executable", return_value="/fake/op"), \
                mock.patch.object(daemon.subprocess, "run", return_value=FakeProc(0, b"sk-or-v1-abc\n")) as run:
            self.assertEqual(daemon.resolve_secret("op://V/I/F"), "sk-or-v1-abc")
        self.assertEqual(run.call_args[0][0], ["/fake/op", "read", "--no-newline", "op://V/I/F"])

    def test_classification(self):
        cases = [
            (b"[ERROR] 2026/09/10 10:00:00 You are not currently signed in.\n", "not signed in", "Sign in"),
            (b"[ERROR] 2026/09/10 10:00:00 \"X\" isn't an item in the \"V\" vault.\n", "isn't an item", "Check openrouter.key_ref"),
            (b"[ERROR] 2026/09/10 10:00:00 authorization prompt dismissed\n", "denied or dismissed", "Approve"),
            (b"[ERROR] 2026/09/10 10:00:00 connecting to desktop app: refused\n", "cannot reach", "Open 1Password"),
        ]
        for stderr, msg, action in cases:
            with mock.patch.object(daemon, "find_executable", return_value="/fake/op"), \
                    mock.patch.object(daemon.subprocess, "run", return_value=FakeProc(1, b"", stderr)):
                with self.assertRaises(daemon.SourceError) as ctx:
                    daemon.resolve_secret("op://V/I/F")
            self.assertIn(msg, str(ctx.exception), stderr)
            self.assertTrue(any(action in text for text, _ in ctx.exception.actions), stderr)

    def test_timeout(self):
        with mock.patch.object(daemon, "find_executable", return_value="/fake/op"), \
                mock.patch.object(daemon.subprocess, "run", side_effect=daemon.subprocess.TimeoutExpired("op", 20)):
            with self.assertRaises(daemon.SourceError) as ctx:
                daemon.resolve_secret("op://V/I/F")
        self.assertIn("did not answer", str(ctx.exception))


class BurnRateTests(unittest.TestCase):
    def test_windows(self):
        now = 200000
        history = [[now - 90000, 100, 10], [now - 86400, 100, 12], [now - 3600, 100, 20], [now, 100, 21]]
        rates = {label: (used, covered) for label, used, covered in daemon.burn_rates(history, now)}
        self.assertEqual(rates["1h"], (1, 3600))
        self.assertEqual(rates["24h"], (9, 86400))
        self.assertEqual(rates["7d"], (11, 90000))

    def test_short_coverage(self):
        rates = daemon.burn_rates([[940, 1, 1], [1000, 1, 2]], 1000)
        self.assertTrue(all(used is None for _, used, _ in rates))


class NoKeychainMixin:
    """Keeps the developer's own keychain out of the source tests."""

    def ignore_keychain(self):
        patcher = mock.patch.object(daemon, "keychain_read", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)


class OpenRouterSourceTests(NoKeychainMixin, unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.mkdtemp()
        self.cfg = daemon.load_config("/nonexistent")
        self.cfg["openrouter"]["key_ref"] = "op://V/I/F"
        self.ignore_keychain()

    def test_resolves_key_once_and_polls(self):
        src = daemon.OpenRouterSource(self.cfg, self.data_dir)
        with mock.patch.object(daemon, "resolve_secret", return_value="k") as resolve, \
                mock.patch.object(daemon, "fetch_credits", return_value=(100.0, 90.0)), \
                mock.patch.object(daemon, "fetch_keys", return_value=[{"hash": "h", "usage_daily": 1}]) as keys:
            data = src.poll(1_700_000_000)
            src.poll(1_700_000_060)
        self.assertEqual(resolve.call_count, 1)
        self.assertEqual(keys.call_count, 1)  # cached for KEYS_REFRESH_SECONDS
        self.assertEqual(data["total_credits"], 100.0)
        self.assertEqual(data["keys"][0]["hash"], "h")
        self.assertTrue(os.path.exists(src.history_file))
        self.assertEqual(len(src.history), 2)

    def test_auth_failure_drops_key(self):
        src = daemon.OpenRouterSource(self.cfg, self.data_dir)
        with mock.patch.object(daemon, "resolve_secret", return_value="k") as resolve, \
                mock.patch.object(daemon, "fetch_credits", side_effect=daemon.SourceError("HTTP 401", auth=True)):
            with self.assertRaises(daemon.SourceError):
                src.poll(1_700_000_000)
            self.assertIsNone(src.key)
            with self.assertRaises(daemon.SourceError):
                src.poll(1_700_000_060)
        self.assertEqual(resolve.call_count, 2)

    def test_key_ref_change_is_picked_up_without_restart(self):
        path = os.path.join(self.data_dir, "config.json")
        with open(path, "w") as fh:
            json.dump({"openrouter": {"key_ref": "op://V/I/old"}}, fh)
        src = daemon.OpenRouterSource(daemon.load_config(path), self.data_dir, config_path=path)
        with mock.patch.object(daemon, "resolve_secret", side_effect=daemon.SourceError("no such field")) as resolve:
            with self.assertRaises(daemon.SourceError):
                src.poll(1_700_000_000)
        self.assertEqual(resolve.call_args[0][0], "op://V/I/old")
        with open(path, "w") as fh:
            json.dump({"openrouter": {"key_ref": "op://V/I/new"}}, fh)
        with mock.patch.object(daemon, "resolve_secret", return_value="k") as resolve, \
                mock.patch.object(daemon, "fetch_credits", return_value=(1.0, 0.0)), \
                mock.patch.object(daemon, "fetch_keys", return_value=[]), \
                mock.patch.object(daemon, "log"):
            src.poll(1_700_000_060)
        self.assertEqual(resolve.call_args[0][0], "op://V/I/new")

    def test_history_survives_restart(self):
        src = daemon.OpenRouterSource(self.cfg, self.data_dir)
        with mock.patch.object(daemon, "resolve_secret", return_value="k"), \
                mock.patch.object(daemon, "fetch_credits", return_value=(100.0, 90.0)), \
                mock.patch.object(daemon, "fetch_keys", return_value=[]):
            src.poll(1_700_000_000)
        again = daemon.OpenRouterSource(self.cfg, self.data_dir)
        self.assertEqual(again.history, [[1_700_000_000, 100.0, 90.0]])

    def test_poll_reports_spend_since_midnight(self):
        src = daemon.OpenRouterSource(self.cfg, self.data_dir)
        now = time.time()
        src.history = [[int(daemon.local_midnight(now)) - 60, 100.0, 80.0]]
        with mock.patch.object(daemon, "resolve_secret", return_value="k"), \
                mock.patch.object(daemon, "fetch_credits", return_value=(100.0, 90.0)), \
                mock.patch.object(daemon, "fetch_keys", return_value=[]):
            data = src.poll(now)
        self.assertAlmostEqual(data["used_today"], 10.0)

    def test_used_today_is_none_before_the_first_full_day(self):
        src = daemon.OpenRouterSource(self.cfg, self.data_dir)
        now = time.time()
        src.history = [[int(now) - 5, 100.0, 89.0]]
        with mock.patch.object(daemon, "resolve_secret", return_value="k"), \
                mock.patch.object(daemon, "fetch_credits", return_value=(100.0, 90.0)), \
                mock.patch.object(daemon, "fetch_keys", return_value=[]):
            data = src.poll(now)
        self.assertIsNone(data["used_today"])


class KeychainKeyTests(NoKeychainMixin, unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.mkdtemp()
        self.cfg = daemon.load_config("/nonexistent")
        self.cfg["openrouter"]["key_ref"] = "op://V/I/F"

    def source(self):
        return daemon.OpenRouterSource(self.cfg, self.data_dir)

    def test_cached_key_skips_op(self):
        src = self.source()
        with mock.patch.object(daemon, "keychain_read", return_value="cached-key"), \
                mock.patch.object(daemon, "resolve_secret") as resolve, \
                mock.patch.object(daemon, "log"):
            src.ensure_key()
        resolve.assert_not_called()
        self.assertEqual(src.key, "cached-key")
        self.assertEqual(src.key_source, "keychain")

    def test_op_runs_when_the_keychain_is_empty(self):
        src = self.source()
        self.ignore_keychain()
        with mock.patch.object(daemon, "resolve_secret", return_value="op-key"), \
                mock.patch.object(daemon, "log"):
            src.ensure_key()
        self.assertEqual(src.key, "op-key")
        self.assertEqual(src.key_source, "op")

    def test_auth_failure_drops_the_cached_key(self):
        src = self.source()
        with mock.patch.object(daemon, "keychain_read", return_value="stale-key"), \
                mock.patch.object(daemon, "keychain_delete") as delete, \
                mock.patch.object(daemon, "fetch_credits",
                                  side_effect=daemon.SourceError("HTTP 401", auth=True)), \
                mock.patch.object(daemon, "log"):
            with self.assertRaises(daemon.SourceError):
                src.poll(1_700_000_000)
        delete.assert_called_once()
        self.assertIsNone(src.key)
        self.assertIsNone(src.key_source)

    def test_auth_failure_keeps_the_keychain_when_op_supplied_the_key(self):
        src = self.source()
        self.ignore_keychain()
        with mock.patch.object(daemon, "keychain_delete") as delete, \
                mock.patch.object(daemon, "resolve_secret", return_value="op-key"), \
                mock.patch.object(daemon, "fetch_credits",
                                  side_effect=daemon.SourceError("HTTP 401", auth=True)), \
                mock.patch.object(daemon, "log"):
            with self.assertRaises(daemon.SourceError):
                src.poll(1_700_000_000)
        delete.assert_not_called()

    def test_op_failure_suggests_storing_the_key(self):
        src = self.source()
        self.ignore_keychain()
        with mock.patch.object(daemon, "resolve_secret",
                               side_effect=daemon.SourceError("1Password: not signed in")), \
                mock.patch.object(daemon, "log"):
            with self.assertRaises(daemon.SourceError) as caught:
                src.ensure_key()
        self.assertIn("--store-key", str(caught.exception.actions[-1]))

    def test_store_key_writes_what_op_returned(self):
        with mock.patch.object(daemon, "resolve_secret", return_value="fresh-key"), \
                mock.patch.object(daemon, "keychain_write") as write, \
                mock.patch.object(daemon, "log"):
            self.assertEqual(daemon.store_key(self.cfg), 0)
        write.assert_called_once_with("fresh-key")

    def test_store_key_reports_a_failure(self):
        with mock.patch.object(daemon, "resolve_secret",
                               side_effect=daemon.SourceError("1Password: not signed in")), \
                mock.patch.object(daemon, "keychain_write") as write, \
                mock.patch.object(daemon, "log"):
            self.assertEqual(daemon.store_key(self.cfg), 1)
        write.assert_not_called()

    def test_write_then_read_round_trip(self):
        with mock.patch.object(daemon.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stderr=b"")
            daemon.keychain_write("abc")
        self.assertEqual(run.call_args[1]["input"], b"abc\nabc\n")
        self.assertNotIn("abc", " ".join(run.call_args[0][0]))


class SpendSinceTests(unittest.TestCase):
    def test_delta_from_the_last_sample_at_or_before_the_cutoff(self):
        history = [[100, 50.0, 10.0], [200, 50.0, 12.0], [300, 50.0, 18.0]]
        self.assertAlmostEqual(daemon.spend_since(history, 200), 6.0)
        self.assertAlmostEqual(daemon.spend_since(history, 250), 6.0)
        self.assertAlmostEqual(daemon.spend_since(history, 100), 8.0)

    def test_none_when_history_starts_after_the_cutoff(self):
        self.assertIsNone(daemon.spend_since([], 100))
        self.assertIsNone(daemon.spend_since([[200, 50.0, 12.0]], 100))

    def test_local_midnight_is_the_start_of_today(self):
        now = time.time()
        midnight = daemon.local_midnight(now)
        t = time.localtime(midnight)
        self.assertEqual((t.tm_hour, t.tm_min, t.tm_sec), (0, 0, 0))
        self.assertLessEqual(midnight, now)
        self.assertLess(now - midnight, 86400 + 3600)


class ClaudeSourceTests(unittest.TestCase):
    def test_fixture_json(self):
        cfg = daemon.load_config("/nonexistent")
        with mock.patch.dict(os.environ, {"CLAUDE_USAGE_FIXTURE": os.path.join(FIXTURES, "claude-usage.json")}):
            src = daemon.ClaudeSource(cfg, tempfile.mkdtemp())
        data = src.poll(0)
        self.assertEqual(data["session"]["label"], "Current session")
        self.assertEqual([w["label"] for w in data["weekly"]], ["all models", "Fable"])
        self.assertNotIn("\x1b", json.dumps(data))
        self.assertFalse(any(x.startswith("Approximate") for x in data["extra"]))

    def test_parse_errors(self):
        with self.assertRaises(daemon.SourceError):
            daemon.parse_usage("Please run /login\n")
        with self.assertRaises(daemon.SourceError):
            daemon.extract_result('{"is_error": true, "result": "Not logged in"}')

    def test_run_claude_command(self):
        cfg = daemon.load_config("/nonexistent")
        cfg["claude"]["claude_path"] = "/fake/claude"
        src = daemon.ClaudeSource(cfg, tempfile.mkdtemp())
        proc = FakeProc(0, b'{"is_error":false,"result":"Current session: 1% used"}\n\x1b[?2004l')
        with mock.patch.object(daemon.os, "access", return_value=True), \
                mock.patch.object(daemon.subprocess, "run", return_value=proc) as run, \
                mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertEqual(src.poll(0)["session"]["percent"], 1)
        self.assertEqual(run.call_args[0][0], ["/fake/claude", "-p", "/usage", "--output-format", "json"])
        self.assertNotIn("CLAUDECODE", run.call_args[1]["env"])
        self.assertEqual(run.call_args[1]["cwd"], src.work_dir)
        self.assertTrue(os.path.isdir(src.work_dir))


LA = "America/Los_Angeles"


class ParseResetTests(unittest.TestCase):
    def at(self, *args):
        return datetime.datetime(*args, tzinfo=ZoneInfo(LA)).timestamp()

    def fields(self, ts):
        got = datetime.datetime.fromtimestamp(ts, ZoneInfo(LA))
        return (got.year, got.month, got.day, got.hour, got.minute)

    def test_hour_only(self):
        ts = daemon.parse_reset("Sep 26 at 10am", LA, self.at(2026, 9, 20, 12, 0))
        self.assertEqual(self.fields(ts), (2026, 9, 26, 10, 0))

    def test_hour_and_minute(self):
        ts = daemon.parse_reset("Sep 30 at 6:10pm", LA, self.at(2026, 9, 30, 13, 0))
        self.assertEqual(self.fields(ts), (2026, 9, 30, 18, 10))

    def test_single_digit_day(self):
        ts = daemon.parse_reset("Oct 1 at 12pm", LA, self.at(2026, 9, 30, 13, 0))
        self.assertEqual(self.fields(ts), (2026, 10, 1, 12, 0))

    def test_year_closest_to_now_across_the_boundary(self):
        ts = daemon.parse_reset("Jan 2 at 10am", LA, self.at(2026, 12, 30, 9, 0))
        self.assertEqual(self.fields(ts)[0], 2027)

    def test_leap_day_skips_the_years_without_one(self):
        ts = daemon.parse_reset("Feb 29 at 10am", LA, self.at(2028, 2, 25, 9, 0))
        self.assertEqual(self.fields(ts), (2028, 2, 29, 10, 0))

    def test_unparseable(self):
        self.assertIsNone(daemon.parse_reset("", LA))
        self.assertIsNone(daemon.parse_reset("sometime soon", LA))

    def test_missing_zone_falls_back_to_local(self):
        self.assertIsNotNone(daemon.parse_reset("Sep 26 at 10am", ""))
        self.assertIsNotNone(daemon.parse_reset("Sep 26 at 10am", "Not/AZone"))

    def test_parse_usage_attaches_the_timestamp(self):
        usage = daemon.parse_usage("Current session: 5% used · resets Sep 26 at 10am (America/Los_Angeles)")
        self.assertIsNotNone(usage["session"]["reset_ts"])


class ParseLimitTests(unittest.TestCase):
    ALL = ("Current week (all models): 63% used \u00b7 day 7 of 7 "
           "\u00b7 resets Dec 12 at 9am (America/Los_Angeles)")
    FABLE = "Current week (Fable): 42% used \u00b7 resets Dec 12 at 9am (America/Los_Angeles)"

    def test_day_segment_before_the_reset(self):
        got = daemon.parse_limit(self.ALL)
        self.assertEqual(got["label"], "all models")
        self.assertEqual(got["percent"], 63)
        self.assertEqual((got["day"], got["days"]), (7, 7))
        self.assertEqual(got["reset"], "Dec 12 at 9am")
        self.assertEqual(got["tz"], "America/Los_Angeles")
        self.assertIsNotNone(got["reset_ts"])

    def test_no_day_segment(self):
        got = daemon.parse_limit(self.FABLE)
        self.assertEqual((got["label"], got["percent"]), ("Fable", 42))
        self.assertEqual((got["day"], got["days"]), (None, None))
        self.assertEqual(got["reset"], "Dec 12 at 9am")

    def test_unknown_segment_is_skipped(self):
        line = ("Current week (all models): 50% used \u00b7 day 3 of 7 "
                "\u00b7 something new \u00b7 resets Dec 12 at 9am (America/Los_Angeles)")
        got = daemon.parse_limit(line)
        self.assertEqual(got["percent"], 50)
        self.assertEqual(got["reset"], "Dec 12 at 9am")

    def test_no_segments_at_all(self):
        got = daemon.parse_limit("Current week (all models): 5% used")
        self.assertEqual((got["percent"], got["reset"], got["tz"]), (5, "", ""))
        self.assertIsNone(got["reset_ts"])

    def test_session_scope(self):
        got = daemon.parse_limit("Current session: 9% used \u00b7 resets Dec 11 at 2pm (America/Los_Angeles)")
        self.assertEqual(got["scope"], "session")
        self.assertEqual(got["label"], "Current session")

    def test_other_lines_do_not_match(self):
        self.assertIsNone(daemon.parse_limit("You are currently using your subscription"))
        self.assertIsNone(daemon.parse_limit("Last 7d \u00b7 5341 requests \u00b7 11 sessions"))

    def test_parse_usage_keeps_both_weekly_limits(self):
        usage = daemon.parse_usage("%s\n%s\n" % (self.ALL, self.FABLE))
        self.assertIsNone(usage["session"])
        self.assertEqual([(w["label"], w["percent"]) for w in usage["weekly"]],
                         [("all models", 63), ("Fable", 42)])
        self.assertNotIn("scope", usage["weekly"][0])


class WeeklyResetTests(unittest.TestCase):
    def test_newest_drop_per_label(self):
        history = [
            [10, 5, [["all models", 80], ["Fable", 10]]],
            [20, 6, [["all models", 90], ["Fable", 20]]],
            [30, 7, [["all models", 3], ["Fable", 25]]],
            [40, 8, [["all models", 9], ["Fable", 4]]],
        ]
        self.assertEqual(daemon.last_weekly_resets(history), {
            "all models": {"percent": 90, "reset_ts": 30},
            "Fable": {"percent": 25, "reset_ts": 40},
        })

    def test_empty_without_a_drop(self):
        self.assertEqual(daemon.last_weekly_resets([]), {})
        self.assertEqual(daemon.last_weekly_resets([[10, 5, [["all models", 3]]],
                                                    [20, 6, [["all models", 9]]]]), {})


class ClaudeHistoryTests(unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.mkdtemp()
        self.cfg = daemon.load_config("/nonexistent")

    def source(self):
        with mock.patch.dict(os.environ, {"CLAUDE_USAGE_FIXTURE": os.path.join(FIXTURES, "claude-usage.json")}):
            return daemon.ClaudeSource(self.cfg, self.data_dir)

    def test_every_poll_is_recorded_and_survives_restart(self):
        src = self.source()
        src.poll(1_700_000_000)
        src.poll(1_700_000_060)
        again = self.source()
        self.assertEqual(len(again.history), 2)
        ts, session, weekly = again.history[0]
        self.assertEqual(ts, 1_700_000_000)
        self.assertEqual(session, 82)
        self.assertEqual(weekly, [["all models", 9], ["Fable", 7]])
        self.assertTrue(os.path.exists(os.path.join(self.data_dir, "claude-history.json")))

    def test_old_samples_are_dropped(self):
        src = self.source()
        src.history = [[1_700_000_000 - daemon.HISTORY_KEEP_SECONDS - 1, 5, []]]
        src.poll(1_700_000_000)
        self.assertEqual([h[0] for h in src.history], [1_700_000_000])

    def test_last_session_reset_finds_the_newest_drop(self):
        history = [[10, 5, []], [20, 40, []], [30, 2, []], [40, 9, []], [50, 20, []]]
        self.assertEqual(daemon.last_session_reset(history), {"percent": 40, "reset_ts": 30})

    def test_last_session_reset_is_none_without_a_drop(self):
        self.assertIsNone(daemon.last_session_reset([]))
        self.assertIsNone(daemon.last_session_reset([[10, 5, []], [20, 9, []]]))

    def test_poll_reports_the_weekly_resets(self):
        src = self.source()
        src.history = [[1_699_999_000, 5, [["all models", 70]]],
                       [1_699_999_060, 6, [["all models", 2]]]]
        data = src.poll(1_700_000_000)
        self.assertEqual(data["weekly_resets"],
                         {"all models": {"percent": 70, "reset_ts": 1_699_999_060}})

    def test_poll_reports_the_last_reset(self):
        src = self.source()
        src.history = [[1_699_999_000, 77, []], [1_699_999_060, 3, []]]
        data = src.poll(1_700_000_000)
        self.assertEqual(data["last_session"], {"percent": 77, "reset_ts": 1_699_999_060})


class FakeSource:
    name = "fake"
    interval = 60

    def __init__(self, results):
        self.results = list(results)

    def poll(self, now):
        result = self.results.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.data_dir = tempfile.mkdtemp()
        self.stop = threading.Event()
        quiet = mock.patch.object(daemon, "log")
        quiet.start()
        self.addCleanup(quiet.stop)

    def snapshot(self):
        with open(os.path.join(self.data_dir, "fake.json")) as fh:
            return json.load(fh)

    def test_success_then_failure_keeps_data(self):
        src = FakeSource([{"v": 1}, daemon.SourceError("boom", [("Fix it", {"href": "x"})])])
        w = daemon.Worker(src, self.data_dir, self.stop)
        self.assertTrue(w.poll_once())
        snap = self.snapshot()
        self.assertTrue(snap["ok"])
        self.assertEqual(snap["data"], {"v": 1})
        self.assertFalse(w.poll_once())
        snap = self.snapshot()
        self.assertFalse(snap["ok"])
        self.assertEqual(snap["error"], "boom")
        self.assertEqual(snap["actions"], [["Fix it", {"href": "x"}]])
        self.assertEqual(snap["data"], {"v": 1})  # last good data retained
        self.assertEqual(snap["fetched_at"], snap["fetched_at"])

    def test_previous_snapshot_reloaded(self):
        src = FakeSource([{"v": 1}])
        daemon.Worker(src, self.data_dir, self.stop).poll_once()
        w2 = daemon.Worker(FakeSource([daemon.SourceError("down")]), self.data_dir, self.stop)
        w2.poll_once()
        self.assertEqual(self.snapshot()["data"], {"v": 1})

    def test_unexpected_exception_does_not_kill_worker(self):
        w = daemon.Worker(FakeSource([RuntimeError("bad")]), self.data_dir, self.stop)
        self.assertFalse(w.poll_once())
        self.assertIn("RuntimeError: bad", self.snapshot()["error"])

    def test_backoff(self):
        w = daemon.Worker(FakeSource([]), self.data_dir, self.stop)
        self.assertEqual(w.next_delay(True), 60)
        w.failures = 1
        self.assertEqual(w.next_delay(False), 15)
        w.failures = 3
        self.assertEqual(w.next_delay(False), 60)
        w.failures = 99
        self.assertEqual(w.next_delay(False), 60)  # capped at the interval

    def test_trigger_file_breaks_wait(self):
        src = FakeSource([{"v": 1}, {"v": 2}])
        w = daemon.Worker(src, self.data_dir, self.stop)
        open(w.trigger_file, "w").close()
        t = threading.Thread(target=w.run, daemon=True)
        t.start()
        t.join(3)
        # First poll, trigger consumed immediately, second poll, then waiting on the interval.
        self.assertEqual(self.snapshot()["data"], {"v": 2})
        self.assertFalse(os.path.exists(w.trigger_file))
        self.stop.set()
        t.join(3)
        self.assertFalse(t.is_alive())


if __name__ == "__main__":
    unittest.main()
