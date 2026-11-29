import _isolate  # noqa: F401  (must come first: strips HC_/HERDR_/OMAC_ env)
import hashlib
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "plugin"))
from omac_herdr import omacinstall  # noqa: E402


class OmacInstallTests(unittest.TestCase):
    def test_kind(self):
        has = lambda *names: (lambda n: f"/usr/bin/{n}" if n in names else None)  # noqa: E731
        self.assertEqual(omacinstall.kind("darwin", has("brew")), "brew")
        self.assertEqual(omacinstall.kind("darwin", has()), "manual")
        self.assertEqual(omacinstall.kind("linux", has("dpkg", "apt-get")), "deb")
        self.assertEqual(omacinstall.kind("linux", has("rpm")), "manual")
        self.assertEqual(omacinstall.kind("win32", has()), "manual")

    def test_arch(self):
        self.assertEqual(omacinstall.deb_arch("x86_64"), "x86_64")
        self.assertEqual(omacinstall.deb_arch("aarch64"), "arm64")
        self.assertIsNone(omacinstall.deb_arch("riscv64"))

    def test_assets(self):
        assets = [{"name": "checksums.txt", "browser_download_url": "https://x/checksums.txt"},
                  {"name": "oh-my-agentic-coder_0.14.0_linux_arm64.deb", "browser_download_url": "https://x/a.deb"}]
        self.assertEqual(omacinstall.deb_asset(assets, "0.14.0", "arm64"), ("https://x/a.deb", "https://x/checksums.txt"))
        self.assertEqual(omacinstall.deb_asset(assets, "0.14.0", "x86_64")[0], None)

    def test_checksum_lookup(self):
        sums = "a" * 64 + "  other.deb\n" + "b" * 64 + "  *mine.deb\nbad line\n"
        self.assertEqual(omacinstall.expected_sha256(sums, "mine.deb"), "b" * 64)
        self.assertIsNone(omacinstall.expected_sha256(sums, "missing.deb"))

    def fake_release(self, data: bytes, digest: str):
        release = {"tag_name": "v0.14.0", "assets": [
            {"name": "oh-my-agentic-coder_0.14.0_linux_x86_64.deb", "browser_download_url": "https://x/o.deb"},
            {"name": "checksums.txt", "browser_download_url": "https://x/sums"}]}
        import json
        pages = {omacinstall.API: json.dumps(release).encode(), "https://x/o.deb": data,
                 "https://x/sums": f"{digest}  oh-my-agentic-coder_0.14.0_linux_x86_64.deb\n".encode()}
        return lambda url, timeout=60: pages[url]

    def test_deb_verified_before_install(self):
        data = b"package"
        ran = []
        with mock.patch.object(omacinstall, "_get", self.fake_release(data, hashlib.sha256(data).hexdigest())), \
                mock.patch.object(omacinstall, "deb_arch", return_value="x86_64"):
            self.assertTrue(omacinstall.install_deb(run=lambda argv: ran.append(argv) or 0, log=lambda m: None))
        self.assertEqual(ran[0][:4], ["sudo", "apt-get", "install", "-y"])
        self.assertEqual(ran[1][:3], ["sudo", "dpkg", "-i"])

    def test_bad_checksum_installs_nothing(self):
        ran = []
        with mock.patch.object(omacinstall, "_get", self.fake_release(b"tampered", "0" * 64)), \
                mock.patch.object(omacinstall, "deb_arch", return_value="x86_64"):
            self.assertFalse(omacinstall.install_deb(run=lambda argv: ran.append(argv) or 0, log=lambda m: None))
        self.assertEqual(ran, [])


if __name__ == "__main__":
    unittest.main()
