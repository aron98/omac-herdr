import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))
from omac_herdr import cleanup, core, gitwt, registry  # noqa: E402

OLD = time.time() - 30 * cleanup.DAY


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.state = self.tmp / "state"
        self.worktrees = self.tmp / "worktrees"
        for p in (mock.patch.object(cleanup, "state_dirs", return_value=[self.state]),
                  mock.patch.object(core, "worktrees_root", return_value=self.worktrees)):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def record(self, **fields):
        rec = {"id": registry.new_id(), "parent": None, "depth": 0, "harness": "claude-code", "status": "running",
               "created": OLD, **fields}
        path = self.state / "agents" / f"{rec['id']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        rec.setdefault("updated", OLD)
        path.write_text(json.dumps(rec))
        return rec

    def helper(self, **fields):
        wt = self.worktrees / "repo" / registry.new_id()
        wt.mkdir(parents=True)
        return self.record(parent="aaaaaaaaaa", depth=1, branch="b", repo=str(self.tmp / "repo"),
                           worktree=str(wt), **fields)

    def plan(self, alive=(), changes=None):
        with mock.patch.object(cleanup, "process_alive", side_effect=lambda pid: pid in alive), \
                mock.patch.object(gitwt, "sandboxed_status", return_value=(True, changes or [])):
            return cleanup.plan()

    def kinds(self, items):
        return sorted((i.kind, i.action) for i in items if i.action != "prune")

    def test_old_dead_record_deleted(self):
        self.record(pid=111)
        self.assertEqual(self.kinds(self.plan()), [("record", "delete")])

    def test_kept_when_running_recent_or_resumable(self):
        self.record(pid=111)                                    # running
        self.record(pid=222, updated=time.time())               # recent
        resumable = self.record(pid=333)
        (self.state / "sessions").mkdir(parents=True)
        (self.state / "sessions" / "t1.json").write_text(json.dumps(
            {"resume_argv": ["python3", "x/launch.py", "resume", "--agent-id", resumable["id"]]}))
        core_resumable = self.record(pid=444)
        (self.state / "sessions" / "core-t2.json").write_text(json.dumps({"agent_id": core_resumable["id"]}))
        self.assertEqual(self.kinds(self.plan(alive={111})), [])

    def test_records_without_pid_are_conservative(self):
        self.record(updated=time.time())                        # unknown process, recent: keep
        self.helper(updated=time.time())                        # its worktree must not be touched
        self.assertEqual(self.kinds(self.plan()), [])

    def test_worktree_checked_in_the_helpers_sandbox(self):
        helper = self.helper(status="stopped", pid=222, sandbox_profile="strict")
        with mock.patch.object(cleanup, "process_alive", return_value=False), \
                mock.patch.object(gitwt, "sandboxed_status", return_value=(True, [])) as status:
            cleanup.plan()
        status.assert_called_once_with(helper["worktree"], sandbox_profile="strict")

    def test_helper_worktrees(self):
        running = self.helper(pid=111)
        clean = self.helper(pid=222, status="stopped")
        dirty = self.helper(pid=333, status="exited")
        pending = self.helper(status="awaiting-approval")
        with mock.patch.object(cleanup, "process_alive", side_effect=lambda pid: pid == 111), \
                mock.patch.object(gitwt, "sandboxed_status",
                                  side_effect=lambda wt, **_: (True, [" M x"] if wt == dirty["worktree"] else [])):
            items = cleanup.plan()
        by_target = {i.target: i.action for i in items if i.kind == "worktree"}
        self.assertEqual(by_target, {clean["worktree"]: "remove", dirty["worktree"]: "ask"})
        self.assertNotIn(running["worktree"], by_target)
        self.assertNotIn(pending["worktree"], by_target)

    def test_status_unknown_leaves_worktree(self):
        self.helper(pid=222, status="stopped")
        with mock.patch.object(cleanup, "process_alive", return_value=False), \
                mock.patch.object(gitwt, "sandboxed_status", return_value=(False, [])):
            self.assertEqual([i for i in cleanup.plan() if i.kind == "worktree"], [])

    def test_never_outside_our_worktrees(self):
        outside = self.tmp / "elsewhere"
        outside.mkdir()
        self.record(parent="aaaaaaaaaa", depth=1, branch="b", repo=str(self.tmp), worktree=str(outside),
                    pid=1, status="stopped")
        with mock.patch.object(cleanup, "process_alive", return_value=False), \
                mock.patch.object(gitwt, "sandboxed_status", return_value=(True, [])):
            items = cleanup.plan()
        self.assertFalse([i for i in items if i.kind == "worktree"])

    def test_orphans(self):
        (self.state / "inbox").mkdir(parents=True)
        (self.state / "inbox" / "zzzzzzzzzz.json").write_text("[]")
        (self.state / "requests").mkdir(parents=True)
        req = self.state / "requests" / "r1.json"
        req.write_text(json.dumps({"relay_pid": 99999999}))
        os.utime(req, (OLD, OLD))
        fresh = self.state / "requests" / "r2.json"
        fresh.write_text(json.dumps({"relay_pid": 99999999}))
        (self.state / "sessions").mkdir(parents=True)
        old_session = self.state / "sessions" / "t9.json"
        old_session.write_text("{}")
        os.utime(old_session, (OLD - 30 * cleanup.DAY,) * 2)
        items = self.plan()
        self.assertEqual(sorted((i.kind, Path(i.target).name) for i in items if i.action == "delete"),
                         [("mailbox", "zzzzzzzzzz.json"), ("request", "r1.json"), ("session", "t9.json")])

    def test_apply_asks_before_discarding(self):
        dirty = self.helper(pid=333, status="exited")
        clean = self.helper(pid=222, status="stopped")
        old = self.record(pid=444)
        with mock.patch.object(cleanup, "process_alive", return_value=False), \
                mock.patch.object(gitwt, "sandboxed_status",
                                  side_effect=lambda wt, **_: (True, [" M x"] if wt == dirty["worktree"] else [])):
            items = cleanup.plan()
        asked = []
        with mock.patch.object(gitwt, "remove_worktree") as rm, mock.patch.object(gitwt, "git"):
            cleanup.apply(items, confirm=lambda item: asked.append(item.target) or False, log=lambda m: None)
        self.assertEqual(asked, [dirty["worktree"]])
        rm.assert_called_once_with(str(self.tmp / "repo"), clean["worktree"])
        self.assertTrue(registry.load(self.state, clean["id"])["worktree_removed"])
        self.assertFalse(registry.load(self.state, dirty["id"]).get("worktree_removed"))
        self.assertIsNone(registry.load(self.state, old["id"]))

    def test_summary(self):
        self.record(pid=1)
        self.assertEqual(cleanup.summary(self.plan()), "1 old agent record")

    def test_process_alive_checks_the_command(self):
        self.assertFalse(cleanup.process_alive(None))
        self.assertFalse(cleanup.process_alive(99999999))
        self.assertFalse(cleanup.process_alive(os.getpid()))     # alive, but not omac/launcher


if __name__ == "__main__":
    unittest.main()
