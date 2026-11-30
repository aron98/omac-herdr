import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))

from omac_herdr import core  # noqa: E402

CLAUDE_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


class HarnessTests(unittest.TestCase):
    def test_aliases_and_labels(self):
        self.assertEqual(core.normalize_harness("claude"), "claude-code")
        self.assertEqual(core.agent_label("claude-code"), "claude")
        self.assertEqual(core.agent_label("opencode"), "opencode")

    def test_unsupported_harness(self):
        for name in ("codex", "pi", "", "claude-code;rm"):
            with self.assertRaises(ValueError):
                core.normalize_harness(name)

    def test_session_ids(self):
        self.assertTrue(core.valid_session_id("claude-code", CLAUDE_ID))
        self.assertTrue(core.valid_session_id("opencode", "ses_abc123XYZ"))
        bad = ["", "ses_abc", CLAUDE_ID.upper(), CLAUDE_ID + "\n", "../x", "ses_a b", "ses_" + "a" * 65, None]
        for value in bad:
            self.assertFalse(core.valid_session_id("claude-code", value), value)
        self.assertFalse(core.valid_session_id("opencode", CLAUDE_ID))
        self.assertFalse(core.valid_session_id("opencode", "ses_x;rm -rf ~"))


class OmacArgvTests(unittest.TestCase):
    def test_start_names_harness(self):
        self.assertEqual(core.omac_argv("start", "claude", []), ["omac", "start", "claude-code"])

    def test_continue_always_names_harness(self):
        # omac defaults to opencode; a claude id without the harness would resume the wrong tool.
        argv = core.omac_argv("continue", "claude-code", [], session_id=CLAUDE_ID)
        self.assertEqual(argv, ["omac", "continue", "claude-code", "-s", CLAUDE_ID])

    def test_continue_rejects_bad_session(self):
        with self.assertRaises(ValueError):
            core.omac_argv("continue", "claude-code", [], session_id="ses_abc")
        with self.assertRaises(ValueError):
            core.omac_argv("start", "claude-code", [], session_id=CLAUDE_ID)

    def test_harness_args_after_separator(self):
        argv = core.omac_argv("start", "claude-code", ["--ephemeral-cache"], harness_args=["--settings", "/x.json"])
        self.assertEqual(argv, ["omac", "start", "claude-code", "--ephemeral-cache", "--", "--settings", "/x.json"])

    def test_omac_args_allowlist(self):
        self.assertEqual(core.validate_omac_args(["--cache-scope=global"]), ["--cache-scope=global"])
        for bad in (["--no-sandbox"], ["--sandbox=no-sandbox-debug"], ["--open-port=22"], ["--inner=sh"],
                    ["--cache-scope=evil"], ["--ephemeral-cache=1"], "--no-sandbox", [1]):
            with self.assertRaises(core.ConfigError, msg=bad):
                core.validate_omac_args(bad)


class EnvTests(unittest.TestCase):
    def test_launch_env_prepends_relay_once(self):
        relay = Path("/opt/omac-herdr/relay")
        env = core.launch_env({"PATH": f"/usr/bin:{relay}:/bin"}, "claude-code", "relay", relay)
        self.assertEqual(env["PATH"], f"{relay}:/usr/bin:/bin")
        self.assertEqual(env["HERDR_AGENT"], "claude")
        self.assertEqual(env["OMAC_HERDR_HARNESS"], "claude-code")
        self.assertEqual(env["OMAC_HERDR_RELAY"], "relay")

    def test_placeholder_display_only_where_needed(self):
        from unittest import mock
        with mock.patch.object(core.sys, "platform", "linux"):
            env = core.launch_env({"PATH": "/usr/bin"}, "claude-code", "relay")
            self.assertEqual(env["WAYLAND_DISPLAY"], "omac-herdr-relay")
            self.assertNotIn("DISPLAY", env)           # DISPLAY would reach the sandbox
            self.assertEqual(core.launch_env({"PATH": "/usr/bin", "DISPLAY": ":0"}, "claude-code", "relay")
                             .get("WAYLAND_DISPLAY"), None)        # a real display stays as is
            self.assertNotIn("WAYLAND_DISPLAY", core.launch_env({"PATH": "/usr/bin"}, "claude-code", "observe"))
        with mock.patch.object(core.sys, "platform", "darwin"):
            self.assertNotIn("WAYLAND_DISPLAY", core.launch_env({"PATH": "/usr/bin"}, "claude-code", "relay"))

    def test_native_mode_leaves_path(self):
        env = core.launch_env({"PATH": "/usr/bin", "OMAC_HERDR_RELAY": "relay"}, "opencode", "native")
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertNotIn("OMAC_HERDR_RELAY", env)

    def test_relay_mode_auto(self):
        self.assertEqual(core.effective_relay_mode("auto", "darwin"), "relay")
        self.assertEqual(core.effective_relay_mode("auto", "darwin", "tui"), "relay")
        self.assertEqual(core.effective_relay_mode("observe", "darwin"), "observe")
        self.assertEqual(core.effective_relay_mode("auto", "linux"), "relay")
        self.assertEqual(core.effective_relay_mode("native", "linux"), "native")


class HarnessArgsTests(unittest.TestCase):
    def test_claude_settings_only_with_skill(self):
        with tempfile.TemporaryDirectory() as tmp:
            skill = Path(tmp)
            self.assertEqual(core.harness_args("claude-code", skill), [])
            (skill / "omac.yaml").write_text("name: herdr-bridge\n")
            args = core.harness_args("claude-code", skill)
            self.assertEqual(args[0], "--settings")
            hook = json.loads(args[1])["hooks"]["SessionStart"][0]["hooks"][0]
            self.assertIn("$OMAC_G_HERDR_BRIDGE_BASE", hook["command"])
            self.assertIn('"$b/session"', hook["command"])
            self.assertTrue(hook["command"].rstrip().endswith("exit 0"))
            self.assertEqual(core.harness_args("opencode", skill), [])

    def test_launcher_path_exported(self):
        env = core.launch_env({"PATH": "/usr/bin"}, "claude-code", "native")
        self.assertTrue(env["OMAC_HERDR_LAUNCHER"].endswith("plugin/launch.py"))


class ResumeTests(unittest.TestCase):
    def test_resume_argv_uses_launcher(self):
        argv = core.resume_argv("claude-code", CLAUDE_ID, "/home/dev/repo")
        self.assertEqual(argv[0], "python3")
        self.assertEqual(argv[2:], ["resume", "--harness", "claude-code", "--session", CLAUDE_ID,
                                    "--workdir", "/home/dev/repo"])
        self.assertTrue(core.resume_argv_ok(argv))

    def test_resume_never_bare_harness(self):
        for harness, sid in (("claude-code", CLAUDE_ID), ("opencode", "ses_abc")):
            argv = core.resume_argv(harness, sid, "/w")
            self.assertNotIn(argv[0], ("claude", "opencode", "omac"))

    def test_resume_refuses_unsafe(self):
        self.assertIsNone(core.resume_argv("claude-code", "not-an-id", "/w"))
        self.assertIsNone(core.resume_argv("claude-code", CLAUDE_ID, "/w/it's"))
        self.assertIsNone(core.resume_argv("claude-code", CLAUDE_ID, "/w/a\nb"))
        self.assertFalse(core.resume_argv_ok(["/usr/bin/python3", "x"]))
        self.assertFalse(core.resume_argv_ok(["a"] * 65))
        self.assertFalse(core.resume_argv_ok(["a", "b" * 9000]))


class PlacementTests(unittest.TestCase):
    def test_plugin_inside_workdir_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            (work / "plugins" / "omac-herdr").mkdir(parents=True)
            self.assertIsNotNone(core.relay_placement_problem(work, work / "plugins" / "omac-herdr"))

    def test_plugin_in_temp_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNotNone(core.relay_placement_problem(Path.home(), Path(tmp)))

    def test_plugin_elsewhere_ok(self):
        home = Path.home()
        root = home / ".config" / "herdr" / "plugins" / "x"
        self.assertIsNone(core.relay_placement_problem(Path("/nonexistent/work"), root))

    def test_symlinked_workdir_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            real = Path(tmp) / "real"
            (real / "p").mkdir(parents=True)
            link = Path(tmp) / "link"
            os.symlink(real, link)
            self.assertTrue(core.is_within(real / "p", link))


class ConfigTests(unittest.TestCase):
    def write(self, data):
        fd, name = tempfile.mkstemp(suffix=".json")
        with os.fdopen(fd, "w") as fh:
            fh.write(data if isinstance(data, str) else json.dumps(data))
        self.addCleanup(os.unlink, name)
        return Path(name)

    def test_defaults_when_missing(self):
        cfg = core.load_config(Path("/nonexistent/config.json"))
        self.assertEqual(cfg["default_harness"], "claude-code")

    def test_valid_config(self):
        cfg = core.load_config(self.write({"default_harness": "opencode", "relay": "native",
                                           "placement": "split", "omac_args": ["--ephemeral-cache"]}))
        self.assertEqual(cfg["default_harness"], "opencode")

    def test_invalid_configs(self):
        for data in ({"relay": "yolo"}, {"placement": "zoomed"}, {"omac_args": ["--no-sandbox"]},
                     {"typo": 1}, {"default_harness": "codex"}, "[1]", "{"):
            with self.assertRaises((core.ConfigError, ValueError), msg=data):
                core.load_config(self.write(data))




class ExtendPathTests(unittest.TestCase):
    def test_adds_existing_user_dirs_after_the_users_path(self):
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as home:
            (Path(home) / ".local" / "bin").mkdir(parents=True)
            with mock.patch.object(Path, "home", return_value=Path(home)), \
                    mock.patch("os.path.isdir", side_effect=lambda d: d == f"{home}/.local/bin"):
                self.assertEqual(core.extend_path("/usr/bin:/bin"), f"/usr/bin:/bin:{home}/.local/bin")
                self.assertEqual(core.extend_path(f"{home}/.local/bin:/usr/bin"), f"{home}/.local/bin:/usr/bin")

if __name__ == "__main__":
    unittest.main()
