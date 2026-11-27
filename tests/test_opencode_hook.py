import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import shutil
import subprocess
import unittest
from pathlib import Path

TEST = Path(__file__).with_name("opencode_hook.test.mjs")


@unittest.skipUnless(shutil.which("node"), "node not installed")
class OpenCodeHookTests(unittest.TestCase):
    def test_node_suite(self):
        out = subprocess.run(["node", "--test", str(TEST)], capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)


if __name__ == "__main__":
    unittest.main()
