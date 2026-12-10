"""Accuracy regression tests: merge detection across every merge style.

Each test builds a real repo exercising one way a branch can end up "merged" and
asserts is_branch_merged() agrees, plus which method caught it. The rebase-merge
case is the one the previous diff-based implementation missed.
"""

import os
from pathlib import Path

import git
import pytest

from git_branch_keeper.services.git.merge_detector import MergeDetector


def _commit(repo, path, fname, content, msg):
    with open(os.path.join(path, fname), "w") as f:
        f.write(content)
    repo.index.add([fname])
    repo.index.commit(msg)


@pytest.fixture
def repo(temp_dir):
    path = temp_dir / "repo"
    path.mkdir()
    r = git.Repo.init(path)
    r.config_writer().set_value("user", "name", "T").release()
    r.config_writer().set_value("user", "email", "t@t.co").release()
    _commit(r, str(path), "base.txt", "base\n", "init")
    r.git.branch("-M", "main")
    return r, str(path)


def _detector(path):
    return MergeDetector(path, {"debug": False})


class TestMergeStyles:
    def test_merge_commit_no_ff(self, repo):
        r, path = repo
        r.git.checkout("-b", "feature/x")
        _commit(r, path, "f.txt", "x\n" * 20, "feat")
        r.git.checkout("main")
        r.git.merge("feature/x", "--no-ff", "-m", "Merge branch 'feature/x'")
        md = _detector(path)
        assert md.is_branch_merged("feature/x", "main") is True
        assert md.merge_detection_stats["reachable"] == 1

    def test_fast_forward(self, repo):
        r, path = repo
        r.git.checkout("-b", "feature/x")
        _commit(r, path, "f.txt", "x\n" * 20, "feat")
        r.git.checkout("main")
        r.git.merge("feature/x")  # fast-forward
        md = _detector(path)
        assert md.is_branch_merged("feature/x", "main") is True
        assert md.merge_detection_stats["reachable"] == 1

    def test_squash_single_commit(self, repo):
        r, path = repo
        r.git.checkout("-b", "feature/x")
        _commit(r, path, "f.txt", "content\n" * 20, "feat")
        r.git.checkout("main")
        r.git.merge("feature/x", "--squash")
        r.git.commit("-m", "squashed (#1)")
        md = _detector(path)
        assert md.is_branch_merged("feature/x", "main") is True
        # A single-commit squash is patch-identical -> caught by git cherry.
        assert md.merge_detection_stats["patch_equivalent"] == 1

    def test_squash_multi_commit(self, repo):
        r, path = repo
        r.git.checkout("-b", "feature/x")
        _commit(r, path, "f1.txt", "a\n" * 15, "a")
        _commit(r, path, "f2.txt", "b\n" * 15, "b")
        r.git.checkout("main")
        r.git.merge("feature/x", "--squash")
        r.git.commit("-m", "squashed (#2)")
        md = _detector(path)
        assert md.is_branch_merged("feature/x", "main") is True
        # N->1 squash has no per-commit patch match -> combined patch-id catches it.
        assert md.merge_detection_stats["squash_diff"] == 1

    def test_squash_multi_commit_beyond_legacy_recent_window(self, repo):
        """Squash detection scans from merge-base, not just the last 50 commits."""
        r, path = repo
        r.git.checkout("-b", "feature/x")
        _commit(r, path, "f1.txt", "a\n" * 15, "a")
        _commit(r, path, "f2.txt", "b\n" * 15, "b")
        r.git.checkout("main")
        r.git.merge("feature/x", "--squash")
        r.git.commit("-m", "squashed (#2)")

        for i in range(60):
            _commit(r, path, f"main-{i}.txt", f"main {i}\n", f"main advances {i}")

        md = _detector(path)
        assert md.is_branch_merged("feature/x", "main") is True
        info = md.get_merge_detection_info("feature/x")
        assert info["method"] == "squash_patch_id"
        assert info["confidence"] == "exact"
        assert info["searched_commits"] > 50
        assert md.merge_detection_stats["squash_diff"] == 1

    def test_rebase_merge_multi_commit(self, repo):
        """Regression: this was MISSED by the old diff-only implementation."""
        r, path = repo
        r.git.checkout("-b", "feature/x")
        _commit(r, path, "f1.txt", "one\n" * 15, "r1")
        _commit(r, path, "f2.txt", "two\n" * 15, "r2")
        orig = r.refs["feature/x"].commit.hexsha
        # main diverges so the replayed commits get different SHAs (faithful rebase-merge)
        r.git.checkout("main")
        _commit(r, path, "main_only.txt", "moved\n", "main advances")
        r.git.cherry_pick("feature/x~1")
        r.git.cherry_pick("feature/x")
        assert r.refs["feature/x"].commit.hexsha == orig  # branch ref untouched
        md = _detector(path)
        assert md.is_branch_merged("feature/x", "main") is True
        assert md.merge_detection_stats["patch_equivalent"] == 1

    def test_cherry_pick_single(self, repo):
        r, path = repo
        r.git.checkout("-b", "feature/x")
        _commit(r, path, "fix.txt", "the fix\n" * 15, "fix")
        orig = r.refs["feature/x"].commit.hexsha
        r.git.checkout("main")
        _commit(r, path, "main_only.txt", "moved\n", "main advances")
        r.git.cherry_pick("feature/x")
        assert r.refs["feature/x"].commit.hexsha == orig
        md = _detector(path)
        assert md.is_branch_merged("feature/x", "main") is True
        assert md.merge_detection_stats["patch_equivalent"] == 1

    def test_unmerged_branch_is_not_merged(self, repo):
        r, path = repo
        r.git.checkout("-b", "feature/x")
        _commit(r, path, "f.txt", "wip\n" * 20, "wip")
        md = _detector(path)
        assert md.is_branch_merged("feature/x", "main") is False
        assert sum(md.merge_detection_stats.values()) == 0

    def test_partially_applied_branch_is_not_merged(self, repo):
        """Only one of two branch commits is cherry-picked -> still has unmerged work."""
        r, path = repo
        r.git.checkout("-b", "feature/x")
        _commit(r, path, "f1.txt", "applied\n" * 15, "c1")
        _commit(r, path, "f2.txt", "still pending\n" * 15, "c2")
        r.git.checkout("main")
        _commit(r, path, "main_only.txt", "moved\n", "main advances")
        r.git.cherry_pick("feature/x~1")  # only the first commit
        md = _detector(path)
        assert md.is_branch_merged("feature/x", "main") is False

    def test_whitespace_only_commit_after_squash_is_not_merged(self, repo):
        """A re-indent after a squash-merge is unmerged work, not noise.

        In Python (or YAML, or a Makefile) indentation is behavior: moving `b()` into
        the `if` block changes what runs. The combined diff must not drop it, or the
        branch exact-matches the squash commit and becomes deletable.
        """
        r, path = repo
        r.git.checkout("-b", "feature/x")
        _commit(r, path, "m.py", "def f(x):\n    if x:\n        a()\n    b()\n", "c1")
        _commit(r, path, "n.txt", "n\n" * 15, "c2")
        r.git.checkout("main")
        r.git.merge("feature/x", "--squash")
        r.git.commit("-m", "squashed (#3)")
        r.git.checkout("feature/x")
        _commit(r, path, "m.py", "def f(x):\n    if x:\n        a()\n        b()\n", "reindent")
        r.git.checkout("main")
        md = _detector(path)
        assert md.is_branch_merged("feature/x", "main") is False

    def test_git_cherry_rejects_whitespace_only_difference_on_single_commit(self, repo):
        """A single commit that differs only in indentation must not pass git cherry."""
        r, path = repo
        r.git.checkout("-b", "feature/reindent")
        _commit(r, path, "m.py", "def f(x):\n    if x:\n        a()\n        b()\n", "branch")
        r.git.checkout("main")
        _commit(r, path, "m.py", "def f(x):\n    if x:\n        a()\n    b()\n", "main")
        md = _detector(path)
        assert md.is_branch_merged("feature/reindent", "main") is False

    def test_git_cherry_rejects_branch_with_merge_commit(self, repo):
        """A branch containing a merge commit with manual edits must not pass git cherry."""
        r, path = repo
        r.git.checkout("-b", "side")
        _commit(r, path, "shared.txt", "side\n", "side work")
        r.git.checkout("main")
        r.git.checkout("-b", "feature/merged-conflict")
        _commit(r, path, "shared.txt", "branch\n", "branch work")
        # Merge `side` into `feature/merged-conflict` with a manual resolution not in main.
        r.git.merge("side", "--no-commit", "--no-ff", "-X", "ours")
        (Path(path) / "shared.txt").write_text("manual resolution\n")
        r.index.add(["shared.txt"])
        r.index.commit("Merge side with manual resolution")
        # Apply both non-merge commits onto main so git cherry would report all '-'.
        r.git.checkout("main")
        r.git.cherry_pick("side")
        r.git.checkout("main", "--", "shared.txt")
        _commit(r, path, "other.txt", "other\n", "advance main")
        md = _detector(path)
        assert md.is_branch_merged("feature/merged-conflict", "main") is False

    def test_tag_matching_remote_branch_name_does_not_shadow_unmerged_remote(self, repo, tmp_path):
        """A tag named origin/<branch> pointing at a merged commit must not mask an unmerged remote."""
        r, path = repo
        bare = tmp_path / "remote.git"
        git.Repo.init(bare, bare=True)
        r.create_remote("origin", str(bare))
        r.git.push("origin", "main")

        # Create an unmerged remote-only branch `feat/tag-clash`.
        r.git.checkout("-b", "feat/tag-clash")
        _commit(r, path, "unmerged.txt", "real unmerged work\n", "unmerged")
        r.git.push("origin", "feat/tag-clash")
        r.git.checkout("main")
        r.git.branch("-D", "feat/tag-clash")

        # Create a tag `origin/feat/tag-clash` pointing at main (already merged!).
        r.git.tag("origin/feat/tag-clash", "main")

        md = _detector(path)
        assert md.is_branch_merged("feat/tag-clash", "main") is False

    def test_local_branch_sharing_name_with_tag_still_detects_merge(self, repo):
        """A merged local branch that shares a name with a tag is still detected as merged."""
        r, path = repo
        r.git.checkout("-b", "v1.0")
        _commit(r, path, "release.txt", "release\n", "release")
        r.git.checkout("main")
        r.git.merge("v1.0", "--no-ff", "-m", "Merge v1.0")
        # Create an unrelated commit and point tag `v1.0` at it.
        r.git.checkout("-b", "temp-tag-target")
        _commit(r, path, "unmerged.txt", "tag target\n", "tag target")
        r.git.tag("v1.0", "HEAD")
        r.git.checkout("main")
        r.git.branch("-D", "temp-tag-target")

        md = _detector(path)
        assert md.is_branch_merged("v1.0", "main") is True
