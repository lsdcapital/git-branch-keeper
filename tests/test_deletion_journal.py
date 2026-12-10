"""Tests for the deletion journal and undo/restore functionality."""

from pathlib import Path

import git
import pytest

from git_branch_keeper.cli.undo import pick_entry, restore_entry, run_undo
from git_branch_keeper.services.deletion_journal import DeletionJournal
from git_branch_keeper.services.git import GitOperations
from git_branch_keeper.services.undo_service import pick_latest_batch


@pytest.fixture
def journal_file(temp_dir):
    """Journal file in a temp location (never touch the real home dir)."""
    return temp_dir / "deletions.jsonl"


@pytest.fixture
def isolated_home(temp_dir, monkeypatch):
    """Redirect Path.home() so services write journals under the temp dir."""
    fake_home = temp_dir / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    return fake_home


class TestDeletionJournal:
    def test_record_and_read_back(self, journal_file):
        journal = DeletionJournal("/repo/a", journal_file=journal_file)
        journal.record_deletion("feature/one", "a" * 40, had_remote=True, remote_deleted=True)
        journal.record_deletion("feature/two", "b" * 40, had_remote=False, remote_deleted=False)

        deletions = journal.deletions()
        assert [e["branch"] for e in deletions] == ["feature/one", "feature/two"]
        assert deletions[0]["sha"] == "a" * 40
        assert deletions[0]["remote_deleted"] is True
        assert deletions[0]["batch_id"]
        assert deletions[1]["had_remote"] is False
        assert deletions[1]["batch_id"]

    def test_entries_scoped_to_repo(self, journal_file):
        journal_a = DeletionJournal("/repo/a", journal_file=journal_file)
        journal_b = DeletionJournal("/repo/b", journal_file=journal_file)
        journal_a.record_deletion("only-in-a", "a" * 40, had_remote=False, remote_deleted=False)
        journal_b.record_deletion("only-in-b", "b" * 40, had_remote=False, remote_deleted=False)

        assert [e["branch"] for e in journal_a.deletions()] == ["only-in-a"]
        assert [e["branch"] for e in journal_b.deletions()] == ["only-in-b"]

    def test_corrupt_lines_are_skipped(self, journal_file):
        journal = DeletionJournal("/repo/a", journal_file=journal_file)
        journal.record_deletion("good", "a" * 40, had_remote=False, remote_deleted=False)
        with open(journal_file, "a") as f:
            f.write("not json at all\n")
        journal.record_deletion("also-good", "b" * 40, had_remote=False, remote_deleted=False)

        assert [e["branch"] for e in journal.deletions()] == ["good", "also-good"]

    def test_restores_excluded_from_deletions(self, journal_file):
        journal = DeletionJournal("/repo/a", journal_file=journal_file)
        journal.record_deletion("branch", "a" * 40, had_remote=False, remote_deleted=False)
        journal.record_restore("branch", "a" * 40)

        assert len(journal.deletions()) == 1

    def test_missing_journal_file(self, journal_file):
        journal = DeletionJournal("/repo/a", journal_file=journal_file)
        assert journal.deletions() == []


class TestDeleteBranchJournaling:
    def test_delete_branch_writes_journal_entry(
        self, git_repo_with_branches, mock_config, isolated_home
    ):
        repo = git_repo_with_branches
        repo_path = repo.working_dir
        expected_sha = repo.heads["feature/to-merge"].commit.hexsha

        ops = GitOperations(repo_path, mock_config)
        assert ops.delete_branch("feature/to-merge") is True

        assert "feature/to-merge" not in [h.name for h in repo.heads]
        deletions = ops.deletion_journal.deletions()
        assert len(deletions) == 1
        assert deletions[0]["branch"] == "feature/to-merge"
        assert deletions[0]["sha"] == expected_sha
        assert deletions[0]["remote_deleted"] is False
        assert deletions[0]["batch_id"]

    def test_dry_run_writes_no_journal_entry(
        self, git_repo_with_branches, mock_config, isolated_home
    ):
        repo = git_repo_with_branches
        ops = GitOperations(repo.working_dir, mock_config)

        assert ops.delete_branch("feature/to-merge", dry_run=True) is True

        assert "feature/to-merge" in [h.name for h in repo.heads]
        assert ops.deletion_journal.deletions() == []


class TestUndo:
    def _delete_and_get_journal(self, repo, mock_config):
        ops = GitOperations(repo.working_dir, mock_config)
        assert ops.delete_branch("feature/to-merge") is True
        return ops.deletion_journal

    def test_restore_entry_recreates_branch_at_same_sha(
        self, git_repo_with_branches, mock_config, isolated_home
    ):
        repo = git_repo_with_branches
        expected_sha = repo.heads["feature/to-merge"].commit.hexsha
        journal = self._delete_and_get_journal(repo, mock_config)

        entry = journal.deletions()[-1]
        success, error = restore_entry(repo.working_dir, entry, journal)

        assert success is True, error
        restored = git.Repo(repo.working_dir).heads["feature/to-merge"]
        assert restored.commit.hexsha == expected_sha

    def test_restore_entry_refuses_existing_branch(
        self, git_repo_with_branches, mock_config, isolated_home
    ):
        repo = git_repo_with_branches
        journal = self._delete_and_get_journal(repo, mock_config)
        entry = journal.deletions()[-1]

        assert restore_entry(repo.working_dir, entry, journal)[0] is True
        success, error = restore_entry(repo.working_dir, entry, journal)
        assert success is False
        assert "already exists" in error

    def test_restore_entry_handles_missing_commit(
        self, git_repo_with_branches, mock_config, isolated_home, journal_file
    ):
        repo = git_repo_with_branches
        journal = DeletionJournal(repo.working_dir, journal_file=journal_file)
        journal.record_deletion("ghost", "0" * 40, had_remote=False, remote_deleted=False)

        success, error = restore_entry(repo.working_dir, journal.deletions()[-1], journal)
        assert success is False
        assert "no longer exists" in error

    def test_pick_entry_skips_existing_branches(
        self, git_repo_with_branches, mock_config, isolated_home
    ):
        repo = git_repo_with_branches
        journal = self._delete_and_get_journal(repo, mock_config)
        deletions = journal.deletions()

        # Most recent deletion whose branch is gone -> picked
        assert pick_entry(deletions, repo)["branch"] == "feature/to-merge"

        # Once restored, there is nothing left to pick
        restore_entry(repo.working_dir, deletions[-1], journal)
        assert pick_entry(journal.deletions(), git.Repo(repo.working_dir)) is None

    def test_pick_entry_with_target(self, git_repo_with_branches, mock_config, isolated_home):
        repo = git_repo_with_branches
        journal = self._delete_and_get_journal(repo, mock_config)

        entry = pick_entry(journal.deletions(), repo, target="feature/to-merge")
        assert entry is not None
        assert entry["branch"] == "feature/to-merge"
        assert pick_entry(journal.deletions(), repo, target="never-existed") is None

    def test_pick_latest_batch_returns_all_missing_branches(
        self, git_repo_with_branches, mock_config, isolated_home
    ):
        repo = git_repo_with_branches
        ops = GitOperations(repo.working_dir, mock_config)
        batch_id = ops.deletion_journal.new_batch_id()

        assert ops.delete_branch("feature/to-merge", batch_id=batch_id) is True
        assert ops.delete_branch("stale/old-branch", batch_id=batch_id) is True

        entries = pick_latest_batch(ops.deletion_journal.deletions(), git.Repo(repo.working_dir))

        assert {entry["branch"] for entry in entries} == {
            "feature/to-merge",
            "stale/old-branch",
        }
        assert {entry["batch_id"] for entry in entries} == {batch_id}

    def test_run_undo_restores_latest_batch(
        self, git_repo_with_branches, mock_config, isolated_home
    ):
        repo = git_repo_with_branches
        ops = GitOperations(repo.working_dir, mock_config)
        batch_id = ops.deletion_journal.new_batch_id()

        assert ops.delete_branch("feature/to-merge", batch_id=batch_id) is True
        assert ops.delete_branch("stale/old-branch", batch_id=batch_id) is True
        assert "feature/to-merge" not in [head.name for head in repo.heads]
        assert "stale/old-branch" not in [head.name for head in repo.heads]

        assert run_undo(repo.working_dir, force=True) == 0

        restored_repo = git.Repo(repo.working_dir)
        restored_names = {head.name for head in restored_repo.heads}
        assert "feature/to-merge" in restored_names
        assert "stale/old-branch" in restored_names
        restored_repo.close()

    def test_non_dict_journal_line_does_not_abort_newer_entries(self, journal_file):
        journal = DeletionJournal("/repo/a", journal_file=journal_file)
        journal.record_deletion("first", "a" * 40, had_remote=False, remote_deleted=False)
        with open(journal_file, "a", encoding="utf-8") as f:
            f.write("null\n123\n[]\n")
        journal.record_deletion("second", "b" * 40, had_remote=False, remote_deleted=False)

        assert [e["branch"] for e in journal.deletions()] == ["first", "second"]

    def test_journal_repo_key_resolves_from_subdirectory(self, git_repo, journal_file):
        subdir = Path(git_repo.working_dir) / "nested" / "dir"
        subdir.mkdir(parents=True)
        root_journal = DeletionJournal(git_repo.working_dir, journal_file=journal_file)
        sub_journal = DeletionJournal(str(subdir), journal_file=journal_file)

        assert root_journal.repo_path == sub_journal.repo_path

    def test_pick_latest_batch_handles_legacy_none_batch_id(self, git_repo_with_branches):
        repo = git_repo_with_branches
        sha = repo.heads["feature/to-merge"].commit.hexsha
        repo.git.branch("-D", "feature/to-merge")
        legacy = [{"branch": "feature/to-merge", "sha": sha, "batch_id": None}]

        picked = pick_latest_batch(legacy, repo)
        assert len(picked) == 1
        assert picked[0]["branch"] == "feature/to-merge"

    def test_restore_entry_rejects_unsafe_branch_and_sha(self, git_repo, journal_file):
        journal = DeletionJournal(git_repo.working_dir, journal_file=journal_file)
        ok, err = restore_entry(
            git_repo.working_dir,
            {"branch": "refs/heads/main", "sha": "a" * 40},
            journal,
        )
        assert ok is False
        assert "unsafe" in (err or "").lower()

        ok2, err2 = restore_entry(
            git_repo.working_dir,
            {"branch": "feat/ok", "sha": "+HEAD"},
            journal,
        )
        assert ok2 is False
        assert "invalid commit sha" in (err2 or "").lower()

    def test_restore_entry_remote_push_refuses_to_overwrite_recreated_remote(
        self, git_repo_with_branches, journal_file
    ):
        repo = git_repo_with_branches
        repo.git.push("origin", "main")
        deleted_sha = repo.heads["feature/to-merge"].commit.hexsha
        # Someone recreated `feature/to-merge` on origin pointing at a different commit.
        repo.git.push("origin", "main:refs/heads/feature/to-merge")
        repo.git.branch("-D", "feature/to-merge")

        # Recreate/keep the remote branch with a different commit so undo must fail closed.
        journal = DeletionJournal(repo.working_dir, journal_file=journal_file)
        entry = {
            "branch": "feature/to-merge",
            "sha": deleted_sha,
            "had_local": True,
            "had_remote": True,
            "remote_deleted": True,
            "remote": "origin",
            "batch_id": "b1",
        }
        ok, err = restore_entry(repo.working_dir, entry, journal, include_remote=True)
        assert ok is False
        assert "remote push failed" in (err or "").lower()
