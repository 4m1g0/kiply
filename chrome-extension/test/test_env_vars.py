"""The environment variables of the Chrome test tooling use the product prefix KIPLY_, like every other variable.

run_e2e.py reads KIPLY_EXT_DIR (run the suite against another copy of the extension) and KIPLY_FAIL_FAST (stop a
phase at its first failed check); mutation_check.py sets the second one for every mutant it runs. No variable of
the previous brand may be left in the tree.

Run:  python3 -I -W error::ResourceWarning -m unittest discover -s chrome-extension/test -p 'test_*.py'
"""
import contextlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
EXT = os.path.dirname(HERE)

# Built from two pieces so that this file does not match its own scan.
OLD_PREFIX_VARIABLE = re.compile(r"\b" + "TT" + r"_[A-Z]")

PROBE = (
    "import json, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import run_e2e\n"
    "print(json.dumps({'fail_fast': run_e2e.FAIL_FAST, 'ext_dir': run_e2e.EXT_DIR}))\n"
)


def clean_env(**extra):
    """The current environment without any KIPLY_ variable (a developer may have set some), plus `extra`."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("KIPLY_")}
    env.update(extra)
    return env


def probe_run_e2e(env):
    p = subprocess.run([sys.executable, "-I", "-B", "-c", PROBE, HERE], env=env, cwd=tempfile.gettempdir(),
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60)
    if p.returncode != 0:
        raise AssertionError("importing run_e2e failed: " + p.stderr[-500:])
    return json.loads(p.stdout)


def load_mutation_check():
    spec = importlib.util.spec_from_file_location("mutation_check_under_test", os.path.join(HERE, "mutation_check.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class RunE2eEnvironment(unittest.TestCase):
    def test_defaults_without_any_variable(self):
        got = probe_run_e2e(clean_env())
        self.assertFalse(got["fail_fast"])
        self.assertEqual(os.path.realpath(got["ext_dir"]), os.path.realpath(EXT))

    def test_fail_fast_is_read_from_the_kiply_variable(self):
        self.assertTrue(probe_run_e2e(clean_env(KIPLY_FAIL_FAST="1"))["fail_fast"])
        self.assertFalse(probe_run_e2e(clean_env(KIPLY_FAIL_FAST="0"))["fail_fast"])

    def test_extension_directory_is_read_from_the_kiply_variable(self):
        with tempfile.TemporaryDirectory(prefix="kiply-envvars.") as other:
            self.assertEqual(probe_run_e2e(clean_env(KIPLY_EXT_DIR=other))["ext_dir"], other)


class MutationCheckEnvironment(unittest.TestCase):
    def test_every_e2e_mutant_runs_with_the_fail_fast_variable_run_e2e_reads(self):
        """mutation_check.py -> run_e2e.py wiring: the variable the former sets is the one the latter honours."""
        mc = load_mutation_check()
        calls = []

        def fake_run(cmd, cwd, env=None, timeout=900):
            calls.append((cmd, env))
            return (0 if len(calls) == 1 else 1), "", 0.0  # control passes, every mutant is killed

        out = io.StringIO()
        with mock.patch.object(mc, "run", fake_run), mock.patch.object(sys, "argv", ["mutation_check.py", "--only", "keep-query-strings"]), \
                contextlib.redirect_stdout(out):
            self.assertEqual(mc.main(), 0, out.getvalue())
        e2e_envs = [env for cmd, env in calls if any(str(a).endswith("run_e2e.py") for a in cmd)]
        self.assertEqual(len(e2e_envs), 1, [c[0] for c in calls])
        env = dict(e2e_envs[0])
        self.assertEqual(env.get("KIPLY_FAIL_FAST"), "1")
        env = {k: v for k, v in env.items() if not k.startswith("KIPLY_")}
        env["KIPLY_FAIL_FAST"] = e2e_envs[0]["KIPLY_FAIL_FAST"]
        self.assertTrue(probe_run_e2e(env)["fail_fast"])


class NoVariableOfTheOldBrandIsLeft(unittest.TestCase):
    def test_tree_has_no_old_prefix_variable(self):
        hits = []
        for root, dirs, files in os.walk(EXT):
            dirs[:] = [d for d in dirs if d not in ("__pycache__", "node_modules")]
            for name in files:
                path = os.path.join(root, name)
                try:
                    with open(path, encoding="utf-8") as f:
                        text = f.read()
                except (UnicodeDecodeError, OSError):
                    continue  # icons, archives
                for lineno, line in enumerate(text.splitlines(), 1):
                    if OLD_PREFIX_VARIABLE.search(line):
                        hits.append("%s:%d" % (os.path.relpath(path, EXT), lineno))
        self.assertEqual(hits, [])

    def test_readme_documents_the_kiply_variables(self):
        with open(os.path.join(EXT, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        for name in ("KIPLY_EXT_DIR", "KIPLY_FAIL_FAST"):
            self.assertIn(name, readme)


if __name__ == "__main__":
    unittest.main()
