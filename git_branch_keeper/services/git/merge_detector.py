"""Merge detection service for git-branch-keeper.

Detection uses three principled, git-native checks, ordered cheapest-first:

1. Reachability (`git merge-base --is-ancestor`): the branch tip is reachable from
   main. Covers ordinary merge commits and fast-forward merges.
2. Patch-equivalence (`git cherry`): every commit unique to the branch has a
   patch-identical commit already in main. Covers rebase-merges, cherry-picks, and
   single-commit squashes - cases where the work lives in main under different SHAs.
3. Combined patch-id match (last resort): the branch's combined diff has the
   same stable patch-id as a first-parent commit on main since the branch fork point.
   Covers multi-commit squash merges, which collapse N commits into one and so have
   no per-commit patch-id match. A high-similarity (non-exact) match is treated as
   advisory only (see `is_likely_squash_merged`), never as merged.
"""

from __future__ import annotations

import subprocess
from threading import Lock
from typing import TYPE_CHECKING, Any

import git

from git_branch_keeper.exceptions import GIT_ERRORS
from git_branch_keeper.services.git.refs import BranchRefResolver
from git_branch_keeper.utils.logging import get_logger

if TYPE_CHECKING:
    from git_branch_keeper.config import Config

logger = get_logger(__name__)


class MergeDetector:
    """Service for detecting if branches have been merged."""

    def __init__(
        self,
        repo_path: str,
        config: Config | dict,
        remote_name: str = "origin",
        ref_resolver: BranchRefResolver | None = None,
    ):
        """Initialize the merge detector.

        Args:
            repo_path: Path to the git repository
            config: Configuration dictionary or Config object
            remote_name: Remote to resolve remote-only branch names against
            ref_resolver: Shared resolver; one is built if not supplied
        """
        self.repo_path = repo_path
        self.config = config
        self.remote_name = remote_name
        self.refs = ref_resolver or BranchRefResolver(repo_path, remote_name)
        self.debug_mode = config.get("debug", False)
        self._merge_status_cache: dict[str, bool] = {}  # Cache for merge status checks
        self._cache_lock = Lock()  # Thread safety for cache access
        self._main_branch_sha_cache: dict[str, str] = (
            {}
        )  # Track main branch SHA for cache invalidation
        # Branches that look squash-merged by fuzzy diff similarity but were NOT
        # confirmed merged by any reliable method. Surfaced as an advisory note,
        # never treated as merged (a fuzzy guess must not trigger deletion).
        self._likely_squash_merged: set = set()
        self._squash_lock = Lock()
        # (landed, total) unique-commit counts for branches where `git cherry` found
        # *some* but not all commits already applied to main - the signature of work
        # that landed while a straggler commit did not (e.g. a changeset pushed
        # seconds after the PR squash-merged). Advisory only: a partial merge is by
        # definition not a merge, so this never makes a branch deletable.
        self._partial_merge: dict[str, tuple[int, int]] = {}
        self._partial_lock = Lock()
        # Branches called UNSTARTED without the reflog proof is_unstarted_branch()
        # normally demands, because they are remote-only and have no local reflog.
        # Surfaced as a note so the label is not read as a confident claim.
        self._unstarted_unverifiable: set = set()
        self._unstarted_lock = Lock()
        # Any remote-only ref with zero unique commits lacks the branch reflog needed
        # to prove when that name was created. Reachability can prove its content is
        # on main, but not that this branch name existed when the content landed.
        self._remote_history_unverifiable: set = set()
        self._remote_history_lock = Lock()
        self._merge_detection_info: dict[str, dict[str, Any]] = {}
        self._merge_info_lock = Lock()
        # (patch-id, diff length) per first-parent commit on main, shared by every
        # branch checked in this run.
        self._main_commit_signatures: dict[str, tuple[str | None, int]] = {}
        self._signature_lock = Lock()
        # Batched commit_sha -> verbatim patch-id populated by a single
        # `git log --first-parent -p | git patch-id --verbatim` pipeline.
        self._main_commit_patch_ids: dict[str, str] = {}
        self._batch_patch_windows: set[tuple[str, int]] = set()
        self._batch_patch_lock = Lock()
        # Set of fully-qualified refs reachable from main, keyed by main's tip SHA.
        # Populated in one `git for-each-ref --merged=<main>` call.
        self._merged_refs: dict[str, set[str]] = {}
        self._merged_refs_lock = Lock()
        # SHAs on main's first-parent line, keyed by main's tip so it is rebuilt when
        # main moves. Used only by the remote-only unstarted path; built lazily so
        # repos without remote-only branches never pay for the walk.
        self._main_first_parent: dict[str, set[str]] = {}
        self._first_parent_lock = Lock()
        # Add counters for merge detection methods
        self.merge_detection_stats = {
            "reachable": 0,  # merge commit / fast-forward (tip reachable from main)
            "patch_equivalent": 0,  # rebase / cherry-pick / single-commit squash (git cherry)
            "squash_diff": 0,  # multi-commit squash (combined patch-id exact match)
        }
        self._stats_lock = Lock()  # Thread safety for stats access

        logger.debug("Merge detector initialized")

    def _get_repo(self):
        """Get a thread-safe git.Repo instance.

        Creates a new repo instance for each call to ensure thread safety.
        GitPython repos are lightweight - they don't clone, just open the existing repo.

        Returns:
            git.Repo: A fresh repository instance
        """
        return git.Repo(self.repo_path)

    def _check_cache(self, key: str) -> tuple[bool, bool]:
        """Thread-safe cache check. Returns (found, value)."""
        with self._cache_lock:
            if key in self._merge_status_cache:
                return (True, self._merge_status_cache[key])
            return (False, False)

    def _set_in_cache(self, key: str, value: bool):
        """Thread-safe cache write."""
        with self._cache_lock:
            self._merge_status_cache[key] = value

    def invalidate(self) -> None:
        """Discard branch-dependent memos before an explicit refresh."""
        with self._cache_lock:
            self._merge_status_cache.clear()
            self._main_branch_sha_cache.clear()
        with self._squash_lock:
            self._likely_squash_merged.clear()
        with self._partial_lock:
            self._partial_merge.clear()
        with self._unstarted_lock:
            self._unstarted_unverifiable.clear()
        with self._remote_history_lock:
            self._remote_history_unverifiable.clear()
        with self._merge_info_lock:
            self._merge_detection_info.clear()
        with self._merged_refs_lock:
            self._merged_refs.clear()
        with self._first_parent_lock:
            self._main_first_parent.clear()
        with self._batch_patch_lock:
            self._batch_patch_windows.clear()

    def _increment_stat(self, method: str):
        """Thread-safe stats increment."""
        with self._stats_lock:
            self.merge_detection_stats[method] += 1

    def _default_merge_detection_info(self, method: str = "not_checked") -> dict[str, Any]:
        """Return a stable, JSON-friendly merge-detection info object."""
        return {
            "merged": False,
            "method": method,
            "confidence": "none",
            "matched_commit": None,
            "searched_commits": 0,
            "scan_limit": None,
            "truncated": False,
        }

    def _set_merge_detection_info(self, branch_name: str, info: dict[str, Any]) -> None:
        """Record structured merge-detection info for later display/JSON output."""
        with self._merge_info_lock:
            self._merge_detection_info[branch_name] = info

    def get_merge_detection_info(self, branch_name: str) -> dict[str, Any]:
        """Return structured merge-detection info for a branch."""
        with self._merge_info_lock:
            return dict(
                self._merge_detection_info.get(branch_name, self._default_merge_detection_info())
            )

    def validate_exact_squash_match(
        self,
        branch_name: str,
        main_branch: str,
        matched_commit: str,
    ) -> bool:
        """Revalidate one previously discovered exact squash match directly.

        The normal discovery scan is deliberately bounded. Once an exact match is
        known, destructive revalidation should not lose it merely because main grew
        past that window: verify the same commit is still on main and still has the
        branch's combined stable patch-id.
        """
        try:
            repo = self._get_repo()
            rev = self.refs.resolve(branch_name, repo, refresh=True)
            main_rev = self.refs.resolve(main_branch, repo)
            main_tip = repo.commit(main_rev)
            matched = repo.commit(matched_commit)
            if not repo.is_ancestor(matched, main_tip):
                logger.debug(
                    f"[squash-proof] Stored match {matched.hexsha[:7]} is no longer on "
                    f"{main_branch}"
                )
                return False

            merge_bases = repo.merge_base(main_rev, rev)
            if not merge_bases:
                return False
            branch_diff = repo.git.diff(
                "--no-ext-diff",
                "--no-color",
                f"{merge_bases[0].hexsha}..{rev}",
                "--",
            )
            branch_patch_id = self._patch_id_for_diff(branch_diff)
            matched_patch_id = self._patch_id_for_diff(self._commit_diff(repo, matched.hexsha))
            if not branch_patch_id or branch_patch_id != matched_patch_id:
                logger.debug(
                    f"[squash-proof] Stored match {matched.hexsha[:7]} no longer matches "
                    f"{branch_name}"
                )
                return False

            self._set_merge_detection_info(
                branch_name,
                {
                    "merged": True,
                    "method": "squash_patch_id",
                    "confidence": "exact",
                    "matched_commit": matched.hexsha,
                    "searched_commits": 1,
                    "scan_limit": None,
                    "truncated": False,
                },
            )
            logger.debug(f"[squash-proof] Revalidated {branch_name} against {matched.hexsha[:7]}")
            return True
        except (*GIT_ERRORS, ValueError) as error:
            logger.debug(f"[squash-proof] Could not revalidate {branch_name}: {error}")
            return False

    def _get_squash_scan_limit(self) -> int:
        """Return the maximum number of first-parent main commits to scan for squash matches."""
        try:
            return max(1, int(self.config.get("squash_scan_limit", 500)))
        except (TypeError, ValueError):
            return 500

    def _patch_id_for_diff(self, diff: str) -> str | None:
        """Return git's stable, whitespace-preserving patch-id for a diff, or None.

        `--verbatim` (git >= 2.39, implies `--stable`) keeps whitespace. The default
        strips it from every line, so re-indenting code inside a file the branch
        adds hashes identically to the squash commit that predates the re-indent.
        On older git the option is rejected and this returns None, which disables
        squash detection rather than risking that false "merged".
        """
        if not diff.strip():
            return None
        # GitPython's repo.git.diff/show strips the trailing newline, whereas
        # `git log -p | git patch-id --verbatim` preserves it. Normalize so both
        # paths produce identical `--verbatim` patch-ids.
        if not diff.endswith("\n"):
            diff = f"{diff}\n"

        try:
            result = subprocess.run(
                ["git", "patch-id", "--verbatim"],
                cwd=self.repo_path,
                input=diff,
                text=True,
                capture_output=True,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as e:
            logger.debug(f"[patch-id] Error running git patch-id: {e}")
            return None

        if result.returncode != 0:
            logger.debug(f"[patch-id] git patch-id failed: {result.stderr.strip()}")
            return None

        output = result.stdout.strip()
        if not output:
            return None
        return output.split()[0]

    def _commit_diff(self, repo, commit_sha: str) -> str:
        """Return a commit's diff using the flags squash detection compares on.

        No `--ignore-space-change` / `--ignore-blank-lines`: they drop whitespace-only
        hunks, so a later re-indent (a behavior change in Python or YAML) would vanish
        and the branch would exact-match the squash commit. See `_patch_id_for_diff`.
        """
        return repo.git.show(
            commit_sha,
            "--no-color",
            "--format=",
        )

    def _batch_patch_ids_for_log(self, log_args: list[str]) -> dict[str, str] | None:
        """Run one `git log -p | git patch-id --verbatim` pipeline -> {commit_sha: patch_id}."""
        log_proc: subprocess.Popen[bytes] | None = None
        patch_proc: subprocess.Popen[bytes] | None = None
        try:
            log_proc = subprocess.Popen(
                ["git", "log", "--no-ext-diff", "--no-color", "-p", *log_args],
                cwd=self.repo_path,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )
            patch_proc = subprocess.Popen(
                ["git", "patch-id", "--verbatim"],
                cwd=self.repo_path,
                stdin=log_proc.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            if log_proc.stdout is not None:
                log_proc.stdout.close()
            stdout_bytes, _ = patch_proc.communicate()
            log_proc.wait()
            if patch_proc.returncode != 0 or log_proc.returncode != 0:
                return None
            result: dict[str, str] = {}
            for line in stdout_bytes.decode("utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 2:
                    patch_id, commit_sha = parts[0], parts[1]
                    result[commit_sha] = patch_id
            return result
        except (OSError, subprocess.SubprocessError) as e:
            logger.debug(f"[patch-id] Batched pipeline failed: {e}")
            return None
        finally:
            for proc in (patch_proc, log_proc):
                if proc is not None and proc.poll() is None:
                    proc.kill()
                    proc.wait()

    def _ensure_main_patch_ids(self, repo, main_rev: str, scan_limit: int) -> bool:
        """Populate verbatim patch-ids for main's first-parent window once (single-flight)."""
        try:
            main_sha = repo.commit(main_rev).hexsha
        except GIT_ERRORS:
            return False

        key = (main_sha, scan_limit)
        with self._batch_patch_lock:
            if key in self._batch_patch_windows:
                return True
            batched = self._batch_patch_ids_for_log(
                ["--first-parent", f"-n{scan_limit}", main_sha, "--"]
            )
            if batched is None:
                return False
            self._main_commit_patch_ids.update(batched)
            self._batch_patch_windows.add(key)
            return True

    def _merged_refs_for_main(self, repo, main_rev: str) -> set[str] | None:
        """Return all local and selected-remote full refs reachable from main (single-flight)."""
        try:
            main_sha = repo.commit(main_rev).hexsha
        except GIT_ERRORS:
            return None

        with self._merged_refs_lock:
            cached = self._merged_refs.get(main_sha)
            if cached is not None:
                return cached
            try:
                output = repo.git.for_each_ref(
                    f"--merged={main_sha}",
                    "--format=%(refname)",
                    "refs/heads",
                    f"refs/remotes/{self.refs.remote_name}",
                )
            except GIT_ERRORS:
                return None
            if not isinstance(output, str):
                return None
            refs = {line.strip() for line in output.splitlines() if line.strip()}
            self._merged_refs[main_sha] = refs
            return refs

    def _main_commit_signature(self, repo, commit_sha: str) -> tuple[str | None, int]:
        """Return (patch-id, diff length) for a commit on main, computed once per run.

        The length is kept so the advisory similarity pass can rule a commit out
        without fetching its diff text again: `branch_diff in commit_diff` requires
        the commit diff to be at least as long as the branch diff, and the >0.9
        similarity ratio caps how much longer it can be. That narrows hundreds of
        candidates down to the handful worth reading.

        A commit that cannot be read is memoised as unusable rather than retried.
        """
        with self._signature_lock:
            cached = self._main_commit_signatures.get(commit_sha)
        if cached is not None:
            return cached

        try:
            diff = self._commit_diff(repo, commit_sha)
            signature: tuple[str | None, int] = (self._patch_id_for_diff(diff), len(diff))
        except GIT_ERRORS as e:
            logger.debug(f"[squash-patch-id] Error reading {commit_sha[:7]}: {e}")
            signature = (None, -1)

        with self._signature_lock:
            self._main_commit_signatures[commit_sha] = signature
        return signature

    def _get_main_branch_sha(self, main_branch: str) -> str:
        """Get the current SHA of the main branch."""
        try:
            repo = self._get_repo()
            main_rev = self.refs.resolve(main_branch, repo)
            return repo.commit(main_rev).hexsha
        except GIT_ERRORS as e:
            logger.debug(f"Error getting main branch SHA: {e}")
            return ""

    def _invalidate_cache_if_needed(self, main_branch: str):
        """Invalidate cache if main branch has changed."""
        current_sha = self._get_main_branch_sha(main_branch)
        if not current_sha:
            return

        with self._cache_lock:
            cached_sha = self._main_branch_sha_cache.get(main_branch)
            changed = bool(cached_sha and cached_sha != current_sha)
            if changed and cached_sha is not None:
                # Main branch has changed, invalidate all cached merge statuses
                logger.debug(
                    f"Main branch {main_branch} changed ({cached_sha[:7]} -> {current_sha[:7]}), invalidating cache"
                )
                self._merge_status_cache.clear()
            # Update cached SHA
            self._main_branch_sha_cache[main_branch] = current_sha

        if changed:
            with self._squash_lock:
                self._likely_squash_merged.clear()
            with self._partial_lock:
                self._partial_merge.clear()
            with self._merge_info_lock:
                self._merge_detection_info.clear()

    def is_tag(self, ref_name: str) -> bool:
        """Check if a reference is a tag."""
        try:
            repo = self._get_repo()
            # Strip refs/tags/ prefix if present
            tag_name = ref_name.replace("refs/tags/", "")
            return tag_name in [tag.name for tag in repo.tags]
        except GIT_ERRORS as e:
            logger.debug(f"Error checking if {ref_name} is a tag: {e}")
            return False

    def get_merge_stats(self) -> str:
        """Get a summary of which methods detected merges."""
        with self._stats_lock:
            snapshot = dict(self.merge_detection_stats)
        total = sum(snapshot.values())
        if total == 0:
            return "No merges detected"

        stats = []
        method_names = {
            "reachable": "Reachable (merge/fast-forward)",
            "patch_equivalent": "Patch-equivalent (rebase/cherry-pick/squash)",
            "squash_diff": "Squash (combined patch-id)",
        }

        for method, count in snapshot.items():
            if count > 0:
                stats.append(f"{method_names[method]}: {count}")

        return f"Merges detected by: {', '.join(stats)}"

    def is_branch_merged(
        self, branch_name: str, main_branch: str, force_refresh: bool = False
    ) -> bool:
        """Check if a branch is merged using multiple methods, ordered by speed.

        Args:
            branch_name: Branch to check
            main_branch: Branch it should be merged into
            force_refresh: Recompute even if memoised. The memo is only invalidated
                when *main* moves, so it can outlive changes to the branch itself;
                pass True before acting destructively on the answer.
        """
        # A branch cannot be merged into itself
        if branch_name == main_branch:
            logger.debug(f"Skipping merge check: {branch_name} is the main branch")
            return False

        # Invalidate cache if main branch has changed
        self._invalidate_cache_if_needed(main_branch)

        # Check cache first (thread-safe)
        cache_key = f"{branch_name}:{main_branch}"
        if not force_refresh:
            found, value = self._check_cache(cache_key)
            if found:
                return value

        self._set_merge_detection_info(branch_name, self._default_merge_detection_info("none"))
        with self._squash_lock:
            self._likely_squash_merged.discard(branch_name)
        with self._partial_lock:
            self._partial_merge.pop(branch_name, None)

        try:
            # Skip only when the name is a pure tag (not a local or remote branch).
            # Refs are fully qualified below, so a branch sharing a name with a tag
            # (e.g. `v1.0`) is resolved as a branch rather than shadowed or skipped.
            if not (
                self.refs.has_local(branch_name) or self.refs.has_remote(branch_name)
            ) and self.is_tag(branch_name):
                logger.debug(f"Skipping tag: {branch_name}")
                self._set_merge_detection_info(
                    branch_name, self._default_merge_detection_info("tag")
                )
                self._set_in_cache(cache_key, False)
                return False

            # Try each detection method in order (cheapest first)
            methods = [
                self._check_reachable,  # merge commit / fast-forward (single is-ancestor)
                self._check_patch_equivalent,  # rebase / cherry-pick / single squash (git cherry)
                self._check_squash_merge,  # multi-commit squash via combined patch-id (last resort)
            ]

            for method in methods:
                result = method(branch_name, main_branch)
                if result:
                    self._set_in_cache(cache_key, True)
                    return True

            self._set_in_cache(cache_key, False)
            return False
        except Exception as e:  # noqa: BLE001 - last-resort safety net
            # Deliberately broad: the individual detection methods already narrow
            # their own git failures, so anything reaching here is unexpected. Report
            # "not merged" rather than propagating - an unexpected failure must never
            # mark a branch deletable, nor abort analysis of the remaining branches.
            logger.debug(f"Error checking if branch is merged: {e}")
            info = self._default_merge_detection_info("error")
            info["error"] = str(e)
            self._set_merge_detection_info(branch_name, info)
            self._set_in_cache(cache_key, False)
            return False

    def _is_on_main_first_parent(self, repo, main_branch: str, rev: str) -> bool:
        """Whether ``rev`` sits on main's first-parent line.

        Main's first-parent line is the sequence of positions the main ref has held,
        so a branch cut from main points somewhere on it. A branch merged with a merge
        commit does not: its tip is that merge's *second* parent, reachable from main
        but off the line. That is what separates "never started" from "merged with a
        merge commit" when neither has commits of its own.

        A fast-forward merge does land on the line, which is exactly why it stays
        indistinguishable from never-started - see :meth:`is_unstarted_branch`.
        """
        main_sha = repo.rev_parse(main_branch).hexsha
        with self._first_parent_lock:
            cached = self._main_first_parent.get(main_sha)
            if cached is None:
                cached = set(repo.git.rev_list("--first-parent", main_branch, "--").split())
                self._main_first_parent[main_sha] = cached
        return repo.rev_parse(rev).hexsha in cached

    def is_unstarted_branch(self, branch_name: str, main_branch: str) -> bool:
        """Whether the branch was created from main and never moved since.

        Such a branch trivially satisfies the reachability check in
        :meth:`_check_reachable` - its tip *is* an ancestor of main - so without this
        distinction it is reported as merged, asserting a merge that never happened.
        Callers use it to classify the branch as :attr:`BranchStatus.UNSTARTED`.

        Zero unique commits (``git rev-list --count <main>..<branch> == 0``) is
        necessary but *not* sufficient: a fast-forward-merged branch also has none,
        because its commits became main's. Refs alone cannot separate the two - after
        a fast-forward there is no merge commit and no record that those commits ever
        belonged to the branch. The reflog is that record, and it is the only local
        evidence which distinguishes them::

            feature/done        (ff-merged)   commit: work
                                              branch: Created from HEAD
            feature/not-started (unstarted)   branch: Created from HEAD

        So this requires *positive* proof: exactly one reflog entry, and that entry a
        creation. Anything else - a commit, reset, rebase, or a reflog that is missing,
        expired, or disabled - returns False and leaves the branch to the ordinary
        merge detection. Being wrong in that direction only over-reports "merged",
        which the existing deletion guards already re-verify; being wrong in the other
        direction would hide a genuinely merged branch behind a label that is never a
        cleanup candidate.

        A **remote-only** branch has no local reflog at all - ``git reflog show
        origin/foo`` records this clone's *fetches*, not the branch's own history - so
        the branch name's provenance cannot be proved. A tip off main's first-parent
        line is still reported merged because reachability proves its content entered
        main through a merge commit, but it is recorded by
        :meth:`remote_history_is_unverifiable` so callers do not overstate that the
        branch name itself existed at the time. A tip on the first-parent line remains
        the more conservative UNSTARTED case because never-started and fast-forward-
        merged are indistinguishable there.
        """
        if branch_name == main_branch:
            return False

        with self._unstarted_lock:
            self._unstarted_unverifiable.discard(branch_name)
        with self._remote_history_lock:
            self._remote_history_unverifiable.discard(branch_name)

        try:
            repo = self._get_repo()
            rev = self.refs.resolve(branch_name, repo)
            main_rev = self.refs.resolve(main_branch, repo)
            merged_refs = self._merged_refs_for_main(repo, main_rev)
            if merged_refs is not None:
                if rev not in merged_refs:
                    return False
            else:
                count = repo.git.rev_list("--count", f"{main_rev}..{rev}", "--").strip()
                if int(count) != 0:
                    return False

            if self.refs.is_remote_only(branch_name, repo):
                # Content reachability does not prove when the branch *name* was
                # created. Record that uncertainty for both outcomes below.
                with self._remote_history_lock:
                    self._remote_history_unverifiable.add(branch_name)

                # Off main's first-parent line means a merge commit put the content
                # there. Report that reachability result as merged, while the note
                # above keeps branch-name provenance explicitly uncertain.
                if not self._is_on_main_first_parent(repo, main_rev, rev):
                    logger.debug(
                        f"[unstarted] {branch_name} is remote-only but off main's "
                        "first-parent line; its tip reached main via a merge commit, "
                        "but branch-name history is unavailable"
                    )
                    return False

                logger.debug(
                    f"[unstarted] {branch_name} is remote-only with no unique commits "
                    "on main's first-parent line; never-started and fast-forward-merged "
                    "are indistinguishable here"
                )
                with self._unstarted_lock:
                    self._unstarted_unverifiable.add(branch_name)
                return True

            # %gs is the reflog subject, newest first.
            reflog = repo.git.reflog("show", "--format=%gs", rev, "--").strip()
            remote_names = [remote.name for remote in repo.remotes]
        except (*GIT_ERRORS, ValueError) as e:
            logger.debug(f"[unstarted] Error for {branch_name}: {e}")
            return False

        entries = [line for line in reflog.splitlines() if line.strip()]
        prefix = "branch: Created from "
        if len(entries) != 1 or not entries[0].startswith(prefix):
            return False

        # A branch checked out from a remote-tracking ref (`git checkout feat` to
        # review a PR records "Created from refs/remotes/origin/feat") carries someone
        # else's history, so one creation entry proves nothing about whether work
        # happened on it. After that PR merges it would otherwise read UNSTARTED and
        # never be offered for cleanup. Fall back to ordinary merge detection.
        source = entries[0][len(prefix) :].strip()
        if source.startswith("refs/remotes/") or any(
            source.startswith(f"{name}/") for name in remote_names
        ):
            logger.debug(f"[unstarted] {branch_name} was created from remote ref {source}")
            return False

        logger.debug(f"[unstarted] {branch_name} was created from main and never moved")
        return True

    def unstarted_is_unverifiable(self, branch_name: str) -> bool:
        """Whether an UNSTARTED verdict rests on zero unique commits alone.

        True only for remote-only branches, where no local reflog exists to separate
        "never committed to" from "fast-forward merged". Only meaningful after
        :meth:`is_unstarted_branch` has run for the branch.
        """
        with self._unstarted_lock:
            return branch_name in self._unstarted_unverifiable

    def remote_history_is_unverifiable(self, branch_name: str) -> bool:
        """Whether a zero-unique-commit remote ref lacks branch-name provenance."""
        with self._remote_history_lock:
            return branch_name in self._remote_history_unverifiable

    def _check_reachable(self, branch_name: str, main_branch: str) -> bool:
        """Reachability: the branch tip is an ancestor of main.

        Covers ordinary merge commits (``--no-ff``) and fast-forward merges - in both
        the branch's commits are reachable from main. This is the canonical
        ``git merge-base --is-ancestor`` check.
        """
        logger.debug("[reachable] Checking if branch tip is an ancestor of main...")
        try:
            repo = self._get_repo()
            rev = self.refs.resolve(branch_name, repo)
            main_rev = self.refs.resolve(main_branch, repo)
            merged_refs = self._merged_refs_for_main(repo, main_rev)
            if merged_refs is not None:
                is_reachable = rev in merged_refs
                state = self.refs.snapshot(repo).get(branch_name)
                branch_tip_sha = state.tip_sha if state is not None else repo.commit(rev).hexsha
            else:
                branch_tip = repo.commit(rev)
                main_tip = repo.commit(main_rev)
                is_reachable = repo.is_ancestor(branch_tip, main_tip)
                branch_tip_sha = branch_tip.hexsha
            if is_reachable:
                logger.debug(f"[reachable] {branch_name} tip is reachable from {main_branch}")
                self._set_merge_detection_info(
                    branch_name,
                    {
                        "merged": True,
                        "method": "reachable",
                        "confidence": "exact",
                        "matched_commit": branch_tip_sha,
                        "searched_commits": 0,
                        "scan_limit": None,
                        "truncated": False,
                    },
                )
                self._increment_stat("reachable")
                return True
        except GIT_ERRORS as e:
            logger.debug(f"[reachable] Error: {e}")

        return False

    def _check_patch_equivalent(self, branch_name: str, main_branch: str) -> bool:
        """Patch-equivalence via ``git cherry``: every commit unique to the branch has
        a patch-identical commit already in main.

        Covers rebase-merges, cherry-picks, and single-commit squashes - cases where
        the branch's work lives in main under different SHAs. Uses git's patch-id,
        which is robust to differing SHAs, parents, and commit metadata (far more
        reliable than matching merge-commit message text).
        """
        logger.debug("[patch-equivalent] Checking via git cherry (patch-id)...")
        try:
            repo = self._get_repo()
            main_rev = self.refs.resolve(main_branch, repo)
            rev = self.refs.resolve(branch_name, repo)

            # `git cherry` silently skips merge commits (--no-merges). If the branch
            # contains merge commits (which may carry conflict resolutions or manual
            # edits), do not accept git cherry as merge proof.
            merge_count = int(
                repo.git.rev_list("--merges", "--count", f"{main_rev}..{rev}", "--").strip()
            )
            if merge_count > 0:
                logger.debug(
                    f"[patch-equivalent] Skipping git cherry for {branch_name}: "
                    f"{merge_count} merge commit(s) in range"
                )
                return False

            # `git cherry <upstream> <head>`: one line per commit in head not reachable
            # from upstream, prefixed '-' (a patch-equivalent commit exists in upstream)
            # or '+' (no equivalent). All '-' => every unique commit is already applied.
            output = repo.git.cherry(main_rev, rev).strip()
            if not output:
                # No commits unique to the branch - the reachable case, which is owned
                # by _check_reachable. Don't double-count it here.
                return False
            lines = [line for line in output.splitlines() if line.strip()]
            if lines and all(line.startswith("-") for line in lines):
                # `git cherry` strips all whitespace when hashing patches, so a
                # whitespace-only behavioral change (e.g. Python/YAML re-indent) can
                # falsely match. Confirm each commit's whitespace-preserving
                # `--verbatim` patch-id exists in main before declaring MERGED.
                branch_shas = [line.split()[1] for line in lines if len(line.split()) >= 2]
                if not self._verify_commits_verbatim_in_main(repo, branch_shas, main_rev, rev):
                    logger.debug(
                        f"[patch-equivalent] git cherry matched {branch_name}, but "
                        "verbatim patch-ids did not match (whitespace difference); not merged"
                    )
                    return False

                logger.debug(
                    f"[patch-equivalent] all {len(lines)} unique commit(s) of "
                    f"{branch_name} are applied to {main_branch}"
                )
                self._set_merge_detection_info(
                    branch_name,
                    {
                        "merged": True,
                        "method": "patch_equivalent",
                        "confidence": "exact",
                        "matched_commit": None,
                        "searched_commits": len(lines),
                        "scan_limit": None,
                        "truncated": False,
                    },
                )
                self._increment_stat("patch_equivalent")
                return True

            # Not all applied - so not merged, and the branch falls through to the
            # squash check. But `git cherry` has already told us *how much* landed,
            # and a mix of '-' and '+' is exactly the orphaned-commit case: the work
            # reached main and one commit was left behind. Recording it here is free;
            # recomputing it later would mean running `git cherry` a second time.
            landed = sum(1 for line in lines if line.startswith("-"))
            if landed:
                logger.debug(
                    f"[patch-equivalent] {branch_name}: {landed}/{len(lines)} unique "
                    f"commit(s) applied to {main_branch} - partial, not merged"
                )
                with self._partial_lock:
                    self._partial_merge[branch_name] = (landed, len(lines))
        except (*GIT_ERRORS, ValueError) as e:
            logger.debug(f"[patch-equivalent] Error: {e}")

        return False

    def _verify_commits_verbatim_in_main(
        self, repo, branch_shas: list[str], main_rev: str, rev: str
    ) -> bool:
        """Confirm every non-empty branch commit has a verbatim patch-id match in main."""
        if not branch_shas:
            return False

        needed_ids: set[str] = set()
        for sha in branch_shas:
            diff = self._commit_diff(repo, sha)
            if not diff.strip():
                continue
            patch_id = self._patch_id_for_diff(diff)
            if not patch_id:
                return False
            needed_ids.add(patch_id)

        if not needed_ids:
            return True

        merge_bases = repo.merge_base(main_rev, rev)
        if not merge_bases:
            return False
        base_sha = merge_bases[0].hexsha

        scan_limit = max(self._get_squash_scan_limit(), 2000)
        batched = self._batch_patch_ids_for_log(
            ["--no-merges", f"-n{scan_limit}", f"{base_sha}..{main_rev}", "--"]
        )
        if batched is not None:
            available_ids = set(batched.values())
            return needed_ids.issubset(available_ids)

        rev_list = repo.git.rev_list(
            "--no-merges",
            f"--max-count={scan_limit}",
            f"{base_sha}..{main_rev}",
            "--",
        ).strip()
        for main_sha in rev_list.splitlines():
            main_sha = main_sha.strip()
            if not main_sha:
                continue
            commit_patch_id, _ = self._main_commit_signature(repo, main_sha)
            if commit_patch_id and commit_patch_id in needed_ids:
                needed_ids.discard(commit_patch_id)
                if not needed_ids:
                    return True

        return False

    def _check_squash_merge(self, branch_name: str, main_branch: str) -> bool:
        """Last resort: detect a multi-commit squash merge by combined patch-id.

        A squash merge collapses N branch commits into a single commit on main, so it
        has no per-commit patch-id match (``git cherry`` misses it). Compare the
        branch's combined patch-id against first-parent commits on main since the
        branch fork point, capped by ``squash_scan_limit`` (default: 500).

        Fuzzy/high-similarity matches are advisory only, never treated as merged.
        """
        logger.debug("[squash-patch-id] Checking for multi-commit squash merge...")
        scan_limit = self._get_squash_scan_limit()
        try:
            repo = self._get_repo()
            rev = self.refs.resolve(branch_name, repo)
            main_rev = self.refs.resolve(main_branch, repo)

            merge_bases = repo.merge_base(main_rev, rev)
            if not merge_bases:
                return False
            base_sha = merge_bases[0].hexsha

            branch_diff = repo.git.diff(
                "--no-ext-diff",
                "--no-color",
                f"{base_sha}..{rev}",
                "--",
            )
            if not branch_diff:
                return False

            branch_patch_id = self._patch_id_for_diff(branch_diff)
            if not branch_patch_id:
                return False

            rev_list = repo.git.rev_list(
                "--first-parent",
                f"--max-count={scan_limit + 1}",
                f"{base_sha}..{main_rev}",
                "--",
            ).strip()
            candidate_shas = [line for line in rev_list.splitlines() if line.strip()]
            truncated = len(candidate_shas) > scan_limit
            candidate_shas = candidate_shas[:scan_limit]

            advisory_info: dict[str, Any] | None = None

            # Pass 1 - exact patch-id match. Pre-populate main's first-parent patch-ids
            # in a single `git log -p | git patch-id --verbatim` pipeline so all branches
            # share one O(1)-lookup table instead of spawning 500x2 subprocesses each.
            use_batched = self._ensure_main_patch_ids(repo, main_rev, scan_limit)
            for searched_count, commit_sha in enumerate(candidate_shas, start=1):
                if use_batched:
                    commit_patch_id = self._main_commit_patch_ids.get(commit_sha)
                else:
                    commit_patch_id, _ = self._main_commit_signature(repo, commit_sha)
                if commit_patch_id and branch_patch_id == commit_patch_id:
                    logger.debug(f"[squash-patch-id] Found squash merge in commit {commit_sha[:7]}")
                    self._set_merge_detection_info(
                        branch_name,
                        {
                            "merged": True,
                            "method": "squash_patch_id",
                            "confidence": "exact",
                            "matched_commit": commit_sha,
                            "searched_commits": searched_count,
                            "scan_limit": scan_limit,
                            "truncated": truncated,
                        },
                    )
                    self._increment_stat("squash_diff")
                    return True

            # Pass 2 - advisory similarity, only reached when nothing matched exactly.
            # Containment requires len(commit_diff) >= len(branch_diff), and the >0.9
            # ratio requires len(commit_diff) < len(branch_diff) / 0.9, so only commits
            # whose memoised length falls in that band need their diff text read.
            if len(branch_diff) > 200:
                min_len = len(branch_diff)
                max_len = len(branch_diff) / 0.9
                for searched_count, commit_sha in enumerate(candidate_shas, start=1):
                    _, diff_len = self._main_commit_signature(repo, commit_sha)
                    if not min_len <= diff_len < max_len:
                        continue
                    try:
                        commit_diff = self._commit_diff(repo, commit_sha)
                    except GIT_ERRORS as e:
                        logger.debug(f"[squash-patch-id] Error processing {commit_sha[:7]}: {e}")
                        continue

                    if branch_diff not in commit_diff:
                        continue
                    similarity = len(branch_diff) / len(commit_diff)
                    if similarity > 0.9:
                        advisory_info = {
                            "merged": False,
                            "method": "squash_similarity",
                            "confidence": "advisory",
                            "matched_commit": commit_sha,
                            "searched_commits": searched_count,
                            "scan_limit": scan_limit,
                            "truncated": truncated,
                            "similarity": round(similarity, 4),
                        }
                        logger.debug(
                            f"[squash-patch-id] Possible squash merge for {branch_name} "
                            f"in commit {commit_sha[:7]} ({similarity:.1%} similarity)"
                        )

            if advisory_info:
                with self._squash_lock:
                    self._likely_squash_merged.add(branch_name)
                self._set_merge_detection_info(branch_name, advisory_info)
            elif candidate_shas or truncated:
                self._set_merge_detection_info(
                    branch_name,
                    {
                        "merged": False,
                        "method": "squash_patch_id",
                        "confidence": "none",
                        "matched_commit": None,
                        "searched_commits": len(candidate_shas),
                        "scan_limit": scan_limit,
                        "truncated": truncated,
                    },
                )
        except git.exc.GitCommandError as e:
            logger.debug(f"[squash-patch-id] Error checking squash merge: {e}")

        return False

    def is_likely_squash_merged(self, branch_name: str) -> bool:
        """Whether a branch looked squash-merged by fuzzy similarity but was not
        confirmed merged by any reliable method. Advisory only - never deletable.
        """
        with self._squash_lock:
            return branch_name in self._likely_squash_merged

    def get_partial_merge(self, branch_name: str) -> tuple[int, int] | None:
        """``(landed, total)`` unique commits when some - but not all - of the branch
        is already in main, else None.

        Only populated when ``landed > 0``: a branch with nothing applied is just an
        ordinary unmerged branch, which is the normal state of anything in progress
        and would put a note on every active branch.
        """
        with self._partial_lock:
            return self._partial_merge.get(branch_name)
