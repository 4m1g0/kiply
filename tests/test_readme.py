"""README.md must describe the tool that actually exists: every command, option, make target and path it
mentions is checked against the code, so the documentation cannot silently drift."""

import re
import shutil
import socket
import subprocess
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from shimenv import ROOT, ShimEnv  # noqa: E402
from kiply import cli, config  # noqa: E402

BASH = shutil.which("bash") or "/bin/bash"
README = (ROOT / "README.md").read_text(encoding="utf-8")
REQUIRED_SECTIONS = ("How it works", "Requirements", "Install in 3 commands", "First-run checklist", "Daily use",
                     "Safety rules and hardening", "Privacy", "Troubleshooting", "Uninstall", "Development",
                     "Known limitations")
# options of programs this project does not own
EXTERNAL_FLAGS = {"--user", "--offline", "--scope"}  # --scope: `claude mcp add --scope user`, the Claude Code command


def parser_flags(parser) -> set[str]:
    import argparse

    flags: set[str] = set()
    for action in parser._actions:
        flags.update(o for o in action.option_strings if o.startswith("--"))
        if isinstance(action, argparse._SubParsersAction):
            for sub in action.choices.values():
                flags |= parser_flags(sub)
    return flags


def subcommands(parser) -> set[str]:
    import argparse

    out: set[str] = set()
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, sub in action.choices.items():
                out.add(name)
                out |= subcommands(sub)
    return out


class ReadmeTest(unittest.TestCase):
    def test_sections_are_present_and_in_order(self):
        headings = re.findall(r"^## (.+)$", README, flags=re.M)
        positions = []
        for wanted in REQUIRED_SECTIONS:
            matches = [i for i, h in enumerate(headings) if h.startswith(wanted)]
            self.assertTrue(matches, f"missing section: {wanted}")
            positions.append(matches[0])
        self.assertEqual(positions, sorted(positions))

    def test_it_is_plain_ascii_english_without_secrets(self):
        self.assertTrue(README.isascii(), [c for c in README if ord(c) > 127][:5])
        self.assertNotRegex(README, r"[0-9a-fA-F]{32,}")  # no token-looking strings
        self.assertNotRegex(README.lower(), r"\b(el|la|los|que|reuni[oó]n)\b.*\b(de|para)\b")  # no Spanish prose

    def test_the_ascii_diagram_is_there(self):
        block = re.search(r"## How it works\n\n```\n(.*?)```", README, flags=re.S)
        self.assertIsNotNone(block)
        for needle in ("127.0.0.1", "SQLite", "OpenProject", "ingest", "Bearer"):
            self.assertIn(needle, block.group(1))

    def test_every_command_it_shows_exists(self):
        known = subcommands(cli.build_parser())
        mentioned = set(re.findall(r"`kiply ([a-z][a-z-]*)", README)) | set(
            re.findall(r"^kiply ([a-z][a-z-]*)", README, flags=re.M))
        self.assertTrue(mentioned)
        self.assertLessEqual(mentioned, known)
        for command in ("open", "doctor", "show-token", "rotate-tokens", "set-key", "pause", "resume", "config",
                        "serve", "version", "mcp"):
            self.assertIn(f"kiply {command}", README, f"the CLI table must list {command}")
        self.assertIn("kiply config trust-host", README)

    def test_every_option_it_shows_exists(self):
        flags = parser_flags(cli.build_parser()) | EXTERNAL_FLAGS
        for script in ("install.sh", "uninstall.sh", "packaging/verify-sandbox.sh", "tests/run_all.sh"):
            proc = subprocess.run([BASH, str(ROOT / script), "--help"], capture_output=True, text=True, check=False,
                                  timeout=30)
            self.assertEqual(proc.returncode, 0, script)
            flags |= set(re.findall(r"--[a-z][a-z0-9-]*", proc.stdout))
        mentioned = set(re.findall(r"(?<![\w-])--[a-z][a-z0-9-]*", README))
        self.assertTrue(mentioned)
        self.assertLessEqual(mentioned, flags, sorted(mentioned - flags))
        for flag in ("--dry-run", "--no-gnome-extension", "--prefix", "--yes", "--purge-data", "--from-file"):
            self.assertIn(flag, README)

    def test_every_make_target_it_shows_exists_and_is_documented_by_make_help(self):
        phony = set(re.search(r"^\.PHONY:(.*)$", (ROOT / "Makefile").read_text(), flags=re.M).group(1).split())
        mentioned = set(re.findall(r"\bmake ([a-z][a-z-]*)", README)) - {"help"}
        self.assertTrue(mentioned)
        self.assertLessEqual(mentioned, phony)

    def test_every_repository_path_it_mentions_exists(self):
        paths = set(re.findall(r"(?<![\w~./-])((?:packaging|tests|systemd|gnome-extension|chrome-extension|docs)/[\w./-]*)",
                               README))
        self.assertTrue(paths)
        for path in paths:
            clean = path.rstrip(".,;:)")
            self.assertTrue((ROOT / clean).exists(), f"README mentions {clean}, which does not exist")

    def test_the_install_locations_match_what_the_installer_plans(self):
        sh = ShimEnv()
        self.addCleanup(sh.close)
        with socket.socket() as sock:  # a free port: the real daemon on this machine may hold the default one
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        proc = subprocess.run([BASH, str(ROOT / "install.sh"), "--dry-run", "--yes"], env=sh.env(KIPLY_PORT=str(port)),
                              capture_output=True, text=True, check=False, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        home = str(sh.home)
        seen = {}
        for line in proc.stdout.splitlines():
            m = re.match(r"\s{4}(application|launcher|systemd unit|GNOME ext|desktop entry|config dir|data dir)\s+(\S+)", line)
            if m:
                seen[m.group(1)] = m.group(2).replace(home, "~")
        self.assertEqual(len(seen), 7, proc.stdout)
        # the first column of the "What it installs" table, not any passing mention of a path
        listed = {cell.rstrip("/") for cell in re.findall(r"^\| `([^`]+)` \|", README, flags=re.M)}
        for label, path in seen.items():
            self.assertIn(path.rstrip("/"), listed, f"{label}: the install table does not list {path}")

    def test_documented_defaults_match_the_configuration(self):
        d = config.DEFAULTS
        flat = re.sub(r"\s+", " ", README)  # paragraphs are wrapped
        self.assertIn(f"127.0.0.1:{d['server']['port']}", flat)
        self.assertIn(f"kept for {d['tracking']['retention_days']} days", flat)
        self.assertIn(f"inventory for {d['tracking']['inventory_retention_days']} days", flat)
        self.assertIn(f"{config.SAFE_MAX_HOURS} hours", flat)
        self.assertIn(f"default {d['push']['round_minutes']}", flat)
        for name in d["tracking"]["ignore_apps"] + d["tracking"]["ignore_domains"]:
            self.assertIn(name, flat, name)
        self.assertEqual(d["push"]["max_hours_per_day"], config.SAFE_MAX_HOURS)

    def test_the_pause_forms_it_documents_are_accepted_by_the_cli(self):
        for form in ("30m", "2h", "until-tomorrow"):
            self.assertIn(form, README)
            self.assertIsInstance(cli._pause_arg(form), dict)

    def test_it_states_that_nothing_prints_tokens_and_how_to_see_them(self):
        self.assertIn("never prints the tokens", README)
        self.assertIn("kiply show-token", README)


if __name__ == "__main__":
    unittest.main()
