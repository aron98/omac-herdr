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


if __name__ == "__main__":
    unittest.main()
