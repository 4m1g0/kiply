"""Branch / repository lookup from .git files (no subprocess): normal, subdir, linked worktree, detached, unborn,
submodule, hostile files, caching. A real ``git`` (when installed) is used only to BUILD fixtures and as an oracle."""

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from kiply import enrich  # noqa: E402
from kiply.enrich import gitinfo  # noqa: E402

from test_enrich_common import EnrichCase  # noqa: E402

SHA = "0123456789abcdef0123456789abcdef01234567"
HAVE_GIT = shutil.which("git") is not None


def git(cwd, *args):
    env = dict(os.environ, GIT_AUTHOR_NAME="T", GIT_AUTHOR_EMAIL="t@example.com", GIT_COMMITTER_NAME="T",
               GIT_COMMITTER_EMAIL="t@example.com", LC_ALL="C", GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_SYSTEM="/dev/null",
               GIT_TERMINAL_PROMPT="0")
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


class HandBuiltRepoTests(EnrichCase):
    def test_normal_repo_and_subdirectory(self):
        repo = self.make_repo("r1", "ref: refs/heads/feat/op-123-thing\n")
        (repo / "a" / "b").mkdir(parents=True)
        for p in (repo, repo / "a" / "b"):
            info = gitinfo.repo_info(str(p))
            self.assertEqual(info["branch"], "feat/op-123-thing")
            self.assertEqual(info["repo_path"], str(repo.resolve()))
            self.assertFalse(info["worktree"])
        self.assertEqual(gitinfo.git_branch(str(repo / "a" / "b")), "feat/op-123-thing")
        self.assertEqual(enrich.git_branch(str(repo)), "feat/op-123-thing")
        self.assertEqual(gitinfo.repo_root(str(repo / "a")), str(repo.resolve()))

    def test_a_file_path_uses_its_directory(self):
        repo = self.make_repo("r1")
        (repo / "f.txt").write_text("x")
        self.assertEqual(gitinfo.git_branch(str(repo / "f.txt")), "main")

    def test_detached_head_has_no_branch_but_a_sha(self):
        repo = self.make_repo("r1", SHA + "\n")
        info = gitinfo.repo_info(str(repo))
        self.assertIsNone(info["branch"])
        self.assertTrue(info["detached"])
        self.assertEqual(info["sha"], SHA[:12])
        self.assertIsNone(gitinfo.git_branch(str(repo)))

    def test_unborn_repo_reports_the_configured_branch(self):
        repo = self.make_repo("r1", "ref: refs/heads/trunk\n")  # no refs/heads/trunk file: unborn
        self.assertEqual(gitinfo.git_branch(str(repo)), "trunk")

    def test_symbolic_ref_outside_heads_has_no_branch(self):
        repo = self.make_repo("r1", "ref: refs/remotes/origin/main\n")
        info = gitinfo.repo_info(str(repo))
        self.assertIsNone(info["branch"])
        self.assertTrue(info["detached"])

    def test_not_a_repo_and_bad_arguments(self):
        plain = self.root / "plain"
        plain.mkdir()
        self.assertIsNone(gitinfo.repo_info(str(plain)))
        for bad in (None, "", 5, "a\x00b", [], str(self.root / "missing" / "dir")):
            self.assertIsNone(gitinfo.repo_info(bad))
            self.assertIsNone(gitinfo.git_branch(bad))

    def test_linked_worktree_via_gitdir_file(self):
        main = self.make_repo("main")
        wt_git = main / ".git" / "worktrees" / "wt"
        wt_git.mkdir(parents=True)
        (wt_git / "HEAD").write_text("ref: refs/heads/task/dp-2-c\n")
        (wt_git / "commondir").write_text("../..\n")
        wt = self.root / "wt"
        wt.mkdir()
        (wt / ".git").write_text(f"gitdir: {wt_git}\n")
        info = gitinfo.repo_info(str(wt))
        self.assertEqual(info["branch"], "task/dp-2-c")
        self.assertTrue(info["worktree"])
        self.assertEqual(info["repo_path"], str(wt.resolve()))
        self.assertEqual(info["main_repo_path"], str(main.resolve()))

    def test_submodule_with_relative_gitdir(self):
        sup = self.make_repo("super")
        mod_git = sup / ".git" / "modules" / "lib"
        mod_git.mkdir(parents=True)
        (mod_git / "HEAD").write_text("ref: refs/heads/dev\n")
        sub = sup / "lib"
        sub.mkdir()
        (sub / ".git").write_text("gitdir: ../.git/modules/lib\n")
        info = gitinfo.repo_info(str(sub))
        self.assertEqual(info["branch"], "dev")
        self.assertEqual(info["repo_path"], str(sub.resolve()))
        self.assertTrue(info["worktree"])

    def test_nested_repo_wins_over_the_outer_one(self):
        outer = self.make_repo("outer", "ref: refs/heads/outer\n")
        inner = outer / "vendor" / "inner"
        (inner / ".git").mkdir(parents=True)
        (inner / ".git" / "HEAD").write_text("ref: refs/heads/inner\n")
        self.assertEqual(gitinfo.git_branch(str(inner)), "inner")
        self.assertEqual(gitinfo.git_branch(str(outer / "vendor")), "outer")

    def test_symlinked_path_is_resolved(self):
        repo = self.make_repo("real/r1")
        link = self.root / "home@corp"
        link.symlink_to(self.root / "real")
        info = gitinfo.repo_info(str(link / "r1"))
        self.assertEqual(info["repo_path"], str(repo.resolve()))

    def test_hostile_git_files(self):
        for name, content in {
            "dangling": "gitdir: /nonexistent/place\n",
            "garbage": "\x00\x01 binary \xff",
            "empty": "",
            "evil": "gitdir: /etc\n",  # exists but has no HEAD: must not be treated as a repo
            "multiline": "gitdir: ../elsewhere\nsecond line\n",
        }.items():
            d = self.root / name
            d.mkdir()
            (d / ".git").write_text(content, errors="surrogateescape") if name != "garbage" else (d / ".git").write_bytes(content.encode("latin-1"))
            self.assertIsNone(gitinfo.repo_info(str(d)), name)

    def test_hostile_head_contents(self):
        cases = {
            "huge": "ref: refs/heads/" + "x" * 100000,
            "ctrl": "ref: refs/heads/a\x07b\x1b[31m\n",
            "empty": "",
            "junk": "not a ref at all",
        }
        for name, content in cases.items():
            repo = self.make_repo(f"h_{name}", content)
            info = gitinfo.repo_info(str(repo))
            self.assertIsNotNone(info, name)
            branch = info["branch"]
            if branch is not None:
                self.assertLessEqual(len(branch), 200)
                self.assertTrue(branch.isprintable(), name)
        self.assertIsNone(gitinfo.git_branch(str(self.root / "h_junk")))

    def test_head_that_is_not_a_regular_file_is_ignored(self):
        repo = self.make_repo("fifo")
        (repo / ".git" / "HEAD").unlink()
        os.mkfifo(repo / ".git" / "HEAD")
        self.assertIsNone(gitinfo.repo_info(str(repo)))  # must not block on open()

    def test_branch_switch_is_seen_without_waiting_for_the_ttl(self):
        repo = self.make_repo("r1", "ref: refs/heads/one\n")
        self.assertEqual(gitinfo.git_branch(str(repo)), "one")
        (repo / ".git" / "HEAD").write_text("ref: refs/heads/another-branch\n")
        self.assertEqual(gitinfo.git_branch(str(repo)), "another-branch")

    def test_head_is_parsed_once_per_signature(self):
        repo = self.make_repo("r1")
        gitinfo.git_branch(str(repo))
        with mock.patch.object(gitinfo, "_read_small", wraps=gitinfo._read_small) as spy:
            for _ in range(20):
                gitinfo.git_branch(str(repo))
        self.assertEqual(spy.call_count, 0)

    def test_negative_walk_result_is_cached_then_expires(self):
        from kiply.enrich import _common as C

        now = [1000.0]
        C.set_clocks(mono_fn=lambda: now[0])
        self.addCleanup(C.set_clocks)
        plain = self.root / "later"
        plain.mkdir()
        self.assertIsNone(gitinfo.repo_info(str(plain)))
        (plain / ".git").mkdir()
        (plain / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
        self.assertIsNone(gitinfo.repo_info(str(plain)))  # cached "not a repo"
        now[0] += 16
        self.assertEqual(gitinfo.git_branch(str(plain)), "main")


@unittest.skipUnless(HAVE_GIT, "git not installed")
class RealGitOracleTests(EnrichCase):
    def test_matches_git_for_normal_branch_worktree_and_detached(self):
        repo = self.root / "real"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "main")
        (repo / "f").write_text("x")
        git(repo, "add", "f")
        git(repo, "commit", "-qm", "init")
        git(repo, "checkout", "-q", "-b", "task/apex-17-a")
        self.assertEqual(gitinfo.git_branch(str(repo)), git(repo, "rev-parse", "--abbrev-ref", "HEAD"))
        wt = self.root / "wt"
        git(repo, "worktree", "add", "-q", str(wt), "-b", "feat/op-123-thing")
        info = gitinfo.repo_info(str(wt))
        self.assertEqual(info["branch"], "feat/op-123-thing")
        self.assertTrue(info["worktree"])
        self.assertEqual(info["main_repo_path"], str(repo.resolve()))
        git(wt, "checkout", "-q", "--detach")
        gitinfo.reset_caches()
        info = gitinfo.repo_info(str(wt))
        self.assertIsNone(info["branch"])
        self.assertTrue(info["detached"])
        self.assertEqual(git(wt, "rev-parse", "--abbrev-ref", "HEAD"), "HEAD")

    def test_unborn_repo_parse_is_better_than_rev_parse(self):
        repo = self.root / "unborn"
        repo.mkdir()
        git(repo, "init", "-q", "-b", "trunk")
        self.assertEqual(gitinfo.git_branch(str(repo)), "trunk")

    def test_real_submodule(self):
        sub_src = self.root / "subsrc"
        sub_src.mkdir()
        git(sub_src, "init", "-q", "-b", "main")
        (sub_src / "f").write_text("x")
        git(sub_src, "add", "f")
        git(sub_src, "commit", "-qm", "i")
        sup = self.root / "sup"
        sup.mkdir()
        git(sup, "init", "-q", "-b", "main")
        git(sup, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_src), "lib")
        info = gitinfo.repo_info(str(sup / "lib"))
        self.assertEqual(info["branch"], git(sup / "lib", "rev-parse", "--abbrev-ref", "HEAD"))
        self.assertEqual(info["repo_path"], str((sup / "lib").resolve()))


if __name__ == "__main__":
    unittest.main()
