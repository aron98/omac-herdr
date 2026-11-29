import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))

from omac_herdr import relay  # noqa: E402

NET_LABELS = ["Allow once", "Allow for this session (this host)", "Allow for this session (*.example.org)",
              "Allow permanently (this host)", "Allow permanently (*.example.org)", "Deny once",
              "Deny for this session (this host)", "Deny for this session (*.example.org)",
              "Deny permanently (this host)", "Deny permanently (*.example.org)", "Explain more"]


class ZenityParseTests(unittest.TestCase):
    def test_network_list(self):
        # Shape from omac internal/netprompt/prompt.go chooseZenityArgs.
        argv = ["--list", "--no-markup", "--title", "omac: network access", "--text", "reach example.org:443",
                "--column", "Choice", "--width", "520", "--height", "640", *NET_LABELS]
        d = relay.parse_zenity(argv)
        self.assertEqual(d.kind, "list")
        self.assertEqual(d.labels, NET_LABELS)
        self.assertEqual(d.default, "Deny once")
        self.assertEqual(d.title, "omac: network access")

    def test_approval_radiolist(self):
        # Shape from omac internal/netprompt/operation.go zenityChoiceArgs.
        labels = ["Allow once", "Allow for this session", "Allow always (this endpoint of this skill)", "Deny",
                  "Deny everything from this skill for this session"]
        pairs = []
        for label in labels:
            pairs += ["TRUE" if label == "Deny" else "FALSE", label]
        argv = ["--list", "--radiolist", "--title", "omac: skill approval", "--text", "POST /send &amp; more",
                "--column", "", "--column", "Decision", "--width", "520", "--height", "640", *pairs]
        d = relay.parse_zenity(argv)
        self.assertEqual(d.kind, "radiolist")
        self.assertEqual(d.labels, labels)
        self.assertEqual(d.default, "Deny")
        self.assertEqual(d.text, "POST /send & more")

    def test_label_that_looks_like_flag_value(self):
        argv = ["--list", "--title", "t", "--column", "Choice", "--text", "x", "--width", "1", "a", "TRUE"]
        self.assertEqual(relay.parse_zenity(argv).labels, ["a", "TRUE"])

    def test_rejects_unknown_shapes(self):
        for argv in (["--notification", "--text", "x"], ["--info", "--text", "x"], ["--list"],
                     ["--list", "--radiolist", "--column", "", "MAYBE", "x"],
                     ["--list", "--radiolist", "TRUE"], ["--list", "--checklist", "TRUE", "a"],
                     ["--list", "a", "a"], ["--list", "--title"]):
            self.assertIsNone(relay.parse_zenity(argv), argv)


class OsascriptTests(unittest.TestCase):
    def test_choose_from_list(self):
        script = ('choose from list {"Allow once", "Deny once"} with title "omac: network access" '
                  'with prompt "x" default items {"Deny once"}')
        self.assertEqual(relay.osascript_choice_title(["-e", script]), "omac: network access")

    def test_other_scripts_pass_through(self):
        self.assertIsNone(relay.osascript_choice_title(["-e", 'display notification "x"']))
        self.assertIsNone(relay.osascript_choice_title(["-l", "JavaScript", "-e", "x"]))
        self.assertIsNone(relay.osascript_choice_title([]))


class FindRealTests(unittest.TestCase):
    def test_skips_relay_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            own, other = Path(tmp) / "relay", Path(tmp) / "bin"
            for d in (own, other):
                d.mkdir()
                exe = d / "zenity"
                exe.write_text("#!/bin/sh\n")
                exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
            old = os.environ["PATH"]
            os.environ["PATH"] = f"{own}:{other}"
            try:
                self.assertEqual(relay.find_real("zenity", own), str(other / "zenity"))
                os.environ["PATH"] = str(own)
                self.assertIsNone(relay.find_real("zenity", own))
            finally:
                os.environ["PATH"] = old


class FailClosedTests(unittest.TestCase):
    def test_no_herdr_socket_denies(self):
        old = os.environ.pop("HERDR_SOCKET_PATH", None)
        try:
            argv = ["--list", "--column", "Choice", *NET_LABELS]
            self.assertEqual(relay.zenity_main(argv, Path("/nonexistent")), 1)
        finally:
            if old is not None:
                os.environ["HERDR_SOCKET_PATH"] = old

    def test_unknown_list_shape_denies(self):
        self.assertEqual(relay.zenity_main(["--list", "a", "a"], Path("/nonexistent")), 1)

    def test_notifications_swallowed(self):
        self.assertEqual(relay.zenity_main(["--notification", "--text", "x"], Path("/nonexistent")), 0)

    def test_unreachable_socket_denies_immediately(self):
        import time
        os.environ["HERDR_SOCKET_PATH"] = "/nonexistent/herdr.sock"
        os.environ["HERDR_PLUGIN_STATE_DIR"] = tempfile.mkdtemp()
        try:
            argv = ["--list", "--column", "Choice", *NET_LABELS]
            started = time.time()
            self.assertEqual(relay.zenity_main(argv, Path("/nonexistent")), 1)
            self.assertLess(time.time() - started, 5)
        finally:
            del os.environ["HERDR_SOCKET_PATH"]
            del os.environ["HERDR_PLUGIN_STATE_DIR"]


class FakeHerdr:
    def __init__(self, panes):
        self.panes, self.calls = panes, []

    def call(self, method, params=None):
        self.calls.append((method, params))
        if method == "pane.list":
            return {"panes": self.panes}
        return {}


CLAUDE_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def stored_report(**override):
    params = {"source": relay.core.SOURCE, "agent": "claude", "agent_session_id": CLAUDE_ID,
              "resume_argv": ["python3", str(relay.core.launcher_path()), "resume", "--harness", "claude-code",
                              "--session", CLAUDE_ID, "--workdir", "/w"]}
    params.update(override)
    return params


class RestoreSessionTests(unittest.TestCase):
    def setUp(self):
        self.state = tempfile.mkdtemp()
        os.environ["HERDR_PLUGIN_STATE_DIR"] = self.state
        self.addCleanup(os.environ.pop, "HERDR_PLUGIN_STATE_DIR")

    def store(self, params):
        path = relay.core.session_file("term_ours")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(params))

    def released(self):
        herdr = FakeHerdr([{"pane_id": "w3:p1", "terminal_id": "term_ours"}])
        relay.PaneFlag(herdr, "term_ours", "w1:p2", "claude").release()
        return [(m, p) for m, p in herdr.calls if m != "pane.list"]

    def test_release_re_reports_session(self):
        self.store(stored_report())
        calls = self.released()
        self.assertEqual([m for m, _ in calls], ["pane.release_agent", "pane.report_agent_session"])
        self.assertEqual(calls[1][1]["pane_id"], "w3:p1")
        self.assertEqual(calls[1][1]["resume_argv"][2], "resume")

    def test_tampered_reports_are_not_sent(self):
        bad = [stored_report(resume_argv=["sh", "-c", "evil"]),
               stored_report(resume_argv=["python3", "/tmp/evil/plugin/launch.py", "resume", "--harness",
                                          "claude-code", "--session", CLAUDE_ID, "--workdir", "/w"]),
               stored_report(source="herdr:claude"),
               stored_report(agent_session_id="not-an-id"),
               stored_report(agent="bash")]
        for params in bad:
            self.store(params)
            self.assertEqual([m for m, _ in self.released()], ["pane.release_agent"], params)

    def test_unsafe_terminal_ids(self):
        for terminal in ("../x", "a/b", "", "x" * 200):
            self.assertIsNone(relay.core.session_file(terminal))


class PaneFlagTests(unittest.TestCase):
    def test_blocks_moved_pane_not_stale_id(self):
        herdr = FakeHerdr([{"pane_id": "w1:p2", "terminal_id": "t_other"}, {"pane_id": "w3:p1", "terminal_id": "t_ours"}])
        relay.PaneFlag(herdr, "t_ours", "w1:p2", "claude").block("omac: network access")
        reports = [p for m, p in herdr.calls if m == "pane.report_agent"]
        self.assertEqual([r["pane_id"] for r in reports], ["w3:p1"])
        self.assertEqual(reports[0]["state"], "blocked")
        self.assertEqual(reports[0]["source"], relay.core.SOURCE)

    def test_gone_terminal_flags_nothing(self):
        herdr = FakeHerdr([{"pane_id": "w1:p2", "terminal_id": "t_other"}])
        flag = relay.PaneFlag(herdr, "t_gone", "w1:p2", "claude")
        flag.block("x")
        flag.release()
        self.assertFalse([m for m, _ in herdr.calls if m != "pane.list"])

    def test_without_terminal_uses_pane_id(self):
        herdr = FakeHerdr([])
        relay.PaneFlag(herdr, None, "w1:p2", "claude").release()
        self.assertEqual(herdr.calls[-1][1]["pane_id"], "w1:p2")


class AskKeysTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))
        import ask
        self.ask = ask
        self.req = {"labels": NET_LABELS, "default": "Deny once"}

    def test_keys_select_enter_confirms(self):
        step = self.ask.step
        self.assertEqual(step(self.req, None, "4"), ("Allow permanently (this host)", None))   # only selects
        self.assertEqual(step(self.req, "Allow once", "\r"), ("Allow once", "Allow once"))
        self.assertEqual(step(self.req, None, "\r"), (None, "Deny once"))                   # default
        self.assertEqual(step(self.req, "Allow once", "q"), ("Allow once", ""))              # cancel
        self.assertEqual(step(self.req, None, "\x1b"), (None, ""))
        self.assertEqual(step(self.req, None, "a"), (NET_LABELS[9], None))                  # 10th
        self.assertEqual(step(self.req, "x", "z"), ("x", None))                              # ignored

    def test_bursts_are_ignored(self):
        k = self.ask.key_from_chunk
        self.assertEqual(k(b"1"), "1")
        self.assertEqual(k(b"\r"), "\r")
        self.assertEqual(k(b"\x1b"), "\x1b")                            # Esc alone
        self.assertIsNone(k(b"clear; python3 launch.py start claude-code\n"))   # injected text
        self.assertIsNone(k(b"a\n"))                                     # even short bursts
        self.assertIsNone(k(b"\x1b[A"))                                  # arrow key

    def test_clicks(self):
        e = self.ask.event_from_chunk
        self.assertEqual(e(b"\x1b[<0;12;7M"), ("click", (12, 7)))      # left press
        self.assertIsNone(e(b"\x1b[<0;12;7m"))                          # release
        self.assertIsNone(e(b"\x1b[<64;12;7M"))                         # wheel
        self.assertIsNone(e(b"\x1b[<2;12;7M"))                          # right button
        self.assertIsNone(e(b"\x1b[<0;12;7Mclear; rm -rf x"))            # click + injected text
        self.assertEqual(e(b"\x1b[<0;12;7M\x1b[<0;12;7m"), ("click", (12, 7)))   # press + release together
        self.assertIsNone(e(b"\x1b[<0;12;7M\x1b[<0;12;8M"))            # two presses: not one click
        self.assertEqual(e(b"\x1b[<35;3;9M"), ("hover", (3, 9)))         # pointer movement
        self.assertEqual(e(b"\x1b[<35;3;9M\x1b[<35;4;10M"), ("hover", (4, 10)))   # last position wins
        self.assertEqual(e(b"\x1b[<35;3;9M\x1b[<0;3;9M\x1b[<0;3;9m"), ("click", (3, 9)))
        self.assertIsNone(e(b"\x1b[<35;3;9Mx"))                          # movement + text

    def test_layout_maps_rows_to_choices(self):
        req = {"title": "omac: network access", "text": "line\n" * 40, "labels": NET_LABELS,
               "default": "Deny once", "harness": "claude-code", "workdir": "/w"}
        lines, rows_of = self.ask.layout(req, 100, 24)
        self.assertEqual(len(rows_of), len(NET_LABELS))
        self.assertLessEqual(len(lines), 24 - 1)                         # status line stays visible
        for row, index in rows_of.items():
            self.assertIn(NET_LABELS[index], lines[row - 1])
        screen = self.ask.Screen(req)
        screen.rows_of = rows_of
        first_row = min(rows_of)
        self.assertEqual(screen.clicked(first_row), NET_LABELS[0])
        self.assertIsNone(screen.clicked(1))                             # the title is not a choice

    def test_request_from_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            req = Path(tmp) / "requests" / ("b" * 32 + ".json")
            req.parent.mkdir()
            req.write_text(json.dumps({"title": "t", "labels": ["x"]}))
            path, data = self.ask.load_request(["--request", str(req), "--state-dir", tmp])
            self.assertEqual(data["title"], "t")
            outside = Path(tmp) / "other.json"
            outside.write_text("{}")
            self.assertIsNone(self.ask.load_request(["--request", str(outside), "--state-dir", tmp]))

    def test_narrow_pane_never_wraps(self):
        import time
        req = {"title": "omac: network access", "text": "The sandboxed process is trying to reach:\n\n"
               "    www.iana.org:443\n\nHow should omac handle this destination? (11 options)",
               "labels": NET_LABELS, "default": "Deny once", "harness": "claude-code",
               "workdir": "/home/someone/work/remote-demo", "deadline": time.time() + 52}
        for cols in (24, 30, 41, 80, 200):
            lines, rows_of = self.ask.layout(req, cols, 30)
            for line in lines:
                self.assertLess(self.ask.visible_len(line), cols, (cols, line))
            self.assertEqual(len(rows_of), len(NET_LABELS))
            for selected in (None, "Allow for this session (*.iana.org)"):
                line = self.ask.status_line(req, selected, "", cols)
                self.assertLess(self.ask.visible_len(line), cols, (cols, line))
                self.assertIn("denies in", line)                       # the countdown always shows

    def test_clip_keeps_colour_codes(self):
        text = f"{self.ask.BOLD}abcdefghij{self.ask.RESET}"
        clipped = self.ask.clip(text, 5)
        self.assertEqual(self.ask.visible_len(clipped), 5)
        self.assertTrue(clipped.startswith(self.ask.BOLD))

    def test_countdown(self):
        import time
        self.assertIn("denies in 42 s", self.ask.countdown({"deadline": time.time() + 42}))
        self.assertIn("denies in 0 s", self.ask.countdown({"deadline": time.time() - 5}))
        self.assertEqual(self.ask.countdown({}), "")


class TimeoutTests(unittest.TestCase):
    def test_dialog_timeouts(self):
        with tempfile.TemporaryDirectory() as tmp:
            prof = Path(tmp) / ".config" / "omac" / "sandbox-profiles"
            prof.mkdir(parents=True)
            self.assertEqual(relay.omac_network_timeout(Path(tmp)), 60)
            (prof / "default.json").write_text(json.dumps({"network": {"network_prompt": {"prompt_timeout_secs": 90}}}))
            self.assertEqual(relay.omac_network_timeout(Path(tmp)), 90)
        self.assertEqual(relay.dialog_timeout("omac: protected files created"), 300)
        self.assertEqual(relay.dialog_timeout("omac: approve sidecar request"), 60)


if __name__ == "__main__":
    unittest.main()
