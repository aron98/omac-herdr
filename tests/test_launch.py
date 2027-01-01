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


# `omac start --help` as Go's flag package prints it (omac 0.17.0, shortened), without --profile.
OLD_HELP = """Usage: omac start [harness] [flags] [-- <harness args>]
  Args after -- go to the harness, e.g. omac start --verbose -- run --model x

  -no-sandbox
    \tRun inner command directly, without a sandbox (debug only).
  -s string
    \tShorthand for --session.
  -sandbox string
    \tName of a sandbox profile from the launcher config.
"""
PROFILE_HELP = "  -profile string\n    \tSandbox profile (grants file) for this start.\n"


class SandboxProfileRulesTests(unittest.TestCase):
    def test_names(self):
        for name in ("default", "web-only", "Strict_2", "a.b", "0", "a" * 128, "json", "pages", "x.json.y"):
            self.assertEqual(core.validate_sandbox_profile(name), name)
        for name in ("", ".", "..", ".x", "-x", "--no-sandbox", "_x", "a/b", "/etc/x", "../x", "a\\b", "a b", "a;b",
                     "a$(x)", "a`x`", "a'b", "a=b", "a\n", "a\x00", "ä", "a" * 129, "x.json", "x.JSON", "x.pages",
                     "x.Pages", "x.pages.json", None, 5, ["x"]):
            with self.assertRaises(ValueError, msg=repr(name)):
                core.validate_sandbox_profile(name)

    def test_argv(self):
        self.assertEqual(core.omac_argv("start", "claude-code", ["--ephemeral-cache"], harness_args=["--x"],
                                        sandbox_profile="strict"),
                         ["omac", "start", "claude-code", "--ephemeral-cache", "--profile", "strict", "--", "--x"])
        self.assertEqual(core.omac_argv("continue", "opencode", [], session_id="ses_a", sandbox_profile="strict"),
                         ["omac", "continue", "opencode", "--profile", "strict", "-s", "ses_a"])
        self.assertEqual(core.sandbox_run_argv(["git", "x"]), ["omac", "sandbox", "run", "--", "git", "x"])
        self.assertEqual(core.sandbox_run_argv(["git", "x"], "strict"),
                         ["omac", "sandbox", "run", "--profile", "strict", "--", "git", "x"])
        for build in (lambda: core.omac_argv("start", "claude-code", [], sandbox_profile="--no-sandbox"),
                      lambda: core.sandbox_run_argv(["git"], "")):
            with self.assertRaises(ValueError):         # validated again here
                build()

    def test_help_detection(self):
        self.assertTrue(core.help_has_profile_option(OLD_HELP + PROFILE_HELP))
        self.assertTrue(core.help_has_profile_option("  -profile name\n    \tGrants file name.\n"))
        for other in ("", "  -sandbox-profile string\n", "  -profiles string\n", "  -profile-dir string\n",
                      "  -profile\n    \tA switch without a value.\n",
                      "Usage: omac start [--profile <ref>]\n", "    \t  -profile string in a description\n"):
            self.assertFalse(core.help_has_profile_option(OLD_HELP + other), other)

    def test_parse(self):
        self.assertEqual(launch.parse(["start", "--sandbox-profile", "x"]).sandbox_profile, "x")
        for argv in (["start", "--sandbox-profile", "a", "--sandbox-profile", "b"], ["start", "--sandbox-profile"],
                     ["start", "--sandbox-profile", "--dry-run"], ["start", "--sandbox", "x"],
                     ["resume", "--last", "--sandbox-profile", "x"]):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit, msg=argv) as cm:
                launch.parse(argv)
            self.assertEqual(cm.exception.code, 2, argv)

    def test_help_lists_the_option(self):           # callers detect support this way
        for argv in (["start", "--help"], ["start", "--dry-run", "--help"]):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
                launch.parse(argv)
            self.assertEqual(cm.exception.code, 0)
            self.assertIn("--sandbox-profile", out.getvalue())


class LaunchBase(unittest.TestCase):
    """launch.main end to end, with a fake omac and temporary state/config dirs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.workdir = root / "repo"
        self.workdir.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        self.omac_help = root / "omac-help"         # what the fake `omac start|continue --help` prints
        self.omac_help.write_text(OLD_HELP)
        self.omac_log = root / "omac-log"
        (bin_dir / "omac").write_text(f'#!/bin/sh\necho "$*" >> "{self.omac_log}"\n'
                                      f'[ "$2" = --help ] && cat "{self.omac_help}"\nexit 0\n')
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

    def start_for_real(self, *argv, workdir=None):
        with mock.patch.object(launch.os, "execvpe", side_effect=SystemExit(0)) as execvpe, \
                mock.patch.object(launch.os, "chdir"):
            code, _, err = self.run_main(["start", *argv, "--workdir", str(workdir or self.workdir)])
        self.assertEqual(code, 0, err)
        return execvpe.call_args[0][1], execvpe.call_args[0][2]

    def resume(self, harness, session, agent_id):
        code, out, err = self.run_main(["resume", "--harness", harness, "--session", session,
                                        "--workdir", str(self.workdir), "--agent-id", agent_id, "--dry-run"])
        self.assertEqual(code, 0, err)
        return json.loads(out), err


class LaunchTests(LaunchBase):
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
        self.assertIn("[--model ID] [--effort LEVEL] [--sandbox-profile NAME]", text)
        self.assertNotIn("--harness-arg", text)


class SandboxProfileLaunchTests(LaunchBase):
    """`--sandbox-profile`: reaches omac as --profile, or nothing starts."""

    def setUp(self):
        super().setUp()
        self.omac_help.write_text(OLD_HELP + PROFILE_HELP)
        self.state = core.state_dir()

    def refused(self, *argv, message):
        """Refused, nothing exec'd. Returns the log of omac calls."""
        with mock.patch.object(launch.os, "execvpe") as execvpe:
            code, out, err = self.run_main([*argv, "--workdir", str(self.workdir)])
        self.assertEqual((code, out), (2, ""), err)
        self.assertRegex(err, message)
        execvpe.assert_not_called()

    def resume_args(self, agent_id=None):
        args = ["resume", "--harness", "claude-code", "--session", CLAUDE_ID]
        return args + (["--agent-id", agent_id] if agent_id else [])

    def test_start(self):
        for harness in ("claude-code", "opencode"):
            code, plan, err = self.dry_run(harness, "--sandbox-profile", "strict", "--profile", "default")
            self.assertEqual(code, 0, err)
            self.assertEqual(plan["argv"][:6], ["omac", "start", harness, "--profile", "strict", "--"])
            self.assertEqual((plan["sandbox_profile"], plan["profile"]), ("strict", "default"))

    def test_start_without_it_is_unchanged(self):
        code, plan, err = self.dry_run("claude-code")
        self.assertEqual(code, 0, err)
        self.assertNotIn("--profile", plan["argv"])
        self.assertIsNone(plan["sandbox_profile"])
        self.assertFalse(self.omac_log.exists())        # omac isn't even asked
        _, env = self.start_for_real("claude-code")
        self.assertNotIn("sandbox_profile", registry.load(self.state, env["OMAC_HERDR_AGENT_ID"]))

    def test_start_refuses_bad_names(self):
        for name in ("../x", "x.json", "a b", "", "-x"):
            self.refused("start", "claude-code", f"--sandbox-profile={name}", message="--sandbox-profile")
        self.assertFalse(self.omac_log.exists())

    def test_start_refuses_an_omac_without_the_option(self):
        self.omac_help.write_text(OLD_HELP)
        for extra in ([], ["--dry-run"]):
            self.refused("start", "claude-code", "--sandbox-profile", "strict", *extra,
                         message="refusing to start: .*omac start --profile NAME")
        self.assertEqual(set(self.omac_log.read_text().splitlines()), {"start --help"})
        self.assertEqual(list((self.state / "agents").glob("*.json")), [])

    def test_unanswered_help_refuses(self):
        for error in (OSError("x"), launch.subprocess.TimeoutExpired("omac", 15)):
            with mock.patch.object(launch.subprocess, "run", side_effect=error):
                self.assertFalse(launch.omac_knows_profile("start"))

    def test_resume_keeps_it(self):
        argv, env = self.start_for_real("claude-code", "--sandbox-profile", "strict")
        self.assertEqual(argv[3:5], ["--profile", "strict"])
        agent_id = env["OMAC_HERDR_AGENT_ID"]
        self.assertEqual(registry.load(self.state, agent_id)["sandbox_profile"], "strict")
        plan, _ = self.resume("claude-code", CLAUDE_ID, agent_id)
        self.assertEqual(plan["argv"][:7], ["omac", "continue", "claude-code", "--profile", "strict", "-s", CLAUDE_ID])
        self.assertIn("continue --help", self.omac_log.read_text())
        with mock.patch.object(launch.os, "execvpe", side_effect=SystemExit(0)), mock.patch.object(launch.os, "chdir"):
            self.run_main([*self.resume_args(agent_id), "--workdir", str(self.workdir)])
        self.assertEqual(registry.load(self.state, agent_id)["sandbox_profile"], "strict")   # and the next time

    def test_resume_refuses_an_invalid_record_or_old_omac(self):
        _, env = self.start_for_real("claude-code", "--sandbox-profile", "strict")
        agent_id = env["OMAC_HERDR_AGENT_ID"]
        for bad in ("../x", "--no-sandbox", "x.pages", "", None, ["strict"]):
            registry.update(self.state, agent_id, sandbox_profile=bad)
            self.refused(*self.resume_args(agent_id), message="refusing to resume: .*recorded sandbox profile")
        registry.update(self.state, agent_id, sandbox_profile="strict")
        self.omac_help.write_text(OLD_HELP)
        self.refused(*self.resume_args(agent_id), message="refusing to resume: .*omac continue --profile NAME")

    def test_resume_refuses_a_lost_record(self):
        _, env = self.start_for_real("claude-code", "--sandbox-profile", "strict")
        agent_id = env["OMAC_HERDR_AGENT_ID"]
        path = self.state / "agents" / f"{agent_id}.json"
        path.write_text("{broken")
        self.refused(*self.resume_args(agent_id), message="missing or unreadable")
        path.unlink()
        self.refused(*self.resume_args(agent_id), message="missing or unreadable")
        self.refused(*self.resume_args("../evil"), message="missing or unreadable")

    def test_resume_without_an_id(self):
        # an older registered skill doesn't pass the agent id on, or the command was typed by hand
        self.start_for_real("opencode", "--sandbox-profile", "strict")
        other = self.workdir.parent / "other"
        other.mkdir()
        self.start_for_real("claude-code", "--sandbox-profile", "strict", workdir=other)
        code, out, err = self.run_main([*self.resume_args(), "--workdir", str(self.workdir), "--dry-run"])
        self.assertEqual(code, 0, err)                  # another harness, another folder: not this one
        self.start_for_real("claude-code", "--sandbox-profile", "strict")
        self.refused(*self.resume_args(), message="without --agent-id")

    def test_resume_of_an_old_record(self):
        # written before the option existed: that agent had omac's default sandbox, and keeps it
        rec = registry.create_root(self.state, "claude-code", str(self.workdir), "default", None)
        self.omac_help.write_text(OLD_HELP)
        plan, err = self.resume("claude-code", CLAUDE_ID, rec["id"])
        self.assertNotIn("--profile", plan["argv"])
        self.assertEqual(err, "")

    def core_session(self, **fields):
        folder = core.core_state_dir() / "sessions"
        folder.mkdir(parents=True)
        (folder / "core-t1.json").write_text(json.dumps(
            {"harness": "claude-code", "session_id": CLAUDE_ID, "workdir": os.path.realpath(self.workdir),
             "terminal": "t1", "updated": 1, **fields}))

    def test_resume_last_outside_herdr_core_keeps_it(self):
        # the session and the record are in Herdr Core's state dir; this shell isn't in Herdr Core
        rec = registry.create_root(core.core_state_dir(), "claude-code", str(self.workdir), "default", "core")
        registry.update(core.core_state_dir(), rec["id"], sandbox_profile="strict")
        self.core_session(agent_id=rec["id"])
        with mock.patch.object(launch.os, "execvpe", side_effect=SystemExit(0)) as execvpe, \
                mock.patch.object(launch.os, "chdir"):
            self.run_main(["resume", "--last", "--workdir", str(self.workdir)])
        self.assertEqual(execvpe.call_args[0][1][3:5], ["--profile", "strict"])
        self.assertEqual(registry.load(self.state, rec["id"])["sandbox_profile"], "strict")

    def test_resume_last_refuses_a_bad_id(self):
        self.core_session(agent_id="nope")
        self.refused("resume", "--last", message="missing or unreadable")

    def helper(self, **parent_fields):
        parent = registry.create_root(self.state, "claude-code", "/p", "default", None)
        parent = registry.update(self.state, parent["id"], **parent_fields)
        child, reason = registry.create_child(self.state, parent, dict(core.DEFAULT_PROFILE), harness="claude-code",
                                              branch="b", task="do it", worktree=os.path.realpath(self.workdir))
        self.assertEqual(reason, "")
        return registry.update(self.state, child["id"], status="starting")

    def test_helper_gets_its_parents(self):
        child = self.helper(sandbox_profile="strict")
        argv, _ = self.start_for_real("claude-code", "--child", child["id"])
        self.assertEqual(argv[:5], ["omac", "start", "claude-code", "--profile", "strict"])
        # its files are checked out in the same sandbox (git filters are the repository's code)
        self.assertIn("sandbox run --profile strict -- git reset --quiet --hard", self.omac_log.read_text())
        plan, _ = self.resume("claude-code", CLAUDE_ID, child["id"])
        self.assertEqual(plan["argv"][3:5], ["--profile", "strict"])

    def test_helper_of_an_agent_without_one(self):
        child = self.helper()
        argv, _ = self.start_for_real("claude-code", "--child", child["id"])
        self.assertNotIn("--profile", argv)
        self.assertIn("sandbox run -- git reset --quiet --hard", self.omac_log.read_text())

    def test_helper_refused(self):
        child = self.helper(sandbox_profile="strict")
        self.refused("start", "claude-code", "--child", child["id"], "--sandbox-profile", "wide",
                     message="helper agents take no --sandbox-profile")
        self.omac_help.write_text(OLD_HELP)
        self.refused("start", "claude-code", "--child", child["id"], message="refusing to start")
        self.assertNotIn("sandbox run", self.omac_log.read_text())          # not even the checkout
        record = registry.load(self.state, child["id"])
        self.assertEqual(record["status"], "failed")
        self.assertIn("omac start --profile", record["error"])


if __name__ == "__main__":
    unittest.main()
