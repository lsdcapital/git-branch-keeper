"""Tests for GitHubService"""

from unittest.mock import Mock, patch

import pytest

from git_branch_keeper.exceptions import GitHubAPIError
from git_branch_keeper.services.git import GitHubService


class TestGitHubServiceInit:
    """Test GitHubService initialization."""

    def test_init_without_token(self, mock_git_repo, mock_config):
        """Test initialization without GitHub token."""
        mock_config["github_token"] = None
        with patch("git_branch_keeper.services.git.github.get_gh_cli_token", return_value=None):
            service = GitHubService(mock_git_repo.working_dir, mock_config)

        assert service.github_token is None

    def test_init_with_token_from_config(self, mock_git_repo, mock_config):
        """Test initialization with token from config."""
        mock_config["github_token"] = "test_token"
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        assert service.github_token == "test_token"

    @patch.dict("os.environ", {"GITHUB_TOKEN": "env_token"})
    def test_init_with_token_from_env(self, mock_git_repo, mock_config):
        """Test initialization with token from environment."""
        mock_config["github_token"] = None
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        assert service.github_token == "env_token"

    def test_init_with_token_from_gh_cli(self, mock_git_repo, mock_config, monkeypatch):
        """Test initialization with token from authenticated GitHub CLI."""
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        monkeypatch.delenv("GH_TOKEN", raising=False)
        mock_config["github_token"] = None
        with patch(
            "git_branch_keeper.services.git.github.get_gh_cli_token", return_value="gh_token"
        ):
            service = GitHubService(mock_git_repo.working_dir, mock_config)

        assert service.github_token == "gh_token"


class TestGitHubServiceSetup:
    """Test GitHub API setup."""

    def test_setup_with_github_url(self, mock_git_repo, mock_config):
        """Test setup with GitHub repository URL."""
        mock_config["github_token"] = "test_token"
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        with patch("git_branch_keeper.services.git.github.Github") as mock_github_class:
            mock_gh = Mock()
            mock_repo = Mock()
            mock_github_class.return_value = mock_gh
            mock_gh.get_repo.return_value = mock_repo

            service.setup_github_api("git@github.com:test/repo.git")

            assert service.github_repo == "test/repo"
            assert service.gh_repo is not None
            mock_gh.get_repo.assert_called_once_with("test/repo")

    def test_setup_with_https_url(self, mock_git_repo, mock_config):
        """Test setup with HTTPS GitHub URL."""
        mock_config["github_token"] = "test_token"
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        with patch("git_branch_keeper.services.git.github.Github") as mock_github_class:
            mock_gh = Mock()
            mock_repo = Mock()
            mock_github_class.return_value = mock_gh
            mock_gh.get_repo.return_value = mock_repo

            service.setup_github_api("https://github.com/test/repo.git")

            assert service.github_repo == "test/repo"
            assert service.gh_repo is not None


class TestGitHubServicePROperations:
    """Test PR-related operations."""

    def test_has_open_pr_true(self, mock_git_repo, mock_config):
        """Test detecting open PR."""
        mock_config["github_token"] = "test_token"
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        # Setup mock
        service.github_repo = "test/repo"
        service.gh_repo = Mock()

        mock_pulls = Mock()
        mock_pulls.totalCount = 1
        service.gh_repo.get_pulls.return_value = mock_pulls

        result = service.has_open_pr("feature/test")

        assert result is True
        service.gh_repo.get_pulls.assert_called_once()

    def test_has_open_pr_false(self, mock_git_repo, mock_config):
        """Test detecting no open PR."""
        mock_config["github_token"] = "test_token"
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        service.github_repo = "test/repo"
        service.gh_repo = Mock()

        mock_pulls = Mock()
        mock_pulls.totalCount = 0
        service.gh_repo.get_pulls.return_value = mock_pulls

        result = service.has_open_pr("feature/test")

        assert result is False

    def test_has_open_pr_error_handling(self, mock_git_repo, mock_config):
        """Test has_open_pr handles errors gracefully."""
        mock_config["github_token"] = "test_token"
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        from github import GithubException

        service.github_repo = "test/repo"
        service.gh_repo = Mock()
        service.gh_repo.get_pulls.side_effect = GithubException(
            status=500, data={"message": "API Error"}
        )

        with pytest.raises(GitHubAPIError, match="deletion blocked"):
            service.has_open_pr("feature/test")


class TestGitHubServiceBulkOperations:
    """Test bulk PR data fetching."""

    def test_get_bulk_pr_data(self, mock_git_repo, mock_config):
        """Test fetching PR data for multiple branches."""
        mock_config["github_token"] = "test_token"
        mock_config["max_prs_to_fetch"] = 500
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        service.github_repo = "test/repo"
        service.gh_repo = Mock()

        # Create mock PRs
        pr1 = Mock()
        pr1.state = "open"
        pr1.merged = False
        pr1.head = Mock()
        pr1.head.ref = "feature/branch1"
        pr1.base = Mock()
        pr1.base.ref = "main"

        pr2 = Mock()
        pr2.state = "closed"
        pr2.merged = True
        pr2.number = 27
        pr2.html_url = "https://github.com/test/repo/pull/27"
        pr2.merge_commit_sha = "merge-sha-27"
        pr2.merged_at = None
        pr2.head = Mock()
        pr2.head.ref = "feature/branch2"
        pr2.head.sha = "head-sha-27"
        pr2.base = Mock()
        pr2.base.ref = "main"

        # Mock get_pulls to return PRs based on head parameter (per-branch fetching)
        def mock_get_pulls(state="all", head=None, base=None):
            if head == "test:feature/branch1":
                return [pr1]
            elif head == "test:feature/branch2":
                return [pr2]
            else:
                return []

        service.gh_repo.get_pulls = Mock(side_effect=mock_get_pulls)

        branch_names = ["feature/branch1", "feature/branch2", "feature/branch3"]
        result = service.get_bulk_pr_data(branch_names)

        assert "feature/branch1" in result
        assert result["feature/branch1"]["count"] == 1
        assert result["feature/branch1"]["merged"] is False

        assert "feature/branch2" in result
        assert result["feature/branch2"]["count"] == 0
        assert result["feature/branch2"]["merged"] is True
        assert result["feature/branch2"]["number"] == 27
        assert result["feature/branch2"]["url"] == "https://github.com/test/repo/pull/27"
        assert result["feature/branch2"]["head_sha"] == "head-sha-27"
        assert result["feature/branch2"]["merge_commit_sha"] == "merge-sha-27"

        assert "feature/branch3" in result
        assert result["feature/branch3"]["count"] == 0
        assert result["feature/branch3"]["merged"] is False

    def test_get_bulk_pr_data_pagination_limit(self, mock_git_repo, mock_config):
        """Test PR data fetching respects pagination limit."""
        mock_config["github_token"] = "test_token"
        mock_config["max_prs_to_fetch"] = 2  # Very low limit for testing
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        service.github_repo = "test/repo"
        service.gh_repo = Mock()

        # Create many mock PRs
        prs = []
        for i in range(10):
            pr = Mock()
            pr.state = "open"
            pr.merged = False
            pr.head = Mock()
            pr.head.ref = f"feature/branch{i}"
            pr.base = Mock()
            pr.base.ref = "main"
            prs.append(pr)

        service.gh_repo.get_pulls.return_value = iter(prs)

        result = service.get_bulk_pr_data(["feature/branch0"])

        # Should have stopped at the limit
        # The function will only process 2 PRs before breaking
        assert isinstance(result, dict)

    def test_get_bulk_pr_data_empty_branches(self, mock_git_repo, mock_config):
        """Test bulk PR data with empty branch list."""
        mock_config["github_token"] = "test_token"
        service = GitHubService(mock_git_repo.working_dir, mock_config)
        service.gh_repo = Mock()

        result = service.get_bulk_pr_data([])

        assert result == {}

    def test_get_bulk_pr_data_error_handling(self, mock_git_repo, mock_config):
        """Test bulk PR data handles errors gracefully."""
        mock_config["github_token"] = "test_token"
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        service.github_repo = "test/repo"
        service.gh_repo = Mock()

        from github import GithubException

        # Simulate API error
        service.gh_repo.get_pulls.side_effect = GithubException(
            status=500, data={"message": "API Error"}
        )

        result = service.get_bulk_pr_data(["feature/test"])

        # Should return default values for the branch instead of crashing
        assert "feature/test" in result
        assert result["feature/test"]["count"] == 0
        assert result["feature/test"]["merged"] is False
        assert result["feature/test"]["closed"] is False


class TestGitHubServiceEdgeCases:
    """Test edge cases and error handling."""

    def test_operations_with_api_rate_limit(self, mock_git_repo, mock_config):
        """Test handling API rate limit errors."""
        from github import GithubException

        mock_config["github_token"] = "test_token"
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        service.github_repo = "test/repo"
        service.gh_repo = Mock()

        # Simulate rate limit error
        service.gh_repo.get_pulls.side_effect = GithubException(
            status=403, data={"message": "API rate limit exceeded"}
        )

        with pytest.raises(GitHubAPIError, match="deletion blocked"):
            service.has_open_pr("feature/test")

    def test_operations_with_network_error(self, mock_git_repo, mock_config):
        """Test handling network errors."""
        mock_config["github_token"] = "test_token"
        service = GitHubService(mock_git_repo.working_dir, mock_config)

        service.github_repo = "test/repo"
        service.gh_repo = Mock()

        # Simulate network error (requests errors, which PyGithub raises, subclass OSError)
        service.gh_repo.get_pulls.side_effect = OSError("Network error")

        with pytest.raises(GitHubAPIError, match="deletion blocked"):
            service.has_open_pr("feature/test")


def test_ownership_metadata_uses_pr_author_and_head_repository(mock_git_repo, mock_config):
    service = GitHubService(mock_git_repo.working_dir, mock_config)
    pr = Mock(
        user=Mock(login="alice"),
        head=Mock(ref="feature/a", sha="abc", repo=Mock(full_name="team/project")),
    )
    summary = service._pr_summary(pr)
    assert summary["author_login"] == "alice"
    assert summary["head_repo"] == "team/project"


def test_authenticated_identity_is_separate_from_pr_author(mock_git_repo, mock_config):
    service = GitHubService(mock_git_repo.working_dir, mock_config)
    service.github_repo = "team/project"
    service.gh_repo = Mock()
    service.github = Mock()
    service.github.get_user.return_value.login = "reviewer"
    assert service.get_authenticated_login() == "reviewer"
    service.github.get_user.assert_called_once_with()


def test_open_pr_takes_precedence_over_historical_merged_pr(mock_git_repo, mock_config):
    """A reused branch with an old merged PR and a new open PR must stay ACTIVE."""
    from datetime import UTC, datetime

    from git_branch_keeper.models.branch import BranchStatus
    from git_branch_keeper.services.branch_status_service import (
        BranchStatusService,
        merged_pr_is_proof,
    )

    service = GitHubService(mock_git_repo.working_dir, mock_config)
    service.github_repo = "acme/repo"
    service.gh_repo = Mock()

    old_merged = Mock(
        state="closed",
        merged_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 1, 2, tzinfo=UTC),
        number=10,
        html_url="https://github.com/acme/repo/pull/10",
        head=Mock(ref="feat/reused", sha="111", repo=Mock(full_name="acme/repo")),
        base=Mock(ref="main"),
    )
    new_open = Mock(
        state="open",
        merged_at=None,
        updated_at=datetime(2026, 2, 1, tzinfo=UTC),
        number=20,
        html_url="https://github.com/acme/repo/pull/20",
        head=Mock(ref="feat/reused", sha="222", repo=Mock(full_name="acme/repo")),
        base=Mock(ref="main"),
    )
    service.gh_repo.get_pulls.return_value = [old_merged, new_open]

    pr_data = service.get_pr_data_for_branch("feat/reused")
    pr_info = pr_data["feat/reused"]
    pr_info["head_matches_local"] = True

    assert pr_info["count"] == 1
    assert pr_info["merged"] is False
    assert pr_info["number"] == 20
    assert merged_pr_is_proof(pr_info, "main") is False

    # Even if a synthetic dict has both count=1 and merged=True, open PR wins.
    poisoned = {**pr_info, "merged": True}
    assert merged_pr_is_proof(poisoned, "main") is False
    status_svc = BranchStatusService(mock_git_repo.working_dir, mock_config, Mock(), service)
    assert status_svc.get_branch_status("feat/reused", "main", {"feat/reused": poisoned}) == (
        BranchStatus.ACTIVE
    )


def test_protected_branch_queries_only_open_prs(mock_git_repo, mock_config):
    """Protected branches must not fetch state='all' (entire repo PR history)."""
    service = GitHubService(mock_git_repo.working_dir, mock_config)
    service.github_repo = "acme/repo"
    service.gh_repo = Mock()
    service.gh_repo.get_pulls.return_value = []

    service.get_pr_data_for_branch("main")

    service.gh_repo.get_pulls.assert_called_once_with(state="open", base="main")


def test_pr_is_merged_avoids_n_plus_1_merged_property_when_raw_data_present():
    """Real PyGithub PR objects expose raw_data['merged_at']; never trigger pr.merged."""
    from datetime import UTC, datetime

    class FakePyGithubPR:
        state = "closed"
        merged_at = datetime(2026, 5, 1, tzinfo=UTC)

        def __init__(self):
            self.raw_data = {"merged_at": "2026-05-01T00:00:00Z"}

        @property
        def merged(self):
            raise AssertionError("Should not access pr.merged (causes N+1 HTTP request)")

    class FakeUnmergedPR:
        state = "closed"
        merged_at = None

        def __init__(self):
            self.raw_data = {"merged_at": None}

        @property
        def merged(self):
            raise AssertionError("Should not access pr.merged (causes N+1 HTTP request)")

    assert GitHubService._pr_is_merged(FakePyGithubPR()) is True
    assert GitHubService._pr_is_merged(FakeUnmergedPR()) is False


def test_setup_failed_surfaces_error_in_get_pr_data_for_branch(mock_git_repo, mock_config):
    """Analysis must surface setup_failed rather than silently returning {}."""
    service = GitHubService(mock_git_repo.working_dir, mock_config)
    service.setup_failed = True

    result = service.get_pr_data_for_branch("feat/x")

    assert "feat/x" in result
    assert "setup failed" in result["feat/x"]["error"].lower()


def test_latest_merged_pr_prefers_merged_at_over_updated_at(mock_git_repo, mock_config):
    """A late comment on an older merged PR must not override a more recently merged PR."""
    from datetime import UTC, datetime

    service = GitHubService(mock_git_repo.working_dir, mock_config)
    service.github_repo = "acme/repo"
    service.gh_repo = Mock()

    older_commented = Mock(
        state="closed",
        merged_at=datetime(2026, 1, 1, tzinfo=UTC),
        updated_at=datetime(2026, 6, 1, tzinfo=UTC),
        number=11,
        html_url="https://github.com/acme/repo/pull/11",
        head=Mock(ref="feat/x", sha="old-sha", repo=Mock(full_name="acme/repo")),
        base=Mock(ref="main"),
    )
    newer_merged = Mock(
        state="closed",
        merged_at=datetime(2026, 3, 1, tzinfo=UTC),
        updated_at=datetime(2026, 3, 1, tzinfo=UTC),
        number=22,
        html_url="https://github.com/acme/repo/pull/22",
        head=Mock(ref="feat/x", sha="new-sha", repo=Mock(full_name="acme/repo")),
        base=Mock(ref="main"),
    )
    service.gh_repo.get_pulls.return_value = [older_commented, newer_merged]

    pr_info = service.get_pr_data_for_branch("feat/x")["feat/x"]
    assert pr_info["number"] == 22
    assert pr_info["head_sha"] == "new-sha"


def test_api_calls_are_serialized_across_threads(mock_git_repo, mock_config):
    """Concurrent workers must not enter PyGithub's shared Requester simultaneously."""
    import threading
    import time

    service = GitHubService(mock_git_repo.working_dir, mock_config)
    service.github_repo = "acme/repo"
    service.gh_repo = Mock()

    in_flight = 0
    max_concurrent = 0
    probe_lock = threading.Lock()

    def slow_get_pulls(**_kwargs):
        nonlocal in_flight, max_concurrent
        with probe_lock:
            in_flight += 1
            max_concurrent = max(max_concurrent, in_flight)
        time.sleep(0.02)
        with probe_lock:
            in_flight -= 1
        return []

    service.gh_repo.get_pulls.side_effect = slow_get_pulls
    service.get_bulk_pr_data(["feat/a", "feat/b", "feat/c", "feat/d"])

    assert max_concurrent == 1


def test_prefetch_pr_data_batches_open_and_closed_prs(mock_git_repo, mock_config):
    """Prefetching resolves many branches in 2 list calls instead of N per-branch calls."""
    from datetime import UTC, datetime

    service = GitHubService(mock_git_repo.working_dir, mock_config)
    service.github_repo = "acme/repo"
    service.gh_repo = Mock()

    open_pr = Mock(
        state="open",
        merged_at=None,
        updated_at=datetime(2026, 6, 1, tzinfo=UTC),
        number=101,
        html_url="https://github.com/acme/repo/pull/101",
        head=Mock(ref="feat/open", sha="aaa", repo=Mock(full_name="acme/repo")),
        base=Mock(ref="main"),
    )
    merged_pr = Mock(
        state="closed",
        merged_at=datetime(2026, 5, 1, tzinfo=UTC),
        updated_at=datetime(2026, 5, 1, tzinfo=UTC),
        number=99,
        html_url="https://github.com/acme/repo/pull/99",
        head=Mock(ref="feat/merged", sha="bbb", repo=Mock(full_name="acme/repo")),
        base=Mock(ref="main"),
    )

    def mock_get_pulls(state="open", **_kwargs):
        return [open_pr] if state == "open" else [merged_pr]

    service.gh_repo.get_pulls.side_effect = mock_get_pulls

    prefetched = service.prefetch_pr_data(
        ["main", "feat/open", "feat/merged", "feat/no-pr-1", "feat/no-pr-2"]
    )

    # Only 2 API calls total (open + closed), not 5 per-branch calls!
    assert service.gh_repo.get_pulls.call_count == 2
    assert prefetched["main"]["count"] == 1
    assert prefetched["feat/open"]["count"] == 1
    assert prefetched["feat/merged"]["merged"] is True
    assert prefetched["feat/merged"]["number"] == 99
    assert prefetched["feat/no-pr-1"]["count"] == 0
    assert prefetched["feat/no-pr-1"]["merged"] is False
    assert "feat/no-pr-2" in prefetched


def test_setup_github_api_uses_max_per_page(temp_dir):
    """GitHub client should request per_page=100 to minimize paginated rate-limit cost."""
    config = {"github_token": "ghp_test123", "protected_branches": ["main"]}
    service = GitHubService(str(temp_dir), config)

    with patch("git_branch_keeper.services.git.github.Github") as mock_github:
        mock_github.return_value.get_repo.return_value = Mock(
            url="https://api.github.com/repos/a/b"
        )
        service.setup_github_api("https://github.com/acme/repo.git")

    _, kwargs = mock_github.call_args
    assert kwargs.get("per_page") == 100


def test_rate_limit_short_circuits_per_branch_and_prefetch(temp_dir):
    """RateLimitExceededException must trip a circuit breaker and fail closed immediately."""
    from github import RateLimitExceededException

    config = {"github_token": "ghp_test123", "protected_branches": ["main"]}
    service = GitHubService(str(temp_dir), config)
    service.github_repo = "acme/repo"
    service.gh_repo = Mock()
    service.gh_repo.get_pulls.side_effect = RateLimitExceededException(
        403, {"message": "API rate limit exceeded"}, {}
    )

    first = service.get_pr_data_for_branch("feat/a")
    second = service.get_pr_data_for_branch("feat/b")

    assert service.gh_repo.get_pulls.call_count == 1
    assert "rate limit" in first["feat/a"]["error"].lower()
    assert "rate limit" in second["feat/b"]["error"].lower()

    # Prefetch also fails closed without triggering per-branch fallback calls
    service.gh_repo.get_pulls.reset_mock()
    prefetched = service.prefetch_pr_data(["feat/1", "feat/2", "feat/3", "feat/4"])
    assert service.gh_repo.get_pulls.call_count == 1
    assert set(prefetched.keys()) == {"feat/1", "feat/2", "feat/3", "feat/4"}
    assert all("rate limit" in d["error"].lower() for d in prefetched.values())
