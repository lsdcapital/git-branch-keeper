"""Core functionality for git-branch-keeper"""

from __future__ import annotations

import os
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import nullcontext
from threading import Event
from time import perf_counter

import git
from rich.console import Console
from rich.markup import escape
from rich.progress import Progress

from git_branch_keeper.config import Config
from git_branch_keeper.exceptions import (
    GIT_ERRORS,
    GITHUB_ERRORS,
    GitBranchKeeperError,
    GitHubAPIError,
)
from git_branch_keeper.formatters import format_deletion_confirmation_items, format_deletion_reason
from git_branch_keeper.models.branch import (
    BranchAnalysisProgress,
    BranchAnalysisProgressCallback,
    BranchAnalysisResult,
    BranchDetails,
    BranchStatus,
    OperationProgressCallback,
    SyncStatus,
)
from git_branch_keeper.services.branch_status_service import (
    BranchStatusService,
    merged_pr_is_proof,
)
from git_branch_keeper.services.branch_validation_service import BranchValidationService
from git_branch_keeper.services.cache_service import CacheService
from git_branch_keeper.services.display_service import DisplayService
from git_branch_keeper.services.git import GitHubService, GitOperations
from git_branch_keeper.services.git.github import resolve_github_token
from git_branch_keeper.utils.logging import get_logger
from git_branch_keeper.utils.patterns import is_protected_name
from git_branch_keeper.utils.remotes import (
    detect_remote_name,
    get_remote_url,
    github_base_url_from_remote,
    parse_github_repo,
)
from git_branch_keeper.utils.repo_format import ensure_supported_object_format
from git_branch_keeper.utils.threading import get_optimal_worker_count

console = Console()
logger = get_logger(__name__)

# PyGithub/urllib3 defaults to a 10-connection pool for api.github.com. Keep
# GitHub-enabled branch processing under that so the unified progress loop does
# not flood the pool with concurrent PR lookups.
GITHUB_ENABLED_WORKER_CAP = 8


class BranchKeeper:
    """Main class for managing Git branches."""

    def __init__(self, repo_path: str, config: Config | dict, tui_mode: bool = False):
        """Initialize BranchKeeper.

        Args:
            repo_path: Path to git repository
            config: Configuration dict or Config object
            tui_mode: If True, suppresses Rich console output (for TUI mode)
        """
        self.repo_path = repo_path
        self.tui_mode = tui_mode
        # Convert dict to Config if needed (backward compatibility)
        if isinstance(config, dict):
            self.config = Config.from_dict(config)
        else:
            self.config = config
        self.verbose = self.config.verbose
        self.debug_mode = self.config.debug

        # Initialize repo first
        try:
            self.repo = git.Repo(self.repo_path)
        except GIT_ERRORS as e:
            raise GitBranchKeeperError(f"Error initializing repository: {e}") from e
        ensure_supported_object_format(self.repo)

        # Detect which remote to use (prefers "origin"; adapts to a single non-origin remote)
        self.remote_name = detect_remote_name(self.repo)

        # Get validated configuration values from self.config
        self.min_stale_days = self.config.stale_days
        self.protected_branches = self.config.protected_branches
        self.ignore_patterns = self.config.ignore_patterns
        self.status_filter = self.config.status_filter
        self.interactive = self.config.interactive
        self.dry_run = self.config.dry_run
        # CLI --force means "don't prompt", never "discard uncommitted work": it runs
        # unattended over every candidate, and `undo` restores branches, not working
        # files. Only an explicit per-row TUI force-mark passes force_mode=True to
        # perform_deletion()/delete_branch().
        self.force_mode = self.config.force
        self.delete_remote = self.config.delete_remote
        self.owned_remote_only = False
        self.owned_remote_tips: dict[str, str] = {}
        self.main_branch = self.config.main_branch
        self._cancel_event = Event()

        # Resolve optional GitHub auth before initializing services.
        # Check for GitHub integration (optional)
        remote_url = None
        is_github_repo = False
        has_github_token = False

        remote_url = get_remote_url(self.repo, self.remote_name)
        if remote_url:
            is_github_repo = parse_github_repo(remote_url) is not None

            if is_github_repo:
                # Check if token exists in config/env or via authenticated gh CLI.
                github_token = resolve_github_token(self.config)
                if github_token and not self.config.get("github_token"):
                    self.config.github_token = github_token
                has_github_token = bool(github_token)

                if not has_github_token:
                    # GitHub repo without token - inform user about limited functionality
                    logger.info(
                        "GitHub auth not found. Running in local-only mode.\n"
                        "  • Branch analysis will work normally\n"
                        "  • PR detection and protection: DISABLED\n"
                        "  • To enable: Set GITHUB_TOKEN/GH_TOKEN, add github_token to config, "
                        "or run `gh auth login`\n"
                        "  • Get token at: https://github.com/settings/tokens"
                    )
                    if not self.tui_mode:
                        self._console_print(
                            "[yellow]ℹ GitHub auth not found - PR detection disabled[/yellow]"
                        )
            else:
                # Non-GitHub repo (GitLab, Bitbucket, local, etc.)
                logger.info(
                    f"Non-GitHub repository detected ({remote_url}). PR detection disabled."
                )
                if not self.tui_mode:
                    self._console_print(
                        "[blue]ℹ Non-GitHub repository - PR detection disabled[/blue]"
                    )
        else:
            # No usable remote - local-only repo
            logger.info(f"No '{self.remote_name}' remote found. Running in local-only mode.")
            if not self.tui_mode:
                self._console_print("[blue]ℹ Local repository - no remote tracking[/blue]")

        # Initialize services
        self.github_service = GitHubService(self.repo_path, self.config)
        self.git_service = GitOperations(self.repo_path, self.config, tui_mode=self.tui_mode)

        # Setup GitHub integration (only if available)
        if is_github_repo and has_github_token and remote_url:
            try:
                logger.debug(f"Setting up GitHub API with remote: {remote_url}")
                self.github_service.setup_github_api(remote_url)
                logger.info("[GitHub] Integration enabled - PR detection active")
            except (*GITHUB_ERRORS, IndexError, ValueError) as e:
                # IndexError: malformed remote_url doesn't match the expected
                # git@github.com:org/repo or https://github.com/org/repo shape.
                logger.debug(f"Failed to setup GitHub API: {e}")
                logger.warning(
                    "[GitHub] Setup failed - deletion blocked until PR protection can be verified"
                )
        else:
            logger.debug("[GitHub] Integration disabled (no token or non-GitHub repo)")

        self.branch_status_service = BranchStatusService(
            self.repo_path, self.config, self.git_service, self.github_service, self.verbose
        )
        self.display_service = DisplayService(verbose=self.verbose, debug=self.debug_mode)
        # include_remote must match _get_filtered_branches(), or cache pruning and
        # branch discovery disagree about which names are legitimate.
        self.cache_service = CacheService(
            self.repo_path,
            remote_name=self.remote_name,
            include_remote=self.config.get("include_remote_branches", True),
            ref_resolver=self.git_service.ref_resolver,
        )

        # Initialize statistics
        self.stats = {"deleted": 0, "skipped_pr": 0, "skipped_protected": 0, "skipped_pattern": 0}

    def _console_print(self, *args, **kwargs):
        """Print to console only when not in TUI mode.

        Args:
            *args: Arguments to pass to console.print()
            **kwargs: Keyword arguments to pass to console.print()
        """
        if not self.tui_mode:
            console.print(*args, **kwargs)

    def sync_remote_refs(self) -> tuple[bool, str | None]:
        """Synchronize and prune the selected remote for an explicit refresh."""
        return self.git_service.sync_remote_refs()

    def _cached_deletion_evidence(self, branch_name: str) -> tuple[str | None, dict | None]:
        """Return the analysis tip and exact merge evidence retained on disk."""
        cached = self.cache_service.load_cache(self.main_branch).get(branch_name, {})
        tip_sha = cached.get("tip_sha")
        merge_detection = cached.get("merge_detection")
        return (
            tip_sha if isinstance(tip_sha, str) else None,
            merge_detection if isinstance(merge_detection, dict) else None,
        )

    def remote_deletion_allowed(self, branch: BranchDetails) -> bool:
        """Return the remote scope selected for this specific row."""
        return self.delete_remote and (
            not self.owned_remote_only
            or self.owned_remote_tips.get(branch.name) == branch.tip_sha
            and branch.tip_sha is not None
            and branch.status == BranchStatus.MERGED
        )

    def _owned_merged_pr(self, name: str, sha: str, login: str | None, info: dict) -> bool:
        """Require same-repository PR ownership and an unchanged merged head."""
        author = info.get("author_login")
        head_repo = info.get("head_repo")
        expected_repo = self.github_service.github_repo
        return bool(
            login
            and isinstance(author, str)
            and author.casefold() == login.casefold()
            and info.get("merged") is True
            and info.get("count") == 0
            and not info.get("error")
            and info.get("head_sha") == sha
            and info.get("head_ref") == name
            and info.get("base_ref") == self.main_branch
            and isinstance(head_repo, str)
            and isinstance(expected_repo, str)
            and head_repo.casefold() == expected_repo.casefold()
            and not is_protected_name(name, self.protected_branches)
            and name != self.main_branch
        )

    def prepare_owned_remote_cleanup(
        self,
        branches: list[BranchDetails],
        progress_callback: BranchAnalysisProgressCallback | None = None,
    ) -> dict[str, str]:
        """Build a reviewable remote selection without changing the active scope."""
        login = self.github_service.get_authenticated_login()
        if not login:
            raise RuntimeError("Cannot verify your GitHub account; keeping remote branches")
        candidates = [
            b
            for b in branches
            if not b.is_worktree
            and b.has_remote
            and b.status == BranchStatus.MERGED
            and not is_protected_name(b.name, self.protected_branches)
            and b.tip_sha
        ]

        def check(branch):
            info = self.github_service.get_pr_data_for_branch(branch.name).get(branch.name, {})
            if not self._owned_merged_pr(branch.name, branch.tip_sha, login, info):
                return None
            try:
                with git.Repo(self.repo_path) as repo:
                    remote_sha = repo.commit(
                        f"refs/remotes/{self.remote_name}/{branch.name}"
                    ).hexsha
                if remote_sha == branch.tip_sha:
                    return branch.name, remote_sha
            except GIT_ERRORS:
                pass
            return None

        if not candidates:
            return {}
        with ThreadPoolExecutor(
            max_workers=self._get_worker_count_for_branches(len(candidates))
        ) as pool:
            pending = {pool.submit(check, branch) for branch in candidates}
            selected = {}
            started = perf_counter()
            completed = 0
            while pending:
                done, pending = wait(pending, timeout=1.0, return_when=FIRST_COMPLETED)
                for future in done:
                    result = future.result()
                    if result is not None:
                        selected[result[0]] = result[1]
                    completed += 1
                self._emit_analysis_progress(
                    progress_callback,
                    "Checking remote ownership",
                    completed,
                    len(candidates),
                    f"Checking GitHub ownership · {int(perf_counter() - started)}s elapsed",
                )
            return selected

    def _verify_owned_remote(self, branch_name: str, expected_sha: str) -> bool:
        """Recheck authenticated ownership, open PRs and merged head at deletion time."""
        login = self.github_service.get_authenticated_login()
        info = self.github_service.get_pr_data_for_branch(branch_name).get(branch_name, {})
        return self._owned_merged_pr(branch_name, expected_sha, login, info)

    def delete_branch(
        self,
        branch_name: str,
        reason: str,
        force_mode: bool = False,
        batch_id: str | None = None,
        expected_tip_sha: str | None = None,
        merge_detection: dict | None = None,
        allow_unmerged_remote: bool = False,
        open_pr_branches: set[str] | None = None,
        live_remote_shas: dict[str, str] | None = None,
        defer_cache_update: bool = False,
        defer_ref_invalidate: bool = False,
    ) -> tuple[bool, str | None]:
        """Delete a branch or show what would be deleted in dry-run mode.

        Args:
            branch_name: Name of the branch to delete
            reason: Reason for deletion (merged/stale)
            force_mode: If True, skip uncommitted changes check
            allow_unmerged_remote: Explicit per-selection override of remote merge proof.

        Returns:
            Tuple of (success, error_message). error_message is None on success.
        """
        try:
            if expected_tip_sha is None or merge_detection is None:
                cached_tip, cached_merge_detection = self._cached_deletion_evidence(branch_name)
                expected_tip_sha = expected_tip_sha or cached_tip
                merge_detection = merge_detection or cached_merge_detection

            # Never delete protected branches or main_branch on any code path.
            if branch_name == self.main_branch or is_protected_name(
                branch_name, self.protected_branches
            ):
                error_msg = f"Cannot delete protected branch: {branch_name}"
                self._console_print(f"[yellow]{escape(error_msg)}[/yellow]")
                self.stats["skipped_protected"] += 1
                return False, error_msg

            # Refresh location at the execution boundary. Merged remote-only refs
            # are valid cleanup targets, but take a separate path because their
            # only mutation is necessarily on the configured remote.
            has_local = self.git_service.has_local_branch(
                branch_name, refresh=not defer_ref_invalidate
            )
            if not has_local:
                return self._delete_remote_only_branch(
                    branch_name,
                    reason,
                    batch_id=batch_id,
                    expected_tip_sha=expected_tip_sha,
                    merge_detection=merge_detection,
                    allow_unmerged_remote=allow_unmerged_remote,
                    open_pr_branches=open_pr_branches,
                    live_remote_shas=live_remote_shas,
                    defer_cache_update=defer_cache_update,
                    defer_ref_invalidate=defer_ref_invalidate,
                )

            current_tip_sha = self.git_service.get_branch_tip_sha(branch_name)
            if expected_tip_sha and current_tip_sha != expected_tip_sha:
                current_label = current_tip_sha[:12] if current_tip_sha else "missing"
                error_msg = f"Branch tip changed from {expected_tip_sha[:12]} to {current_label}"
                self._console_print(
                    f"[yellow]Cannot delete {branch_name} - {escape(error_msg)}[/yellow]"
                )
                return False, error_msg

            # Check for open PRs first (use batch snapshot when supplied by perform_deletion)
            has_open = (
                branch_name in open_pr_branches
                if open_pr_branches is not None
                else self.github_service.has_open_pr(branch_name)
            )
            if has_open:
                error_msg = "Has open pull request"
                self._console_print(
                    f"[yellow]Skipping {branch_name} - {escape(error_msg)}[/yellow]"
                )
                self.stats["skipped_pr"] += 1
                return False, error_msg

            # Cannot delete current branch - check BEFORE dry_run
            try:
                current_branch = self.repo.active_branch.name
                if branch_name == current_branch:
                    error_msg = "Cannot delete current branch"
                    self._console_print(f"[yellow]{escape(error_msg)}: {branch_name}[/yellow]")
                    return False, error_msg
            except TypeError:
                # Detached HEAD state - no active branch, so we can delete any branch
                pass

            # Re-read worktree metadata before touching the branch. Analysis
            # cached it, and the TUI can sit on that cache for minutes while the
            # user reviews, so a worktree created (or removed) in between would
            # otherwise be missed. Doing it here rather than just before the
            # delete also keeps the status probe below from trying to build a
            # temporary worktree for a branch that is already checked out
            # elsewhere, which fails with an opaque git error.
            worktree = self.git_service.worktree_service.find_worktree_for_branch(
                branch_name, refresh=True
            )
            if worktree is not None:
                error_msg = f"Branch is checked out in a worktree ({worktree.path})"
                self._console_print(
                    f"[yellow]Cannot delete {branch_name} - {escape(error_msg)}[/yellow]"
                )
                return False, error_msg

            # Check for local changes
            status_details = self.git_service.get_branch_status_details(branch_name)

            # Cannot delete while in a worktree - even with force
            if status_details.get("in_worktree"):
                error_msg = "Branch is checked out in a worktree"
                self._console_print(
                    f"[yellow]Cannot delete {branch_name} - {escape(error_msg)}[/yellow]"
                )
                return False, error_msg

            # Check if there was an error checking status
            error = status_details.get("error")
            if error:
                error_msg = str(error)
                self._console_print(
                    f"[yellow]Cannot verify {branch_name} status: {error_msg}[/yellow]"
                )
                return False, error_msg

            # Check for uncommitted changes (skip if force_mode is enabled)
            if not force_mode and (
                status_details.get("modified")
                or status_details.get("untracked")
                or status_details.get("staged")
            ):
                warning = []
                if status_details.get("modified"):
                    warning.append("modified files")
                if status_details.get("untracked"):
                    warning.append("untracked files")
                if status_details.get("staged"):
                    warning.append("staged files")

                # Show a cleaner warning
                change_indicators = []
                if status_details.get("modified"):
                    change_indicators.append("M")
                if status_details.get("untracked"):
                    change_indicators.append("U")
                if status_details.get("staged"):
                    change_indicators.append("S")

                error_msg = f"Has uncommitted changes ({'/'.join(change_indicators)})"
                self._console_print(
                    f"[yellow]⚠️  {branch_name} has uncommitted changes when checked out: {'/'.join(change_indicators)}[/yellow]"
                )
                self._console_print(
                    "[dim]   This might indicate files that are ignored differently between branches[/dim]"
                )

                if self.interactive and not self.tui_mode:
                    response = input(f"   Still want to delete branch {branch_name}? [y/N] ")
                    if response.lower() != "y":
                        return False, error_msg
                else:
                    self._console_print("   Skipping due to uncommitted changes")
                    return False, error_msg

            remote_exists = self.git_service.has_remote_branch(branch_name)
            delete_remote = self.delete_remote
            if self.owned_remote_only:
                selected_sha = self.owned_remote_tips.get(branch_name)
                delete_remote = bool(delete_remote and selected_sha)
                if (
                    delete_remote
                    and selected_sha is not None
                    and (
                        reason != "merged"
                        or current_tip_sha != selected_sha
                        or not self._verify_owned_remote(branch_name, selected_sha)
                    )
                ):
                    return False, "Remote ownership or merged tip changed; review this branch again"
            if self.dry_run:
                if remote_exists and delete_remote:
                    self._console_print(
                        f"Would delete local and remote branch {branch_name} ({reason})"
                    )
                elif remote_exists:
                    self._console_print(
                        f"Would delete local branch {branch_name} ({reason}) - "
                        "remote kept (use --remote to also delete it)"
                    )
                else:
                    self._console_print(f"Would delete local branch {branch_name} ({reason})")
                return True, None

            # Confirm "merged" against live git before discarding anything. The row
            # being acted on may have come from the on-disk cache or from an analysis
            # run that happened long before the user confirmed, and a branch that has
            # picked up commits since is no longer merged.
            if reason == "merged" and not self._has_current_merge_proof(
                branch_name,
                merge_detection=merge_detection,
            ):
                tip_label = current_tip_sha[:12] if current_tip_sha else "unknown"
                error_msg = (
                    f"Could not re-establish merge proof for unchanged branch tip {tip_label}"
                )
                self._console_print(
                    f"[yellow]Cannot delete {branch_name} - {escape(error_msg)}[/yellow]"
                )
                return False, error_msg

            # Delete the branch
            remote_checks: dict = {}
            if self.owned_remote_only and delete_remote:
                # Ownership was just verified against current_tip_sha above; only
                # re-query GitHub if the live SHA somehow differs.
                verified_sha = current_tip_sha
                remote_checks["verify_remote"] = lambda sha: (
                    sha == self.owned_remote_tips.get(branch_name)
                    and (sha == verified_sha or self._verify_owned_remote(branch_name, sha))
                )
            # Lease the delete to the tip validated above. GitOperations.delete_branch
            # re-checks worktree membership and tip SHA immediately before mutating.
            success = self.git_service.delete_branch(
                branch_name,
                self.dry_run,
                delete_remote=delete_remote,
                batch_id=batch_id,
                expected_sha=current_tip_sha,
                live_remote_shas=live_remote_shas,
                defer_ref_invalidate=defer_ref_invalidate,
                **remote_checks,
            )

            # If deletion was successful, remove from cache (deferred to one batch write
            # when called from perform_deletion).
            if success:
                if not defer_cache_update:
                    self.cache_service.remove_branch_from_cache(branch_name)
                    logger.debug(f"Removed {branch_name} from cache after deletion")
                return True, None
            else:
                return False, "Git deletion failed (may be protected remotely)"

        except Exception as e:  # noqa: BLE001 - per-branch deletion must fail closed
            # Deliberately broad: an unexpected failure here must be reported and
            # move on to the next branch, not abort the whole cleanup run.
            error_msg = str(e)
            self._console_print(f"[red]Error deleting branch {branch_name}: {escape(str(e))}[/red]")
            return False, error_msg

    def _delete_remote_only_branch(
        self,
        branch_name: str,
        reason: str,
        batch_id: str | None = None,
        expected_tip_sha: str | None = None,
        merge_detection: dict | None = None,
        allow_unmerged_remote: bool = False,
        open_pr_branches: set[str] | None = None,
        live_remote_shas: dict[str, str] | None = None,
        defer_cache_update: bool = False,
        defer_ref_invalidate: bool = False,
    ) -> tuple[bool, str | None]:
        """Delete a remote-only branch with merge proof or an explicit override.

        The low-level operation uses the observed remote-tracking SHA as a
        force-with-lease expectation. If the upstream ref advanced after analysis,
        the push is rejected instead of deleting unseen commits.
        """
        if reason != "merged" and not allow_unmerged_remote:
            error_msg = "Remote-only branches require positive merge proof"
            self._console_print(
                f"[yellow]Cannot delete {branch_name} - {escape(error_msg)}[/yellow]"
            )
            return False, error_msg

        if not self.delete_remote:
            error_msg = "Remote deletion is disabled; enable LOCAL + REMOTE first"
            self._console_print(
                f"[yellow]Cannot delete {branch_name} - {escape(error_msg)}[/yellow]"
            )
            return False, error_msg

        if is_protected_name(branch_name, self.protected_branches):
            error_msg = "Protected branch"
            self._console_print(
                f"[yellow]Cannot delete {branch_name} - {escape(error_msg)}[/yellow]"
            )
            return False, error_msg

        if not self.git_service.has_remote_branch(branch_name, refresh=not defer_ref_invalidate):
            error_msg = f"No branch exists on {self.remote_name}"
            self._console_print(
                f"[yellow]Cannot delete {branch_name} - {escape(error_msg)}[/yellow]"
            )
            return False, error_msg

        has_open = (
            branch_name in open_pr_branches
            if open_pr_branches is not None
            else self.github_service.has_open_pr(branch_name)
        )
        if has_open:
            error_msg = "Has open pull request"
            self._console_print(f"[yellow]Skipping {branch_name} - {escape(error_msg)}[/yellow]")
            self.stats["skipped_pr"] += 1
            return False, error_msg

        current_tip_sha = self.git_service.get_branch_tip_sha(branch_name)
        if not current_tip_sha:
            error_msg = "Could not resolve remote branch tip"
            self._console_print(
                f"[yellow]Cannot delete {branch_name} - {escape(error_msg)}[/yellow]"
            )
            return False, error_msg
        if expected_tip_sha and current_tip_sha != expected_tip_sha:
            error_msg = f"Branch tip changed from {expected_tip_sha[:12]} to {current_tip_sha[:12]}"
            self._console_print(
                f"[yellow]Cannot delete {branch_name} - {escape(error_msg)}[/yellow]"
            )
            return False, error_msg
        expected_sha = expected_tip_sha or current_tip_sha
        if self.owned_remote_only and (
            self.owned_remote_tips.get(branch_name) != expected_sha
            or not self._verify_owned_remote(branch_name, expected_sha)
        ):
            return False, "Remote branch is not an unchanged merged PR owned by your GitHub account"

        # The mutation service performs the live remote check (or uses the batch
        # ls-remote snapshot), then calls verify_merge once before pushing with a
        # lease. Ownership for expected_sha was already verified above, so
        # owned_remote_only does not repeat the same GitHub REST call.
        def verify_merge() -> bool:
            if self.owned_remote_only:
                return True
            return self._has_current_merge_proof(branch_name, merge_detection=merge_detection)

        result = self.git_service.delete_remote_only_branch(
            branch_name,
            expected_sha=expected_sha,
            dry_run=self.dry_run,
            batch_id=batch_id,
            verify_merge=(
                None if allow_unmerged_remote and not self.owned_remote_only else verify_merge
            ),
            live_remote_shas=live_remote_shas,
            defer_ref_invalidate=defer_ref_invalidate,
        )
        if result.success:
            if self.dry_run:
                self._console_print(result.message)
            elif not defer_cache_update:
                self.cache_service.remove_branch_from_cache(branch_name)
                logger.debug(f"Removed {branch_name} from cache after remote-only deletion")
            return True, None
        return False, result.message

    def _create_worktree_entry(
        self,
        worktree_info,
        parent_branch: BranchDetails,
        status_details: dict | None = None,
    ) -> BranchDetails:
        """Create a BranchDetails entry representing a worktree.

        Args:
            worktree_info: WorktreeInfo object with worktree data
            parent_branch: The BranchDetails of the branch this worktree is based on
            status_details: Optional pre-computed worktree status dict to avoid re-running git status

        Returns:
            BranchDetails object representing the worktree
        """
        if status_details is None:
            status_details = self.git_service.worktree_service.get_worktree_status_details(
                worktree_info.path
            )

        # If status is unavailable, leave flags as None and surface the reason in notes.
        modified_files = status_details.get("modified") if status_details else None
        untracked_files = status_details.get("untracked") if status_details else None
        staged_files = status_details.get("staged") if status_details else None
        status_error = status_details.get("error") if status_details else None
        notes = f"{'[ORPHANED] ' if worktree_info.is_orphaned else ''}{worktree_info.path}"
        if status_error:
            notes = f"{notes}\n[ERROR] {status_error}"

        # Reuse parent branch data but mark as worktree
        return BranchDetails(
            name=parent_branch.name,
            last_commit_date=parent_branch.last_commit_date,
            age_days=parent_branch.age_days,
            status=parent_branch.status,
            modified_files=modified_files,
            untracked_files=untracked_files,
            staged_files=staged_files,
            has_remote=parent_branch.has_remote,
            sync_status=parent_branch.sync_status,
            pr_status=parent_branch.pr_status,
            pr_details=parent_branch.pr_details,
            notes=notes,
            in_worktree=False,  # This IS the worktree, not "in" a worktree
            is_worktree=True,
            worktree_path=worktree_info.path,
            worktree_is_orphaned=worktree_info.is_orphaned,
            merge_detection=parent_branch.merge_detection,
            tip_sha=parent_branch.tip_sha,
        )

    def _insert_worktree_entries(
        self, branch_details: list, worktree_status_cache: dict[str, dict] | None = None
    ) -> list:
        """Insert worktree entries after their parent branches.

        Args:
            branch_details: List of BranchDetails objects
            worktree_status_cache: Optional pre-computed status map keyed by worktree path

        Returns:
            New list with worktree entries inserted
        """
        # Only worktrees that could actually be removed get their own row. Git
        # refuses to remove the main working tree, and GBK refuses to remove the
        # one it is running in; both still protect their branch via
        # _apply_dynamic_worktree_status.
        worktree_infos = [
            wt for wt in self.git_service.worktree_service.get_other_worktrees() if not wt.is_main
        ]

        if not worktree_infos:
            return branch_details

        worktrees_by_branch: dict[str, list] = {}
        for wt in worktree_infos:
            if wt.branch_name:
                worktrees_by_branch.setdefault(wt.branch_name, []).append(wt)

        # Build new list with worktrees inserted
        result = []
        for branch in branch_details:
            branch_worktrees = worktrees_by_branch.get(branch.name, [])

            # Check if any worktree is orphaned and update parent branch
            if any(wt.is_orphaned for wt in branch_worktrees):
                branch.worktree_is_orphaned = True

            result.append(branch)

            # Add worktree entries after this branch
            for wt in branch_worktrees:
                cached_status = (
                    worktree_status_cache.get(wt.path) if worktree_status_cache else None
                )
                worktree_entry = self._create_worktree_entry(
                    wt, branch, status_details=cached_status
                )
                result.append(worktree_entry)

        return result

    def process_branches(self, cleanup_enabled: bool = False) -> bool:
        """Analyze branches, render the CLI view, and optionally preview/perform cleanup.

        Returns False when the run errored or any deletion failed, so the CLI can
        exit non-zero; a user declining the confirmation prompt is not a failure.
        """
        try:
            analysis = self.analyze_branches(show_progress=True)
            if not analysis.local_branch_names:
                self._console_print("No branches to process")
                return True

            return self._display_and_cleanup(analysis, cleanup_enabled)

        except Exception as e:  # noqa: BLE001 - top-level run must fail closed
            # Deliberately broad: this wraps the entire analyze+display+cleanup
            # run; report the failure instead of crashing with a raw traceback.
            self._console_print(f"[red]Error processing branches: {escape(str(e))}[/red]")
            return False

    def _emit_operation_progress(
        self,
        progress_callback: OperationProgressCallback | None,
        phase: str,
        current: int = 0,
        total: int | None = None,
        message: str | None = None,
    ) -> None:
        """Emit a shared operation progress update if a callback was supplied."""
        if progress_callback is None:
            return

        try:
            progress_callback(
                BranchAnalysisProgress(
                    phase=phase,
                    current=current,
                    total=total,
                    message=message,
                )
            )
        except Exception:
            # Deliberately broad: progress_callback is arbitrary caller code; a
            # failure in it must not abort the operation it's just reporting on.
            logger.debug("Operation progress callback failed", exc_info=True)

    def _emit_analysis_progress(
        self,
        progress_callback: BranchAnalysisProgressCallback | None,
        phase: str,
        current: int = 0,
        total: int | None = None,
        message: str | None = None,
    ) -> None:
        """Emit a branch-analysis progress update if a callback was supplied."""
        self._emit_operation_progress(progress_callback, phase, current, total, message)

    def analyze_branches(
        self,
        show_progress: bool = True,
        progress_callback: BranchAnalysisProgressCallback | None = None,
        view: str = "all",
    ) -> BranchAnalysisResult:
        """Analyze branch state using the shared CLI/TUI data path.

        This is the single source of truth for branch discovery, cache refresh
        decisions, status calculation, sorting, dynamic worktree state, and
        deletion eligibility. CLI and TUI code should consume this result rather
        than reimplementing branch-data assembly.

        Args:
            show_progress: Whether to show Rich progress while processing branches.
            progress_callback: Optional callback for UI-native progress updates.
            view: Discover local, remote, or all branch names before doing analysis.

        Returns:
            BranchAnalysisResult with display rows and shared metadata.
        """
        self._emit_analysis_progress(progress_callback, "Checking main branch")
        if not self._check_main_branch_status():
            self._emit_analysis_progress(progress_callback, "Complete", 0, 0)
            return BranchAnalysisResult(is_complete=False)

        self._emit_analysis_progress(progress_callback, "Discovering branches")
        branches = self._get_filtered_branches(view=view)
        if not branches:
            self._emit_analysis_progress(
                progress_callback,
                "Complete",
                0,
                0,
                "No branches found",
            )
            return BranchAnalysisResult(local_branch_names=[])

        use_cache = not self.config.get("refresh", False)
        cached_branches: dict[str, BranchDetails] = {}
        branches_to_process = branches

        if use_cache:
            self._emit_analysis_progress(progress_callback, "Loading cache")
            cache_snapshot = self.cache_service.load_cache(self.main_branch)
            cached_branches = self.cache_service.get_cached_branches(branches, cache=cache_snapshot)
            logger.debug(f"Loaded {len(cached_branches)} cached branches")

            branches_to_process = self.cache_service.get_stale_branches(
                branches, self.main_branch, cache=cache_snapshot
            )

            stable_count = len(branches) - len(branches_to_process)
            if (self.verbose or self.debug_mode) and stable_count > 0:
                self._console_print(
                    f"[dim]Using {stable_count} stable cached branches, refreshing {len(branches_to_process)} branches[/dim]"
                )
        else:
            self._emit_analysis_progress(
                progress_callback,
                "Preparing refresh",
                message=f"Refreshing all {len(branches)} branches",
            )
            if self.verbose or self.debug_mode:
                self._console_print(
                    f"[dim]Refreshing all {len(branches)} branches (--refresh mode)[/dim]"
                )

        refreshed_details = self._collect_branch_details(
            branches_to_process,
            show_progress=show_progress,
            progress_callback=progress_callback,
        )

        branch_rows = list(refreshed_details)
        scheduled_for_refresh = set(branches_to_process)

        # Only reuse cached branches that were deliberately skipped as stable.
        # If a branch was scheduled for refresh but now no longer matches the
        # filter, do not re-add its stale cached row.
        for branch_name, cached_branch in cached_branches.items():
            if branch_name in scheduled_for_refresh:
                continue
            if self._branch_matches_status_filter(cached_branch):
                branch_rows.append(cached_branch)

        self._emit_analysis_progress(progress_callback, "Finalizing", len(branches), len(branches))
        analysis = self._finalize_branch_analysis(
            branch_rows,
            local_branch_names=branches,
            branches_to_process=branches_to_process,
            cached_count=len(cached_branches),
            refreshed_count=len(refreshed_details),
            is_complete=True,
            save_cache=True,
        )
        self._emit_analysis_progress(
            progress_callback,
            "Complete",
            len(branches_to_process),
            len(branches_to_process),
            "Branch data ready",
        )
        return analysis

    def get_cached_analysis_fast(
        self,
        finalize_partial: bool = False,
        include_refresh_candidates: bool = False,
        view: str = "all",
    ) -> BranchAnalysisResult:
        """Load cached analysis rows without processing branches.

        This supports fast TUI startup. Complete cached snapshots are finalized
        using the same core logic as full analysis. Partial snapshots are cheap
        by default: callers get ``branches_to_process`` and can schedule the
        shared analyzer without paying worktree/deletion finalization cost for
        rows they will immediately replace.

        Args:
            finalize_partial: If True, also finalize cached rows when some
                branches still need refresh.
            include_refresh_candidates: If True, include cached rows even when
                they are scheduled for refresh. This is useful for a provisional
                cache-first UI that will update rows in the background.
            view: Limit cached rows and refresh candidates to this branch view.
        """
        try:
            branches = self._get_filtered_branches(view=view)
            if not branches:
                return BranchAnalysisResult(local_branch_names=[])

            use_cache = not self.config.get("refresh", False)
            if not use_cache:
                return BranchAnalysisResult(
                    local_branch_names=branches,
                    branches_to_process=branches,
                    is_complete=False,
                )

            cache_snapshot = self.cache_service.load_cache(self.main_branch)
            cached_branches = self.cache_service.get_cached_branches(branches, cache=cache_snapshot)
            logger.debug(f"Fast-loaded {len(cached_branches)} cached branches")

            branches_to_process = self.cache_service.get_stale_branches(
                branches, self.main_branch, cache=cache_snapshot
            )

            if branches_to_process and not finalize_partial:
                return BranchAnalysisResult(
                    local_branch_names=branches,
                    branches_to_process=branches_to_process,
                    cached_count=len(cached_branches),
                    is_complete=False,
                )

            scheduled_for_refresh = set(branches_to_process)

            cached_branch_rows = []
            for branch_name, cached_branch in cached_branches.items():
                if not include_refresh_candidates and branch_name in scheduled_for_refresh:
                    continue
                if self._branch_matches_status_filter(cached_branch):
                    cached_branch_rows.append(cached_branch)

            return self._finalize_branch_analysis(
                cached_branch_rows,
                local_branch_names=branches,
                branches_to_process=branches_to_process,
                cached_count=len(cached_branches),
                refreshed_count=0,
                is_complete=not bool(branches_to_process),
                save_cache=False,
            )

        except Exception as e:  # noqa: BLE001 - cache fast-path must degrade gracefully
            # Deliberately broad: the cache file is untrusted on-disk state (may be
            # corrupt, stale-schema, etc.); any failure here should fall back to a
            # fresh listing rather than crash the whole analysis.
            logger.debug(f"Error fast-loading cached analysis: {e}")
            try:
                branches = self._get_filtered_branches(view=view)
                return BranchAnalysisResult(
                    local_branch_names=branches,
                    branches_to_process=branches,
                    is_complete=False,
                )
            except Exception:  # noqa: BLE001 - last-resort fallback, must not raise
                return BranchAnalysisResult(is_complete=False)

    def get_cached_branches_fast(self) -> tuple[list, list]:
        """Backward-compatible wrapper around get_cached_analysis_fast()."""
        analysis = self.get_cached_analysis_fast(
            finalize_partial=True, include_refresh_candidates=True
        )
        return analysis.branches, analysis.branches_to_process

    def get_branch_details(self, show_progress: bool = True) -> list:
        """Return analyzed branch display rows for callers that need only rows.

        Args:
            show_progress: Whether to show Rich Progress bars (default True for CLI, False for TUI)

        Returns:
            List of BranchDetails objects, including worktree rows.
        """
        try:
            return self.analyze_branches(show_progress=show_progress).branches
        except Exception as e:  # noqa: BLE001 - caller expects a list, never a raise
            self._console_print(f"[red]Error getting branch details: {escape(str(e))}[/red]")
            return []

    def _branch_matches_status_filter(self, branch: BranchDetails) -> bool:
        """Return True if a branch row matches the active status filter."""
        status_filter = self.config.get("status_filter", "all")
        return status_filter == "all" or branch.status.value == status_filter

    def _current_branch_name(self) -> str | None:
        """Return the current branch name, or None for detached HEAD."""
        try:
            return self.repo.active_branch.name
        except (TypeError, AttributeError):
            return None

    def _apply_dynamic_worktree_status(self, branch_rows: list) -> dict[str, dict]:
        """Refresh dynamic worktree flags for local branch rows.

        Worktree membership and file changes are not trusted from cache; both
        can change independently of the commit used to cache merge evidence.
        Returns a map of worktree_path -> status_details so worktree rows can
        reuse the same `git status` result without re-probing.
        """
        worktree_infos = self.git_service.worktree_service.get_other_worktrees(refresh=True)
        worktree_by_branch = {wt.branch_name: wt for wt in worktree_infos if wt.branch_name}
        worktree_branches = set(worktree_by_branch)
        logger.debug(f"Worktree branches detected: {worktree_branches}")

        worktree_status_cache: dict[str, dict] = {}
        current_branch = self._current_branch_name()
        for branch in branch_rows:
            is_current = branch.name == current_branch if current_branch else False
            branch.in_worktree = branch.name in worktree_branches and not is_current
            branch.worktree_path = (
                worktree_by_branch[branch.name].path if branch.in_worktree else None
            )
            branch.worktree_is_orphaned = (
                worktree_by_branch[branch.name].is_orphaned if branch.in_worktree else False
            )
            if is_current:
                details = self.git_service.get_branch_status_details(branch.name)
                # Failed probes stay unknown, never inherit a cached clean result.
                branch.modified_files = details.get("modified")
                branch.untracked_files = details.get("untracked")
                branch.staged_files = details.get("staged")
            elif branch.in_worktree and branch.worktree_path:
                wt_details = worktree_status_cache.get(branch.worktree_path)
                if wt_details is None:
                    wt_details = self.git_service.worktree_service.get_worktree_status_details(
                        branch.worktree_path
                    )
                    worktree_status_cache[branch.worktree_path] = wt_details
                branch.modified_files = wt_details.get("modified")
                branch.untracked_files = wt_details.get("untracked")
                branch.staged_files = wt_details.get("staged")
            else:
                # Uncommitted files belong to a checkout, not a branch ref.
                branch.modified_files = False
                branch.untracked_files = False
                branch.staged_files = False
            logger.debug(f"Setting in_worktree={branch.in_worktree} for {branch.name}")
        return worktree_status_cache

    def _finalize_branch_analysis(
        self,
        branch_rows: list,
        local_branch_names: list,
        branches_to_process: list,
        cached_count: int,
        refreshed_count: int,
        is_complete: bool,
        save_cache: bool,
    ) -> BranchAnalysisResult:
        """Finalize shared branch analysis rows and metadata."""
        if self._is_cancelled():
            return BranchAnalysisResult(
                branches=[],
                local_branch_names=list(local_branch_names),
                branches_to_process=list(branches_to_process),
                deletable_branches=[],
                removable_worktrees=[],
                current_branch=None,
                github_base_url=None,
                cached_count=cached_count,
                refreshed_count=refreshed_count,
                is_complete=False,
            )

        worktree_status_cache = self._apply_dynamic_worktree_status(branch_rows)
        branch_rows = self.sort_branches(branch_rows)

        if save_cache:
            # Cache only local branch rows. Worktree rows are view-specific and
            # are re-derived from Git worktree metadata each analysis run.
            self.cache_service.save_cache(branch_rows, self.main_branch)

        display_rows = self._insert_worktree_entries(
            branch_rows, worktree_status_cache=worktree_status_cache
        )

        removable_worktrees = self.get_removable_worktrees(display_rows)
        deletable_branches = self.get_deletable_branches(display_rows)
        deletable_branches.extend(
            self.get_branches_unblocked_by_worktree_removal(
                display_rows,
                branches_to_delete=deletable_branches,
                worktrees_to_remove=removable_worktrees,
            )
        )

        return BranchAnalysisResult(
            branches=display_rows,
            local_branch_names=list(local_branch_names),
            branches_to_process=list(branches_to_process),
            deletable_branches=deletable_branches,
            removable_worktrees=removable_worktrees,
            current_branch=self._current_branch_name(),
            github_base_url=self._get_github_base_url(),
            cached_count=cached_count,
            refreshed_count=refreshed_count,
            is_complete=is_complete,
        )

    def _check_main_branch_status(self) -> bool:
        """Check if main branch is up to date. Returns False if behind."""
        main_sync_status = self.git_service.get_branch_sync_status(
            self.main_branch, self.main_branch
        )
        if "behind" in main_sync_status:
            self._console_print(
                f"[yellow]Warning: Your {self.main_branch} branch is {main_sync_status}[/yellow]"
            )
            self._console_print(
                f"[yellow]Please update your {self.main_branch} branch first:[/yellow]"
            )
            self._console_print(f"  git checkout {self.main_branch}")
            self._console_print(f"  git pull {self.remote_name} {self.main_branch}")
            self._console_print("")
        return True

    def _get_filtered_branches(self, view: str = "all") -> list:
        """Get branch names to analyze, excluding ignored patterns.

        Local rows come only from ``refs/heads/*``. Never iterate ``repo.refs`` for
        this: it also contains tags, stash refs, and arbitrary custom refs (for example
        ``refs/conductor-checkpoints/*``), none of which are branches. Worktrees are
        discovered separately from ``git worktree list --porcelain`` and then attached
        to these branch rows.

        Remote-only branches (on ``refs/remotes/<remote>/*`` with no local head) are
        appended unless the view is local or ``include_remote_branches`` is off.
        They are the larger and more
        interesting population - a branch you deleted locally but left on the remote is
        invisible to a local-only listing, which is exactly how remotes accumulate
        hundreds of them. Deletion requires separate remote opt-in and merge evidence.

        Names are plain (``feat/mermaid``, not ``origin/feat/mermaid``) so ignore and
        protection patterns, cache keys, and TUI marks work identically for both.
        """
        if view not in ("local", "remote", "all"):
            raise ValueError(f"Unknown branch view: {view}")
        branches = [head.name for head in self.repo.heads]
        if view == "local":
            # Remote discovery normally refreshes this snapshot. Local-only
            # discovery must also notice newly created or removed local refs.
            self.git_service.ref_resolver.invalidate()

        if view != "local" and self.config.get("include_remote_branches", True):
            local = set(branches)
            branches.extend(
                name
                for name in self.git_service.get_remote_only_branches()
                if name not in local and name != self.main_branch
            )

        if view == "remote":
            branches = [name for name in branches if self.git_service.has_remote_branch(name)]

        # Only filter out ignored branches, keep protected ones
        return [b for b in branches if not self.branch_status_service.should_ignore_branch(b)]

    def sort_branches(self, branch_details: list) -> list:
        """Sort branches according to configuration with protected branches always first.

        Worktree rows always stay immediately after their parent branch row.
        """
        sort_by = self.config.get("sort_by", "age")
        sort_order = self.config.get("sort_order", "asc")
        reverse = sort_order == "desc"

        def date_to_int(date_str: str) -> int:
            """Convert date string to integer for sorting. Returns 0 for invalid dates."""
            try:
                return int(date_str.replace("-", ""))
            except (ValueError, AttributeError):
                return 0  # Invalid dates sort to beginning

        status_order = {
            BranchStatus.ACTIVE: 0,
            BranchStatus.UNSTARTED: 1,
            BranchStatus.STALE: 2,
            BranchStatus.MERGED: 3,
        }

        def _sort_group(items: list) -> list:
            if sort_by == "name":
                items.sort(key=lambda b: (b.name.lower(), b.is_worktree))
                if reverse:
                    by_name: dict[str, list] = {}
                    for b in items:
                        by_name.setdefault(b.name.lower(), []).append(b)
                    return [row for key in sorted(by_name, reverse=True) for row in by_name[key]]
                return items
            if sort_by == "age":
                items.sort(
                    key=lambda b: (
                        b.age_days if not reverse else -b.age_days,
                        -date_to_int(b.last_commit_date),
                        b.name.lower(),
                        b.is_worktree,
                    )
                )
                return items
            if sort_by == "date":
                items.sort(
                    key=lambda b: (
                        (
                            date_to_int(b.last_commit_date)
                            if not reverse
                            else -date_to_int(b.last_commit_date)
                        ),
                        b.name.lower(),
                        b.is_worktree,
                    )
                )
                return items
            if sort_by == "status":
                items.sort(
                    key=lambda b: (
                        (
                            status_order.get(b.status, 99)
                            if not reverse
                            else -status_order.get(b.status, 99)
                        ),
                        b.age_days if not reverse else -b.age_days,
                        -date_to_int(b.last_commit_date),
                        b.name.lower(),
                        b.is_worktree,
                    )
                )
                return items
            return items

        protected = [
            b for b in branch_details if is_protected_name(b.name, self.protected_branches)
        ]
        regular = [
            b for b in branch_details if not is_protected_name(b.name, self.protected_branches)
        ]
        branch_details[:] = _sort_group(protected) + _sort_group(regular)
        return branch_details

    def _collect_branch_details(
        self,
        branches: list,
        show_progress: bool = True,
        progress_callback: BranchAnalysisProgressCallback | None = None,
    ) -> list:
        """Process branches and collect their details with unified progress tracking.

        Branch analysis must not modify the user's working tree or stash. The
        current branch is inspected in place with ``git status --porcelain``;
        branches checked out elsewhere are inspected in their existing worktrees.

        Args:
            branches: List of branch names to process
            show_progress: Whether to show Rich Progress bars (default True for CLI, False for TUI)
            progress_callback: Optional callback for UI-native progress updates.
        """
        if not branches:
            self._emit_analysis_progress(progress_callback, "Processing branches", 0, 0)
            return []

        branch_details = []
        status_filter = self.config.get("status_filter", "all")
        sequential = self.config.get("sequential", False)

        # Capture current branch file status directly. This is read-only and
        # preserves uncommitted/staged/untracked indicators without stashing.
        current_branch_status = None
        try:
            current_branch = self.repo.active_branch.name
            logger.debug(f"Capturing file status for current branch {current_branch}")
            current_branch_status = self.git_service.get_branch_status_details(current_branch)
            logger.debug(
                f"Current branch status: modified={current_branch_status.get('modified')}, "
                f"untracked={current_branch_status.get('untracked')}, "
                f"staged={current_branch_status.get('staged')}"
            )
        except (TypeError, AttributeError):
            # Detached HEAD or other error
            current_branch = None
            logger.debug("No current branch (detached HEAD?), skipping current status check")

        # Batch-prefetch GitHub PR data once when analyzing multiple branches so a
        # 400-branch repo does not issue 400 serialized per-branch REST requests.
        prefetched_pr_data: dict[str, dict] | None = None
        if len(branches) >= 4 and (
            self.github_service.is_enabled() or self.github_service.setup_failed
        ):
            self._emit_analysis_progress(
                progress_callback,
                "Fetching PRs",
                0,
                len(branches),
                "Fetching pull request metadata",
            )
            prefetched_pr_data = (
                self.github_service.prefetch_pr_data(
                    branches, cancel_event=getattr(self, "_cancel_event", None)
                )
                or None
            )

        if self._is_cancelled():
            return []

        # Verbose mode: show simple output. PR metadata is fetched inside each
        # branch work item so there is one processing path/progress state.
        if self.verbose or self.debug_mode:
            self._console_print("Processing branches...")
            self._emit_analysis_progress(
                progress_callback,
                "Processing branches",
                0,
                len(branches),
                "Processing branches sequentially",
            )

            # Process branches sequentially in verbose mode for readable logs
            for completed, branch_name in enumerate(branches, start=1):
                if self._is_cancelled():
                    break
                details = self._process_single_branch(
                    branch_name,
                    status_filter,
                    prefetched_pr_data,
                    None,
                    current_branch,
                    current_branch_status,
                    skip_status_probe=True,
                )
                if details:
                    branch_details.append(details)
                self._emit_analysis_progress(
                    progress_callback,
                    "Processing branches",
                    completed,
                    len(branches),
                    "Processing branches sequentially",
                )
        else:
            # PR metadata fetches happen inside the branch workers and are covered
            # by this single progress bar.
            progress_context = Progress() if show_progress else nullcontext()

            with progress_context as progress:
                # Determine worker count for progress message
                if sequential:
                    task_desc = "Processing branches..."
                else:
                    max_workers = self._get_worker_count_for_branches(len(branches))
                    worker_label = "worker" if max_workers == 1 else "workers"
                    task_desc = f"Processing branches ({max_workers} {worker_label})..."

                self._emit_analysis_progress(
                    progress_callback,
                    "Processing branches",
                    0,
                    len(branches),
                    task_desc.rstrip("."),
                )

                # Only create task if we have a real Progress object
                task = (
                    progress.add_task(task_desc, total=len(branches))
                    if progress is not None
                    else None
                )

                if sequential:
                    # Sequential processing
                    branch_details = self._process_branches_sequential(
                        branches,
                        status_filter,
                        prefetched_pr_data,
                        progress if show_progress else None,
                        task,
                        current_branch,
                        current_branch_status,
                        progress_callback,
                    )
                else:
                    # Parallel processing
                    branch_details = self._process_branches_parallel(
                        branches,
                        status_filter,
                        prefetched_pr_data,
                        progress if show_progress else None,
                        task,
                        current_branch,
                        current_branch_status,
                        progress_callback,
                    )

        return branch_details

    def _process_branches_sequential(
        self,
        branches: list,
        status_filter: str,
        pr_data: dict[str, dict] | None,
        progress,
        task,
        current_branch_name: str | None = None,
        current_branch_status: dict | None = None,
        progress_callback: BranchAnalysisProgressCallback | None = None,
    ) -> list:
        """Process branches sequentially."""
        branch_details = []
        for completed, branch_name in enumerate(branches, start=1):
            if self._is_cancelled():
                break
            details = self._process_single_branch(
                branch_name,
                status_filter,
                pr_data,
                None,
                current_branch_name,
                current_branch_status,
                skip_status_probe=True,
            )
            if details:
                branch_details.append(details)
            if progress:  # Only update if progress bar exists
                progress.update(task, advance=1)
            self._emit_analysis_progress(
                progress_callback,
                "Processing branches",
                completed,
                len(branches),
            )
        return branch_details

    def _get_worker_count_for_branches(self, branch_count: int) -> int:
        """Return the effective worker count, capped by branch count and GitHub limits."""
        configured_workers = get_optimal_worker_count(self.config.get("workers"))
        if branch_count <= 0:
            return 1

        if self.github_service.is_enabled():
            configured_workers = min(configured_workers, GITHUB_ENABLED_WORKER_CAP)

        return max(1, min(configured_workers, branch_count))

    def _process_branches_parallel(
        self,
        branches: list,
        status_filter: str,
        pr_data: dict[str, dict] | None,
        progress,
        task,
        current_branch_name: str | None = None,
        current_branch_status: dict | None = None,
        progress_callback: BranchAnalysisProgressCallback | None = None,
    ) -> list:
        """Process branches in parallel using ThreadPoolExecutor."""
        branch_details: list[BranchDetails] = []

        if not branches:
            return branch_details

        # Cap workers to queued branch jobs; extra branches are queued by the executor.
        max_workers = self._get_worker_count_for_branches(len(branches))
        logger.debug(
            f"Using {max_workers} workers for parallel processing of {len(branches)} branches"
        )

        # Submit all branch processing tasks. Manage shutdown explicitly so Ctrl-C
        # can cancel queued work instead of waiting for every pending future.
        executor = ThreadPoolExecutor(max_workers=max_workers)
        future_to_branch: dict[Future[BranchDetails | None], str] = {}
        interrupted = False
        try:
            future_to_branch = {
                executor.submit(
                    self._process_single_branch,
                    branch,
                    status_filter,
                    pr_data,
                    None,
                    current_branch_name,
                    current_branch_status,
                    skip_status_probe=True,
                ): branch
                for branch in branches
            }

            # Report activity while whole-branch jobs are still running. Throttle UI
            # callbacks and compute running/queued in O(1) so 400+ branches don't
            # stall the TUI event loop.
            completed = 0
            started = perf_counter()
            last_emit = 0.0
            pending = set(future_to_branch)
            while pending:
                if self._is_cancelled():
                    interrupted = True
                    for future in future_to_branch:
                        future.cancel()
                    break
                done, pending = wait(pending, timeout=0.2, return_when=FIRST_COMPLETED)
                if self._is_cancelled():
                    interrupted = True
                    for future in future_to_branch:
                        future.cancel()
                    break
                for future in done:
                    branch_name = future_to_branch[future]
                    try:
                        details = future.result()
                        if details:
                            branch_details.append(details)
                    except Exception as e:  # noqa: BLE001 - one bad branch must not abort the batch
                        # Deliberately broad: this collects results from worker threads
                        # running arbitrary per-branch analysis; any failure must be
                        # logged and skipped so the rest of the batch still completes.
                        logger.error(f"Error processing branch {branch_name}: {e}")
                        if self.debug_mode and not self.tui_mode:
                            console.print_exception()
                    finally:
                        if progress:  # Only update if progress bar exists
                            progress.update(task, advance=1)
                        completed += 1
                now = perf_counter()
                if not pending or (now - last_emit) >= 0.15:
                    last_emit = now
                    running = min(len(pending), max_workers)
                    queued = max(0, len(pending) - running)
                    elapsed = int(now - started)
                    self._emit_analysis_progress(
                        progress_callback,
                        "Processing branches",
                        completed,
                        len(branches),
                        f"Branches · {running} running · {queued} queued · {elapsed}s elapsed",
                    )
        except (KeyboardInterrupt, SystemExit):
            interrupted = True
            for future in future_to_branch:
                future.cancel()
            raise
        finally:
            executor.shutdown(wait=not interrupted, cancel_futures=interrupted)

        return branch_details

    def _get_github_base_url(self) -> str | None:
        """Extract clean GitHub base URL (without credentials) from remote URL."""
        remote_url = get_remote_url(self.repo, self.remote_name)
        return github_base_url_from_remote(remote_url)

    def _display_and_cleanup(self, analysis: BranchAnalysisResult, cleanup_enabled: bool) -> bool:
        """Display branch analysis and optionally perform cleanup; False if anything failed."""
        if not analysis.branches:
            self._console_print("No branches match the filter criteria")
            return True

        self.display_service.display_branch_table(
            analysis.branches,
            self.repo,
            analysis.github_base_url,
            self.branch_status_service,
            self.protected_branches,
            show_summary=self.verbose,
            delete_remote=self.delete_remote,
        )

        if cleanup_enabled:
            return self._perform_cleanup(
                analysis.branches,
                branches_to_delete=analysis.deletable_branches,
                worktrees_to_remove=analysis.removable_worktrees,
            )
        return True

    def get_deletable_branches(self, branches: list, force_mode: bool = False) -> list:
        """Filter branches to get only those that can be deleted.

        Args:
            branches: List of BranchDetails objects
            force_mode: If True, include branches with uncommitted changes

        Returns:
            List of deletable BranchDetails (excludes worktree entries)
        """
        # The checked-out branch can never be deleted. When GBK runs from a
        # linked worktree that branch is usually a feature branch rather than
        # main, so without this it would be offered up as a cleanup candidate
        # and then fail at deletion time.
        current_branch = self._current_branch_name()

        deletable = []
        for branch in branches:
            # Skip worktree entries
            if branch.is_worktree:
                continue

            if current_branch and branch.name == current_branch:
                continue

            # Force mode must never turn age alone into permission to delete a
            # remote ref. Remote-only branches remain eligible only when merged.
            if not branch.has_local:
                if (
                    self.remote_deletion_allowed(branch)
                    and branch.has_remote
                    and branch.status == BranchStatus.MERGED
                    and not is_protected_name(branch.name, self.protected_branches)
                ):
                    deletable.append(branch)
                continue

            # Check if deletable using validation service
            if force_mode:
                # In force mode, allow branches with uncommitted changes
                # but still respect protected branches and worktree checks
                is_force_deletable = (
                    branch.status in [BranchStatus.STALE, BranchStatus.MERGED]
                    and not is_protected_name(branch.name, self.protected_branches)
                    and not branch.in_worktree
                )
                if is_force_deletable:
                    deletable.append(branch)
            else:
                # Normal mode - use standard validation
                if BranchValidationService.is_deletable(
                    branch,
                    self.protected_branches,
                    allow_remote_deletion=self.delete_remote,
                ):
                    deletable.append(branch)

        return deletable

    def get_removable_worktrees(self, branches: list) -> list:
        """Filter branches to get only worktree entries that can be removed.

        Args:
            branches: List of BranchDetails objects

        Returns:
            List of removable worktree entries
        """
        return [
            branch
            for branch in branches
            if branch.is_worktree
            and BranchValidationService.is_worktree_removable(branch)
            and not self._worktree_has_uncommitted_work(branch)
        ]

    @staticmethod
    def _worktree_has_uncommitted_work(branch) -> bool:
        """Whether removing this worktree would need --force and discard files.

        An orphaned worktree has no directory left to lose. `None` (status unknown)
        counts as dirty: removal is only planned when it is known to be safe.
        """
        if branch.worktree_is_orphaned or (branch.notes and branch.notes.startswith("[ORPHANED] ")):
            return False
        flags = (branch.modified_files, branch.untracked_files, branch.staged_files)
        return any(flag is not False for flag in flags)

    def get_branches_unblocked_by_worktree_removal(
        self,
        branches: list,
        branches_to_delete: list,
        worktrees_to_remove: list,
        force_mode: bool = False,
    ) -> list:
        """Return parent branches that become deletable after removing worktrees.

        A branch checked out in a worktree cannot be deleted directly. If GBK is
        already going to remove that branch's worktree, include the clean
        merged/stale parent branch in the same cleanup plan so deletion happens
        immediately after the worktree is removed.
        """
        planned_branch_names = {
            branch.name for branch in branches_to_delete if not branch.is_worktree
        }
        removable_worktree_names = {wt.name for wt in worktrees_to_remove if wt.is_worktree}
        current_branch = self._current_branch_name()

        unblocked = []
        for branch in branches:
            if branch.is_worktree:
                continue
            if current_branch and branch.name == current_branch:
                continue
            if branch.name in planned_branch_names:
                continue
            if branch.name not in removable_worktree_names:
                continue
            if is_protected_name(branch.name, self.protected_branches):
                continue
            if branch.status not in [BranchStatus.STALE, BranchStatus.MERGED]:
                continue

            has_uncommitted = (
                branch.modified_files is True
                or branch.untracked_files is True
                or branch.staged_files is True
            )
            if has_uncommitted and not force_mode:
                continue

            unblocked.append(branch)
            planned_branch_names.add(branch.name)

        return unblocked

    def perform_deletion(
        self,
        branches_to_delete: list,
        worktrees_to_remove: list,
        force_mode: bool = False,
        batch_id: str | None = None,
        progress_callback: OperationProgressCallback | None = None,
        show_progress: bool = False,
        allow_unmerged_remote: bool = False,
    ) -> tuple:
        """Perform deletion of branches and removal of worktrees.

        This is the shared deletion logic used by both CLI and TUI.
        Worktrees are removed first, then branches are deleted.

        Args:
            branches_to_delete: List of BranchDetails to delete
            worktrees_to_remove: List of BranchDetails (worktree entries) to remove
            force_mode: If True, skip uncommitted changes checks (but not PR or worktree checks)
            progress_callback: Optional callback for UI-native progress updates.
            show_progress: Whether to show a Rich progress bar for CLI cleanup.
            allow_unmerged_remote: Explicit selection may bypass remote merge proof.

        Returns:
            Tuple of (deleted_branches, failed_branches, removed_worktrees, failed_worktrees)
            where failed items are tuples of (branch_name, error_message)
        """
        deleted_branches = []
        failed_branches = []
        removed_worktrees = []
        failed_worktrees = []

        total_steps = len(worktrees_to_remove) + len(branches_to_delete)
        completed = 0
        progress_context = Progress() if show_progress and total_steps else nullcontext()

        def update_progress(message: str) -> None:
            nonlocal completed
            completed += 1
            if progress is not None and task is not None:
                progress.update(task, advance=1, description=message)
            self._emit_operation_progress(
                progress_callback,
                "Cleaning up",
                completed,
                total_steps,
                message.rstrip("."),
            )

        self._emit_operation_progress(
            progress_callback,
            "Cleaning up",
            0,
            total_steps,
            "Starting cleanup",
        )

        if branches_to_delete and batch_id is None and not self.dry_run:
            batch_id = self.git_service.deletion_journal.new_batch_id()

        # Batch-prefetch live safety checks once per cleanup run instead of repeating
        # per-branch GitHub REST calls, `git ls-remote`, and full 400+ ref scans.
        open_pr_branches: set[str] | None = None
        open_pr_error: str | None = None
        if (
            total_steps >= 2
            and isinstance(self.github_service, GitHubService)
            and (self.github_service.is_enabled() or self.github_service.setup_failed)
        ):
            try:
                open_pr_branches = self.github_service.get_open_pr_branches()
            except GitHubAPIError as error:
                open_pr_error = str(error)

        live_remote_shas: dict[str, str] | None = None
        if self.delete_remote and len(branches_to_delete) >= 2:
            shas, _ = self.git_service.get_all_live_remote_branch_shas()
            if isinstance(shas, dict):
                live_remote_shas = shas

        batch_defer = len(branches_to_delete) >= 2
        if batch_defer:
            self.git_service.ref_resolver.snapshot(refresh=True)

        try:
            with progress_context as progress:
                task = (
                    progress.add_task("Cleaning up...", total=total_steps)
                    if progress is not None and total_steps
                    else None
                )

                # Remove worktrees first. In dry-run mode, report what would happen
                # without touching worktree directories or Git metadata.
                for wt in worktrees_to_remove:
                    message = f"Removing worktree {wt.worktree_path}"
                    self._emit_operation_progress(
                        progress_callback, "Cleaning up", completed, total_steps, message
                    )
                    if self.dry_run:
                        self._console_print(
                            f"Would remove worktree at {escape(str(wt.worktree_path))}"
                        )
                        removed_worktrees.append(wt.worktree_path)
                        update_progress("Would remove worktree")
                        continue

                    if wt.name == self.main_branch or is_protected_name(
                        wt.name, self.protected_branches
                    ):
                        failed_worktrees.append(
                            (
                                wt.worktree_path,
                                f"Cannot remove worktree for protected branch: {wt.name}",
                            )
                        )
                        update_progress("Protected branch blocked worktree removal")
                        continue

                    try:
                        if open_pr_error is not None:
                            raise GitHubAPIError("verify open pull requests", open_pr_error)
                        has_open = (
                            wt.name in open_pr_branches
                            if open_pr_branches is not None
                            else self.github_service.has_open_pr(wt.name)
                        )
                        if has_open:
                            raise GitHubAPIError(
                                "verify open pull requests", "Has open pull request"
                            )
                    except GitHubAPIError as error:
                        failed_worktrees.append((wt.worktree_path, str(error)))
                        update_progress("PR protection blocked worktree removal")
                        continue

                    # Only elevate to force=True for orphaned worktrees when the directory is
                    # actually absent on disk right now. Never trust cached notes substrings:
                    # a path may contain "[ORPHANED]" or have been recreated since analysis.
                    is_missing_on_disk = bool(wt.worktree_path) and not os.path.lexists(
                        wt.worktree_path
                    )
                    force = is_missing_on_disk or force_mode

                    success, error_message = self.git_service.worktree_service.remove_worktree(
                        wt.worktree_path, force=force
                    )

                    if success:
                        removed_worktrees.append(wt.worktree_path)
                        message = "Removed worktree"
                    else:
                        failed_worktrees.append(
                            (wt.worktree_path, error_message or "Unknown error")
                        )
                        message = "Failed to remove worktree"
                    update_progress(message)

                # Delete branches
                for branch in branches_to_delete:
                    message = f"Deleting {branch.name}"
                    self._emit_operation_progress(
                        progress_callback, "Cleaning up", completed, total_steps, message
                    )
                    if open_pr_error is not None:
                        failed_branches.append((branch.name, open_pr_error))
                        update_progress(f"Failed to delete {branch.name}")
                        continue
                    started = perf_counter()
                    reason = format_deletion_reason(branch.status)
                    delete_kwargs: dict = {
                        "force_mode": force_mode,
                        "batch_id": batch_id,
                        "expected_tip_sha": branch.tip_sha,
                        "merge_detection": branch.merge_detection,
                        "allow_unmerged_remote": allow_unmerged_remote,
                    }
                    if open_pr_branches is not None:
                        delete_kwargs["open_pr_branches"] = open_pr_branches
                    if live_remote_shas is not None:
                        delete_kwargs["live_remote_shas"] = live_remote_shas
                    if batch_defer:
                        delete_kwargs["defer_cache_update"] = True
                        delete_kwargs["defer_ref_invalidate"] = True
                    success, error_message = self.delete_branch(
                        branch.name,
                        reason,
                        **delete_kwargs,
                    )

                    logger.debug(
                        "Deletion of %s completed in %.2fs (success=%s)",
                        branch.name,
                        perf_counter() - started,
                        success,
                    )
                    if success:
                        deleted_branches.append(branch.name)
                        message = f"Deleted {branch.name}"
                    else:
                        failed_branches.append((branch.name, error_message or "Unknown error"))
                        message = f"Failed to delete {branch.name}"
                    update_progress(message)
        finally:
            if batch_defer:
                if deleted_branches and not self.dry_run:
                    self.cache_service.remove_branches_from_cache(deleted_branches)
                self.git_service.ref_resolver.invalidate()

        self._emit_operation_progress(
            progress_callback,
            "Complete",
            total_steps,
            total_steps,
            "Cleanup complete",
        )

        return (deleted_branches, failed_branches, removed_worktrees, failed_worktrees)

    def _print_blocked_summary(self, branch_details: list) -> None:
        """Account for merged/stale branches that were shown but not offered.

        This primarily explains candidates held back by protection, worktrees,
        uncommitted changes, or a remote-only stale verdict without merge proof.
        """
        blocked = BranchValidationService.summarize_blocked(
            branch_details,
            self.protected_branches,
            self._current_branch_name(),
            allow_remote_deletion=self.delete_remote,
        )
        if not blocked:
            return

        total = sum(count for count, _ in blocked)
        noun = "branch" if total == 1 else "branches"
        self._console_print(f"[dim]{total} merged/stale {noun} shown above, none deletable:[/dim]")
        for count, reason in blocked:
            self._console_print(f"[dim]  {count} {reason}[/dim]")

    def _perform_cleanup(
        self,
        branch_details: list,
        branches_to_delete: list | None = None,
        worktrees_to_remove: list | None = None,
    ) -> bool:
        """Delete stale and merged branches and remove worktrees after confirmation.

        Returns False if any branch or worktree failed to delete.
        """
        # Use precomputed analysis data when available; otherwise keep the
        # historical behavior for direct/internal callers.
        if branches_to_delete is None:
            branches_to_delete = self.get_deletable_branches(branch_details)
        if worktrees_to_remove is None:
            worktrees_to_remove = self.get_removable_worktrees(branch_details)

        branches_to_delete = list(branches_to_delete)
        worktrees_to_remove = list(worktrees_to_remove)
        branches_to_delete.extend(
            self.get_branches_unblocked_by_worktree_removal(
                branch_details,
                branches_to_delete=branches_to_delete,
                worktrees_to_remove=worktrees_to_remove,
            )
        )

        if not branches_to_delete and not worktrees_to_remove:
            self._console_print("\n[green]No branches or worktrees to clean up![/green]")
            self._print_blocked_summary(branch_details)
            return True

        if self.dry_run:
            self._console_print(
                f"\n[yellow]Dry run: found {len(branches_to_delete)} branches and {len(worktrees_to_remove)} worktrees that would be cleaned up[/yellow]"
            )
        else:
            self._console_print(
                f"\n[yellow]Found {len(branches_to_delete)} branches and {len(worktrees_to_remove)} worktrees to clean up[/yellow]"
            )

        # Get confirmation for real deletion if not in force mode.
        # Dry-run is always read-only and should never prompt.
        if (
            not self.force_mode
            and not self.dry_run
            and not self._confirm_deletion_with_worktrees(branches_to_delete, worktrees_to_remove)
        ):
            self._console_print("[yellow]Cleanup cancelled[/yellow]")
            return True

        # Perform the deletion using shared method
        self._console_print("")
        deleted_branches, failed_branches, removed_worktrees, failed_worktrees = (
            self.perform_deletion(
                branches_to_delete,
                worktrees_to_remove,
                show_progress=not self.dry_run and not self.verbose and not self.debug_mode,
            )
        )

        # Display results
        for wt_path in removed_worktrees:
            if not self.dry_run:
                self._console_print(f"[green]✓ Removed worktree at {escape(str(wt_path))}[/green]")

        for wt_path, error in failed_worktrees:
            self._console_print(
                f"[red]✗ Failed to remove worktree at {escape(str(wt_path))}: {escape(str(error))}[/red]"
            )

        total_deleted = len(deleted_branches)
        total_removed = len(removed_worktrees)
        if self.dry_run:
            self._console_print(
                f"\n[green]Dry run complete: would remove {total_removed} worktrees and delete {total_deleted} branches[/green]"
            )
        else:
            self._console_print(
                f"\n[green]Successfully removed {total_removed} worktrees and deleted {total_deleted} branches[/green]"
            )
            if total_deleted > 0:
                self._console_print(
                    "[dim]Deleted branches can be restored with: git-branch-keeper undo[/dim]"
                )

        if failed_branches:
            self._console_print(f"\n[red]Failed to delete {len(failed_branches)} branches:[/red]")
            for branch_name, error in failed_branches:
                self._console_print(f"[red]  • {branch_name}: {escape(str(error))}[/red]")

        return not failed_branches and not failed_worktrees

    @staticmethod
    def _ask_yes_no(prompt: str) -> bool:
        """Ask on the terminal; refuse to guess when there is no one to ask.

        Without a TTY `console.input` raises EOFError, which the run-level handler
        used to swallow - so `--cli --delete` in CI printed an error and exited 0.
        """
        try:
            response = console.input(prompt)
        except EOFError:
            raise RuntimeError(
                "Deletion needs confirmation but stdin is not a terminal. "
                "Re-run with --force to skip the prompt, or --dry-run to preview."
            ) from None
        return response.lower() == "y"

    def _confirm_deletion_with_worktrees(
        self, branches_to_delete: list, worktrees_to_remove: list
    ) -> bool:
        """Show branches and worktrees to delete/remove and ask for confirmation."""
        if branches_to_delete:
            self._console_print("\nThe following branches will be deleted:")
            self._console_print(
                format_deletion_confirmation_items(branches_to_delete, self.delete_remote)
            )

        if worktrees_to_remove:
            self._console_print("\nThe following worktrees will be removed:")
            for wt in worktrees_to_remove:
                status = (
                    "[ORPHANED]"
                    if wt.notes and "[ORPHANED]" in wt.notes
                    else format_deletion_reason(wt.status)
                )
                self._console_print(
                    f"  • {escape(str(wt.worktree_path))} (branch: {wt.name}, {escape(str(status))})"
                )

        return self._ask_yes_no("\nProceed with cleanup? [y/N] ")

    def _annotate_pr_head_match(self, branch: str, pr_info: dict) -> None:
        """Add local-tip comparison fields to PR metadata when a PR head SHA is available."""
        head_sha = pr_info.get("head_sha")
        if not head_sha or pr_info.get("local_head_sha"):
            return

        local_head_sha = self.git_service.get_branch_tip_sha(branch)
        pr_info["local_head_sha"] = local_head_sha
        pr_info["head_matches_local"] = bool(local_head_sha and local_head_sha == head_sha)

    def _has_current_merge_proof(
        self,
        branch: str,
        merge_detection: dict | None = None,
    ) -> bool:
        """Revalidate Git or authoritative merged-PR proof at deletion time."""
        if merge_detection:
            matched_commit = merge_detection.get("matched_commit")
            if (
                merge_detection.get("method") == "squash_patch_id"
                and merge_detection.get("confidence") == "exact"
                and isinstance(matched_commit, str)
                and matched_commit
                and self.git_service.validate_exact_squash_match(
                    branch,
                    self.main_branch,
                    matched_commit,
                )
            ):
                return True

        if self.git_service.is_branch_merged(branch, self.main_branch, force_refresh=True):
            return True

        # A squash/rebase PR may be authoritative even when Git's local content
        # checks cannot prove it. Re-fetch the PR instead of trusting the cached
        # analysis row, and require its merged head SHA to match the current
        # effective local-or-remote branch tip.
        pr_data = self.github_service.get_pr_data_for_branch(branch)
        pr_info = pr_data.get(branch) if pr_data else None
        if not pr_info:
            return False
        self._annotate_pr_head_match(branch, pr_info)
        return merged_pr_is_proof(pr_info, self.main_branch)

    def _determine_branch_status(self, branch: str, pr_data: dict | None = None) -> tuple:
        """
        Consolidated method to determine branch status, sync_status, pr_status, and notes.

        Args:
            branch: Branch name to analyze
            pr_data: Optional PR data dictionary

        Returns:
            Tuple of (status, sync_status, pr_status, notes)
        """
        status = None
        pr_status = None
        notes = None

        def append_note(note: str) -> None:
            nonlocal notes
            notes = f"{notes}; {note}" if notes else note

        # Step 1: Determine status based on PR data (if available) or git analysis
        if pr_data and branch in pr_data:
            pr_info = pr_data[branch]
            if pr_info.get("error"):
                status = BranchStatus.ACTIVE
                append_note("PR protection could not be verified; deletion blocked")
            self._annotate_pr_head_match(branch, pr_info)

            # Keep the selected source PR visible regardless of whether it is open,
            # merged, or closed without merging. GitHubService prefers the latest
            # open PR, then merged, then closed, and retains its number in pr_info.
            # Protected target branches deliberately keep showing an aggregate open
            # count instead of implying that one source PR represents the target.
            is_protected = branch == self.main_branch or is_protected_name(
                branch, self.protected_branches
            )
            if is_protected:
                if pr_info["count"] > 0:
                    pr_status = f"target:{pr_info['count']}"
            else:
                pr_number = pr_info.get("number")
                if isinstance(pr_number, int) and not isinstance(pr_number, bool):
                    pr_status = str(pr_number)

            # If branch has open PRs, it's always ACTIVE
            if pr_info["count"] > 0:
                status = BranchStatus.ACTIVE
                # Compatibility fallback for incomplete provider data. Real GitHub
                # PRs have a number, but retaining a non-empty display still signals
                # an open PR if a mock/provider omits it.
                if not is_protected and pr_status is None:
                    pr_status = str(pr_info["count"])

            # If branch was merged via PR
            elif pr_info["merged"]:
                # Don't mark main or protected branches as merged - PRs are merged INTO them
                if not is_protected:
                    number = pr_info.get("number")
                    pr_label = f"PR #{number}" if number else "merged PR"
                    base_ref = pr_info.get("base_ref")
                    if merged_pr_is_proof(pr_info, self.main_branch):
                        status = BranchStatus.MERGED
                    elif pr_info.get("head_matches_local") is False:
                        append_note(f"{pr_label} merged but local tip differs from PR head")
                    elif base_ref and base_ref != self.main_branch:
                        append_note(f"{pr_label} merged into {base_ref}, not {self.main_branch}")

            # If branch had PR that was closed without merging
            elif pr_info["closed"]:
                # Closing one PR does not prove the work never reached main: it may
                # have arrived through another PR, a cherry-pick, or a rebase. Keep
                # the provider event as context and let local Git determine status.
                append_note("PR closed without merging")

        # If status not determined by PR data, use git analysis
        if status is None:
            status = self.branch_status_service.get_branch_status(branch, self.main_branch, pr_data)

        merge_detection = self.git_service.get_merge_detection_info(branch)

        # Surface squash-detection details in the existing Notes column. Exact
        # patch-id matches may mark the branch merged; fuzzy matches stay advisory.
        if status == BranchStatus.MERGED and merge_detection.get("method") == "squash_patch_id":
            matched_commit = merge_detection.get("matched_commit")
            short_sha = str(matched_commit)[:7] if matched_commit else "unknown"
            append_note(f"squash-merged: exact patch-id match in {short_sha}")
        elif status != BranchStatus.MERGED and self.git_service.is_likely_squash_merged(branch):
            append_note("possible squash-merge - verify before deleting")

        # Some commits landed, some did not. Without this the branch reports as plain
        # `active` - indistinguishable from one being worked on - and a commit left
        # behind after a squash-merge is invisible unless GitHub auth happens to be
        # configured. Advisory only; a partial merge is not a merge.
        if status != BranchStatus.MERGED:
            partial = self.git_service.get_partial_merge(branch)
            if partial:
                landed, total = partial
                append_note(
                    f"partially merged: {landed}/{total} commits in main, "
                    f"{total - landed} not landed"
                )

        # An UNSTARTED label normally rests on positive reflog proof. A remote-only
        # branch has no local reflog to consult (`git reflog show origin/foo` records
        # fetches, not the branch's own history), so never-started and
        # fast-forward-merged are indistinguishable. Say so rather than let the label
        # read as a confident claim.
        if status == BranchStatus.UNSTARTED and self.git_service.unstarted_is_unverifiable(branch):
            append_note(
                "remote-only: no local reflog, cannot confirm never-started vs fast-forward merged"
            )
        elif status == BranchStatus.MERGED and self.git_service.remote_history_is_unverifiable(
            branch
        ):
            append_note(
                "remote-only: tip is reachable from main, but no local reflog "
                "can verify when the branch name was created or merged"
            )

        if status != BranchStatus.MERGED and merge_detection.get("truncated"):
            scan_limit = merge_detection.get("scan_limit") or "configured limit"
            append_note(f"squash scan truncated at {scan_limit} commits")

        # Step 2 & 3: Derive sync_status without re-running merge/unstarted checks
        # that Step 1 already performed.
        if status == BranchStatus.MERGED:
            pr_info = pr_data.get(branch) if pr_data else None
            if (
                pr_info
                and pr_info.get("count", 0) == 0
                and not pr_info.get("error")
                and pr_info.get("merged") is True
                and pr_info.get("head_matches_local") is not False
                and (pr_info.get("base_ref") is None or pr_info.get("base_ref") == self.main_branch)
            ):
                sync_status = SyncStatus.MERGED_PR.value
            else:
                sync_status = SyncStatus.MERGED_GIT.value
        elif status == BranchStatus.UNSTARTED:
            sync_status = SyncStatus.NO_COMMITS.value
        else:
            sync_status = self.git_service.get_branch_sync_status(
                branch, self.main_branch, skip_merge_check=True
            )

        return status, sync_status, pr_status, notes

    def _process_single_branch(
        self,
        branch: str,
        status_filter: str,
        pr_data: dict[str, dict] | None,
        progress=None,
        current_branch_name: str | None = None,
        current_branch_status: dict | None = None,
        *,
        skip_status_probe: bool = False,
    ) -> BranchDetails | None:
        """Process a single branch and return its details if it matches the filter.

        Args:
            branch: Branch name to process
            status_filter: Filter to apply (all/merged/stale)
            pr_data: Pull request data (may be partial from batch prefetch)
            progress: Optional progress tracker
            current_branch_name: Name of the currently checked out branch
            current_branch_status: Pre-captured file status for current branch (before stashing)
            skip_status_probe: When True (batch analysis), defer working-tree status to
                ``_apply_dynamic_worktree_status`` instead of probing every branch twice.
        """
        if self._is_cancelled():
            return None

        # Use prefetched PR metadata when available; fall back per-branch only if missing.
        if pr_data is not None and branch in pr_data:
            branch_pr_data: dict[str, dict] | None = {branch: pr_data[branch]}
        else:
            branch_pr_data = self.github_service.get_pr_data_for_branch(branch)

        # Use consolidated method to determine status
        status, sync_status, pr_status_str, notes = self._determine_branch_status(
            branch, branch_pr_data
        )
        merge_detection = self.git_service.get_merge_detection_info(branch)

        # Skip if doesn't match filter
        if status_filter != "all" and status.value != status_filter:
            logger.debug(
                f"Skipping {branch} - status {status.value} doesn't match filter {status_filter}"
            )
            return None

        # Check for local changes (uncommitted work) - store detailed breakdown
        modified_files: bool | None = False
        untracked_files: bool | None = False
        staged_files: bool | None = False
        in_worktree = False
        worktree_path_for_details = None  # Store worktree path for BranchDetails
        status_error = None
        if not skip_status_probe:
            try:
                # Use pre-captured status for current branch (captured before stashing)
                # to avoid stash hiding the uncommitted changes
                if branch == current_branch_name and current_branch_status is not None:
                    logger.debug(f"Using pre-captured status for current branch {branch}")
                    status_details = current_branch_status
                else:
                    status_details = self.git_service.get_branch_status_details(branch)
                if status_details.get("in_worktree"):
                    in_worktree = True
                    worktree_path = status_details.get("worktree_path")
                    worktree_path_for_details = worktree_path
                    logger.debug(
                        f"[CORE] Branch {branch} in_worktree set to TRUE at {worktree_path}"
                    )
                    if status_details.get("error"):
                        status_error = status_details.get("error")
                        modified_files = None
                        untracked_files = None
                        staged_files = None
                    elif all(k in status_details for k in ("modified", "untracked", "staged")):
                        modified_files = status_details["modified"]
                        untracked_files = status_details["untracked"]
                        staged_files = status_details["staged"]
                    else:
                        modified_files = None
                        untracked_files = None
                        staged_files = None
                elif status_details.get("error"):
                    status_error = status_details.get("error")
                    logger.warning(f"[CORE] Status check error for {branch}: {status_error}")
                    modified_files = None
                    untracked_files = None
                    staged_files = None
                elif all(key in status_details for key in ("modified", "untracked", "staged")):
                    modified_files = status_details["modified"]
                    untracked_files = status_details["untracked"]
                    staged_files = status_details["staged"]
                else:
                    status_error = "Status check returned incomplete data"
                    logger.debug(f"[CORE] Incomplete status data for {branch}: {status_details}")
                    modified_files = None
                    untracked_files = None
                    staged_files = None
            except Exception as e:  # noqa: BLE001 - one branch's status must not abort the run
                error_msg = str(e)
                logger.warning(f"Could not check branch status for {branch}: {error_msg}")
                status_error = f"Unexpected error: {error_msg}"
                modified_files = None
                untracked_files = None
                staged_files = None

        # Append status error to notes if it exists
        final_notes = notes
        if status_error:
            if final_notes:
                final_notes = f"{final_notes}\n[ERROR] {status_error}"
            else:
                final_notes = f"[ERROR] {status_error}"

        details = BranchDetails(
            name=branch,
            last_commit_date=self.git_service.get_last_commit_date(branch),
            age_days=self.git_service.get_branch_age(branch),
            status=status,
            modified_files=modified_files,
            untracked_files=untracked_files,
            staged_files=staged_files,
            has_remote=self.git_service.has_remote_branch(branch),
            has_local=self.git_service.has_local_branch(branch),
            sync_status=sync_status,
            pr_status=pr_status_str,
            pr_details=(
                branch_pr_data.get(branch) if branch_pr_data and branch in branch_pr_data else None
            ),
            notes=final_notes,
            in_worktree=in_worktree,
            worktree_path=worktree_path_for_details,  # Store worktree path for branches in worktrees
            merge_detection=merge_detection,
            tip_sha=self.git_service.get_branch_tip_sha(branch),
        )

        logger.debug(
            f"[CORE] Created BranchDetails for {branch}: status={status.value}, in_worktree={details.in_worktree}"
        )

        return details

    def cleanup(self) -> bool:
        """Clean up branches."""
        return self.process_branches(cleanup_enabled=True)

    def _is_cancelled(self) -> bool:
        """Return True when cancellation has been requested."""
        cancel_event = getattr(self, "_cancel_event", None)
        return bool(cancel_event is not None and cancel_event.is_set())

    def cancel(self) -> None:
        """Signal any in-flight branch analysis or PR prefetch to stop immediately."""
        cancel_event = getattr(self, "_cancel_event", None)
        if cancel_event is not None:
            cancel_event.set()

    def close(self) -> None:
        """Clean up resources and close connections."""
        logger.debug("Closing BranchKeeper resources")
        self.cancel()
        try:
            # Close GitHub API connection and GitPython repo handles
            if self.github_service:
                self.github_service.close()
            if getattr(self, "repo", None) is not None:
                self.repo.close()
        except Exception as e:  # noqa: BLE001 - cleanup must never raise
            logger.debug(f"Error during cleanup: {e}")
