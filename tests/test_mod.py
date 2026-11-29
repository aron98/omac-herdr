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

    def test_windows_paths_render_with_forward_slashes(self):
        from pathlib import PureWindowsPath
        files = install.render_mod("omac-herdr", root=PureWindowsPath("C:\\Users\\me\\omac-herdr"),
                                   state=PureWindowsPath("C:\\Users\\me\\.local\\state\\omac-herdr"))
        line = next(l for l in files["main.js"].splitlines() if l.startswith("const DIR"))
        self.assertEqual(line, 'const DIR = "C:/Users/me/.local/state/omac-herdr/requests";')

    def test_installer_io_is_explicitly_utf8(self):
        """Windows defaults to cp1252: every file read/write in the installer path must say
        utf-8 (the mod contains characters like ⏱; a real Windows 11 install failed on it)."""
        import re
        for rel in ("plugin/omac_herdr/install.py", "plugin/omac_herdr/core.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            for call in re.findall(r"\.(?:read_text|write_text)\([^\n]*", src):
                self.assertIn('encoding="utf-8"', call, f"{rel}: {call}")

    def test_requests_only_from_state_dir(self):
        self.assertIn('const DIR = "@STATE_DIR@/requests"', self.source())
        self.assertNotIn("terminals()", self.source())      # content never comes from terminal data


class ProgramsTests(unittest.TestCase):
    def test_merge_keeps_user_entries(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "programs.json").write_text(json.dumps({"programs": {"lazygit": {"name": "Git"}}, "shells": ["xonsh"]}))
            install.install_programs(home)
            data = json.loads((home / "programs.json").read_text())
            self.assertEqual(data["programs"]["lazygit"], {"name": "Git"})
            self.assertEqual(data["shells"], ["xonsh"])
            entry = data["programs"]["omac-claude-code"]
            self.assertEqual(entry["match"], ["omac-claude-code"])
            self.assertEqual(entry["run"], ["sh", "-c", '"$HOME/.local/bin/omac-herdr" start claude-code'])
            self.assertTrue((ROOT / "mod" / "omac-herdr" / Path(entry["icon"]).name).is_file())

    def test_refuses_broken_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "programs.json").write_text("{broken")
            with self.assertRaises(RuntimeError):
                install.install_programs(Path(tmp))
            self.assertEqual((Path(tmp) / "programs.json").read_text(), "{broken")


class WrapperTests(unittest.TestCase):
    def test_wrapper_installs_and_dispatches(self):
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            install.install_wrapper(Path(tmp))
            wrapper = Path(tmp) / "omac-herdr"
            self.assertTrue(wrapper.stat().st_mode & 0o111)
            out = subprocess.run([str(wrapper), "bogus"], capture_output=True, text=True)
            self.assertEqual(out.returncode, 2)
            self.assertIn("usage: omac-herdr", out.stderr)
            out = subprocess.run([str(wrapper), "start", "--help"], capture_output=True, text=True)
            self.assertIn("omac-herdr launch", out.stdout + out.stderr)

    def test_never_overwrites_a_foreign_file(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "omac-herdr").write_text("#!/bin/sh\necho mine\n")
            with self.assertRaises(RuntimeError):
                install.install_wrapper(Path(tmp))
            self.assertIn("mine", (Path(tmp) / "omac-herdr").read_text())

    def test_palette_runs_the_portable_command(self):
        import json
        mod = json.loads(install.render_mod("omac-herdr")["mod.json"])
        for entry in mod["palette"]:
            argv = entry["args"]["argv"]
            self.assertEqual(argv[:2], ["sh", "-c"])
            self.assertTrue(argv[2].startswith('"$HOME/.local/bin/omac-herdr" '), argv)


class RewriterTests(unittest.TestCase):
    def setUp(self):
        from omac_herdr import ptyproxy
        self.rw = ptyproxy.Rewriter({"claude-code": "omac-claude-code"})

    def test_rewrites_app_field_only(self):
        seq = b"hi\x1b]7501;state=idle:app=claude-code:msg=YXBwPWNsYXVkZS1jb2Rl\x1b\\there"
        self.assertEqual(self.rw.feed(seq),
                         b"hi\x1b]7501;state=idle:app=omac-claude-code:msg=YXBwPWNsYXVkZS1jb2Rl\x1b\\there")

    def test_split_across_reads_and_bel_terminator(self):
        data = b"a\x1b]7501;state=working:app=claude-code\x07b"
        out = b"".join(self.rw.feed(data[i:i + 3]) for i in range(0, len(data), 3)) + self.rw.flush()
        self.assertEqual(out, b"a\x1b]7501;state=working:app=omac-claude-code\x07b")

    def test_leaves_everything_else(self):
        for data in (b"plain text app=claude-code", b"\x1b]0;title app=claude-code\x07",
                     b"\x1b]7501;state=idle:app=claude-codex\x1b\\", b"\x1b]7501;state=idle:app=other\x1b\\"):
            self.assertEqual(self.rw.feed(data) + self.rw.flush(), data)

    def test_unterminated_garbage_is_not_held_forever(self):
        from omac_herdr import ptyproxy
        data = b"\x1b]7501;" + b"x" * (ptyproxy.MAX_PENDING + 10)
        self.assertEqual(self.rw.feed(data), data)


if __name__ == "__main__":
    unittest.main()
