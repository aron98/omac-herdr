import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import base64
import json
import os
import stat
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))

from omac_herdr import frontends, relay  # noqa: E402

# A real script captured from omac's network prompt on macOS (internal/netprompt/prompt.go).
OMAC_SCRIPT = ('choose from list {"Allow once", "Allow for this session (this host)", "Deny once", '
               '"Explain more"} with title "omac: network access" with prompt "The sandboxed process is '
               'trying to reach:\\n\\n    api.anthropic.com:443\\n\\nSay \\"hi\\" \\\\ ok" default items '
               '{"Deny once"} OK button name "Select" cancel button name "Cancel"')


class DetectTests(unittest.TestCase):
    def test_innermost_multiplexer_wins(self):
        both = {"HERDR_SOCKET_PATH": "/s", "HC_TERMINAL_ID": "t3"}
        self.assertEqual(frontends.detect(both), "tui")
        self.assertEqual(frontends.detect({"HC_TERMINAL_ID": "t3"}), "core")
        self.assertIsNone(frontends.detect({}))

    def test_explicit(self):
        self.assertEqual(frontends.detect({"OMAC_HERDR_FRONTEND": "core", "HERDR_SOCKET_PATH": "/s"}), "core")
        self.assertIsNone(frontends.detect({"OMAC_HERDR_FRONTEND": "none", "HC_TERMINAL_ID": "t1"}))


class Osc7501Tests(unittest.TestCase):
    def test_blocked_record(self):
        seq = frontends.osc7501({"state": "blocked", "kind": "permission", "app": "claude-code",
                                 "msg": "omac: network access"})
        self.assertTrue(seq.startswith("\x1b]7501;state=blocked:") and seq.endswith("\x1b\\"))
        fields = dict(f.split("=", 1) for f in seq[len("\x1b]7501;"):-2].split(":"))
        self.assertEqual(fields["kind"], "permission")
        self.assertEqual(base64.b64decode(fields["msg"]).decode(), "omac: network access")
        self.assertNotIn("id", fields)                       # root record: the app ignores child records

    def test_clear_and_unsafe_values(self):
        self.assertEqual(frontends.osc7501(None), "\x1b]7501;state=clear\x1b\\")
        seq = frontends.osc7501({"state": "idle", "app": "evil:state=done\x1b"})
        self.assertNotIn("evil", seq)                         # ':' / ESC can't be smuggled into fields


class ParseOsascriptTests(unittest.TestCase):
    def test_omac_network_prompt(self):
        d = relay.parse_osascript(["-e", OMAC_SCRIPT])
        self.assertEqual(d.labels, ["Allow once", "Allow for this session (this host)", "Deny once", "Explain more"])
        self.assertEqual(d.title, "omac: network access")
        self.assertEqual(d.default, "Deny once")
        self.assertIn('api.anthropic.com:443\n\nSay "hi" \\ ok', d.text)

    def test_rejects_anything_else(self):
        bad = [OMAC_SCRIPT.replace("Select", "OK"),                       # different button
               OMAC_SCRIPT.replace(" default items", " default item"),
               OMAC_SCRIPT.replace('{"Deny once"}', '{"Nope"}'),         # default not a label
               OMAC_SCRIPT + ' & (do shell script "x")',                  # trailing code
               OMAC_SCRIPT.replace("\\n", "\\t"),                         # unknown escape
               'display notification "x" with title "y"']
        for script in bad:
            self.assertIsNone(relay.parse_osascript(["-e", script]), script[:60])
        self.assertIsNone(relay.parse_osascript(["-l", "JavaScript", "-e", OMAC_SCRIPT]))


def fake_hc(folder: Path, status_file: Path) -> None:
    """`hc get <t> --json` prints {"status": <contents of status_file>}."""
    script = folder / "hc"
    script.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        [ "$1" = get ] || exit 1
        printf '{{"status": %s}}' "$(cat {status_file} 2>/dev/null || echo null)"
        """))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


class CoreFlagTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.status = self.tmp / "status.json"
        self.tty = self.tmp / "tty"
        self.tty.write_text("")
        fake_hc(self.tmp, self.status)
        self.hc = str(self.tmp / "hc")

    def written(self):
        return self.tty.read_text()

    def test_block_saves_and_release_restores(self):
        self.status.write_text(json.dumps({"state": "working", "app": "claude-code"}))
        flag = frontends.CoreFlag(self.hc, "t9", str(self.tty))
        flag.block("omac: network access")
        self.assertEqual(flag.saved, {"state": "working", "app": "claude-code"})
        self.assertIn("state=blocked", self.written())
        self.assertIn("app=claude-code", self.written())
        # the core now holds our record
        self.status.write_text(json.dumps({"state": "blocked", "msg": flag.ours, "app": "claude-code"}))
        self.tty.write_text("")
        flag.release()
        self.assertEqual(self.written(), frontends.osc7501({"state": "working", "app": "claude-code"}))

    def test_release_leaves_newer_agent_report_alone(self):
        self.status.write_text("null")
        flag = frontends.CoreFlag(self.hc, "t9", str(self.tty))
        flag.block("x")
        self.status.write_text(json.dumps({"state": "idle", "app": "claude-code"}))   # the agent reported since
        self.tty.write_text("")
        flag.release()
        self.assertEqual(self.written(), "")

    def test_tick_reasserts_after_agent_overwrote(self):
        self.status.write_text("null")
        flag = frontends.CoreFlag(self.hc, "t9", str(self.tty))
        flag.block("x")
        self.status.write_text(json.dumps({"state": "working", "app": "claude-code"}))
        self.tty.write_text("")
        flag.last = 0
        flag.tick()
        self.assertIn("state=blocked", self.written())

    def test_never_saves_our_own_leftover(self):
        self.status.write_text(json.dumps({"state": "blocked", "msg": "omac: old"}))
        flag = frontends.CoreFlag(self.hc, "t9", str(self.tty))
        flag.block("new")
        self.assertIsNone(flag.saved)


def fake_remote_hc(folder: Path, labels: dict, log: Path) -> None:
    """`hc get` -> labels/status; `hc run` -> records argv, returns an address; kill/rm logged."""
    script = folder / "hc"
    script.write_text(textwrap.dedent(f"""\
        #!/bin/sh
        echo "$@" >> {log}
        case "$1" in
          get) printf '{{"status": null, "labels": %s}}' '{json.dumps(labels)}' ;;
          run) printf '{{"address": "t9z"}}' ;;
        esac
        """))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)


class CoreRemoteTests(unittest.TestCase):
    """A machine without herdr-app (WSL, SSH server): the decision opens as a Herdr Core
    terminal in the agent's tab, carrying that tab's labels."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.log = self.tmp / "hc.log"
        self.env = {"PATH": f"{self.tmp}:/usr/bin:/bin", "HC_TERMINAL_ID": "t5",
                    "OMAC_HERDR_STATE_DIR": str(self.tmp / "state")}

    def core(self, labels):
        fake_remote_hc(self.tmp, labels, self.log)
        return frontends.Core(self.env)

    def test_remote_opens_terminal_in_agent_tab(self):
        fe = self.core({"herdr.space": "sp1", "herdr.tab": "tb1", "where": "x"})
        self.assertTrue(fe.remote)
        fe.check()
        self.assertEqual(fe.ask_lock(), ("agent-t5", True))
        req = self.tmp / "state" / "requests" / ("a" * 32 + ".json")
        self.assertTrue(fe.ensure_ask(req))
        run_line = next(l for l in self.log.read_text().splitlines() if l.startswith("run"))
        self.assertIn("--label herdr.space=sp1", run_line)
        self.assertIn("--label herdr.tab=tb1", run_line)
        self.assertIn("--no-parent", run_line)
        self.assertIn(f"--request {req}", run_line)
        self.assertNotIn("where=", run_line)
        fe.close_ask()
        self.assertIn("kill t9z", self.log.read_text())

    def test_remote_without_tab_labels_denies_at_once(self):
        fe = self.core({"where": "x"})
        with self.assertRaises(RuntimeError):
            fe.check()

    def test_bad_label_values_are_not_passed_on(self):
        fe = self.core({"herdr.space": "sp1; rm -rf ~", "herdr.tab": "tb1"})
        self.assertEqual(fe.tab_labels(), {})

    def test_reaper_closes_only_hc_addresses(self):
        fake_remote_hc(self.tmp, {}, self.log)
        old = os.environ["PATH"]
        os.environ["PATH"] = self.env["PATH"]
        try:
            frontends.Core.reap({"ask_pane": "hc:t9z", "terminal": "t5"})
            frontends.Core.reap({"ask_pane": "hc:t9z; rm -rf /", "terminal": "t5"})
        finally:
            os.environ["PATH"] = old
        kills = [l for l in self.log.read_text().splitlines() if l.startswith("kill")]
        self.assertEqual(kills, ["kill t9z"])


class CoreRelayRoundTripTests(unittest.TestCase):
    """relay_decision against fake `hc` and `herdr-app` (never the real app)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.status = self.tmp / "status.json"
        self.status.write_text(json.dumps({"state": "working", "app": "claude-code"}))
        fake_hc(self.tmp, self.status)
        self.opened = self.tmp / "opened"
        app = self.tmp / "herdr-app"
        app.write_text(textwrap.dedent(f"""\
            #!/bin/sh
            case "$1" in
              status) [ -f {self.opened} ] && echo '{{"overlays": ["omac-herdr"]}}' || echo '{{"overlays": []}}' ;;
              do) touch {self.opened} ;;
            esac
            """))
        app.chmod(app.stat().st_mode | stat.S_IXUSR)
        self.env = {"PATH": f"{self.tmp}:/usr/bin:/bin", "HC_TERMINAL_ID": "t9", "OMAC_HERDR_HARNESS": "claude-code",
                    "PWD": "/w"}
        os.environ["XDG_STATE_HOME"] = str(self.tmp / "state")
        self.addCleanup(os.environ.pop, "XDG_STATE_HOME")

    def answer_when_opened(self, label):
        """Play the ask mod: once opened, answer the oldest pending request."""
        def run():
            requests = self.tmp / "state" / "omac-herdr" / "requests"
            for _ in range(100):
                if self.opened.exists():
                    reqs = sorted(requests.glob("*.json"), key=lambda p: json.loads(p.read_text())["created"])
                    if reqs:
                        Path(str(reqs[0]) + ".answer").write_text(label)
                        return
                time.sleep(0.05)
        threading.Thread(target=run, daemon=True).start()

    def test_answer_round_trip(self):
        self.answer_when_opened("Allow once")
        dialog = relay.Dialog(title="omac: network access", text="x", labels=["Allow once", "Deny once"],
                              default="Deny once")
        self.assertEqual(relay.relay_decision(dialog, env=self.env, poll=0.05), "Allow once")
        requests = self.tmp / "state" / "omac-herdr" / "requests"
        self.assertEqual(list(requests.glob("*.json*")), [])            # cleaned up

    def test_cancel_and_foreign_labels_deny(self):
        for answer in ("", "Allow everything forever"):
            self.opened.unlink(missing_ok=True)
            self.answer_when_opened(answer)
            dialog = relay.Dialog(title="t", text="x", labels=["Allow once", "Deny once"], default="Deny once")
            self.assertIsNone(relay.relay_decision(dialog, env=self.env, poll=0.05))

    def test_no_app_denies_immediately(self):
        env = dict(self.env, PATH="/usr/bin:/bin")
        dialog = relay.Dialog(title="t", text="x", labels=["Allow once"], default="Allow once")
        with self.assertRaises(RuntimeError):
            relay.relay_decision(dialog, env=env, poll=0.05)



class ControllingPtsTests(unittest.TestCase):
    def test_from_proc_stat(self):
        from omac_herdr.frontends import controlling_pts
        # tty_nr 34822 = major 136, minor 6 -> /dev/pts/6; a command name with spaces and ")"
        self.assertEqual(controlling_pts("123 (py thon) x) S 1 123 123 34822 0"), "/dev/pts/6")
        self.assertEqual(controlling_pts("1 (x) S 0 1 1 0 0"), None)          # no terminal
        self.assertEqual(controlling_pts("garbage"), None)

if __name__ == "__main__":
    unittest.main()
