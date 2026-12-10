"""Tests for cache persistence during refresh operations."""

from datetime import UTC, datetime
from pathlib import Path

from git_branch_keeper.core.branch_keeper import BranchKeeper
from git_branch_keeper.models.branch import BranchDetails, BranchStatus, SyncStatus
from git_branch_keeper.services import cache_service as cache_service_module


class FrozenDateTime(datetime):
    """Controllable clock for cache age rollover tests."""

    current = datetime(2026, 7, 28, 23, 59, tzinfo=UTC)

    @classmethod
    def now(cls, tz=None):
        current = cls.current
        return current.astimezone(tz) if tz is not None else current.replace(tzinfo=None)


class TestCacheRefreshPersistence:
    """Test that cache is updated correctly during refresh operations."""

    def test_merged_status_error_is_retried_until_recovered(self, git_repo):
        """Legacy stable errors must refresh even when the branch tip is unchanged."""
        git_repo.create_head("fix/st-connect")
        cache = cache_service_module.CacheService(git_repo.working_dir)
        branch = BranchDetails(
            name="fix/st-connect",
            last_commit_date="2025-10-30",
            age_days=310,
            status=BranchStatus.MERGED,
            modified_files=None,
            untracked_files=None,
            staged_files=None,
            has_remote=False,
            sync_status=SyncStatus.MERGED_GIT.value,
            notes="[ERROR] Git error: Cmd('git') failed due to: exit code(1)",
        )
        cache.save_cache([branch], "main")
        rows = cache.load_cache()
        assert rows[branch.name]["stable"] is False

        # Reproduce the on-disk rows written by older versions.
        rows[branch.name]["stable"] = True
        assert cache.get_stale_branches([branch.name], "main", cache=rows) == [branch.name]

        branch.notes = None
        branch.modified_files = False
        branch.untracked_files = False
        branch.staged_files = False
        cache.save_cache([branch], "main")
        assert cache.load_cache()[branch.name]["stable"] is True
        assert cache.get_stale_branches([branch.name], "main") == []

    def test_cached_pr_metadata_backfills_missing_display_number(self, git_repo):
        """Stable pre-upgrade rows show their retained PR number without a refresh."""
        cache = cache_service_module.CacheService(git_repo.working_dir)
        branch = BranchDetails(
            name="nicer-yes-no-dialog",
            last_commit_date="2026-07-28",
            age_days=2,
            status=BranchStatus.MERGED,
            modified_files=False,
            untracked_files=False,
            staged_files=False,
            has_remote=True,
            has_local=False,
            sync_status=SyncStatus.MERGED_PR.value,
            pr_status=None,
            pr_details={
                "count": 0,
                "merged": True,
                "closed": False,
                "number": 1,
                "url": "https://github.com/lsdcapital/git-branch-keeper/pull/1",
            },
        )

        cached = cache._serialize_branch(branch, tip_sha="abc123")
        restored = cache.deserialize_branch(cached)

        assert restored is not None
        assert restored.pr_status == "1"
        assert restored.pr_details == branch.pr_details

    def test_cached_branch_age_rolls_over_at_utc_midnight(self, git_repo, monkeypatch):
        """Stable cached rows derive age from their commit date on every load."""
        cache = cache_service_module.CacheService(git_repo.working_dir)
        branch = BranchDetails(
            name="nicer-yes-no-dialog",
            last_commit_date="2026-07-28",
            age_days=0,
            status=BranchStatus.MERGED,
            modified_files=False,
            untracked_files=False,
            staged_files=False,
            has_remote=True,
            has_local=False,
            sync_status=SyncStatus.REMOTE_ONLY.value,
            pr_status="closed:merged",
        )
        cached = cache._serialize_branch(branch, tip_sha="abc123")
        assert cached["stable"] is True

        monkeypatch.setattr(cache_service_module, "datetime", FrozenDateTime)
        before_midnight = cache.deserialize_branch(cached)
        assert before_midnight is not None
        assert before_midnight.age_days == 0

        monkeypatch.setattr(FrozenDateTime, "current", datetime(2026, 7, 29, tzinfo=UTC))
        after_midnight = cache.deserialize_branch(cached)
        assert after_midnight is not None
        assert after_midnight.age_days == 1

    def test_cache_saved_after_refresh(self, git_repo, mock_config):
        """Test that cache is saved after refresh, preserving fresh data."""
        repo = git_repo
        repo_path = Path(repo.working_dir)

        # Create a test file to make the branch "dirty"
        test_file = repo_path / "uncommitted.txt"
        test_file.write_text("uncommitted content\n")

        # Create BranchKeeper with refresh=False (normal mode)
        config = mock_config.copy()
        config["refresh"] = False
        keeper = BranchKeeper(str(repo_path), config)

        # Clear any existing cache first
        keeper.cache_service.clear_cache()

        # First pass: Get branch details (should detect uncommitted file)
        branches = keeper.get_branch_details(show_progress=False)

        # Find main branch
        main_branch = next((b for b in branches if b.name == "main"), None)
        assert main_branch is not None

        # Should have untracked file
        assert main_branch.untracked_files is True, "Should detect untracked file on first pass"

        # Verify cache was saved
        cached_branches = keeper.cache_service.load_cache()
        assert "main" in cached_branches, "Main branch should be in cache"
        assert (
            cached_branches["main"]["untracked_files"] is True
        ), "Cache should have untracked=True"

        # Now enable refresh mode and call again
        keeper.config.refresh = True

        # Second pass: Refresh (should still detect uncommitted file and update cache)
        branches_refreshed = keeper.get_branch_details(show_progress=False)

        # Find main branch again
        main_branch_refreshed = next((b for b in branches_refreshed if b.name == "main"), None)
        assert main_branch_refreshed is not None

        # Should still have untracked file
        assert (
            main_branch_refreshed.untracked_files is True
        ), "Should detect untracked file after refresh"

        # Verify cache was updated (this is the key test)
        cached_branches_after_refresh = keeper.cache_service.load_cache()
        assert (
            "main" in cached_branches_after_refresh
        ), "Main branch should be in cache after refresh"
        assert (
            cached_branches_after_refresh["main"]["untracked_files"] is True
        ), "Cache should STILL have untracked=True after refresh"

    def test_cache_updated_when_file_status_changes(self, git_repo, mock_config):
        """Test that cache reflects changed file status after refresh."""
        repo = git_repo
        repo_path = Path(repo.working_dir)

        config = mock_config.copy()
        config["refresh"] = False
        keeper = BranchKeeper(str(repo_path), config)

        # Clear cache
        keeper.cache_service.clear_cache()

        # First pass: Clean state
        branches1 = keeper.get_branch_details(show_progress=False)
        main1 = next((b for b in branches1 if b.name == "main"), None)

        # Should be clean
        assert main1.untracked_files is False, "Should be clean initially"

        # Verify cache
        cache1 = keeper.cache_service.load_cache()
        assert cache1["main"]["untracked_files"] is False, "Cache should show clean"

        # NOW add an uncommitted file
        test_file = repo_path / "new_file.txt"
        test_file.write_text("new content\n")

        # Enable refresh and get details again
        keeper.config.refresh = True
        branches2 = keeper.get_branch_details(show_progress=False)
        main2 = next((b for b in branches2 if b.name == "main"), None)

        # Should detect the new file
        assert main2.untracked_files is True, "Should detect new untracked file"

        # KEY TEST: Cache should be updated with new status
        cache2 = keeper.cache_service.load_cache()
        assert (
            cache2["main"]["untracked_files"] is True
        ), "Cache should be updated to show untracked file"

    def test_cache_always_saved_regardless_of_use_cache_flag(self, git_repo, mock_config):
        """Test that cache is saved whether use_cache is True or False."""
        repo = git_repo
        repo_path = Path(repo.working_dir)

        # Test with refresh=False (use_cache=True)
        config1 = mock_config.copy()
        config1["refresh"] = False
        keeper1 = BranchKeeper(str(repo_path), config1)

        # Clear cache first
        keeper1.cache_service.clear_cache()

        keeper1.get_branch_details(show_progress=False)
        cache1 = keeper1.cache_service.load_cache()
        assert len(cache1) > 0, "Cache should be saved when use_cache=True"

        # Clear cache
        keeper1.cache_service.clear_cache()
        assert len(keeper1.cache_service.load_cache()) == 0, "Cache should be cleared"

        # Test with refresh=True (use_cache=False)
        config2 = mock_config.copy()
        config2["refresh"] = True
        keeper2 = BranchKeeper(str(repo_path), config2)

        keeper2.get_branch_details(show_progress=False)
        cache2 = keeper2.cache_service.load_cache()
        assert (
            len(cache2) > 0
        ), "Cache should ALSO be saved when use_cache=False (this was the bug!)"

    def test_fast_cached_analysis_can_return_provisional_rows(self, git_repo, mock_config):
        """TUI startup can display cached rows even when refresh is still needed."""
        repo_path = Path(git_repo.working_dir)
        config = mock_config.copy()
        config["refresh"] = False
        keeper = BranchKeeper(str(repo_path), config)

        keeper.cache_service.clear_cache()
        keeper.get_branch_details(show_progress=False)

        analysis = keeper.get_cached_analysis_fast(
            finalize_partial=True, include_refresh_candidates=True
        )
        names = {branch.name for branch in analysis.branches}

        assert "main" in names
        assert "main" in analysis.branches_to_process
        assert analysis.is_complete is False

    def test_file_status_preserved_across_cache_operations(self, git_repo, mock_config):
        """Test that file status (M/U/S) is preserved through cache save/load cycles."""
        repo = git_repo
        repo_path = Path(repo.working_dir)

        # Create files in different states
        # Untracked file
        (repo_path / "untracked.txt").write_text("untracked\n")

        # Modified file
        readme = repo_path / "README.md"
        readme.write_text(readme.read_text() + "\nmodified\n")

        # Staged file
        staged_file = repo_path / "staged.txt"
        staged_file.write_text("staged content\n")
        repo.index.add(["staged.txt"])

        config = mock_config.copy()
        config["refresh"] = True  # Force fresh check
        keeper = BranchKeeper(str(repo_path), config)

        # Clear cache
        keeper.cache_service.clear_cache()

        # Get branch details
        branches = keeper.get_branch_details(show_progress=False)
        main = next((b for b in branches if b.name == "main"), None)

        # Should detect all file types
        assert main.untracked_files is True, "Should detect untracked file"
        assert main.modified_files is True, "Should detect modified file"
        assert main.staged_files is True, "Should detect staged file"

        # Verify cache has correct values
        cache = keeper.cache_service.load_cache()
        assert cache["main"]["untracked_files"] is True
        assert cache["main"]["modified_files"] is True
        assert cache["main"]["staged_files"] is True

        # Load from cache (simulate next run without refresh)
        config2 = mock_config.copy()
        config2["refresh"] = False  # Use cache
        keeper2 = BranchKeeper(str(repo_path), config2)

        branches2 = keeper2.get_branch_details(show_progress=False)
        main2 = next((b for b in branches2 if b.name == "main"), None)

        # Status should be preserved from cache
        assert main2.untracked_files is True, "Untracked status should be preserved"
        assert main2.modified_files is True, "Modified status should be preserved"
        assert main2.staged_files is True, "Staged status should be preserved"


def test_cache_fast_path_reads_one_snapshot(git_repo, mock_config, mocker):
    keeper = BranchKeeper(git_repo.working_dir, mock_config)
    load = mocker.spy(keeper.cache_service, "load_cache")

    keeper.get_cached_analysis_fast(finalize_partial=True, include_refresh_candidates=True)

    assert load.call_count == 1


def test_unstable_cache_does_not_scan_refs_for_validation(git_repo, mocker):
    cache = cache_service_module.CacheService(git_repo.working_dir)
    scan = mocker.patch.object(
        cache, "_get_current_branch_states", side_effect=AssertionError("unnecessary ref scan")
    )
    rows = {"feature/active": {"stable": False}}

    assert cache.get_stale_branches(
        ["main", "feature/active", "feature/new"], "main", cache=rows
    ) == ["main", "feature/active", "feature/new"]
    scan.assert_not_called()


def test_cached_merged_file_flags_follow_live_worktree_state(git_repo):
    """Stable merge evidence must not freeze dirty flags or checkout membership."""
    from git_branch_keeper.config import Config

    name = "feature/cached-files"
    git_repo.create_head(name)
    keeper = BranchKeeper(
        git_repo.working_dir,
        Config(dry_run=True, interactive=False, main_branch="main", protected_branches=["main"]),
    )
    row = BranchDetails(
        name=name,
        last_commit_date="2025-01-01",
        age_days=1,
        status=BranchStatus.MERGED,
        modified_files=False,
        untracked_files=True,
        staged_files=False,
        has_remote=False,
        sync_status=SyncStatus.MERGED_GIT.value,
    )
    keeper.cache_service.save_cache([row], "main")

    def cached_row():
        result = keeper.get_cached_analysis_fast(
            finalize_partial=True, include_refresh_candidates=True
        )
        return next(b for b in result.branches if b.name == name and not b.is_worktree)

    # The exact reported bug: stable, merged, unused ref with a stale dirty flag.
    restored = cached_row()
    assert restored.untracked_files is False
    assert restored.in_worktree is False

    # A checkout can appear and become dirty without moving the cached commit.
    path = Path(git_repo.working_dir).parent / "cached-checkout"
    git_repo.git.worktree("add", str(path), name)
    (path / "new.txt").write_text("unsaved work")
    restored = cached_row()
    assert restored.in_worktree is True
    assert restored.untracked_files is True
    assert restored.worktree_path == str(path)

    (path / "new.txt").unlink()
    assert cached_row().untracked_files is False
    git_repo.git.worktree("remove", str(path))
    restored = cached_row()
    assert restored.in_worktree is False
    assert restored.worktree_path is None
    assert restored.untracked_files is False


class TestCacheIsTiedToMain:
    """Every stable row is a "merged into main" verdict made against one main."""

    def _merged(self, git_repo):
        git_repo.git.checkout("-b", "feature/done")
        git_repo.git.commit("--allow-empty", "-m", "work")
        git_repo.git.checkout("main")
        git_repo.git.merge("--no-ff", "feature/done", "-m", "merge")
        return git_repo.head.commit.hexsha

    def _cache_with_row(self, git_repo, main="main"):
        from git_branch_keeper.services.cache_service import CacheService

        service = CacheService(git_repo.working_dir)
        row = BranchDetails(
            name="feature/done",
            last_commit_date="2024-01-01",
            age_days=1,
            status=BranchStatus.MERGED,
            modified_files=False,
            untracked_files=False,
            staged_files=False,
            has_remote=False,
            has_local=True,
            sync_status=SyncStatus.MERGED_GIT.value,
        )
        service.save_cache([row], main)
        return service

    def test_survives_main_moving_forward(self, git_repo):
        self._merged(git_repo)
        service = self._cache_with_row(git_repo)
        git_repo.git.commit("--allow-empty", "-m", "main advances")

        assert "feature/done" in service.load_cache("main")

    def test_discarded_when_main_is_rewritten(self, git_repo):
        before_merge = git_repo.head.commit.hexsha
        self._merged(git_repo)
        service = self._cache_with_row(git_repo)
        git_repo.git.reset("--hard", before_merge)  # force-push-style rewrite dropping the merge

        assert service.load_cache("main") == {}
        assert "feature/done" in service.get_stale_branches(["feature/done"], "main")

    def test_discarded_when_main_branch_changes(self, git_repo):
        self._merged(git_repo)
        git_repo.git.branch("develop")
        service = self._cache_with_row(git_repo)

        assert service.load_cache("develop") == {}
        assert "feature/done" in service.load_cache("main")

    def test_linked_worktree_shares_cache_file_with_main_repo(self, git_repo, tmp_path):
        from git_branch_keeper.services.cache_service import CacheService

        self._merged(git_repo)
        wt_path = tmp_path / "linked-wt"
        git_repo.git.worktree("add", str(wt_path), "feature/done")
        main_cache = CacheService(git_repo.working_dir)
        wt_cache = CacheService(str(wt_path))

        assert main_cache.cache_file == wt_cache.cache_file

    def test_remote_name_change_invalidates_cache(self, git_repo):
        from git_branch_keeper.services.cache_service import CacheService

        self._merged(git_repo)
        origin_cache = self._cache_with_row(git_repo)
        assert "feature/done" in origin_cache.load_cache("main")

        upstream_cache = CacheService(git_repo.working_dir, remote_name="upstream")
        assert upstream_cache.load_cache("main") == {}

    def test_malformed_stable_entry_is_marked_stale_not_dropped(self, git_repo):
        import json

        self._merged(git_repo)
        service = self._cache_with_row(git_repo)
        raw = json.loads(service.cache_file.read_text(encoding="utf-8"))
        # Corrupt the date so deserialize_branch() fails while basic keys remain.
        raw["branches"]["feature/done"]["last_commit_date"] = "not-a-date"
        service.cache_file.write_text(json.dumps(raw), encoding="utf-8")

        assert "feature/done" in service.get_stale_branches(["feature/done"], "main")
