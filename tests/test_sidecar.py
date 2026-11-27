import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))
from omac_herdr import core  # noqa: E402

spec = importlib.util.spec_from_file_location("sidecar", ROOT / "skill/herdr-bridge/scripts/sidecar.py")
sidecar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sidecar)

CLAUDE_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"
LAUNCHER = str(core.launcher_path())


def env(**extra):
    base = {"HERDR_SOCKET_PATH": "/run/herdr.sock", "HERDR_PANE_ID": "w1:p2", "OMAC_HERDR_HARNESS": "claude-code",
            "OMAC_HERDR_LAUNCHER": LAUNCHER, "OMAC_WORKDIR": "/home/dev/repo"}
    base.update(extra)
    return {k: v for k, v in base.items() if v is not None}


class SyncTests(unittest.TestCase):
    """The sidecar is self-contained; its rules must match the plugin's."""

    def test_same_harnesses_and_patterns(self):
        self.assertEqual(set(sidecar.HARNESSES), set(core.HARNESSES))
        for name, (label, pattern) in sidecar.HARNESSES.items():
            self.assertEqual(label, core.HARNESSES[name]["agent"])
            self.assertEqual(pattern, core.HARNESSES[name]["session_re"])
        self.assertEqual(sidecar.SOURCE, core.SOURCE)

    def test_same_resume_argv(self):
        self.assertEqual(sidecar.resume_argv(env(), "claude-code", CLAUDE_ID),
                         core.resume_argv("claude-code", CLAUDE_ID, "/home/dev/repo"))


class SessionReportTests(unittest.TestCase):
    def test_claude_hook_payload(self):
        body = {"session_id": CLAUDE_ID, "hook_event_name": "SessionStart", "source": "startup",
                "transcript_path": "/x", "cwd": "/y"}
        status, resp, params = sidecar.session_report(env(), body)
        self.assertEqual(status, 200)
        self.assertEqual(params["pane_id"], "w1:p2")
        self.assertEqual(params["source"], "custom:omac-herdr")
        self.assertEqual(params["agent"], "claude")
        self.assertEqual(params["resume_argv"][2:6], ["resume", "--harness", "claude-code", "--session"])

    def test_request_cannot_choose_pane_source_or_command(self):
        body = {"session_id": CLAUDE_ID, "pane_id": "w9:p9", "source": "herdr:claude", "agent": "x",
                "resume_argv": ["sh", "-c", "evil"], "harness": "opencode"}
        _, _, params = sidecar.session_report(env(), body)
        self.assertEqual(params["pane_id"], "w1:p2")
        self.assertEqual(params["source"], "custom:omac-herdr")
        self.assertEqual(params["agent"], "claude")           # trusted harness wins over the claim
        self.assertEqual(params["resume_argv"][0], "python3")

    def test_invalid_ids_rejected(self):
        for sid in ("", "ses_abc", "../../etc", CLAUDE_ID + "'", 42, None):
            status, _, params = sidecar.session_report(env(), {"session_id": sid})
            self.assertEqual(status, 400, sid)
            self.assertIsNone(params)

    def test_no_herdr_is_noop(self):
        status, _, params = sidecar.session_report(env(HERDR_SOCKET_PATH=None), {"session_id": CLAUDE_ID})
        self.assertEqual((status, params), (204, None))

    def test_untrusted_harness_only_when_launcher_absent(self):
        e = env(OMAC_HERDR_HARNESS=None, OMAC_HERDR_LAUNCHER=None)
        status, _, params = sidecar.session_report(e, {"session_id": "ses_abc1", "harness": "opencode"})
        self.assertEqual(status, 200)
        self.assertEqual(params["agent"], "opencode")
        self.assertNotIn("resume_argv", params)            # no launcher -> no resume command at all
        status, _, _ = sidecar.session_report(e, {"session_id": "ses_abc1", "harness": "bash"})
        self.assertEqual(status, 400)

    def test_bad_launcher_means_no_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "evil.sh"
            fake.write_text("")
            for value in (str(fake), "plugin/launch.py", "/nonexistent/plugin/launch.py"):
                _, resp, params = sidecar.session_report(env(OMAC_HERDR_LAUNCHER=value), {"session_id": CLAUDE_ID})
                self.assertNotIn("resume_argv", params, value)
                self.assertFalse(resp["resume"])

    def test_workdir_with_quote_means_no_resume(self):
        _, _, params = sidecar.session_report(env(OMAC_WORKDIR="/home/dev/it's"), {"session_id": CLAUDE_ID})
        self.assertNotIn("resume_argv", params)


class CoreModeTests(unittest.TestCase):
    def env(self, **extra):
        base = {"OMAC_HERDR_FRONTEND": "core", "HC_TERMINAL_ID": "t12", "OMAC_HERDR_HARNESS": "claude-code",
                "OMAC_WORKDIR": "/home/dev/repo"}
        base.update(extra)
        return {k: v for k, v in base.items() if v is not None}

    def test_stores_validated_record_only(self):
        status, _, record = sidecar.core_record(self.env(), {"session_id": CLAUDE_ID, "terminal": "t1",
                                                             "workdir": "/evil", "harness": "opencode"})
        self.assertEqual(status, 202)
        self.assertEqual(record, {"harness": "claude-code", "session_id": CLAUDE_ID, "workdir": "/home/dev/repo",
                                  "terminal": "t12"})

    def test_rejects(self):
        self.assertEqual(sidecar.core_record(self.env(), {"session_id": "nope"})[0], 400)
        self.assertEqual(sidecar.core_record(self.env(HC_TERMINAL_ID="../x"), {"session_id": CLAUDE_ID})[0], 204)
        self.assertEqual(sidecar.core_record(self.env(HC_TERMINAL_ID=None), {"session_id": CLAUDE_ID})[0], 204)

    def test_store_writes_private_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = self.env(OMAC_HERDR_STATE_DIR=tmp)
            _, _, record = sidecar.core_record(env, {"session_id": CLAUDE_ID})
            self.assertTrue(sidecar.store_core_record(env, record))
            path = Path(tmp) / "sessions" / "core-t12.json"
            self.assertEqual(json.loads(path.read_text())["session_id"], CLAUDE_ID)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)


class RetryTests(unittest.TestCase):
    def call_failing(self, codes):
        calls = []

        def call(method, params):
            calls.append(method)
            if codes:
                raise RuntimeError({"code": codes.pop(0)})
            return {}
        return call, calls

    def test_retries_until_agent_detected(self):
        call, calls = self.call_failing(["resume_not_accepted", "resume_not_accepted"])
        self.assertTrue(sidecar.report_with_retry(call, {"pane_id": "w1:p1"}, attempts=5, sleep=lambda _: None))
        self.assertEqual(len(calls), 3)

    def test_gives_up(self):
        call, calls = self.call_failing(["resume_not_accepted"] * 10)
        self.assertFalse(sidecar.report_with_retry(call, {"pane_id": "w1:p1"}, attempts=3, sleep=lambda _: None))
        self.assertEqual(len(calls), 3)

    def test_no_retry_on_other_errors(self):
        call, calls = self.call_failing(["invalid_params"])
        self.assertFalse(sidecar.report_with_retry(call, {"pane_id": "w1:p1"}, attempts=5, sleep=lambda _: None))
        self.assertEqual(len(calls), 1)

    def test_never_takes_lifecycle_authority(self):
        call, calls = self.call_failing([])
        sidecar.report_with_retry(call, {"pane_id": "w1:p1"}, sleep=lambda _: None)
        self.assertEqual(calls, ["pane.report_agent_session"])

    def test_follows_moved_pane_by_terminal(self):
        sent = []

        def call(method, params):
            if method == "pane.list":
                return {"panes": [{"pane_id": "w1:p2", "terminal_id": "term_other"},
                                  {"pane_id": "w3:p1", "terminal_id": "term_ours"}]}
            sent.append(params["pane_id"])
            return {}
        self.assertTrue(sidecar.report_with_retry(call, {"pane_id": "w1:p2"}, terminal="term_ours",
                                                  sleep=lambda _: None))
        self.assertEqual(sent, ["w3:p1"])          # never the stale launch-time id

    def test_gone_terminal_reports_nothing(self):
        sent = []

        def call(method, params):
            if method == "pane.list":
                return {"panes": [{"pane_id": "w1:p2", "terminal_id": "term_other"}]}
            sent.append(params)
            return {}
        self.assertFalse(sidecar.report_with_retry(call, {"pane_id": "w1:p2"}, terminal="term_gone",
                                                   sleep=lambda _: None))
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
