"""Service for determining branch status and related operations"""

from __future__ import annotations

from fnmatch import fnmatchcase
from typing import TYPE_CHECKING

from rich.console import Console

from git_branch_keeper.models.branch import BranchStatus
from git_branch_keeper.utils.logging import get_logger
from git_branch_keeper.utils.patterns import is_protected_name

if TYPE_CHECKING:
    from git_branch_keeper.config import Config

console = Console()
logger = get_logger(__name__)


def merged_pr_is_proof(pr_info: dict, main_branch: str) -> bool:
    """Whether a merged PR proves the branch's current work is in main.

    All conditions must hold:
    - No open PRs on the branch (`count == 0`) and no PR verification error.
    - `merged` is True.
    - `head_matches_local` is True (`None` means unverified, not proof).
    - `base_ref` equals `main_branch`: a stacked PR merged into `feat-a` says
      nothing about main if `feat-a` never lands.
    """
    return (
        pr_info.get("count", 0) == 0
        and not pr_info.get("error")
        and pr_info.get("merged") is True
        and pr_info.get("head_matches_local") is True
        and pr_info.get("base_ref") == main_branch
    )


class BranchStatusService:
    """Service for determining branch status."""

    def __init__(
        self,
        repo_path: str,
        config: Config | dict,
        git_service,
        github_service,
        verbose: bool = False,
    ):
        """Initialize the service."""
        self.repo_path = repo_path
        self.config = config
        self.git_service = git_service
        self.github_service = github_service
        self.verbose = verbose
        self.debug_mode = config.get("debug", False)
        self.protected_branches = config.get("protected_branches", ["main", "master"])
        self.ignore_patterns = config.get("ignore_patterns", [])
        self.min_stale_days = config.get("stale_days", 30)
        self.status_filter = config.get("status_filter", "all")
        self.main_branch = config.get("main_branch", "main")

    def get_branch_status(
        self, branch_name: str, main_branch: str, pr_data: dict | None = None
    ) -> BranchStatus:
        """Get the status of a branch."""
        logger.debug(f"Checking status for branch: {branch_name}")

        # Main branch is always active (cannot be merged into itself)
        if branch_name == main_branch:
            logger.debug(f"Branch {branch_name} is the main branch, marking as active")
            return BranchStatus.ACTIVE

        # Skip protected branches
        if is_protected_name(branch_name, self.protected_branches):
            logger.debug(f"Branch {branch_name} is protected, marking as active")
            return BranchStatus.ACTIVE

        # Check PR data if available. BranchKeeper fetches this as part of each
        # branch processing work item when GitHub integration is enabled.
        if pr_data and branch_name in pr_data:
            pr_info = pr_data[branch_name]
            if pr_info.get("error"):
                return BranchStatus.ACTIVE
            if pr_info.get("count", 0) > 0:
                logger.debug(f"Branch {branch_name} marked as active (has open PRs)")
                return BranchStatus.ACTIVE
            # Anything short of proof falls through to the git-native checks below
            # rather than being trusted - if the branch really is merged, those will
            # say so anyway.
            if merged_pr_is_proof(pr_info, main_branch):
                logger.debug(f"Branch {branch_name} is merged (PR was merged)")
                return BranchStatus.MERGED
            if pr_info.get("closed", False):
                logger.debug(
                    f"Branch {branch_name} had PR closed without merging; "
                    "falling through to local Git status"
                )

        # A branch created from main that never moved was never merged - there was
        # nothing to merge. Checked before the git-native detection below because
        # reachability would otherwise call it MERGED (its tip is already in main, so
        # it is trivially an ancestor) and make a freshly-cut branch a cleanup
        # candidate. Also short-circuits the staleness check: age is meaningless here,
        # since the branch inherits main's commit date rather than having one of its own.
        if self.git_service.is_unstarted_branch(branch_name, main_branch):
            logger.debug(f"Branch {branch_name} was never committed to, marking as unstarted")
            return BranchStatus.UNSTARTED

        # Then try to detect merge using Git methods (faster)
        logger.debug(f"Checking if {branch_name} is merged into {main_branch}...")
        if self.git_service.is_branch_merged(branch_name, main_branch):
            logger.debug(f"Branch {branch_name} is merged into {main_branch} (Git)")
            return BranchStatus.MERGED

        # Check branch age last (simplest check)
        age_days = self.git_service.get_branch_age(branch_name)
        logger.debug(f"Branch age: {age_days} days")

        if age_days >= self.config.get("stale_days", 30):
            logger.debug(f"Branch {branch_name} marked as stale (age: {age_days} days)")
            return BranchStatus.STALE

        logger.debug(f"Branch {branch_name} marked as active (default)")
        return BranchStatus.ACTIVE

    def is_protected_branch(self, branch_name: str) -> bool:
        """Check if a branch is protected."""
        return is_protected_name(branch_name, self.protected_branches)

    def should_ignore_branch(self, branch_name: str) -> bool:
        """Check if a branch should be ignored based on ignore patterns."""
        return any(fnmatchcase(branch_name, pattern) for pattern in self.ignore_patterns)
