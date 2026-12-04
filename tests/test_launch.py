import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))

import launch  # noqa: E402
from omac_herdr import core, install, registry  # noqa: E402

CLAUDE_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


class HarnessArgValidationTests(unittest.TestCase):
    def test_model_flags_allowed(self):
        v = core.validate_harness_args
        self.assertEqual(v("claude-code", []), [])
        self.assertEqual(v("claude-code", ["--model", "opus"]), ["--model", "opus"])
        self.assertEqual(v("claude", ["--model=claude-opus-4-5[1m]"]), ["--model", "claude-opus-4-5[1m]"])
        self.assertEqual(v("claude-code", ["--model", "sonnet", "--fallback-model", "haiku", "--effort", "high"]),
                         ["--model", "sonnet", "--fallback-model", "haiku", "--effort", "high"])
        self.assertEqual(v("opencode", []), [])

    def test_opencode_refused(self):
        # OpenCode's interactive command has no --model/-m (v2.3.2): Claude Code only for now
        for args in (["--model", "anthropic/claude-sonnet-4-5#high"], ["-m", "openai/gpt-5"], ["--model=a/b"]):
            with self.assertRaisesRegex(ValueError, "Claude Code only"):
                core.validate_harness_args("opencode", args)

    def test_refused_flags(self):
        refused = {
            "claude-code": [["--permission-mode", "bypassPermissions"], ["--dangerously-skip-permissions"],
                            ["--settings", "{}"], ["--add-dir", "/"], ["--mcp-config", "x.json"],
                            ["--resume", CLAUDE_ID], ["--continue"], ["--agent", "x"], ["--plugin-dir", "/tmp"],
                            ["--allowedTools", "Bash"], ["--append-system-prompt", "x"], ["-p"], ["--debug-file", "/x"],
                            ["-m", "opus"]],           # -m is OpenCode's, not Claude Code's
            "opencode": [["--auto"], ["--server", "http://x"], ["--session", "ses_a"], ["-c"],
                         ["--prompt", "hi"], ["--agent", "build"], ["--effort", "high"]],
        }
        for harness, cases in refused.items():
            for args in cases:
                with self.assertRaises(ValueError, msg=(harness, args)):
                    core.validate_harness_args(harness, args)

    def test_refused_positional_values(self):
        # Claude Code's prompt, OpenCode's <directory>: a bare value is never passed
        for harness in ("claude-code", "opencode"):
            for args in (["opus"], ["/etc"], [".."], ["--model", "opus", "extra"]):
                with self.assertRaises(ValueError, msg=(harness, args)):
                    core.validate_harness_args(harness, args)

    def test_refused_values(self):
        bad = ["", "-x", "--settings", "a b", "a;b", "$(id)", "`id`", "a'b", 'a"b', "a\nb", "a\x00b",
               "a=b", "x" * 129, "~/x"]
        for value in bad:
            for args in (["--model", value], ["--model=" + value]):
                with self.assertRaises(ValueError, msg=args):
                    core.validate_harness_args("claude-code", args)
        with self.assertRaises(ValueError):
            core.validate_harness_args("claude-code", ["--effort", "HIGH;x"])

    def test_missing_value_duplicates_and_limits(self):
        v = core.validate_harness_args
        for args in (["--model"], ["--model", "opus", "--model", "sonnet"], ["--model=opus", "--model", "x"]):
            with self.assertRaises(ValueError, msg=args):
                v("claude-code", args)
        with self.assertRaises(ValueError):
            v("claude-code", ["--model", "opus"] * 9)           # more than HARNESS_ARGS_MAX
        for bad in ("--model opus", ("--model", "opus"), ["--model", 3], None):
            with self.assertRaises(ValueError):
                v("claude-code", bad)

    def test_harness_args_order(self):
        # user args after auto-approve, before a task (Claude Code's prompt must stay last)
        with tempfile.TemporaryDirectory() as tmp:
            args = core.harness_args("claude-code", skill=Path(tmp), task="do it", auto_approve=True,
                                     user_args=["--model", "opus"])
        self.assertEqual(args, ["--permission-mode", "bypassPermissions", "--model", "opus", "do it"])
        with self.assertRaises(ValueError):
            core.harness_args("opencode", user_args=["--auto"])

    def test_omac_argv_keeps_elements(self):
        argv = core.omac_argv("start", "claude-code", [], harness_args=core.harness_args(
            "claude-code", user_args=["--model", "claude-opus-4-5[1m]"]))
        self.assertEqual(argv[:4], ["omac", "start", "claude-code", "--"])
        self.assertEqual(argv[-2:], ["--model", "claude-opus-4-5[1m]"])


class SplitHarnessArgsTests(unittest.TestCase):
    def test_split(self):
        rest, values = launch.split_harness_args(
            ["start", "claude-code", "--harness-arg", "--model", "--workdir", "/x",
             "--harness-arg=opus", "--dry-run"])
        self.assertEqual(rest, ["start", "claude-code", "--workdir", "/x", "--dry-run"])
        self.assertEqual(values, ["--model", "opus"])

    def test_value_kept_verbatim(self):
        # one argv element each, never split on spaces or interpreted by a shell
        _, values = launch.split_harness_args(["--harness-arg", "a b; rm -rf ~", "--harness-arg", ""])
        self.assertEqual(values, ["a b; rm -rf ~", ""])

    def test_missing_value(self):
        with self.assertRaises(ValueError):
            launch.split_harness_args(["start", "--harness-arg"])

    def test_parse(self):
        args = launch.parse(["start", "opencode", "--harness-arg", "-m", "--harness-arg", "a/b"])
        self.assertEqual((args.harness, args.harness_args), ("opencode", ["-m", "a/b"]))
        self.assertEqual(launch.parse(["start"]).harness_args, [])

    def test_prefixes_refused(self):
        # argparse must not read a prefix as --harness-arg (the value would be silently dropped)
        for argv in (["start", "claude-code", "--harness-a", "opus"],
                     ["start", "claude-code", "--harness-ar", "opus"],
                     ["start", "claude-code", "--harness-ar=--model=opus"],
                     ["start", "claude-code", "--harness", "opus"],
                     ["resume", "--harness-a", "opus"],
                     ["start", "claude-code", "--work", "/tmp"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit, msg=argv) as cm:
                launch.parse(argv)
            self.assertEqual(cm.exception.code, 2, argv)


class LaunchTests(unittest.TestCase):
    """launch.main end to end, with a fake omac and temporary state/config dirs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.workdir = root / "repo"
        self.workdir.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        (bin_dir / "omac").write_text("#!/bin/sh\nexit 0\n")
        (bin_dir / "omac").chmod(0o755)
        env = {"HOME": str(root / "home"), "XDG_STATE_HOME": str(root / "state"),
               "XDG_CONFIG_HOME": str(root / "config"), "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self.tmp.cleanup)
        # The plugin checkout must not be inside a temp dir (S3): pretend it lives elsewhere.
        placement = mock.patch.object(launch.core, "relay_placement_problem", return_value=None)
        placement.start()
        self.addCleanup(placement.stop)

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = launch.main(argv)
            except SystemExit as exc:
                code = exc.code
        return code, out.getvalue(), err.getvalue()

    def dry_run(self, *argv):
        code, out, err = self.run_main(["start", *argv, "--workdir", str(self.workdir), "--dry-run"])
        return code, (json.loads(out) if code == 0 else None), err

    def test_start_passes_harness_args(self):
        code, plan, err = self.dry_run("claude-code", "--harness-arg", "--model", "--harness-arg", "opus")
        self.assertEqual(code, 0, err)
        self.assertEqual(plan["argv"][:3], ["omac", "start", "claude-code"])
        self.assertEqual(plan["argv"][-2:], ["--model", "opus"])
        self.assertEqual(plan["harness_args"], ["--model", "opus"])
        self.assertEqual(plan["argv"].index("--"), 3)

    def test_start_equals_form(self):
        code, plan, err = self.dry_run("claude-code", "--harness-arg=--model=opus")
        self.assertEqual(code, 0, err)
        self.assertEqual(plan["argv"][-2:], ["--model", "opus"])

    def test_start_opencode_refused(self):
        code, plan, err = self.dry_run("opencode", "--harness-arg=--model=openai/gpt-5")
        self.assertEqual(code, 2)
        self.assertIn("Claude Code only", err)
        code, plan, err = self.dry_run("opencode")
        self.assertEqual(code, 0, err)
        self.assertEqual(plan["harness_args"], [])

    def test_start_without_harness_args_unchanged(self):
        code, plan, err = self.dry_run("claude-code")
        self.assertEqual(code, 0, err)
        self.assertNotIn("--model", plan["argv"])
        self.assertEqual(plan["harness_args"], [])

    def test_start_refuses_unsafe_args(self):
        for extra in (["--permission-mode", "default"], ["--add-dir", "/"], ["--settings", "{}"],
                      ["--model", "a b"], ["sonnet"], ["--model"]):
            argv = ["claude-code"]
            for value in extra:
                argv += ["--harness-arg", value]
            code, plan, err = self.dry_run(*argv)
            self.assertEqual(code, 2, extra)
            self.assertIn("--harness-arg", err)
        code, _, err = self.dry_run("opencode", "--harness-arg", "/etc")   # OpenCode's <directory>
        self.assertEqual(code, 2)
        code, _, err = self.dry_run("claude-code", "--harness-arg")
        self.assertEqual(code, 2)

    def test_child_refuses_harness_args(self):
        code, _, err = self.run_main(["start", "claude-code", "--child", "abcdefghij", "--workdir", str(self.workdir),
                                      "--harness-arg", "--model", "--harness-arg", "opus", "--dry-run"])
        self.assertEqual(code, 2)
        self.assertIn("helper agents take no --harness-arg", err)

    def test_resume_refuses_harness_args(self):
        code, _, err = self.run_main(["resume", "--harness", "claude-code", "--session", CLAUDE_ID,
                                      "--workdir", str(self.workdir), "--harness-arg=--model=opus", "--dry-run"])
        self.assertEqual(code, 2)
        self.assertIn("only for start", err)

    def test_start_records_and_resume_reapplies(self):
        with mock.patch.object(launch.os, "execvpe", side_effect=SystemExit(0)) as execvpe, \
                mock.patch.object(launch.os, "chdir"):
            code, _, err = self.run_main(["start", "claude-code", "--workdir", str(self.workdir),
                                          "--harness-arg", "--model", "--harness-arg", "opus"])
        self.assertEqual(code, 0, err)
        argv = execvpe.call_args[0][1]
        self.assertEqual(argv[-2:], ["--model", "opus"])
        agent_id = execvpe.call_args[0][2]["OMAC_HERDR_AGENT_ID"]
        state = core.state_dir()
        self.assertEqual(registry.load(state, agent_id)["harness_args"], ["--model", "opus"])

        resume = ["resume", "--harness", "claude-code", "--session", CLAUDE_ID, "--workdir", str(self.workdir),
                  "--agent-id", agent_id, "--dry-run"]
        code, out, err = self.run_main(resume)
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertEqual(plan["argv"][:3], ["omac", "continue", "claude-code"])
        self.assertEqual(plan["argv"][-2:], ["--model", "opus"])

        # a record that no longer validates is never run: the agent resumes without it (a warning),
        # so a bad record can't make every restore fail
        registry.update(state, agent_id, harness_args=["--add-dir", "/"])
        code, out, err = self.run_main(resume)
        self.assertEqual(code, 0, err)
        self.assertIn("resuming without the stored harness args", err)
        plan = json.loads(out)
        self.assertNotIn("--add-dir", plan["argv"])
        self.assertEqual(plan["harness_args"], [])

        # without a record: no harness args
        code, out, err = self.run_main(resume[:-3] + ["--dry-run"])
        self.assertEqual(code, 0, err)
        self.assertNotIn("--model", json.loads(out)["argv"])

    def test_resume_opencode_record_from_0_5_0_draft(self):
        # an OpenCode agent recorded with --model (accepted before) resumes without it
        state = core.state_dir()
        rec = registry.create_root(state, "opencode", str(self.workdir), "default", None)
        registry.update(state, rec["id"], harness_args=["--model", "anthropic/claude-opus-4-5"])
        code, out, err = self.run_main(["resume", "--harness", "opencode", "--session", "ses_abc",
                                        "--workdir", str(self.workdir), "--agent-id", rec["id"], "--dry-run"])
        self.assertEqual(code, 0, err)
        plan = json.loads(out)
        self.assertEqual(plan["argv"][:3], ["omac", "continue", "opencode"])
        self.assertNotIn("--model", plan["argv"])
        self.assertIn("Claude Code only", err)

    def test_wrapper_passes_arguments_through(self):
        text = install.wrapper_text(Path("/opt/omac-herdr"))
        self.assertIn('start|resume) exec python3 "$ROOT/plugin/launch.py" "$@"', text)
        self.assertIn("--harness-arg", text)


if __name__ == "__main__":
    unittest.main()
