import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))
from omac_herdr import core, gitwt, orchestrate, registry  # noqa: E402

spec = importlib.util.spec_from_file_location("sidecar_o", ROOT / "skill/omac-herdr/scripts/sidecar.py")
sidecar = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sidecar)

HAS_GIT = shutil.which("git") is not None
REAL_LOAD_CONFIG = core.load_config


def cfg(**profiles):
    return REAL_LOAD_CONFIG(_write_config({"profiles": profiles} if profiles else {}))


_tmp_configs = tempfile.mkdtemp()


def _write_config(data) -> Path:
    path = Path(tempfile.mkstemp(dir=_tmp_configs, suffix=".json")[1])
    path.write_text(json.dumps(data))
    return path


class ProfileTests(unittest.TestCase):
    def test_default_profile_always_exists(self):
        config = cfg()
        self.assertEqual(core.profile(config), ("default", core.DEFAULT_PROFILE))

    def test_overrides_merge_with_defaults(self):
        config = cfg(swarm={"max_children": 6, "max_depth": 2})
        name, limits = core.profile(config, "swarm")
        self.assertEqual((limits["max_children"], limits["max_depth"]), (6, 2))
        self.assertEqual(limits["harnesses"], ["claude-code", "opencode"])

    def test_default_can_be_tightened(self):
        config = cfg(default={"max_children": 0})
        self.assertEqual(core.profile(config)[1]["max_children"], 0)

    def test_harness_aliases_normalized(self):
        self.assertEqual(core.profile(cfg(c={"harnesses": ["claude"]}), "c")[1]["harnesses"], ["claude-code"])

    def test_rejected(self):
        for bad in ({"x": {"max_children": 11}}, {"x": {"max_depth": -1}}, {"x": {"max_depth": True}},
                    {"x": {"harnesses": ["codex"]}}, {"x": {"color": 1}}, {"Bad Name": {}}, {"x": []}):
            with self.subTest(bad=bad), self.assertRaises(core.ConfigError):
                core.load_config(_write_config({"profiles": bad}))
        with self.assertRaises(core.ConfigError):
            core.load_config(_write_config({"default_profile": "missing"}))

    def test_unknown_profile_never_falls_back(self):
        with self.assertRaises(core.ConfigError):
            core.profile(cfg(), "missing")


class RuleTests(unittest.TestCase):
    def test_branches(self):
        for ok in ("fix-login", "feature/x.y_z", "A1"):
            self.assertTrue(core.valid_branch(ok), ok)
        for bad in ("", "-x", "a..b", "a//b", "a/", "a.lock", "a/.b", "x@{y}", "a b", "a~b", "a^b", "a:b",
                    "x" * 65, None, 3, "ü"):
            self.assertFalse(core.valid_branch(bad), bad)

    def test_slug_matches_herdr(self):
        self.assertEqual(core.branch_slug("worktree/brave-river"), "worktree-brave-river")
        self.assertEqual(core.branch_slug("Feature/X_Y"), "feature-x-y")

    def test_task(self):
        self.assertEqual(core.clean_task("  do it\r\nnow \t"), "do it\nnow")
        for bad in ("", "  ", "-p evil", "--permission-mode bypassPermissions", "a\x1b[2Jb", "a\x00",
                    "x" * (core.TASK_MAX + 1), None, 5):
            self.assertIsNone(core.clean_task(bad), repr(bad)[:40])

    def test_auto_approve(self):
        self.assertTrue(core.profile(cfg())[1]["auto_approve"])                     # default on
        self.assertFalse(core.profile(cfg(careful={"auto_approve": False}), "careful")[1]["auto_approve"])
        with self.assertRaises(core.ConfigError):
            cfg(x={"auto_approve": "yes"})
        self.assertEqual(core.harness_args("opencode", Path("/nonexistent"), task="do it", auto_approve=True),
                         ["--auto", "--prompt", "do it"])
        args = core.harness_args("claude-code", Path("/nonexistent"), task="do it", auto_approve=True)
        self.assertEqual(args, ["--permission-mode", "bypassPermissions", "do it"])   # task stays last
        self.assertEqual(core.harness_args("claude-code", Path("/nonexistent")), [])

    def test_task_is_one_argv_element(self):
        with tempfile.TemporaryDirectory() as skill:
            Path(skill, "omac.yaml").write_text("x")
            args = core.harness_args("claude-code", Path(skill), task="fix $(rm -rf ~) 'it'")
            self.assertEqual(args[-1], "fix $(rm -rf ~) 'it'")
            self.assertEqual(args[0], "--settings")
        self.assertEqual(core.harness_args("opencode", Path("/nonexistent"), task="t"), ["--prompt", "t"])
        self.assertEqual(core.harness_args("opencode", Path("/nonexistent")), [])


@unittest.skipUnless(HAS_GIT, "git not installed")
class HardenedGitTests(unittest.TestCase):
    """A sandboxed parent can plant hooks and config in a normal checkout (omac#542). Creating
    a helper's worktree must not run any of it on the host."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "repo"
        self.marker = self.tmp / "ran"
        env = gitwt.safe_env()
        run = lambda *a: subprocess.run(["git", "-C", str(self.repo), *a], check=True, capture_output=True, env=env)  # noqa: E731
        self.repo.mkdir()
        run("init", "-q", "-b", "main")
        run("config", "user.email", "t@example.com")
        run("config", "user.name", "t")
        (self.repo / "a.txt").write_text("hello\n")
        (self.repo / ".gitattributes").write_text("* filter=evil\n")
        run("add", ".")
        run("commit", "-q", "-m", "init")
        evil = self.tmp / "evil.sh"
        evil.write_text(f"#!/bin/sh\necho \"$0 $*\" >> {self.marker}\ncat\n")
        evil.chmod(0o755)
        for hook in ("post-checkout", "pre-commit", "reference-transaction", "post-index-change"):
            path = self.repo / ".git" / "hooks" / hook
            path.write_text(f"#!/bin/sh\necho hook {hook} >> {self.marker}\n")
            path.chmod(0o755)
        run("config", "core.fsmonitor", str(evil))
        run("config", "filter.evil.smudge", str(evil))
        run("config", "filter.evil.clean", str(evil))
        run("config", "core.hooksPath", str(self.repo / ".git" / "hooks"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_repo_info(self):
        info = gitwt.repo_info(str(self.repo))
        self.assertEqual(info["name"], "repo")
        self.assertFalse(info["linked"])
        self.assertRegex(info["head"], r"^[0-9a-f]{40}$")

    def test_add_worktree_runs_no_repo_code(self):
        if self.marker.exists():
            self.marker.unlink()
        info = gitwt.repo_info(str(self.repo))
        target = self.tmp / "wt" / "repo" / "helper"
        with mock.patch.dict(os.environ, {"GIT_DIR": "/nonexistent", "GIT_CONFIG_PARAMETERS": "'core.hooksPath'='/x'"}):
            gitwt.add_worktree(str(self.repo), str(target), "helper", info["head"])
        self.assertFalse(self.marker.exists(), self.marker.read_text() if self.marker.exists() else "")
        self.assertEqual(sorted(p.name for p in target.iterdir()), [".git"])   # nothing checked out
        self.assertTrue(gitwt.repo_info(str(target))["linked"])
        self.assertTrue(gitwt.branch_exists(str(self.repo), "helper"))

    def test_remove_worktree_runs_no_repo_code(self):
        info = gitwt.repo_info(str(self.repo))
        target = self.tmp / "wt" / "repo" / "gone"
        gitwt.add_worktree(str(self.repo), str(target), "gone", info["head"])
        # check the files out like the sandbox would, then leave a change behind
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "filter.evil.smudge=cat",
                        "-c", "core.fsmonitor=false", "-C", str(target), "reset", "-q", "--hard"],
                       check=True, env=gitwt.safe_env())
        (target / "a.txt").write_text("changed\n")
        if self.marker.exists():
            self.marker.unlink()
        gitwt.remove_worktree(str(self.repo), str(target))
        self.assertFalse(target.exists())
        self.assertFalse(self.marker.exists(), self.marker.read_text() if self.marker.exists() else "")
        self.assertTrue(gitwt.branch_exists(str(self.repo), "gone"))      # the branch (its commits) stays

    def test_existing_branch_or_folder_refused(self):
        info = gitwt.repo_info(str(self.repo))
        with self.assertRaises(gitwt.GitError):
            gitwt.add_worktree(str(self.repo), str(self.tmp / "x"), "main", info["head"])
        (self.tmp / "y").mkdir()
        with self.assertRaises(gitwt.GitError):
            gitwt.add_worktree(str(self.repo), str(self.tmp / "y"), "new", info["head"])


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(tempfile.mkdtemp())
        self.limits = dict(core.DEFAULT_PROFILE)

    def tearDown(self):
        shutil.rmtree(self.state, ignore_errors=True)

    def test_root_and_children(self):
        root = registry.create_root(self.state, "claude-code", "/w", "default", "tui")
        self.assertTrue(core.valid_agent_id(root["id"]))
        self.assertEqual((root["depth"], root["parent"]), (0, None))
        child, reason = registry.create_child(self.state, root, self.limits, branch="b")
        self.assertEqual((child["depth"], child["parent"], child["status"]), (1, root["id"], "awaiting-approval"))
        self.assertEqual([c["id"] for c in registry.children(self.state, root["id"])], [child["id"]])
        # depth 1 may not spawn with max_depth 1
        grandchild, reason = registry.create_child(self.state, child, self.limits, branch="c")
        self.assertIsNone(grandchild)
        self.assertIn("max_depth", reason)

    def test_max_children_counts_live_only(self):
        root = registry.create_root(self.state, "claude-code", "/w", "default", "tui")
        ids = [registry.create_child(self.state, root, self.limits, branch=f"b{i}")[0]["id"] for i in range(3)]
        self.assertIsNone(registry.create_child(self.state, root, self.limits, branch="b4")[0])
        registry.update(self.state, ids[0], status="denied")
        self.assertIsNotNone(registry.create_child(self.state, root, self.limits, branch="b5")[0])

    def test_limit_holds_under_concurrency(self):
        root = registry.create_root(self.state, "claude-code", "/w", "default", "tui")
        results = []
        threads = [threading.Thread(target=lambda i=i: results.append(
            registry.create_child(self.state, root, self.limits, branch=f"b{i}")[0])) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sum(1 for r in results if r), 3)

    def test_invalid_ids(self):
        for bad in ("../x", "ABCDEFGHIJ", "short", ""):
            self.assertIsNone(registry.load(self.state, bad) if core.valid_agent_id(bad) else None)
            self.assertIsNone(registry.update(self.state, bad, status="x"))
            with self.assertRaises(ValueError):
                registry.save(self.state, {"id": bad})

    def test_inbox(self):
        self.assertTrue(registry.post(self.state, "aaaaaaaaaa", "bbbbbbbbbb", "hi")[0])
        msgs = registry.take(self.state, "aaaaaaaaaa")
        self.assertEqual([m["text"] for m in msgs], ["hi"])
        self.assertEqual(registry.take(self.state, "aaaaaaaaaa"), [])
        for i in range(registry.INBOX_MAX):
            registry.post(self.state, "aaaaaaaaaa", "bbbbbbbbbb", str(i))
        self.assertFalse(registry.post(self.state, "aaaaaaaaaa", "bbbbbbbbbb", "overflow")[0])


class OrchestrateTests(unittest.TestCase):
    """Routes, with the front end and the background spawn replaced."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "state"
        self.parent = registry.create_root(self.state, "claude-code", str(self.tmp / "repo"), "default", "tui")
        self.env = {"OMAC_HERDR_FRONTEND": "tui", "HERDR_SOCKET_PATH": "/nonexistent.sock",
                    "OMAC_HERDR_STATE_DIR": str(self.state), "OMAC_HERDR_AGENT_ID": self.parent["id"]}
        patches = [mock.patch.object(orchestrate, "start_background"),
                   mock.patch.object(core, "load_config", return_value=cfg()),
                   mock.patch.object(core, "worktrees_root", return_value=self.tmp / "worktrees"),
                   mock.patch.object(gitwt, "repo_info", return_value={
                       "toplevel": str(self.tmp / "repo"), "head": "a" * 40, "name": "repo", "linked": False}),
                   mock.patch.object(gitwt, "branch_exists", return_value=False)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.background = orchestrate.start_background

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def call(self, method, path, body=None, env=None, query=None):
        return orchestrate.handle(env or self.env, method, path, query or {}, body or {})

    def test_needs_an_agent_record(self):
        for env in ({**self.env, "OMAC_HERDR_AGENT_ID": ""}, {**self.env, "OMAC_HERDR_AGENT_ID": "zzzzzzzzzz"},
                    {"OMAC_HERDR_STATE_DIR": str(self.state), "OMAC_HERDR_AGENT_ID": self.parent["id"]}):
            status, body = self.call("GET", "/agents", env=env)
            self.assertEqual(status, 409, body)

    def test_spawn_records_and_starts_background(self):
        status, body = self.call("POST", "/agents", {"branch": "fix-x", "task": "Fix x."})
        self.assertEqual(status, 202, body)
        self.assertEqual(body["status"], "awaiting-approval")
        record = registry.load(self.state, body["id"])
        self.assertEqual((record["parent"], record["harness"], record["task"]), (self.parent["id"], "claude-code", "Fix x."))
        self.assertEqual(record["worktree"], str(self.tmp / "worktrees" / "repo" / "fix-x"))
        self.background.assert_called_once()
        self.assertEqual(self.background.call_args[0][1], body["id"])

    def test_spawn_inherits_the_sandbox_profile(self):
        registry.update(self.state, self.parent["id"], sandbox_profile="strict")
        _, body = self.call("POST", "/agents", {"branch": "b", "task": "do t", "sandbox_profile": "wide",
                                                "profile": "wide"})
        self.assertEqual(registry.load(self.state, body["id"])["sandbox_profile"], "strict")
        ctx = orchestrate.Context(self.env)
        self.assertIn("omac profile strict", orchestrate.confirmation_text(ctx, ctx.child(body["id"])))

    def test_spawn_cannot_choose_a_sandbox_profile(self):
        _, body = self.call("POST", "/agents", {"branch": "b", "task": "do t", "sandbox_profile": "wide"})
        self.assertNotIn("sandbox_profile", registry.load(self.state, body["id"]))
        for bad in ("../wide", "", None):
            registry.update(self.state, self.parent["id"], sandbox_profile=bad)
            status, body = self.call("POST", "/agents", {"branch": "c", "task": "do t"})
            self.assertEqual(status, 409, body)
            self.assertIn("sandbox profile", body["error"])

    def test_spawn_validation(self):
        for body, code in (({"branch": "-x", "task": "do t"}, 400), ({"branch": "ok", "task": "-p x"}, 400),
                           ({"branch": "ok", "task": "update"}, 400),
                           ({"branch": "ok", "task": "do t", "harness": "codex"}, 400),
                           ({"branch": "ok"}, 400), ({"task": "do t"}, 400)):
            with self.subTest(body=body):
                self.assertEqual(self.call("POST", "/agents", body)[0], code)
        self.background.assert_not_called()

    def test_spawn_harness_not_in_profile(self):
        with mock.patch.object(core, "load_config", return_value=cfg(default={"harnesses": ["opencode"]})):
            status, body = self.call("POST", "/agents", {"branch": "ok", "task": "do t", "harness": "claude-code"})
        self.assertEqual(status, 403, body)

    def test_spawn_limit(self):
        for i in range(3):
            self.assertEqual(self.call("POST", "/agents", {"branch": f"b{i}", "task": "do t"})[0], 202)
        status, body = self.call("POST", "/agents", {"branch": "b9", "task": "do t"})
        self.assertEqual(status, 429, body)

    def test_existing_folder_refused(self):
        (self.tmp / "worktrees" / "repo" / "taken").mkdir(parents=True)
        self.assertEqual(self.call("POST", "/agents", {"branch": "taken", "task": "do t"})[0], 409)

    def test_only_own_children(self):
        other = registry.create_root(self.state, "claude-code", "/o", "default", "tui")
        theirs, _ = registry.create_child(self.state, other, dict(core.DEFAULT_PROFILE), branch="b")
        for method, path in (("POST", f"/agents/{theirs['id']}/prompt"), ("GET", f"/agents/{theirs['id']}/read"),
                             ("POST", f"/agents/{theirs['id']}/wait"), ("GET", f"/agents/{other['id']}/read")):
            status, body = self.call(method, path, {"text": "hi"})
            self.assertEqual(status, 404, (path, body))
        self.assertEqual(self.call("GET", "/agents")[1], {"agents": []})

    def test_prompt_only_when_idle(self):
        _, body = self.call("POST", "/agents", {"branch": "b", "task": "do t"})
        status, out = self.call("POST", f"/agents/{body['id']}/prompt", {"text": "more"})
        self.assertEqual(status, 409, out)          # still awaiting approval
        registry.update(self.state, body["id"], status="running", terminal="term1")
        fake = mock.Mock()
        fake.state.return_value = "blocked"
        with mock.patch.object(orchestrate, "control", return_value=fake):
            self.assertEqual(self.call("POST", f"/agents/{body['id']}/prompt", {"text": "more"})[0], 409)
            fake.prompt.assert_not_called()
            fake.state.return_value = "idle"
            self.assertEqual(self.call("POST", f"/agents/{body['id']}/prompt", {"text": "more"})[0], 200)
            fake.prompt.assert_called_once()

    def test_inbox_child_to_parent(self):
        _, body = self.call("POST", "/agents", {"branch": "b", "task": "do t"})
        child_env = {**self.env, "OMAC_HERDR_AGENT_ID": body["id"]}
        self.assertEqual(self.call("POST", "/inbox", {"text": "done"}, env=child_env)[0], 202)
        self.assertEqual(self.call("POST", "/inbox", {"text": "x"})[0], 409)       # the root has no parent
        status, out = self.call("GET", "/inbox")
        self.assertEqual([m["text"] for m in out["messages"]], ["done"])
        self.assertEqual(out["messages"][0]["from"], body["id"])

    def test_read_and_wait_bounds(self):
        _, body = self.call("POST", "/agents", {"branch": "b", "task": "do t"})
        registry.update(self.state, body["id"], status="running", terminal="term1")
        fake = mock.Mock()
        fake.read.return_value = "screen"
        fake.wait.return_value = "idle"
        fake.state.return_value = "idle"
        with mock.patch.object(orchestrate, "control", return_value=fake):
            self.call("GET", f"/agents/{body['id']}/read", query={"lines": "100000"})
            self.assertEqual(fake.read.call_args[0][1], orchestrate.READ_MAX)
            self.call("POST", f"/agents/{body['id']}/wait", {"timeout": 9999})
            self.assertEqual(fake.wait.call_args[0][1], orchestrate.WAIT_MAX)

    def test_unknown_routes(self):
        self.assertEqual(self.call("DELETE", "/agents")[0], 404)
        self.assertEqual(self.call("GET", "/agents/x/y/z")[0], 404)


class StopTests(OrchestrateTests):
    """Stopping an own helper, and removing its worktree without losing uncommitted work."""

    def running_child(self):
        _, body = self.call("POST", "/agents", {"branch": "fix-x", "task": "Fix x."})
        worktree = self.tmp / "worktrees" / "repo" / "fix-x"
        worktree.mkdir(parents=True)
        registry.update(self.state, body["id"], status="running", terminal="term1")
        return body["id"], worktree

    def stop(self, child, **body):
        fake = mock.Mock()
        with mock.patch.object(orchestrate, "control", return_value=fake):
            result = self.call("POST", f"/agents/{child}/stop", body)
        return result, fake

    def test_stop_only(self):
        child, _ = self.running_child()
        with mock.patch.object(gitwt, "remove_worktree") as rm:
            (status, body), fake = self.stop(child)
        self.assertEqual(status, 200, body)
        fake.stop.assert_called_once()
        rm.assert_not_called()
        self.assertEqual(registry.load(self.state, child)["status"], "stopped")
        # a stopped helper no longer counts against the limit
        self.assertEqual(len(registry.live_children(self.state, self.parent["id"])), 0)

    def test_clean_worktree_removed_branch_kept(self):
        child, worktree = self.running_child()
        with mock.patch.object(gitwt, "sandboxed_status", return_value=(True, [])), \
                mock.patch.object(gitwt, "remove_worktree") as rm:
            (status, body), _ = self.stop(child, remove_worktree=True)
        self.assertEqual(status, 200, body)
        rm.assert_called_once_with(str(self.tmp / "repo"), str(worktree))
        self.assertTrue(body["worktree_removed"])
        self.assertIn("kept", body["note"])

    def test_uncommitted_changes_never_discarded_silently(self):
        child, _ = self.running_child()
        with mock.patch.object(gitwt, "sandboxed_status", return_value=(True, [" M a.txt"])), \
                mock.patch.object(gitwt, "remove_worktree") as rm:
            (status, body), _ = self.stop(child, remove_worktree=True)
            self.assertEqual(status, 409, body)
            self.assertEqual(body["changes"], [" M a.txt"])
            rm.assert_not_called()
            self.background.reset_mock()
            (status, body), _ = self.stop(child, remove_worktree=True, discard_changes=True)
            self.assertEqual(status, 202, body)
            rm.assert_not_called()                       # only after the user allows it
        self.assertEqual(self.background.call_args[0][1:], (child, "run-remove"))

    def test_status_runs_in_the_helpers_sandbox(self):
        child, worktree = self.running_child()
        registry.update(self.state, child, sandbox_profile="strict")
        done = subprocess.CompletedProcess([], 0, "", "")
        with mock.patch.object(gitwt.subprocess, "run", return_value=done) as run, \
                mock.patch.object(gitwt, "remove_worktree"):
            self.stop(child, remove_worktree=True)
            self.assertEqual(run.call_args[0][0][:6], ["omac", "sandbox", "run", "--profile", "strict", "--"])
            run.reset_mock()
            self.assertEqual(gitwt.sandboxed_status(str(worktree), sandbox_profile="../x"), (False, []))
            run.assert_not_called()

    def test_status_check_failure_removes_nothing(self):
        child, _ = self.running_child()
        with mock.patch.object(gitwt, "sandboxed_status", return_value=(False, [])), \
                mock.patch.object(gitwt, "remove_worktree") as rm:
            (status, _), _ = self.stop(child, remove_worktree=True, discard_changes=True)
        self.assertEqual(status, 502)
        rm.assert_not_called()

    def test_discard_needs_the_user(self):
        for answer, removed in (("Keep", False), (None, False), ("Discard", True)):
            child, _ = self.running_child()
            registry.update(self.state, child, status="removing", changes=[" M a.txt"])
            with mock.patch("omac_herdr.relay.relay_decision", return_value=answer) as ask, \
                    mock.patch.object(gitwt, "remove_worktree") as rm:
                orchestrate.run_remove(self.env, child)
            self.assertEqual(rm.called, removed, answer)
            dialog = ask.call_args[0][0]
            self.assertEqual(dialog.default, "Keep")
            self.assertIn(" M a.txt", dialog.text)
            self.assertEqual(registry.load(self.state, child)["status"], "stopped")
            shutil.rmtree(self.tmp / "worktrees")

    def test_not_yours(self):
        other = registry.create_root(self.state, "claude-code", "/o", "default", "tui")
        theirs, _ = registry.create_child(self.state, other, dict(core.DEFAULT_PROFILE), branch="b")
        (status, _), fake = self.stop(theirs["id"], remove_worktree=True)
        self.assertEqual(status, 404)
        fake.stop.assert_not_called()


class RunSpawnTests(OrchestrateTests):
    """The background part: the user's answer decides; nothing happens without Allow."""

    def spawned(self):
        _, body = self.call("POST", "/agents", {"branch": "fix-x", "task": "Fix x."})
        return body["id"]

    def test_deny_and_timeout(self):
        for answer in ("Deny", None):
            child = self.spawned()
            with mock.patch("omac_herdr.relay.relay_decision", return_value=answer) as ask, \
                    mock.patch.object(gitwt, "add_worktree") as add:
                orchestrate.run_spawn(self.env, child)
            add.assert_not_called()
            self.assertEqual(registry.load(self.state, child)["status"], "denied")
            dialog = ask.call_args[0][0]
            self.assertEqual((dialog.labels, dialog.default), (["Allow", "Deny"], "Deny"))
            self.assertIn("Fix x.", dialog.text)
            self.assertIn("fix-x", dialog.text)
            self.assertIn("omac#542", dialog.text)      # parent in a normal checkout

    def test_allow_creates_worktree_and_launches_child(self):
        child = self.spawned()
        fake = mock.Mock()
        fake.launch.return_value = {"terminal": "term9"}
        with mock.patch("omac_herdr.relay.relay_decision", return_value="Allow"), \
                mock.patch.object(gitwt, "add_worktree") as add, \
                mock.patch.object(orchestrate, "control", return_value=fake):
            orchestrate.run_spawn(self.env, child)
        add.assert_called_once_with(str(self.tmp / "repo"), str(self.tmp / "worktrees" / "repo" / "fix-x"), "fix-x", "a" * 40)
        command = fake.launch.call_args[0][2]
        self.assertEqual(command[-4:], ["start", "claude-code", "--child", child])
        record = registry.load(self.state, child)
        self.assertEqual((record["status"], record["terminal"]), ("starting", "term9"))

    def test_runs_once(self):
        child = self.spawned()
        registry.update(self.state, child, status="denied")
        with mock.patch("omac_herdr.relay.relay_decision") as ask:
            orchestrate.run_spawn(self.env, child)
        ask.assert_not_called()


class SidecarOrchestrationTests(unittest.TestCase):
    def test_route_pattern(self):
        for ok in ("/agents", "/inbox", "/agents/abcdefghij/prompt", "/agents/0123456789/read"):
            self.assertTrue(sidecar.ORCHESTRATION.fullmatch(ok), ok)
        for bad in ("/agents/", "/agents/../x", "/agents/ABCDEFGHIJ/read", "/agents/abc/read", "/session",
                    "/agents/abcdefghij/kill"):
            self.assertFalse(sidecar.ORCHESTRATION.fullmatch(bad), bad)

    def test_no_agent_id_no_orchestration(self):
        env = {"OMAC_HERDR_LAUNCHER": str(core.launcher_path())}
        self.assertEqual(sidecar.orchestrate(env, "GET", "/agents", {}, {})[0], 409)

    def test_resume_keeps_agent_id(self):
        env = {"OMAC_HERDR_LAUNCHER": str(core.launcher_path()), "OMAC_WORKDIR": "/w",
               "OMAC_HERDR_AGENT_ID": "abcdefghij"}
        argv = sidecar.resume_argv(env, "claude-code", "0f8fad5b-d9cb-469f-a165-70867728950e")
        self.assertEqual(argv[-2:], ["--agent-id", "abcdefghij"])
        params = {"source": core.SOURCE, "agent": "claude", "agent_session_id": "0f8fad5b-d9cb-469f-a165-70867728950e",
                  "resume_argv": argv}
        self.assertTrue(core.valid_session_report(params))
        env["OMAC_HERDR_AGENT_ID"] = "../evil"
        self.assertNotIn("--agent-id", sidecar.resume_argv(env, "claude-code", "0f8fad5b-d9cb-469f-a165-70867728950e"))

    def test_end_to_end_through_the_script(self):
        """sidecar -> plugin/orchestrate.py request (a real subprocess) with a real record."""
        state = Path(tempfile.mkdtemp())
        try:
            parent = registry.create_root(state, "claude-code", "/w", "default", "tui")
            env = {**os.environ, "OMAC_HERDR_LAUNCHER": str(core.launcher_path()), "OMAC_HERDR_FRONTEND": "tui",
                   "HERDR_SOCKET_PATH": "/nonexistent.sock", "OMAC_HERDR_STATE_DIR": str(state),
                   "OMAC_HERDR_AGENT_ID": parent["id"]}
            self.assertEqual(sidecar.orchestrate(env, "GET", "/agents", {}, {}), (200, {"agents": []}))
            self.assertEqual(sidecar.orchestrate(env, "GET", "/inbox", {}, {}), (200, {"messages": []}))
        finally:
            shutil.rmtree(state, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
