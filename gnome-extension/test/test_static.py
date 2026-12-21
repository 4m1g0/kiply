"""unittest wrappers around static_checks: no GNOME Shell needed.

    python3 -I -W error::ResourceWarning -m unittest discover -s gnome-extension/test -p 'test_*.py' -v
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)  # python -I does not add the script directory

import static_checks  # noqa: E402


def collect(fn):
    failures = []
    count = []

    def check(cond, message, detail=None):
        count.append(1)
        if not cond:
            failures.append(message + (f" -- {detail}" if detail is not None else ""))

    fn(check)
    return len(count), failures


class SourceRules(unittest.TestCase):
    def test_source_rules(self):
        count, failures = collect(static_checks.check_sources)
        self.assertGreater(count, 30)
        self.assertEqual(failures, [])


@unittest.skipUnless(shutil.which("gnome-extensions"), "gnome-extensions is not installed")
class Packaging(unittest.TestCase):
    def test_bundle_is_complete(self):
        """The zip holds sender.js and every other module, and metadata.json lists shell 49, 50, 51."""
        out = tempfile.mkdtemp(prefix="kiply-gext-pack-", dir="/tmp")
        self.addCleanup(shutil.rmtree, out, True)
        proc = static_checks.run_pack(out)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with zipfile.ZipFile(os.path.join(out, f"{static_checks.UUID}.shell-extension.zip")) as zf:
            names = set(zf.namelist())
            meta = json.loads(zf.read("metadata.json"))
        self.assertIn("sender.js", names)
        self.assertIn("metadata.json", names)
        self.assertEqual(names, set(os.listdir(static_checks.SRC)))
        for shell in ("49", "50", "51"):
            self.assertIn(shell, meta["shell-version"])

    def test_bundle_rules(self):
        count, failures = collect(static_checks.check_bundle)
        self.assertGreaterEqual(count, 8)
        self.assertEqual(failures, [])

    def test_pack_refuses_an_incomplete_bundle(self):
        """A file that gnome-extensions would silently leave out must make pack.sh fail."""
        work = tempfile.mkdtemp(prefix="kiply-gext-pack-", dir="/tmp")
        self.addCleanup(shutil.rmtree, work, True)
        shutil.copy(static_checks.PACK_SH, work)
        shutil.copytree(static_checks.SRC, os.path.join(work, static_checks.UUID))
        with open(os.path.join(work, static_checks.UUID, "data.json"), "w", encoding="utf-8") as fh:
            fh.write("{}")  # neither .js nor one of the files gnome-extensions packs by default
        out = os.path.join(work, "out")
        proc = static_checks.run_pack(out, pack_sh=os.path.join(work, "pack.sh"))
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("data.json", proc.stderr)

    def test_pack_picks_up_new_modules(self):
        """A module added later is packed without editing pack.sh."""
        work = tempfile.mkdtemp(prefix="kiply-gext-pack-", dir="/tmp")
        self.addCleanup(shutil.rmtree, work, True)
        shutil.copy(static_checks.PACK_SH, work)
        shutil.copytree(static_checks.SRC, os.path.join(work, static_checks.UUID))
        with open(os.path.join(work, static_checks.UUID, "later.js"), "w", encoding="utf-8") as fh:
            fh.write("export const x = 1;\n")
        out = os.path.join(work, "out")
        proc = static_checks.run_pack(out, pack_sh=os.path.join(work, "pack.sh"))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        with zipfile.ZipFile(os.path.join(out, f"{static_checks.UUID}.shell-extension.zip")) as zf:
            self.assertIn("later.js", zf.namelist())


if __name__ == "__main__":
    unittest.main()
