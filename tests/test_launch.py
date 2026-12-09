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


class ModelEffortValidationTests(unittest.TestCase):
    def test_models_accepted(self):
        for model in ("opus", "sonnet", "claude-opus-4-5", "claude-sonnet-4-5@20250929", "us.anthropic.claude:v1",
                      "a" * 128):
            self.assertEqual(core.validate_model("claude-code", model), model)
        for model in ("anthropic/claude-sonnet-4-5", "openrouter/org/model-1.5", "p/m#high", "p/m:free#x_1.2"):
            self.assertEqual(core.validate_model("opencode", model), model)

    def test_models_refused(self):
        for harness in ("claude-code", "opencode"):
            for model in ("", "-x", "--model", "--dangerously-skip-permissions", "-m", "_x", ".x", "/x", "a b",
                          "a;b", "a$(x)", "a`x`", "a'b", 'a"b', "a\nb", "a\x00", "a=b", "a,b", "a[1m]", "a+b",
                          "ä", "a" * 129, "p/m#", "p/m#-x", "p/m#a#b", "p/m#a b", None, 5, ["opus"]):
                with self.assertRaises(ValueError, msg=(harness, model)):
                    core.validate_model(harness, model)

    def test_model_harness_rules(self):
        with self.assertRaisesRegex(ValueError, "no #variant"):
            core.validate_model("claude-code", "opus#high")
        for model in ("opus", "anthropic/", "anthropic//m"):
            with self.assertRaisesRegex(ValueError, "provider/model", msg=model):
                core.validate_model("opencode", model)

    def test_effort_levels(self):
        for level in ("low", "medium", "high", "xhigh", "max"):
            self.assertEqual(core.validate_effort("claude-code", level), level)
            self.assertEqual(core.validate_effort("opencode", level), level)
        for level in ("none", "minimal"):
            self.assertEqual(core.validate_effort("opencode", level), level)
            with self.assertRaises(ValueError):
                core.validate_effort("claude-code", level)
        for level in ("", "HIGH", "-high", "--effort", "high ", "high;x", "ultra", None, 3):
            for harness in ("claude-code", "opencode"):
                with self.assertRaises(ValueError, msg=(harness, level)):
                    core.validate_effort(harness, level)

    def test_no_value_can_start_with_a_dash(self):
        # whatever passes can never be read as a flag by the harness
        for value in ("-", "-x", "--x", "-m", "--effort"):
            for harness in ("claude-code", "opencode"):
                with self.assertRaises(ValueError):
                    core.validate_model(harness, value)
                with self.assertRaises(ValueError):
                    core.validate_effort(harness, value)

    def test_combinations(self):
        v = core.validate_launch_options
        self.assertEqual(v("claude-code"), {"model": None, "effort": None})
        self.assertEqual(v("claude-code", effort="high"), {"model": None, "effort": "high"})
        self.assertEqual(v("opencode", "p/m", "high"), {"model": "p/m", "effort": "high"})
        with self.assertRaisesRegex(ValueError, "not both"):
            v("opencode", "p/m#low", "high")
        with self.assertRaisesRegex(ValueError, "needs --model"):
            v("opencode", effort="high")

    def test_claude_code_argv(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "hooks").mkdir()
            args = core.harness_args("claude-code", skill=Path(tmp), task="do it", auto_approve=True,
                                     model="opus", effort="high")
        # after --settings and auto_approve, before the prompt
        self.assertEqual(args[-7:], ["--permission-mode", "bypassPermissions", "--model", "opus",
                                     "--effort", "high", "do it"])
        self.assertEqual(core.harness_args("claude-code", Path("/nonexistent"), model="opus"), ["--model", "opus"])
        self.assertEqual(core.harness_args("claude-code", Path("/nonexistent"), effort="max"), ["--effort", "max"])
        argv = core.omac_argv("start", "claude-code", [], harness_args=core.harness_args(
            "claude-code", Path("/nonexistent"), model="opus"))
        self.assertEqual(argv, ["omac", "start", "claude-code", "--", "--model", "opus"])
        with self.assertRaises(ValueError):           # validated again here
            core.harness_args("claude-code", Path("/nonexistent"), model="--add-dir")

    def test_opencode_gets_no_flags(self):
        self.assertEqual(core.harness_args("opencode", Path("/nonexistent"), model="p/m", effort="high"), [])
        self.assertEqual(core.harness_args("opencode", Path("/nonexistent"), auto_approve=True, model="p/m"),
                         ["--auto"])

    def test_launch_env(self):
        base = {"PATH": "/usr/bin", "OMAC_HERDR_MODEL": "inherited/x", "OMAC_HERDR_EFFORT": "max"}
        env = core.launch_env(base, "opencode", "native", model="p/m#high")
        self.assertEqual(env["OMAC_HERDR_MODEL"], "p/m#high")
        self.assertNotIn("OMAC_HERDR_EFFORT", env)    # never inherited from the caller
        env = core.launch_env(base, "opencode", "native", model="p/m", effort="low")
        self.assertEqual((env["OMAC_HERDR_MODEL"], env["OMAC_HERDR_EFFORT"]), ("p/m", "low"))
        env = core.launch_env(base, "claude-code", "native", model="opus", effort="low")   # argv instead
        self.assertNotIn("OMAC_HERDR_MODEL", env)
        self.assertNotIn("OMAC_HERDR_EFFORT", env)
        env = core.launch_env(base, "opencode", "native")
        self.assertNotIn("OMAC_HERDR_MODEL", env)
        with self.assertRaises(ValueError):
            core.launch_env(base, "opencode", "native", model="-x/y")

    def test_parse(self):
        args = launch.parse(["start", "opencode", "--model", "p/m", "--effort", "high"])
        self.assertEqual((args.harness, args.model, args.effort), ("opencode", "p/m", "high"))
        args = launch.parse(["start", "claude-code", "--model=opus"])
        self.assertEqual((args.model, args.effort), ("opus", None))
        self.assertEqual((launch.parse(["start"]).model, launch.parse(["start"]).effort), (None, None))

    def test_parse_refusals(self):
        for argv in (["start", "claude-code", "--model", "opus", "--model", "sonnet"],      # at most once
                     ["start", "claude-code", "--effort", "low", "--effort=high"],
                     ["start", "claude-code", "--model"],
                     ["start", "claude-code", "--model", "--effort", "high"],             # no value
                     ["start", "claude-code", "--model", "-x"],                           # looks like a flag
                     ["start", "claude-code", "--mod", "opus"],                           # no prefixes
                     ["start", "claude-code", "--eff", "high"],
                     ["start", "claude-code", "--harness-arg", "--model"],                # removed
                     ["resume", "--model", "opus"],                                       # start only
                     ["resume", "--effort", "high"],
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

    def test_start_claude_code(self):
        code, plan, err = self.dry_run("claude-code", "--model", "opus", "--effort", "xhigh")
        self.assertEqual(code, 0, err)
        self.assertEqual(plan["argv"][:4], ["omac", "start", "claude-code", "--"])
        self.assertEqual(plan["argv"][-4:], ["--model", "opus", "--effort", "xhigh"])
        self.assertEqual((plan["model"], plan["effort"]), ("opus", "xhigh"))
        self.assertNotIn("OMAC_HERDR_MODEL", plan["env"])

    def test_start_opencode_uses_env_not_flags(self):
        code, plan, err = self.dry_run("opencode", "--model", "anthropic/claude-sonnet-4-5", "--effort", "high")
        self.assertEqual(code, 0, err)
        self.assertEqual(plan["argv"], ["omac", "start", "opencode", "--", "--auto"])   # the profile's only
        self.assertEqual(plan["env"]["OMAC_HERDR_MODEL"], "anthropic/claude-sonnet-4-5")
        self.assertEqual(plan["env"]["OMAC_HERDR_EFFORT"], "high")

    def test_start_without_options_unchanged(self):
        with mock.patch.dict(os.environ, {"OMAC_HERDR_MODEL": "inherited/x"}):
            for harness in ("claude-code", "opencode"):
                code, plan, err = self.dry_run(harness)
                self.assertEqual(code, 0, err)
                self.assertNotIn("--model", plan["argv"])
                self.assertEqual((plan["model"], plan["effort"]), (None, None))
                self.assertNotIn("OMAC_HERDR_MODEL", plan["env"])

    def test_start_refuses_bad_values(self):
        for harness, extra, message in (
                ("claude-code", ["--model=-x"], "--model"),
                ("claude-code", ["--model", "a b"], "--model"),
                ("claude-code", ["--model=--dangerously-skip-permissions"], "--model"),
                ("claude-code", ["--model", "opus#high"], "no #variant"),
                ("claude-code", ["--effort", "none"], "--effort"),
                ("claude-code", ["--effort=-high"], "--effort"),
                ("opencode", ["--model", "opus"], "provider/model"),
                ("opencode", ["--effort", "high"], "needs --model"),
                ("opencode", ["--model", "p/m#low", "--effort", "high"], "not both")):
            code, plan, err = self.dry_run(harness, *extra)
            self.assertEqual(code, 2, (harness, extra))
            self.assertIn(message, err, (harness, extra))

    def test_child_refuses_options(self):
        for extra in (["--model", "opus"], ["--effort", "high"]):
            code, _, err = self.run_main(["start", "claude-code", "--child", "abcdefghij",
                                          "--workdir", str(self.workdir), *extra, "--dry-run"])
            self.assertEqual(code, 2)
            self.assertIn("helper agents take no --model or --effort", err)

    def start_for_real(self, *argv):
        with mock.patch.object(launch.os, "execvpe", side_effect=SystemExit(0)) as execvpe, \
                mock.patch.object(launch.os, "chdir"):
            code, _, err = self.run_main(["start", *argv, "--workdir", str(self.workdir)])
        self.assertEqual(code, 0, err)
        return execvpe.call_args[0][1], execvpe.call_args[0][2]

    def resume(self, harness, session, agent_id):
        code, out, err = self.run_main(["resume", "--harness", harness, "--session", session,
                                        "--workdir", str(self.workdir), "--agent-id", agent_id, "--dry-run"])
        self.assertEqual(code, 0, err)
        return json.loads(out), err

    def test_start_records_and_resume_reapplies(self):
        argv, env = self.start_for_real("claude-code", "--model", "opus", "--effort", "high")
        self.assertEqual(argv[-4:], ["--model", "opus", "--effort", "high"])
        agent_id = env["OMAC_HERDR_AGENT_ID"]
        state = core.state_dir()
        record = registry.load(state, agent_id)
        self.assertEqual((record["model"], record["effort"]), ("opus", "high"))

        plan, _ = self.resume("claude-code", CLAUDE_ID, agent_id)
        self.assertEqual(plan["argv"][:3], ["omac", "continue", "claude-code"])
        self.assertEqual(plan["argv"][-4:], ["--model", "opus", "--effort", "high"])

        # without a record: nothing
        code, out, err = self.run_main(["resume", "--harness", "claude-code", "--session", CLAUDE_ID,
                                        "--workdir", str(self.workdir), "--dry-run"])
        self.assertEqual(code, 0, err)
        self.assertNotIn("--model", json.loads(out)["argv"])

    def test_resume_drops_values_that_no_longer_pass(self):
        # a stored value that no longer validates is never used: the agent resumes without it,
        # with a warning, so a bad record can't make every restore fail
        _, env = self.start_for_real("claude-code", "--model", "opus", "--effort", "high")
        agent_id = env["OMAC_HERDR_AGENT_ID"]
        state = core.state_dir()
        registry.update(state, agent_id, model="--add-dir=/")
        plan, err = self.resume("claude-code", CLAUDE_ID, agent_id)
        self.assertIn("resuming without the stored --model", err)
        self.assertNotIn("--add-dir=/", plan["argv"])
        self.assertEqual(plan["argv"][-2:], ["--effort", "high"])
        self.assertEqual((plan["model"], plan["effort"]), (None, "high"))
        registry.update(state, agent_id, model=["opus"], effort="ultra")
        plan, err = self.resume("claude-code", CLAUDE_ID, agent_id)
        self.assertIn("resuming without the stored --effort", err)
        self.assertEqual(plan["argv"][-2:], ["--permission-mode", "bypassPermissions"])
        self.assertEqual((plan["model"], plan["effort"]), (None, None))

    def test_opencode_resume_reapplies_through_env(self):
        _, env = self.start_for_real("opencode", "--model", "p/m", "--effort", "max")
        self.assertEqual((env["OMAC_HERDR_MODEL"], env["OMAC_HERDR_EFFORT"]), ("p/m", "max"))
        agent_id = env["OMAC_HERDR_AGENT_ID"]
        plan, _ = self.resume("opencode", "ses_abc", agent_id)
        self.assertEqual(plan["argv"][:3], ["omac", "continue", "opencode"])
        self.assertEqual(plan["argv"][-2:], ["--", "--auto"])
        self.assertEqual((plan["env"]["OMAC_HERDR_MODEL"], plan["env"]["OMAC_HERDR_EFFORT"]), ("p/m", "max"))
        # the model no longer passes: both go (OpenCode's effort needs the model), with warnings
        registry.update(core.state_dir(), agent_id, model="no-provider")
        plan, err = self.resume("opencode", "ses_abc", agent_id)
        self.assertIn("resuming without the stored --model", err)
        self.assertIn("resuming without the stored --effort", err)
        self.assertNotIn("OMAC_HERDR_MODEL", plan["env"])
        self.assertNotIn("OMAC_HERDR_EFFORT", plan["env"])

    def test_resume_ignores_draft_harness_args(self):
        # records written by the unreleased --harness-arg draft carry `harness_args`: ignored
        state = core.state_dir()
        rec = registry.create_root(state, "claude-code", str(self.workdir), "default", None)
        registry.update(state, rec["id"], harness_args=["--model", "opus"])
        plan, err = self.resume("claude-code", CLAUDE_ID, rec["id"])
        self.assertNotIn("--model", plan["argv"])

    def test_helper_records_never_apply_options(self):
        state = core.state_dir()
        rec = registry.create_root(state, "claude-code", str(self.workdir), "default", None)
        registry.update(state, rec["id"], parent="abcdefghij", model="opus", effort="high")
        plan, _ = self.resume("claude-code", CLAUDE_ID, rec["id"])
        self.assertNotIn("--model", plan["argv"])

    def test_wrapper_passes_arguments_through(self):
        text = install.wrapper_text(Path("/opt/omac-herdr"))
        self.assertIn('start|resume) exec python3 "$ROOT/plugin/launch.py" "$@"', text)
        self.assertIn("[--model ID] [--effort LEVEL]", text)
        self.assertNotIn("--harness-arg", text)


if __name__ == "__main__":
    unittest.main()
