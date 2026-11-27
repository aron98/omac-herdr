import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugin"))

import action  # noqa: E402
from omac_herdr import doctor  # noqa: E402


class VersionTests(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(doctor.version_tuple("herdr 0.9.5"), (0, 9, 5))
        self.assertEqual(doctor.version_tuple("omac 0.14.0"), (0, 14, 0))
        self.assertIsNone(doctor.version_tuple("garbage"))

    def test_old_herdr_fails(self):
        with mock.patch.object(doctor, "run", return_value=(0, "herdr 0.9.4")):
            self.assertEqual(doctor.check_herdr().status, doctor.FAIL)

    def test_dev_omac_warns(self):
        with mock.patch.object(doctor, "run", return_value=(0, "omac 0.1.0-dev")), \
                mock.patch.object(doctor.shutil, "which", return_value="/usr/bin/omac"):
            self.assertEqual(doctor.check_omac().status, doctor.WARN)


class SandboxProbeTests(unittest.TestCase):
    def probe(self, output, code=0):
        with mock.patch.object(doctor, "sandbox_probe", return_value=(code, output)), \
                mock.patch.object(doctor.shutil, "which", return_value="/usr/bin/omac"):
            return {c.name: c.status for c in doctor.check_sandbox_isolation()}

    def test_clean(self):
        result = self.probe("")
        self.assertEqual(set(result.values()), {doctor.OK})

    def test_writable_plugin_fails(self):
        self.assertEqual(self.probe("WRITABLE plugin")["sandbox cannot write our files"], doctor.FAIL)

    def test_socket_leak_fails(self):
        self.assertEqual(self.probe("SOCKET_REACHABLE")["sandbox cannot reach herdr"], doctor.FAIL)
        self.assertEqual(self.probe("HERDR_ENV_VISIBLE")["sandbox cannot reach herdr"], doctor.FAIL)

    def test_probe_failure_warns(self):
        self.assertEqual(set(self.probe("boom", code=1).values()), {doctor.WARN})


class TreeHashTests(unittest.TestCase):
    def test_detects_changes_and_ignores_pycache(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "a.txt").write_text("1")
            first = doctor.tree_hash(root)
            (root / "__pycache__").mkdir()
            (root / "__pycache__" / "x.pyc").write_text("junk")
            self.assertEqual(doctor.tree_hash(root), first)
            (root / "a.txt").write_text("2")
            self.assertNotEqual(doctor.tree_hash(root), first)


class WorktreePathTests(unittest.TestCase):
    def test_finds_nested_path(self):
        ctx = {"workspace_id": "w2", "worktree": {"path": "/repo/.worktrees/feat"}}
        self.assertEqual(action.worktree_path(ctx, {}), "/repo/.worktrees/feat")

    def test_ignores_relative_and_missing(self):
        self.assertIsNone(action.worktree_path({"path": "relative"}, {}))
        self.assertIsNone(action.worktree_path({}, {}))


if __name__ == "__main__":
    unittest.main()
