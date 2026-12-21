"""pairing.json (it holds the ingest token) must never end up in a packaged artefact or in git.

Run:  python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_*.py'
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
EXT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(EXT, "tools"))
import pack_extension  # noqa: E402

SECRET = "f" * 64


def copy_tree(dst):
    shutil.copytree(EXT, dst, ignore=shutil.ignore_patterns("__pycache__", "node_modules", "*.zip"))


class PackagedArtefact(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="kiply-pack-test.")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.src = os.path.join(self.tmp, "ext")
        copy_tree(self.src)

    def plant_secrets(self):
        for rel in ("pairing.json", "lib/pairing.json", "icons/pairing.json", ".pairing.json.tmp", ".pairing.json.a1b2c3d4.tmp", "lib/.pairing.json.deadbeef.tmp", "signing.pem", "lib/key.pem"):
            with open(os.path.join(self.src, rel), "w") as f:
                json.dump({"url": "http://127.0.0.1:8731", "token": SECRET}, f)

    def test_pairing_file_and_keys_are_never_packaged(self):
        self.plant_secrets()
        out = os.path.join(self.tmp, "out.zip")
        names = pack_extension.build_zip(self.src, out)
        with zipfile.ZipFile(out) as z:
            members = z.namelist()
            blob = b"".join(z.read(n) for n in members)
        self.assertEqual(sorted(members), names)
        self.assertFalse([n for n in members if "pairing" in n or n.endswith((".pem", ".key"))], members)
        self.assertFalse([n for n in os.listdir(self.src) if n.startswith(".pairing") and n in members])
        self.assertNotIn(SECRET.encode(), blob)

    def test_only_runtime_files_are_packaged(self):
        names = pack_extension.runtime_files(self.src)
        for forbidden in ("README.md", "package.json", ".gitignore"):
            self.assertNotIn(forbidden, names)
        self.assertFalse([n for n in names if n.startswith(("test/", "tools/"))], names)
        self.assertIn("manifest.json", names)
        self.assertIn("background.js", names)

    def test_zip_is_reproducible(self):
        a, b = os.path.join(self.tmp, "a.zip"), os.path.join(self.tmp, "b.zip")
        pack_extension.build_zip(self.src, a)
        pack_extension.build_zip(self.src, b)
        with open(a, "rb") as fa, open(b, "rb") as fb:
            self.assertEqual(fa.read(), fb.read())

    def test_allowlist_covers_everything_the_extension_loads(self):
        """A new lib file or icon that the allowlist misses would ship a broken extension."""
        names = set(pack_extension.runtime_files(self.src))
        with open(os.path.join(self.src, "manifest.json")) as f:
            manifest = json.load(f)
        needed = {manifest["background"]["service_worker"], manifest["options_ui"]["page"]}
        needed |= set(manifest["icons"].values()) | set(manifest["action"]["default_icon"].values())
        for rel in ("options.html",):
            with open(os.path.join(self.src, rel)) as f:
                html = f.read()
            needed |= set(re.findall(r'(?:src|href)="([^"#:]+\.(?:js|css))"', html))
        pending = [n for n in needed if n.endswith(".js")]
        seen = set()
        while pending:  # follow relative ES module imports
            rel = pending.pop()
            if rel in seen:
                continue
            seen.add(rel)
            with open(os.path.join(self.src, rel)) as f:
                for spec in re.findall(r"""from\s+['"](\.[^'"]+)['"]""", f.read()):
                    target = os.path.normpath(os.path.join(os.path.dirname(rel), spec)).replace(os.sep, "/")
                    needed.add(target)
                    pending.append(target)
        self.assertFalse(needed - names, sorted(needed - names))

    def test_manifest_has_no_broad_host_permission_and_no_web_accessible_resources(self):
        """pairing.json is readable only by the extension itself: no web_accessible_resources, no <all_urls>. Besides the
        loopback daemon, the extension may reach only the pages its content scripts already run in (to put the scripts
        into the pages that were open before an install or update)."""
        with open(os.path.join(EXT, "manifest.json")) as f:
            manifest = json.load(f)
        self.assertNotIn("web_accessible_resources", manifest)
        sites = [m for cs in manifest["content_scripts"] for m in cs["matches"]]
        self.assertEqual(manifest["host_permissions"], ["http://127.0.0.1/*", "http://localhost/*"] + sites)
        for pattern in sites:
            self.assertRegex(pattern, r"^https://[a-z0-9.-]+\.[a-z]+/\*$")
        self.assertNotIn("optional_host_permissions", manifest)
        self.assertNotIn("<all_urls>", json.dumps(manifest))


class GitIgnore(unittest.TestCase):
    def test_gitignore_lists_pairing_json(self):
        with open(os.path.join(EXT, ".gitignore")) as f:
            lines = {ln.strip() for ln in f if ln.strip() and not ln.startswith("#")}
        self.assertIn("pairing.json", lines)
        self.assertIn("*.pem", lines)

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_git_ignores_pairing_json_in_a_scratch_repo(self):
        with tempfile.TemporaryDirectory(prefix="kiply-gitignore-test.") as tmp:
            ext = os.path.join(tmp, "chrome-extension")
            os.makedirs(ext)
            shutil.copy(os.path.join(EXT, ".gitignore"), ext)
            env = {"PATH": os.environ.get("PATH", ""), "HOME": tmp, "GIT_CONFIG_NOSYSTEM": "1"}
            subprocess.run(["git", "init", "-q", tmp], check=True, env=env, stdout=subprocess.DEVNULL)
            for name in ("pairing.json", ".pairing.json.a1b2c3d4.tmp"):
                with open(os.path.join(ext, name), "w") as f:
                    f.write("{}")
            for name in ("pairing.json", ".pairing.json.a1b2c3d4.tmp"):
                ignored = subprocess.run(["git", "-C", tmp, "check-ignore", "-q", "chrome-extension/" + name], env=env)
                self.assertEqual(ignored.returncode, 0, name)
            other = subprocess.run(["git", "-C", tmp, "check-ignore", "-q", "chrome-extension/background.js"], env=env)
            self.assertEqual(other.returncode, 1)


if __name__ == "__main__":
    unittest.main()
