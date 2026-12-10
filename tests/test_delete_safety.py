"""Tests for the guards that stand between analysis and an irreversible delete.

Every case here is the same shape: GBK decided a branch was merged at some earlier
point, the branch changed afterwards, and the deletion must not go ahead on the
strength of the older answer.
"""

from pathlib import Path

import git
import pytest

from git_branch_keeper.config import Config
from git_branch_keeper.core import BranchKeeper
from git_branch_keeper.services.cache_service import CacheService


@pytest.fixture
def merged_repo(git_repo):
    """Repo on main with feature/done merged into it."""
    repo = git_repo
    repo_path = Path(repo.working_dir)

    repo.git.checkout("-b", "feature/done")
    (repo_path / "done.txt").write_text("work\n")
    repo.index.add(["done.txt"])
    repo.index.commit("Add done")
    repo.git.checkout("main")
    repo.git.merge("feature/done", "--no-ff", "-m", "Merge feature/done")

    return repo


def _keeper(repo, dry_run=False) -> BranchKeeper:
    return BranchKeeper(
        repo.working_dir,
        Config(
            dry_run=dry_run,
            interactive=False,
            main_branch="main",
            protected_branches=["main"],
        ),
    )


def _commit_onto(repo, branch_name: str, filename: str) -> str:
    """Add a commit to branch_name and return to main. Returns the new tip SHA."""
    repo_path = Path(repo.working_dir)
    repo.git.checkout(branch_name)
    (repo_path / filename).write_text("later work\n")
    repo.index.add([filename])
    sha = repo.index.commit(f"Add {filename}").hexsha
    repo.git.checkout("main")
    return sha


def test_cache_entry_is_invalidated_when_the_branch_tip_moves(merged_repo, monkeypatch, tmp_path):
    """A cached "merged" row must not outlive the commit it described."""
    repo = merged_repo
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    # First run caches feature/done as merged and therefore "stable".
    first = _keeper(repo).analyze_branches()
    assert next(b.status for b in first.branches if b.name == "feature/done").value == "merged"

    cache = CacheService(repo.working_dir)
    assert cache.load_cache()["feature/done"]["tip_sha"] == repo.heads["feature/done"].commit.hexsha
    assert "feature/done" not in cache.get_stale_branches(["feature/done"], "main")

    # Work continues on the already-merged branch.
    _commit_onto(repo, "feature/done", "more.txt")

    assert "feature/done" in cache.get_stale_branches(["feature/done"], "main")

    second = _keeper(repo).analyze_branches()
    assert next(b.status for b in second.branches if b.name == "feature/done").value != "merged"
    assert "feature/done" not in [b.name for b in second.deletable_branches]


def _strip_tip_sha(cache: CacheService, branch_name: str) -> None:
    """Rewrite a cache entry as an older version would have written it."""
    import json

    with open(cache.cache_file) as f:
        full = json.load(f)
    del full["branches"][branch_name]["tip_sha"]
    with open(cache.cache_file, "w") as f:
        json.dump(full, f)


def test_legacy_cache_entry_is_kept_when_git_still_confirms_it(merged_repo, monkeypatch, tmp_path):
    """Pre-tip_sha entries re-validate cheaply rather than forcing a full re-analysis."""
    repo = merged_repo
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    _keeper(repo).analyze_branches()
    cache = CacheService(repo.working_dir)
    _strip_tip_sha(cache, "feature/done")

    # Still reachable from main, so the cached "merged" verdict is confirmed as-is.
    assert "feature/done" not in cache.get_stale_branches(["feature/done"], "main")


def test_legacy_cache_entry_is_refreshed_when_git_cannot_confirm_it(
    merged_repo, monkeypatch, tmp_path
):
    """An unverifiable legacy entry must never be trusted."""
    repo = merged_repo
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    _keeper(repo).analyze_branches()
    cache = CacheService(repo.working_dir)
    _strip_tip_sha(cache, "feature/done")

    # New commits take the branch back out of main's history.
    _commit_onto(repo, "feature/done", "after.txt")

    assert "feature/done" in cache.get_stale_branches(["feature/done"], "main")


def test_legacy_squash_merged_entry_is_refreshed(git_repo, monkeypatch, tmp_path):
    """Squash merges are not reachable, so they fall back to a full re-analysis."""
    repo = git_repo
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    repo_path = Path(repo.working_dir)

    repo.git.checkout("-b", "feature/sq")
    (repo_path / "s1.txt").write_text("1\n")
    repo.index.add(["s1.txt"])
    repo.index.commit("s1")
    (repo_path / "s2.txt").write_text("2\n")
    repo.index.add(["s2.txt"])
    repo.index.commit("s2")
    repo.git.checkout("main")
    repo.git.merge("--squash", "feature/sq")
    repo.git.commit("-m", "Squashed")

    _keeper(repo).analyze_branches()
    cache = CacheService(repo.working_dir)
    _strip_tip_sha(cache, "feature/sq")

    assert "feature/sq" in cache.get_stale_branches(["feature/sq"], "main")


def test_delete_refuses_a_branch_that_gained_commits_after_analysis(merged_repo):
    """Defence in depth: even a stale in-memory decision is re-checked at delete time."""
    repo = merged_repo
    keeper = _keeper(repo)

    result = keeper.analyze_branches()
    assert "feature/done" in [b.name for b in result.deletable_branches]

    new_sha = _commit_onto(repo, "feature/done", "later.txt")

    success, error = keeper.delete_branch("feature/done", "merged")

    assert success is False
    assert "Branch tip changed" in error
    assert "feature/done" in [h.name for h in repo.heads]
    assert repo.heads["feature/done"].commit.hexsha == new_sha


def test_reachable_branch_is_deleted_with_the_safe_flag(merged_repo):
    """`-d` is used where git can verify the branch itself."""
    repo = merged_repo
    keeper = _keeper(repo)

    assert keeper.git_service._git_can_verify_deletion(repo, "feature/done") is True

    success, error = keeper.delete_branch("feature/done", "merged")
    assert success is True, error
    assert "feature/done" not in [h.name for h in repo.heads]


def test_fast_forwarded_branch_ahead_of_its_upstream_still_deletes(git_repo):
    """`-d` checks the upstream, not HEAD, when one is set.

    Commit, push, commit again, fast-forward main: the branch is merged into HEAD
    but `-d` refuses it as "not yet merged to refs/remotes/origin/...". GBK used to
    predict `-d` from HEAD and report the refusal as a generic failure.
    """
    repo = git_repo
    origin = repo.remote("origin").url
    repo.git.push("origin", "main")

    repo.git.checkout("-b", "feature/ff")
    _commit_onto(repo, "feature/ff", "pushed.txt")
    repo.git.push("-u", "origin", "feature/ff")
    tip = _commit_onto(repo, "feature/ff", "unpushed.txt")
    repo.git.merge("--ff-only", "feature/ff")

    keeper = _keeper(repo)
    assert keeper.git_service._git_can_verify_deletion(repo, "feature/ff") is False

    success, error = keeper.delete_branch("feature/ff", "merged")

    assert success is True, error
    assert "feature/ff" not in [h.name for h in repo.heads]
    assert repo.commit("main").hexsha == tip
    # Local-only by default: the pushed ref is kept.
    assert "refs/heads/feature/ff" in git.Repo(origin).git.for_each_ref()


def test_branch_merged_into_its_upstream_uses_the_safe_flag(merged_repo):
    repo = merged_repo
    repo.git.push("-u", "origin", "feature/done")

    assert _keeper(repo).git_service._git_can_verify_deletion(repo, "feature/done") is True


def test_refused_safe_delete_reports_gits_reason(merged_repo, monkeypatch):
    repo = merged_repo
    keeper = _keeper(repo)

    def refuse(*_args, **_kwargs):
        raise git.exc.GitCommandError(
            ["git", "branch", "-d"], 1, stderr="error: the branch is not fully merged"
        )

    monkeypatch.setattr(git.Repo, "delete_head", refuse)

    success, error = keeper.delete_branch("feature/done", "merged")

    assert success is False
    assert "not fully merged" in error
    assert "protected remotely" not in error
    assert "feature/done" in [h.name for h in repo.heads]


def test_squash_merged_branch_still_deletes(git_repo):
    """`-d` cannot vouch for squash merges, so `-D` must still be used for them."""
    repo = git_repo
    repo_path = Path(repo.working_dir)

    repo.git.checkout("-b", "feature/squashed")
    (repo_path / "one.txt").write_text("1\n")
    repo.index.add(["one.txt"])
    repo.index.commit("one")
    (repo_path / "two.txt").write_text("2\n")
    repo.index.add(["two.txt"])
    repo.index.commit("two")

    repo.git.checkout("main")
    repo.git.merge("--squash", "feature/squashed")
    repo.git.commit("-m", "Squashed feature")

    keeper = _keeper(repo)
    # git itself would refuse `-d` here...
    assert keeper.git_service._git_can_verify_deletion(repo, "feature/squashed") is False

    # ...but GBK's own detection recognises the squash, so cleanup still works.
    assert keeper.git_service.is_branch_merged("feature/squashed", "main") is True
    success, error = keeper.delete_branch("feature/squashed", "merged")
    assert success is True, error
    assert "feature/squashed" not in [h.name for h in repo.heads]


def test_stored_exact_squash_proof_survives_a_tiny_scan_window(git_repo):
    """Execution revalidates the stored match directly after main moves past it."""
    repo = git_repo
    repo_path = Path(repo.working_dir)

    repo.git.checkout("-b", "feature/squashed")
    (repo_path / "one.txt").write_text("1\n")
    repo.index.add(["one.txt"])
    repo.index.commit("one")
    (repo_path / "two.txt").write_text("2\n")
    repo.index.add(["two.txt"])
    repo.index.commit("two")
    repo.git.checkout("main")
    repo.git.merge("--squash", "feature/squashed")
    repo.git.commit("-m", "Squashed feature")

    keeper = BranchKeeper(
        repo.working_dir,
        Config(
            interactive=False,
            main_branch="main",
            protected_branches=["main"],
            squash_scan_limit=1,
        ),
    )
    analysis = keeper.analyze_branches(show_progress=False)
    branch = next(b for b in analysis.branches if b.name == "feature/squashed")
    assert branch.merge_detection["method"] == "squash_patch_id"
    assert branch.merge_detection["confidence"] == "exact"

    # Move the exact squash commit outside the configured discovery window.
    for index in range(2):
        filename = f"later-{index}.txt"
        (repo_path / filename).write_text(f"{index}\n")
        repo.index.add([filename])
        repo.index.commit(f"Later main work {index}")

    fresh = BranchKeeper(
        repo.working_dir,
        Config(
            interactive=False,
            main_branch="main",
            protected_branches=["main"],
            squash_scan_limit=1,
        ),
    )
    assert fresh.git_service.is_branch_merged("feature/squashed", "main") is False

    success, error = keeper.delete_branch(
        branch.name,
        "merged",
        expected_tip_sha=branch.tip_sha,
        merge_detection=branch.merge_detection,
    )

    assert success is True, error
    assert "feature/squashed" not in [head.name for head in repo.heads]


def test_stale_unmerged_branch_still_deletes(git_repo):
    """Stale cleanup is unmerged by definition and must not be blocked by the guards."""
    repo = git_repo
    repo_path = Path(repo.working_dir)

    repo.git.checkout("-b", "feature/abandoned")
    (repo_path / "abandoned.txt").write_text("never merged\n")
    repo.index.add(["abandoned.txt"])
    repo.index.commit("Abandoned work")
    repo.git.checkout("main")

    keeper = _keeper(repo)
    assert keeper.git_service._git_can_verify_deletion(repo, "feature/abandoned") is False

    success, error = keeper.delete_branch("feature/abandoned", "stale")
    assert success is True, error
    assert "feature/abandoned" not in [h.name for h in repo.heads]


def _abandoned_branch(repo) -> None:
    repo_path = Path(repo.working_dir)
    repo.git.checkout("-b", "feature/abandoned")
    (repo_path / "abandoned.txt").write_text("never merged\n")
    repo.index.add(["abandoned.txt"])
    repo.index.commit("Abandoned work")
    repo.git.checkout("main")


def test_stale_delete_keeps_commit_that_lands_during_the_checks(git_repo, monkeypatch):
    """A commit arriving while delete_branch probes status must not be force-deleted.

    Stale branches get no live merge re-check, and `git branch -D` deletes whatever
    the tip is when it runs, so the delete is leased to the tip validated up front.
    """
    repo = git_repo
    _abandoned_branch(repo)
    keeper = _keeper(repo)
    real_probe = keeper.git_service.get_branch_status_details
    landed = {}

    def probe_while_someone_commits(name):
        result = real_probe(name)
        tree = repo.heads["feature/abandoned"].commit.tree.hexsha
        parent = repo.heads["feature/abandoned"].commit.hexsha
        landed["sha"] = repo.git.commit_tree(tree, "-p", parent, "-m", "late work")
        repo.git.update_ref("refs/heads/feature/abandoned", landed["sha"])
        return result

    monkeypatch.setattr(
        keeper.git_service, "get_branch_status_details", probe_while_someone_commits
    )

    success, error = keeper.delete_branch("feature/abandoned", "stale")

    assert success is False
    assert "changed" in error or "moved" in error
    assert repo.heads["feature/abandoned"].commit.hexsha == landed["sha"]


def test_force_delete_removes_upstream_config_like_branch_D(git_repo):
    repo = git_repo
    _abandoned_branch(repo)
    repo.git.config("branch.feature/abandoned.remote", "origin")
    repo.git.config("branch.feature/abandoned.merge", "refs/heads/feature/abandoned")

    success, error = _keeper(repo).delete_branch("feature/abandoned", "stale")

    assert success is True, error
    assert "feature/abandoned" not in [h.name for h in repo.heads]
    assert "branch.feature/abandoned" not in repo.git.config("--list")


def test_safe_delete_refuses_if_tip_moves_after_remote_check(merged_repo, monkeypatch):
    """A commit landing between the initial SHA capture and `git branch -d` is kept."""
    from git_branch_keeper.exceptions import BranchMovedError

    repo = merged_repo
    repo.git.push("origin", "main")
    repo.git.push("-u", "origin", "feature/done")
    keeper = _keeper(repo)

    real_live_sha = keeper.git_service.get_live_remote_branch_sha
    landed = {}

    def advance_branch_during_remote_check(name):
        sha, err = real_live_sha(name)
        tree = repo.heads[name].commit.tree.hexsha
        parent = repo.heads[name].commit.hexsha
        landed["sha"] = repo.git.commit_tree(tree, "-p", parent, "-m", "late commit")
        repo.git.update_ref(f"refs/heads/{name}", landed["sha"])
        return sha, err

    monkeypatch.setattr(
        keeper.git_service, "get_live_remote_branch_sha", advance_branch_during_remote_check
    )

    with pytest.raises(BranchMovedError):
        keeper.git_service.delete_branch("feature/done", dry_run=False, delete_remote=True)

    assert repo.heads["feature/done"].commit.hexsha == landed["sha"]


def test_git_operations_delete_branch_refuses_branch_checked_out_in_worktree(merged_repo, tmp_path):
    """Direct GitOperations.delete_branch refuses branches checked out in a linked worktree."""
    from git_branch_keeper.exceptions import LocalDeletionRefusedError

    repo = merged_repo
    wt_path = tmp_path / "wt-done"
    repo.git.worktree("add", str(wt_path), "feature/done")
    keeper = _keeper(repo)

    with pytest.raises(LocalDeletionRefusedError, match="worktree"):
        keeper.git_service.delete_branch("feature/done", dry_run=False)

    assert "feature/done" in [h.name for h in repo.heads]


def test_dict_config_custom_main_branch_is_protected_from_delete(git_repo):
    """Passing a dict config with custom main_branch still protects that branch."""
    repo = git_repo
    repo.git.checkout("-b", "develop")
    repo.git.checkout("main")

    keeper = BranchKeeper(
        repo.working_dir,
        {"main_branch": "develop", "dry_run": False, "interactive": False},
    )

    assert "develop" in keeper.protected_branches
    success, error = keeper.delete_branch("develop", "stale")
    assert success is False
    assert "protected" in error.lower()
    assert "develop" in [h.name for h in repo.heads]


def test_delete_branch_and_perform_deletion_refuse_protected_branch_and_worktree(
    git_repo, tmp_path
):
    """Protected branches and their worktrees cannot be deleted even under detached HEAD."""
    from git_branch_keeper.models.branch import BranchDetails, BranchStatus

    repo = git_repo
    repo.git.checkout("-b", "release/1.0")
    repo.git.checkout("main")
    wt_path = tmp_path / "wt-release"
    repo.git.worktree("add", str(wt_path), "release/1.0")
    # Detach HEAD so current-branch check alone would not protect `main` or `release/1.0`.
    repo.git.checkout("--detach", "HEAD")

    keeper = BranchKeeper(
        repo.working_dir,
        Config(
            dry_run=False,
            interactive=False,
            main_branch="main",
            protected_branches=["main", "release/*"],
        ),
    )

    ok_main, err_main = keeper.delete_branch("main", "stale")
    assert ok_main is False
    assert "protected" in err_main.lower()
    assert "main" in [h.name for h in repo.heads]

    wt_row = BranchDetails(
        name="release/1.0",
        last_commit_date="2026-01-01",
        age_days=100,
        status=BranchStatus.STALE,
        modified_files=False,
        untracked_files=False,
        staged_files=False,
        has_remote=False,
        sync_status="local",
        is_worktree=True,
        worktree_path=str(wt_path),
    )
    _, _, removed_wt, failed_wt = keeper.perform_deletion([], [wt_row], force_mode=True)
    assert removed_wt == []
    assert len(failed_wt) == 1
    assert "protected" in failed_wt[0][1].lower()
    assert wt_path.exists()


def test_perform_deletion_batches_open_pr_ls_remote_and_cache_updates(git_repo, monkeypatch):
    """Multi-branch deletion must batch open-PR checks, ls-remote, and cache writes."""
    from unittest.mock import Mock

    from git_branch_keeper.models.branch import BranchDetails, BranchStatus

    repo = git_repo
    branch_names = ["feature/b1", "feature/b2", "feature/b3-open-pr"]
    for name in branch_names:
        repo.git.checkout("-b", name)
        repo.git.commit("--allow-empty", "-m", f"work on {name}")
        repo.git.push("origin", name)
        repo.git.checkout("main")
        repo.git.merge("--no-ff", name, "-m", f"merge {name}")
    repo.git.push("origin", "main")

    keeper = _keeper(repo)
    keeper.delete_remote = True

    # Simulate enabled GitHub service with 1 open PR on feature/b3-open-pr
    keeper.github_service.github_repo = "acme/repo"
    keeper.github_service.gh_repo = Mock()
    open_pr = Mock(head=Mock(ref="feature/b3-open-pr", repo=Mock(full_name="acme/repo")))
    keeper.github_service.gh_repo.get_pulls.return_value = [open_pr]

    has_open_spy = Mock(wraps=keeper.github_service.has_open_pr)
    monkeypatch.setattr(keeper.github_service, "has_open_pr", has_open_spy)

    per_branch_ls_spy = Mock(wraps=keeper.git_service.get_live_remote_branch_sha)
    monkeypatch.setattr(keeper.git_service, "get_live_remote_branch_sha", per_branch_ls_spy)

    batch_ls_spy = Mock(wraps=keeper.git_service.get_all_live_remote_branch_shas)
    monkeypatch.setattr(keeper.git_service, "get_all_live_remote_branch_shas", batch_ls_spy)

    cache_batch_spy = Mock(wraps=keeper.cache_service.remove_branches_from_cache)
    monkeypatch.setattr(keeper.cache_service, "remove_branches_from_cache", cache_batch_spy)

    rows = [
        BranchDetails(
            name=name,
            last_commit_date="2026-01-01",
            age_days=1,
            status=BranchStatus.MERGED,
            modified_files=False,
            untracked_files=False,
            staged_files=False,
            has_remote=True,
            sync_status="merged-git",
            tip_sha=repo.heads[name].commit.hexsha,
        )
        for name in branch_names
    ]

    deleted, failed, _, _ = keeper.perform_deletion(rows, [])

    assert set(deleted) == {"feature/b1", "feature/b2"}
    assert len(failed) == 1
    assert failed[0][0] == "feature/b3-open-pr"
    assert "open pull request" in failed[0][1].lower()
    # Batched: 1 open-PR list call (0 per-branch has_open_pr), 1 ls-remote (0 per-branch), 1 cache write
    assert keeper.github_service.gh_repo.get_pulls.call_count == 1
    assert has_open_spy.call_count == 0
    assert batch_ls_spy.call_count == 1
    assert per_branch_ls_spy.call_count == 0
    assert cache_batch_spy.call_count == 1
