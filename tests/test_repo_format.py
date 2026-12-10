"""SHA-256 repositories: refused clearly until GitPython can read them.

GitPython 3.2.x assumes 40-character SHA-1 ids. On a SHA-256 repo it does not
raise; it resolves refs wrongly and every branch reads "active" with unknown age,
including ones that are merged. GBK therefore refuses such repos up front.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import git
import pytest

from git_branch_keeper.cli.undo import run_undo
from git_branch_keeper.config import Config
from git_branch_keeper.core import BranchKeeper
from git_branch_keeper.exceptions import UnsupportedRepositoryError
from git_branch_keeper.models.branch import BranchStatus
from git_branch_keeper.utils import repo_format
from git_branch_keeper.utils.repo_format import get_object_format


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def _sha256_repo(path: Path) -> git.Repo:
    """main plus `feat` (merged with a merge commit), built with the git CLI."""
    try:
        _git(path.parent, "init", "-q", "-b", "main", "--object-format=sha256", path.name)
    except subprocess.CalledProcessError:
        pytest.skip("installed git cannot create SHA-256 repositories")
    _git(path, "commit", "-q", "--allow-empty", "-m", "init")
    _git(path, "switch", "-q", "-c", "feat")
    (path / "f.txt").write_text("feature\n")
    _git(path, "add", "f.txt")
    _git(path, "commit", "-q", "-m", "feature")
    _git(path, "switch", "-q", "main")
    _git(path, "merge", "-q", "--no-ff", "feat", "-m", "merge feat")
    return git.Repo(path)


def _keeper(path: Path) -> BranchKeeper:
    return BranchKeeper(
        str(path),
        Config(interactive=False, main_branch="main", protected_branches=["main"]),
    )


def test_fixture_repos_are_sha1_regardless_of_user_gitconfig(git_repo):
    assert get_object_format(git_repo) == "sha1"


def test_sha256_repo_is_refused_with_a_clear_error(temp_dir):
    repo = _sha256_repo(temp_dir / "sha256_repo")
    assert get_object_format(repo) == "sha256"

    with pytest.raises(UnsupportedRepositoryError, match="sha256"):
        _keeper(temp_dir / "sha256_repo")


def test_undo_refuses_sha256_repo(temp_dir, monkeypatch, capsys):
    path = temp_dir / "sha256_repo"
    _sha256_repo(path)
    monkeypatch.setattr(
        "git_branch_keeper.cli.undo.DeletionJournal.deletions",
        lambda self: [{"branch": "feat", "sha": "0" * 64}],
    )

    assert run_undo(str(path), target="feat") == 1
    assert "sha256" in capsys.readouterr().out


@pytest.mark.xfail(
    strict=True,
    reason="GitPython 3.2.x cannot read SHA-256 repos. When this passes, add "
    "'sha256' to SUPPORTED_OBJECT_FORMATS and remove this marker.",
)
def test_sha256_repo_analysis_is_correct_without_the_guard(temp_dir, monkeypatch):
    path = temp_dir / "sha256_repo"
    _sha256_repo(path)
    monkeypatch.setattr(repo_format, "SUPPORTED_OBJECT_FORMATS", frozenset({"sha1", "sha256"}))

    result = _keeper(path).analyze_branches()
    feat = next(b for b in result.branches if b.name == "feat")

    assert feat.status == BranchStatus.MERGED
