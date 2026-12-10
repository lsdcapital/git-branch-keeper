"""GitHub API integration service"""

from __future__ import annotations

import os
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from functools import lru_cache
from threading import Event, Lock
from typing import TYPE_CHECKING

from github import Auth, Github, GithubException, RateLimitExceededException
from rich.console import Console

from git_branch_keeper.exceptions import GITHUB_ERRORS, GitHubAPIError
from git_branch_keeper.utils.logging import get_logger
from git_branch_keeper.utils.patterns import is_protected_name
from git_branch_keeper.utils.remotes import parse_github_repo

if TYPE_CHECKING:
    from github.Repository import Repository

    from git_branch_keeper.config import Config

console = Console()
logger = get_logger(__name__)


@lru_cache(maxsize=1)
def get_gh_cli_token() -> str | None:
    """Return a token from the GitHub CLI if it is installed and authenticated.

    This is intentionally non-interactive: prompts are disabled so GBK never hangs
    waiting for `gh auth login`. If `gh` is unavailable or unauthenticated, return
    None and let the app continue in local-only mode.
    """
    if os.environ.get("GBK_DISABLE_GH_AUTH_FALLBACK"):
        return None

    gh_path = shutil.which("gh")
    if not gh_path:
        return None

    try:
        env = {**os.environ, "GH_PROMPT_DISABLED": "1"}
        result = subprocess.run(
            [gh_path, "auth", "token", "--hostname", "github.com"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
    except (OSError, subprocess.SubprocessError) as e:
        logger.debug(f"[GitHub] Could not read token from gh CLI: {e}")
        return None

    if result.returncode != 0:
        logger.debug(f"[GitHub] gh auth token unavailable: {result.stderr.strip()}")
        return None

    token = result.stdout.strip()
    if token:
        logger.debug("[GitHub] Using token from gh CLI authentication")
        return token
    return None


def resolve_github_token(config: Config | dict) -> str | None:
    """Resolve a GitHub token from environment, config, or gh CLI auth."""
    return (
        os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
        or config.get("github_token")
        or get_gh_cli_token()
    )


class GitHubService:
    def __init__(self, repo_path: str, config: Config | dict):
        """Initialize the service.

        Note: GitHub integration is optional. Call setup_github_api() to enable.
        """
        self.repo_path = repo_path
        self.config = config
        self.verbose = config.get("verbose", False)
        self.debug_mode = config.get("debug", False)
        self.github_token = resolve_github_token(config)
        self.github_repo: str | None = None
        self.github: Github | None = None
        self.gh_repo: Repository | None = None
        self.setup_failed = False
        self._rate_limited = False
        # PyGithub's persistent Requester connection mutates unlocked instance state
        # between request() and getresponse(); serialize API calls across threads.
        self._api_lock = Lock()

    @staticmethod
    def _is_rate_limit_error(exc: Exception) -> bool:
        """Return True when GitHub rejected a request due to primary or secondary rate limits."""
        if isinstance(exc, RateLimitExceededException):
            return True
        if isinstance(exc, GithubException):
            if exc.status == 429:
                return True
            if exc.status == 403 and "rate limit" in str(exc).lower():
                return True
        return False

    def is_enabled(self) -> bool:
        """Check if GitHub integration is enabled and configured."""
        return self.gh_repo is not None

    def setup_github_api(self, remote_url: str) -> None:
        """Setup GitHub API access.

        Note: This assumes remote is a GitHub URL and token exists (validated in core.py).
        """
        try:
            # Parse GitHub repository from remote URL (validates host/scheme, strips credentials)
            path = parse_github_repo(remote_url)
            if not path:
                raise ValueError(f"Unsupported GitHub remote URL: {remote_url}")

            self.github_repo = path

            # Initialize GitHub API (token is guaranteed to exist).
            # per_page=100 minimizes paginated list requests (vs PyGithub's default 30).
            assert self.github_token is not None, "GitHub token must be set"
            self.github = Github(auth=Auth.Token(self.github_token), per_page=100)
            self.gh_repo = self.github.get_repo(self.github_repo)
            self.setup_failed = False
            self._rate_limited = False

            logger.debug(f"[GitHub] GitHub API URL: {self.gh_repo.url}")
            logger.debug(f"[GitHub] GitHub integration enabled for: {path}")

        except Exception as e:
            self.setup_failed = True
            logger.error(f"[GitHub] Failed to setup GitHub API: {e}")
            raise  # Re-raise since this is now a critical error

    def has_open_pr(self, branch_name: str) -> bool:
        """Check if a branch has any open PRs.

        Returns False if GitHub integration is not enabled.
        Raises GitHubAPIError when configured protection cannot be verified.
        """
        if self.setup_failed:
            raise GitHubAPIError(
                "verify open pull requests", "GitHub setup failed; deletion blocked"
            )
        if not self.is_enabled():
            logger.debug(f"[GitHub] Skipping PR check for {branch_name} - integration disabled")
            return False

        if self.gh_repo is None or self.github_repo is None:
            logger.debug(f"[GitHub] Skipping PR check for {branch_name} - repo not resolved")
            return False

        try:
            with self._api_lock:
                pulls = self.gh_repo.get_pulls(
                    state="open", head=f"{self.github_repo.split('/')[0]}:{branch_name}"
                )
                return pulls.totalCount > 0
        except GITHUB_ERRORS as e:
            raise GitHubAPIError(
                "verify open pull requests",
                f"Could not verify PR protection for {branch_name}; deletion blocked",
            ) from e

    def get_open_pr_branches(self) -> set[str]:
        """Return all same-org branch names that currently have an open PR in one call.

        Raises GitHubAPIError when configured protection cannot be verified so
        batch deletion fails closed instead of making N per-branch REST calls.
        """
        if self.setup_failed:
            raise GitHubAPIError(
                "verify open pull requests", "GitHub setup failed; deletion blocked"
            )
        if not self.is_enabled() or self.gh_repo is None or self.github_repo is None:
            return set()

        org_name = self.github_repo.split("/")[0].casefold()
        try:
            with self._api_lock:
                open_branches: set[str] = set()
                for pr in self.gh_repo.get_pulls(state="open"):
                    head = getattr(pr, "head", None)
                    head_ref = self._safe_str(getattr(head, "ref", None))
                    if not head_ref:
                        continue
                    head_repo = self._safe_str(
                        getattr(getattr(head, "repo", None), "full_name", None)
                    )
                    if head_repo and org_name and head_repo.split("/")[0].casefold() != org_name:
                        continue
                    open_branches.add(head_ref)
                return open_branches
        except GITHUB_ERRORS as e:
            if self._is_rate_limit_error(e):
                self._rate_limited = True
            raise GitHubAPIError(
                "verify open pull requests",
                "Could not verify PR protection; deletion blocked",
            ) from e

    def _empty_pr_data(self) -> dict:
        """Return the default PR data shape used throughout the app."""
        return {
            "count": 0,
            "merged": False,
            "closed": False,
            "number": None,
            "url": None,
            "head_ref": None,
            "head_sha": None,
            "base_ref": None,
            "merge_commit_sha": None,
            "merged_at": None,
            "head_matches_local": None,
            "local_head_sha": None,
        }

    def _safe_str(self, value) -> str | None:
        """Return a string only for real scalar values; ignore MagicMock placeholders."""
        if value is None:
            return None
        if isinstance(value, str):
            return value
        return None

    def _safe_int(self, value) -> int | None:
        """Return an int only for real integer values; ignore MagicMock placeholders."""
        if isinstance(value, int) and not isinstance(value, bool):
            return value
        return None

    def _safe_isoformat(self, value) -> str | None:
        """Return an ISO timestamp string for datetime-like values."""
        if not isinstance(value, datetime):
            return None
        try:
            return value.isoformat()
        except (AttributeError, ValueError):
            return None

    def _pr_summary(self, pr) -> dict:
        """Extract stable scalar metadata from a PyGithub PR object."""
        head = getattr(pr, "head", None)
        base = getattr(pr, "base", None)
        return {
            "author_login": self._safe_str(getattr(getattr(pr, "user", None), "login", None)),
            "head_repo": self._safe_str(getattr(getattr(head, "repo", None), "full_name", None)),
            "number": self._safe_int(getattr(pr, "number", None)),
            "url": self._safe_str(getattr(pr, "html_url", None)),
            "head_ref": self._safe_str(getattr(head, "ref", None)),
            "head_sha": self._safe_str(getattr(head, "sha", None)),
            "base_ref": self._safe_str(getattr(base, "ref", None)),
            "merge_commit_sha": self._safe_str(getattr(pr, "merge_commit_sha", None)),
            "merged_at": self._safe_isoformat(getattr(pr, "merged_at", None)),
        }

    def get_authenticated_login(self) -> str | None:
        """Resolve ownership from the authenticated account, never commit authorship."""
        if not self.is_enabled() or self.github is None:
            return None
        try:
            with self._api_lock:
                return self._safe_str(self.github.get_user().login)
        except GITHUB_ERRORS as error:
            logger.warning(f"Could not verify authenticated GitHub account: {error}")
            return None

    @staticmethod
    def _pr_is_merged(pr) -> bool:
        """Detect whether a PR was merged without triggering PyGithub's N+1 GET /pulls/{n}.

        GitHub's list-pulls endpoint includes ``merged_at`` but omits ``merged``, so
        accessing ``pr.merged`` on a real PyGithub PullRequest fetches the full PR one
        by one. Checking ``merged_at`` / ``raw_data`` avoids those extra HTTP requests
        while still supporting unit-test mocks that set ``merged=True`` directly.
        """
        if getattr(pr, "state", None) == "open":
            return False
        merged_at = getattr(pr, "merged_at", None)
        if isinstance(merged_at, datetime):
            return True
        raw_data = getattr(pr, "raw_data", None)
        if isinstance(raw_data, dict):
            return bool(raw_data.get("merged_at"))
        return bool(getattr(pr, "merged", False))

    def _latest_pr(self, prs: list, *, by_merged_at: bool = False) -> object | None:
        """Return the latest PR by merged_at (optional) or updated_at, else first PR."""
        if not prs:
            return None

        def timestamp(pr):
            if by_merged_at:
                value = (
                    getattr(pr, "merged_at", None)
                    or getattr(pr, "updated_at", None)
                    or getattr(pr, "created_at", None)
                )
            else:
                value = getattr(pr, "updated_at", None) or getattr(pr, "created_at", None)
            if not isinstance(value, datetime):
                return 0
            try:
                return value.timestamp()
            except (OSError, OverflowError, ValueError):
                return 0

        return max(prs, key=timestamp)

    def _fetch_single_branch_pr_data(self, branch_name: str) -> tuple[str, dict]:
        """Fetch PR data for a single branch. Returns (branch_name, pr_data_dict)."""
        if self._rate_limited:
            data = self._empty_pr_data()
            data["error"] = "GitHub API rate limit exceeded; deletion blocked"
            return (branch_name, data)

        try:
            # These should never be None when this method is called (guarded by public fetch methods)
            assert self.github_repo is not None
            assert self.gh_repo is not None

            org_name = self.github_repo.split("/")[0]

            with self._api_lock:
                if self._rate_limited:
                    data = self._empty_pr_data()
                    data["error"] = "GitHub API rate limit exceeded; deletion blocked"
                    return (branch_name, data)
                if is_protected_name(
                    branch_name, self.config.get("protected_branches", ["main", "master"])
                ):
                    # For protected branches, fetch only OPEN PRs targeting this branch.
                    # Fetching state="all" would paginate the repo's entire PR history
                    # only to discard closed/merged PRs.
                    open_pr_list = list(self.gh_repo.get_pulls(state="open", base=branch_name))
                    merged_pr_list = []
                    closed_pr_list = []
                else:
                    # For other branches, fetch PRs from this branch
                    branch_prs = list(
                        self.gh_repo.get_pulls(state="all", head=f"{org_name}:{branch_name}")
                    )
                    open_pr_list = [pr for pr in branch_prs if pr.state == "open"]
                    merged_pr_list = [pr for pr in branch_prs if self._pr_is_merged(pr)]
                    closed_pr_list = [
                        pr
                        for pr in branch_prs
                        if pr.state == "closed" and not self._pr_is_merged(pr)
                    ]

                open_prs = len(open_pr_list)
                # Never mix open-PR metadata with `merged=True` from an older PR on a
                # reused branch name: an open PR takes precedence over historical merges.
                merged_prs = bool(merged_pr_list) and open_prs == 0
                closed_prs = bool(closed_pr_list)

                selected_pr = (
                    self._latest_pr(open_pr_list)
                    or self._latest_pr(merged_pr_list, by_merged_at=True)
                    or self._latest_pr(closed_pr_list)
                )
                pr_data = self._empty_pr_data()
                pr_data.update(
                    {
                        "count": open_prs,
                        "merged": merged_prs,
                        "closed": closed_prs,
                    }
                )
                if selected_pr is not None:
                    pr_data.update(self._pr_summary(selected_pr))

            if self.debug_mode:
                if merged_prs:
                    logger.debug(f"[GitHub] Branch {branch_name} has merged PR")
                elif closed_prs:
                    logger.debug(f"[GitHub] Branch {branch_name} has closed (unmerged) PR")
                elif open_prs:
                    logger.debug(f"[GitHub] Branch {branch_name} has {open_prs} open PR(s)")

            return (branch_name, pr_data)

        except GITHUB_ERRORS as e:
            if self._is_rate_limit_error(e):
                if not self._rate_limited:
                    logger.warning(
                        f"[GitHub] Rate limit exceeded while fetching PRs; "
                        f"skipping remaining GitHub lookups: {e}"
                    )
                self._rate_limited = True
                data = self._empty_pr_data()
                data["error"] = "GitHub API rate limit exceeded; deletion blocked"
                return (branch_name, data)
            logger.debug(f"[GitHub] Error fetching PRs for branch {branch_name}: {e}")
            # Return default values if branch PR fetch fails
            data = self._empty_pr_data()
            data["error"] = "Could not verify PR protection"
            return (branch_name, data)

    def get_pr_data_for_branch(self, branch_name: str) -> dict[str, dict]:
        """Get PR data for one branch.

        Returns an empty dict if GitHub integration is not enabled. This is used
        inside the per-branch processing loop so the progress bar covers both PR
        lookup and local Git analysis for each branch.
        """
        if self.setup_failed:
            data = self._empty_pr_data()
            data["error"] = "GitHub setup failed; deletion blocked"
            return {branch_name: data}

        if not self.is_enabled():
            logger.debug(f"[GitHub] Skipping PR fetch for {branch_name} - integration disabled")
            return {}

        fetched_branch, pr_data = self._fetch_single_branch_pr_data(branch_name)
        return {fetched_branch: pr_data}

    def prefetch_pr_data(
        self, branch_names: list[str], *, cancel_event: Event | None = None
    ) -> dict[str, dict]:
        """Batch-fetch PR metadata for many branches to avoid N+1 REST calls.

        1. Fetches all open PRs in one paginated query (`state="open"`), resolving
           all protected branches (as targets) and all branches with open PRs.
        2. Fetches recent closed PRs (`state="closed", sort="updated", direction="desc"`)
           up to `max_prs_to_fetch`. Any branch matched in open or closed PRs — or any
           branch when the closed list was not truncated — needs zero per-branch calls.
        3. Returns a dict containing only branches whose PR data is definitively known;
           any remaining branch falls back to `get_pr_data_for_branch()` inside the
           worker loop.
        """
        if self.setup_failed:
            return {
                branch: {**self._empty_pr_data(), "error": "GitHub setup failed; deletion blocked"}
                for branch in branch_names
            }
        if not self.is_enabled() or not branch_names or self.gh_repo is None:
            return {}
        if len(branch_names) < 4:
            return {}

        protected_patterns = self.config.get("protected_branches", ["main", "master"])
        max_closed = max(1, int(self.config.get("max_prs_to_fetch", 500)))
        org_name = (self.github_repo or "").split("/")[0].casefold()

        def _is_same_org(pr) -> bool:
            head_repo = self._safe_str(
                getattr(getattr(getattr(pr, "head", None), "repo", None), "full_name", None)
            )
            if not head_repo or not org_name:
                return True
            return head_repo.split("/")[0].casefold() == org_name

        self._rate_limited = False
        result: dict[str, dict] = {}
        try:
            with self._api_lock:
                open_prs = []
                for pr in self.gh_repo.get_pulls(state="open"):
                    if cancel_event is not None and cancel_event.is_set():
                        return result
                    open_prs.append(pr)

                open_by_base: dict[str, list] = {}
                open_by_head: dict[str, list] = {}
                for pr in open_prs:
                    base_ref = self._safe_str(getattr(getattr(pr, "base", None), "ref", None))
                    if base_ref:
                        open_by_base.setdefault(base_ref, []).append(pr)
                    if _is_same_org(pr):
                        head_ref = self._safe_str(getattr(getattr(pr, "head", None), "ref", None))
                        if head_ref:
                            open_by_head.setdefault(head_ref, []).append(pr)

                remaining_for_closed: list[str] = []
                for name in branch_names:
                    if is_protected_name(name, protected_patterns):
                        target_open = open_by_base.get(name, [])
                        data = self._empty_pr_data()
                        data["count"] = len(target_open)
                        selected = self._latest_pr(target_open)
                        if selected is not None:
                            data.update(self._pr_summary(selected))
                        result[name] = data
                    elif name in open_by_head:
                        branch_open = open_by_head[name]
                        data = self._empty_pr_data()
                        data["count"] = len(branch_open)
                        selected = self._latest_pr(branch_open)
                        if selected is not None:
                            data.update(self._pr_summary(selected))
                        result[name] = data
                    else:
                        remaining_for_closed.append(name)

                if not remaining_for_closed:
                    return result

                # Batch-fetch closed PRs up to max_prs_to_fetch
                closed_prs = []
                closed_iter = self.gh_repo.get_pulls(
                    state="closed", sort="updated", direction="desc"
                )
                truncated = False
                for idx, pr in enumerate(closed_iter):
                    if cancel_event is not None and cancel_event.is_set():
                        return result
                    if idx >= max_closed:
                        truncated = True
                        break
                    closed_prs.append(pr)

                merged_by_head: dict[str, list] = {}
                closed_only_by_head: dict[str, list] = {}
                for pr in closed_prs:
                    if not _is_same_org(pr):
                        continue
                    head_ref = self._safe_str(getattr(getattr(pr, "head", None), "ref", None))
                    if not head_ref:
                        continue
                    if self._pr_is_merged(pr):
                        merged_by_head.setdefault(head_ref, []).append(pr)
                    else:
                        closed_only_by_head.setdefault(head_ref, []).append(pr)

                for name in remaining_for_closed:
                    merged_list = merged_by_head.get(name, [])
                    closed_list = closed_only_by_head.get(name, [])
                    if merged_list or closed_list or not truncated:
                        data = self._empty_pr_data()
                        data["merged"] = bool(merged_list)
                        data["closed"] = bool(closed_list)
                        selected = self._latest_pr(
                            merged_list, by_merged_at=True
                        ) or self._latest_pr(closed_list)
                        if selected is not None:
                            data.update(self._pr_summary(selected))
                        result[name] = data

                logger.debug(
                    f"[GitHub] Prefetched PR data for {len(result)}/{len(branch_names)} branches "
                    f"(open={len(open_prs)}, closed={len(closed_prs)}, truncated={truncated})"
                )
                return result
        except GITHUB_ERRORS as e:
            if self._is_rate_limit_error(e):
                self._rate_limited = True
                logger.warning(
                    f"[GitHub] Rate limit exceeded during PR prefetch; "
                    f"failing closed for remaining branches: {e}"
                )
                for name in branch_names:
                    if name not in result:
                        data = self._empty_pr_data()
                        data["error"] = "GitHub API rate limit exceeded; deletion blocked"
                        result[name] = data
                return result
            logger.debug(f"[GitHub] Batch PR prefetch failed, falling back per-branch: {e}")
            return {}

    def get_bulk_pr_data(self, branch_names: list[str]) -> dict[str, dict]:
        """Get PR data for multiple branches by fetching PRs in parallel.

        Returns empty dict if GitHub integration is not enabled.
        Kept for direct callers/tests; normal branch analysis fetches PR data per
        branch inside the main processing loop.
        """
        if not self.is_enabled():
            logger.debug("[GitHub] Skipping bulk PR fetch - integration disabled")
            return {}

        if not branch_names:
            return {}

        try:
            assert self.gh_repo is not None
            result = {}

            # Use parallel fetching with ThreadPoolExecutor
            # Benefits from Python 3.14 free-threading when available
            from git_branch_keeper.utils.threading import get_optimal_worker_count

            max_workers = min(10, get_optimal_worker_count())  # Cap at 10 for API rate limiting

            logger.debug(
                f"[GitHub] Fetching PR data for {len(branch_names)} branches using {max_workers} workers"
            )

            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                future_to_branch = {
                    executor.submit(self._fetch_single_branch_pr_data, branch): branch
                    for branch in branch_names
                }

                for future in as_completed(future_to_branch):
                    branch_name, pr_data = future.result()
                    result[branch_name] = pr_data

            logger.debug(f"[GitHub] Fetched PR data for {len(result)} branches")

            return result

        except GITHUB_ERRORS as e:
            logger.debug(f"[GitHub] Error getting bulk PR data: {e}")
            return {}

    def close(self) -> None:
        """Close the GitHub API connection to clean up resources."""
        if self.github:
            try:
                self.github.close()
                logger.debug("[GitHub] Closed GitHub API connection")
            except GITHUB_ERRORS as e:
                logger.debug(f"[GitHub] Error closing GitHub API connection: {e}")
