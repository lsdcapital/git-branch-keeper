"""Shared undo/restore helpers for deleted branches."""

from __future__ import annotations

import re

import git

from git_branch_keeper.exceptions import GIT_ERRORS
from git_branch_keeper.services.deletion_journal import DeletionJournal

_SHA_RE = re.compile(r"^[0-9a-fA-F]{40}$")
_ZERO_OID = "0" * 40


def _local_branch_names(repo: git.Repo) -> list[str]:
    return [head.name for head in repo.heads]


def pick_entry(deletions: list[dict], repo: git.Repo, target: str | None = None) -> dict | None:
    """Pick the journal entry to restore.

    With a target branch name, returns its most recent deletion entry.
    Without one, returns the most recent deletion whose branch does not
    currently exist locally (so repeated undo walks back through history).
    """
    existing = set(_local_branch_names(repo))
    for entry in reversed(deletions):
        if target is not None:
            if entry["branch"] == target:
                return entry
        elif entry["branch"] not in existing:
            return entry
    return None


def pick_latest_batch(deletions: list[dict], repo: git.Repo) -> list[dict]:
    """Pick the latest deletion batch with at least one missing local branch.

    Returns entries in original deletion order so restored branch creation is
    deterministic. Entries whose branches already exist locally are skipped,
    and duplicate branch names within a batch are deduplicated (keeping latest).
    Legacy entries without a ``batch_id`` are returned as a single-entry batch.
    """
    existing = set(_local_branch_names(repo))

    latest_entry: dict | None = None
    for entry in reversed(deletions):
        if entry["branch"] in existing:
            continue
        latest_entry = entry
        break

    if latest_entry is None:
        return []

    latest_batch_id = latest_entry.get("batch_id")
    if latest_batch_id is None:
        return [latest_entry]

    # Deduplicate by branch name, keeping the latest occurrence while preserving order.
    matching = [
        entry
        for entry in deletions
        if entry.get("batch_id") == latest_batch_id and entry["branch"] not in existing
    ]
    deduped: dict[str, dict] = {}
    for entry in matching:
        deduped[entry["branch"]] = entry
    return list(deduped.values())


def restore_entries(
    repo_path: str,
    entries: list[dict],
    journal: DeletionJournal,
    include_remote: bool = False,
) -> tuple[list[str], list[tuple[str, str]]]:
    """Restore multiple deletion journal entries.

    Returns:
        Tuple of (restored_branch_names, failed_items). failed_items contains
        tuples of (branch_name, error_message).
    """
    restored = []
    failed = []

    for entry in entries:
        success, error = restore_entry(repo_path, entry, journal, include_remote=include_remote)
        if success:
            restored.append(entry["branch"])
        else:
            failed.append((entry["branch"], error or "Unknown error"))

    return restored, failed


def restore_entry(
    repo_path: str, entry: dict, journal: DeletionJournal, include_remote: bool = False
) -> tuple[bool, str | None]:
    """Restore a branch from a journal entry.

    Returns:
        Tuple of (success, error_message). error_message is None on success.
    """
    branch_name = entry.get("branch")
    sha = entry.get("sha")
    if not isinstance(branch_name, str) or not branch_name:
        return False, "Invalid journal entry: missing branch name"
    if not isinstance(sha, str) or not _SHA_RE.match(sha):
        return False, f"Invalid commit SHA in journal entry: {sha!r}"
    if branch_name.startswith(("-", "refs/")):
        return False, f"Refusing to restore unsafe branch name: {branch_name}"

    try:
        repo = git.Repo(repo_path, search_parent_directories=True)
    except GIT_ERRORS as e:
        return False, f"Could not open repository: {e}"

    try:
        try:
            repo.git.check_ref_format("--branch", branch_name)
        except GIT_ERRORS as e:
            return False, f"Invalid branch name {branch_name!r}: {e}"

        had_local = entry.get("had_local", True)
        if had_local and branch_name in _local_branch_names(repo):
            return False, f"Branch {branch_name} already exists locally"

        if not had_local and not (include_remote and entry.get("remote_deleted")):
            return False, (
                f"Branch {branch_name} was remote-only; pass remote restore to push it back"
            )

        try:
            # cat-file -e verifies the object actually exists in the object database
            # (GitPython's repo.commit() creates lazy objects without checking)
            repo.git.cat_file("-e", f"{sha}^{{commit}}")
        except GIT_ERRORS:
            return False, (
                f"Commit {sha[:12]} no longer exists in this repository "
                "(it may have been garbage-collected)"
            )

        if had_local:
            try:
                # Atomic compare-and-create against zero OID: works with packed refs &
                # reftable, writes a reflog entry, and never overwrites an existing ref.
                repo.git.update_ref(
                    "--create-reflog",
                    "-m",
                    "git-branch-keeper undo",
                    f"refs/heads/{branch_name}",
                    sha,
                    _ZERO_OID,
                )
            except (*GIT_ERRORS, OSError) as e:
                return False, f"Could not recreate branch: {e}"

        if include_remote and entry.get("remote_deleted"):
            remote_name = entry.get("remote", "origin")
            try:
                # `--force-with-lease=refs/heads/<branch>:` requires the remote ref to be
                # absent, so undo never overwrites a branch someone recreated.
                repo.git.push(
                    f"--force-with-lease=refs/heads/{branch_name}:",
                    "--",
                    remote_name,
                    f"{sha}:refs/heads/{branch_name}",
                )
            except GIT_ERRORS as e:
                if had_local:
                    journal.record_restore(branch_name, sha, batch_id=entry.get("batch_id"))
                    return False, f"Branch restored locally, but remote push failed: {e}"
                return False, f"Could not restore remote branch: {e}"

        journal.record_restore(branch_name, sha, batch_id=entry.get("batch_id"))
        return True, None
    finally:
        repo.close()
