"""Tests for GitOperations"""

from unittest.mock import Mock, patch

import git
import pytest

from git_branch_keeper.models.branch import SyncStatus
from git_branch_keeper.services.git import GitOperations


class TestGitServiceInit:
    """Test GitService initialization."""

    def test_init_with_repo_object(self, git_repo, mock_config):
        """Test initialization with a Repo path."""
        service = GitOperations(git_repo.working_dir, mock_config)
        assert service.repo_path == git_repo.working_dir
        assert service.config == mock_config
        assert service.verbose is False

    def test_init_with_repo_path(self, git_repo, mock_config):
        """Test initialization with a repository path."""
        service = GitOperations(git_repo.working_dir, mock_config)
        repo = service._get_repo()
        assert repo.working_dir == git_repo.working_dir

    def test_init_with_invalid_path(self, temp_dir, mock_config):
        """Test initialization with invalid path."""
        # GitService doesn't validate path in __init__, it creates repo on-demand
        service = GitOperations(str(temp_dir / "nonexistent"), mock_config)
        # Should fail when we try to get the repo
        with pytest.raises(git.exc.NoSuchPathError):
            service._get_repo()


class TestGitServiceBranchOperations:
    """Test basic branch operations."""

    def test_unused_branch_status_never_checks_out_files(self, git_repo, mock_config, mocker):
        """Dirty files in main do not belong to an unused branch; no checkout is needed."""
        from pathlib import Path

        git_repo.create_head("feature/unused")
        root = Path(git_repo.working_dir)
        (root / "README.md").write_text("staged change\n")
        git_repo.index.add(["README.md"])
        (root / "README.md").write_text("unstaged change\n")
        (root / "untracked.txt").write_text("untracked\n")
        service = GitOperations(git_repo.working_dir, mock_config)
        temp_checkout = mocker.patch.object(
            service.worktree_service,
            "create_temporary_worktree",
            side_effect=AssertionError("Status must not create a checkout"),
        )
        before = git_repo.git.status("--porcelain")

        assert service.get_branch_status_details("feature/unused") == {
            "modified": False,
            "untracked": False,
            "staged": False,
        }
        assert service.get_branch_status_details("main") == {
            "modified": True,
            "untracked": True,
            "staged": True,
        }
        temp_checkout.assert_not_called()
        assert git_repo.git.status("--porcelain") == before
        assert git_repo.active_branch.name == "main"

    def test_has_remote_branch_exists(self, git_repo_with_branches, mock_config):
        """Test detecting existing remote branch."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        # Create a remote tracking branch
        git_repo_with_branches.git.checkout("feature/test-feature")
        # has_remote_branch should return False if no remote exists
        assert service.has_remote_branch("feature/test-feature") is False

    def test_has_remote_branch_not_exists(self, git_repo_with_branches, mock_config):
        """Test detecting non-existent remote branch."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        assert service.has_remote_branch("nonexistent-branch") is False

    def test_get_branch_age(self, git_repo_with_branches, mock_config):
        """Test getting branch age in days."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        age = service.get_branch_age("main")
        assert age >= 0  # Should be recent (today or yesterday)
        assert age < 2  # Should not be more than a day old for fresh repo

    def test_get_branch_age_invalid_branch(self, git_repo_with_branches, mock_config):
        """Test getting age of non-existent branch."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        age = service.get_branch_age("nonexistent-branch")
        assert age == 0  # Should return 0 on error

    def test_get_last_commit_date(self, git_repo_with_branches, mock_config):
        """Test getting last commit date."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        date = service.get_last_commit_date("main")
        assert date  # Should return a date string
        assert "-" in date  # Should be in YYYY-MM-DD format

    def test_get_last_commit_date_invalid_branch(self, git_repo_with_branches, mock_config):
        """Test getting date of non-existent branch."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        date = service.get_last_commit_date("nonexistent-branch")
        assert date == "unknown"


class TestGitServiceSyncStatus:
    """Test branch sync status detection."""

    def test_sync_status_protected_branch_local_only(self, git_repo_with_branches, mock_config):
        """Test sync status for protected branch with no remote."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        status = service.get_branch_sync_status("main", "main")
        assert status == SyncStatus.LOCAL_ONLY.value

    def test_sync_status_merged_branch(self, git_repo_with_branches, mock_config):
        """Test sync status for merged branch."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        # feature/to-merge was merged into main
        status = service.get_branch_sync_status("feature/to-merge", "main")
        # Should detect as merged
        assert SyncStatus.MERGED_GIT.value in status or status == SyncStatus.SYNCED.value

    def test_sync_status_local_only_branch(self, git_repo_with_branches, mock_config):
        """Test sync status for local-only branch."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        status = service.get_branch_sync_status("feature/test-feature", "main")
        # Branch exists locally but not on remote
        assert status == SyncStatus.LOCAL_ONLY.value or status == SyncStatus.MERGED_GIT.value


class TestGitServiceMergeDetection:
    """Test merge detection logic."""

    def test_is_branch_merged_true(self, git_repo_with_branches, mock_config):
        """Test detecting a merged branch."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        # feature/to-merge was merged into main
        is_merged = service.is_branch_merged("feature/to-merge", "main")
        assert is_merged is True

    def test_is_branch_merged_false(self, git_repo_with_branches, mock_config):
        """Test detecting an unmerged branch."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        # feature/test-feature is not merged
        is_merged = service.is_branch_merged("feature/test-feature", "main")
        assert is_merged is False

    def test_is_branch_merged_cache(self, git_repo_with_branches, mock_config):
        """Test that merge detection uses cache."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)

        # First call - should cache result
        result1 = service.is_branch_merged("feature/to-merge", "main")

        # Second call - should use cache
        result2 = service.is_branch_merged("feature/to-merge", "main")

        assert result1 == result2
        # Check cache was used (cache is now in merge_detector)
        cache_key = f"feature/to-merge:{mock_config['main_branch']}"
        assert cache_key in service.merge_detector._merge_status_cache

    def test_merge_detection_statistics(self, git_repo_with_branches, mock_config):
        """Test that merge detection statistics are tracked."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        service.verbose = True

        service.is_branch_merged("feature/to-merge", "main")

        # At least one method should have been incremented (stats are now in merge_detector)
        total_attempts = sum(service.merge_detector.merge_detection_stats.values())
        assert total_attempts > 0


class TestGitServiceBranchDeletion:
    """Test branch deletion operations."""

    def test_delete_branch_local_only_dry_run(self, git_repo_with_branches, mock_config):
        """Test deleting local-only branch in dry-run mode."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        result = service.delete_branch("feature/test-feature", dry_run=True)
        assert result is True
        # Branch should still exist
        assert "feature/test-feature" in [b.name for b in git_repo_with_branches.branches]

    def test_delete_branch_local_only_real(self, git_repo_with_branches, mock_config):
        """Test actually deleting a local-only branch."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        # Ensure we're not on the branch to delete
        git_repo_with_branches.git.checkout("main")

        result = service.delete_branch("feature/test-feature", dry_run=False)
        assert result is True
        # Branch should be deleted
        assert "feature/test-feature" not in [b.name for b in git_repo_with_branches.branches]

    @patch("git_branch_keeper.services.git.operations.console")
    def test_delete_branch_protected_remote(
        self, mock_console, git_repo_with_branches, mock_config
    ):
        """Test deleting branch with protected remote."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        sha = git_repo_with_branches.heads["feature/test-feature"].commit.hexsha

        with (
            patch.object(service, "has_remote_branch", return_value=True),
            patch.object(service, "get_live_remote_branch_sha", return_value=(sha, None)),
            patch.object(service, "is_branch_merged", return_value=True),
            patch.object(service, "_git_can_verify_deletion", return_value=True),
            patch.object(service, "_get_repo") as mock_get_repo,
        ):
            mock_repo = Mock()
            mock_repo.heads = {"feature/test-feature": Mock(commit=Mock(hexsha=sha))}
            mock_repo.git.push.side_effect = git.exc.GitCommandError(
                "git push", status=1, stderr="remote: error: GH006: Protected branch"
            )
            mock_get_repo.return_value = mock_repo

            result = service.delete_branch(
                "feature/test-feature", dry_run=False, delete_remote=True
            )

            # Local deletion succeeded; remote push rejection is surfaced as partial success
            assert result is True
            mock_repo.delete_head.assert_called_once_with("feature/test-feature")
            mock_repo.git.push.assert_called_once()
            assert service.last_deletion_warning is not None
            assert "Protected branch" in service.last_deletion_warning


class TestGitServiceBranchStatusDetails:
    """Test getting branch status details."""

    def test_get_branch_status_details_clean(self, git_repo_with_branches, mock_config):
        """Test getting status of clean branch."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        git_repo_with_branches.git.checkout("main")

        details = service.get_branch_status_details("main")

        assert details["modified"] is False
        assert details["untracked"] is False
        assert details["staged"] is False

    def test_get_branch_status_details_with_changes(self, git_repo_with_branches, mock_config):
        """Test getting status of branch with changes."""
        import os

        service = GitOperations(git_repo_with_branches.working_dir, mock_config)
        repo_path = git_repo_with_branches.working_dir

        # Create untracked file
        untracked_file = os.path.join(repo_path, "untracked.txt")
        with open(untracked_file, "w") as f:
            f.write("untracked content")

        details = service.get_branch_status_details("main")

        # Should detect untracked file
        assert details["untracked"] is True

    def test_get_branch_status_details_detached_head(self, git_repo_with_branches, mock_config):
        """Test getting status when in detached HEAD state."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)

        # Create detached HEAD state
        commit_sha = git_repo_with_branches.head.commit.hexsha
        git_repo_with_branches.git.checkout(commit_sha)

        # Should not crash
        details = service.get_branch_status_details("main")
        assert "modified" in details


class TestGitServiceDebug:
    """Test debug functionality."""

    def test_debug_mode_off(self, git_repo, mock_config):
        """Test debug mode is correctly set to False."""
        mock_config["debug"] = False
        service = GitOperations(git_repo.working_dir, mock_config)
        assert service.debug_mode is False

    def test_debug_mode_on(self, git_repo, mock_config):
        """Test debug mode is correctly set to True."""
        mock_config["debug"] = True
        service = GitOperations(git_repo.working_dir, mock_config)
        assert service.debug_mode is True


class TestGitServiceEdgeCases:
    """Test edge cases and error handling."""

    def test_is_tag_detection(self, git_repo_with_branches, mock_config):
        """Test detecting tags vs branches."""
        service = GitOperations(git_repo_with_branches.working_dir, mock_config)

        # Create a tag
        git_repo_with_branches.create_tag("v1.0.0")

        assert service.is_tag("refs/tags/v1.0.0") is True
        assert service.is_tag("main") is False


class TestMergeDetails:
    """The Merge tab must not attribute another branch's merge commit to this one."""

    @pytest.mark.parametrize(
        ("branch", "subject", "expected"),
        [
            ("foo", "Merge pull request #1 from org/foo", True),
            ("foo", "Merge pull request #1 from org/foo-bar", False),
            ("x", "Merge pull request #1 from org/feature/x", False),
            ("feature/x", "Merge pull request #1 from org/feature/x", True),
            ("feature/x", "Merge branch 'feature/x' into main", True),
            ("a.b", "Merge pull request #2 from org/aXb", False),
        ],
    )
    def test_matches_only_this_branch(self, git_repo, mock_config, branch, subject, expected):
        git_repo.git.commit("--allow-empty", "-m", subject)
        service = GitOperations(git_repo.working_dir, mock_config)

        assert service.get_merge_details(branch, "main")["found"] is expected
