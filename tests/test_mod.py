import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))
from omac_herdr import install  # noqa: E402

# fs/promises as the Herdr app provides it to mods (gpui-kit.d.ts). There is no stat():
# calling it threw, a catch swallowed it, and clicks silently wrote no answer.
FS_API = {"readFile", "writeFile", "readdir", "exists", "unlink", "rmdir", "mkdir"}


class ModTests(unittest.TestCase):
    def source(self):
        return (ROOT / "mod" / "omac-herdr" / "main.js").read_text()

    def test_only_supported_fs_calls(self):
        used = set(re.findall(r"\bfs\.(\w+)\(", self.source()))
        self.assertTrue(used, "expected fs usage")
        self.assertLessEqual(used, FS_API, f"unsupported fs calls: {used - FS_API}")

    def test_no_placeholders_left_after_render(self):
        for name in install.CORE_MODS:
            for filename, text in install.render_mod(name, root=Path("/opt/omac-herdr"),
                                                     state=Path("/home/u/.local/state/omac-herdr")).items():
                self.assertNotIn("@ROOT@", text, filename)
                self.assertNotIn("@STATE_DIR@", text, filename)

    def test_requests_only_from_state_dir(self):
        self.assertIn('const DIR = "@STATE_DIR@/requests"', self.source())
        self.assertNotIn("terminals()", self.source())      # content never comes from terminal data


if __name__ == "__main__":
    unittest.main()
