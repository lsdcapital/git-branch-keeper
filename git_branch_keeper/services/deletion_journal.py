"""Deletion journal - records every deleted branch so deletions are recoverable.

Every branch deletion appends a JSON line to ~/.git-branch-keeper/deletions.jsonl
containing the branch's tip SHA. As long as the commit object still exists
(git keeps unreachable objects for ~90 days by default), the branch can be
restored with `git-branch-keeper undo`.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import git

from git_branch_keeper.exceptions import GIT_ERRORS
from git_branch_keeper.utils.logging import get_logger

# Import fcntl for POSIX file locking (Unix/Linux/macOS)
try:
    import fcntl

    HAS_FCNTL = True
except ImportError:
    HAS_FCNTL = False

logger = get_logger(__name__)


class DeletionJournal:
    """Append-only journal of branch deletions, shared across repositories."""

    def __init__(self, repo_path: str, journal_file: Path | None = None):
        """Initialize the journal for a repository.

        Args:
            repo_path: Path to the git repository or any of its worktrees
            journal_file: Override journal location (mainly for tests)
        """
        self.repo_path = self._repo_key(repo_path)
        self.journal_file = journal_file or (Path.home() / ".git-branch-keeper" / "deletions.jsonl")

    @staticmethod
    def _repo_key(repo_path: str) -> str:
        """Return a scope key that is identical for every worktree of one repository.

        The journal is shared across repositories and filtered by this key, so it has
        to be a property of the *repository*, not of the directory GBK happened to be
        invoked from. Scoping by the invocation path meant deletions made from a linked
        worktree were invisible to `undo` run from the main working tree - and were
        orphaned entirely once that worktree was removed.

        `common_dir` is shared by all worktrees, so its parent is the main working tree
        and matches what the old path-based key produced for ordinary runs, keeping
        existing journals readable.
        """
        try:
            repo = git.Repo(repo_path, search_parent_directories=True)
            try:
                common_dir = Path(repo.common_dir).resolve()
            finally:
                repo.close()
            # Non-bare repositories: <main worktree>/.git -> <main worktree>
            if common_dir.name == ".git":
                return str(common_dir.parent)
            # Bare repos, submodules and other gitdir layouts have no working tree
            # above them; the git directory itself is the stable identity.
            return str(common_dir)
        except (*GIT_ERRORS, OSError) as e:
            logger.debug(f"Could not resolve repository key for {repo_path}: {e}")
            return str(Path(repo_path).resolve())

    @staticmethod
    def new_batch_id() -> str:
        """Return a new id shared by all deletions from one cleanup operation."""
        timestamp = datetime.now().astimezone().strftime("%Y%m%dT%H%M%S%z")
        return f"{timestamp}-{uuid4().hex[:8]}"

    def record_deletion(
        self,
        branch_name: str,
        sha: str,
        had_remote: bool,
        remote_deleted: bool,
        remote_name: str = "origin",
        batch_id: str | None = None,
        had_local: bool = True,
    ) -> None:
        """Record a branch deletion. Never raises - journaling must not block deletion."""
        self._append(
            {
                "action": "deleted",
                "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
                "repo": self.repo_path,
                "batch_id": batch_id or self.new_batch_id(),
                "branch": branch_name,
                "sha": sha,
                "had_local": had_local,
                "had_remote": had_remote,
                "remote_deleted": remote_deleted,
                "remote": remote_name,
            }
        )

    def record_restore(self, branch_name: str, sha: str, batch_id: str | None = None) -> None:
        """Record that a branch was restored from the journal."""
        self._append(
            {
                "action": "restored",
                "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
                "repo": self.repo_path,
                "batch_id": batch_id,
                "branch": branch_name,
                "sha": sha,
            }
        )

    def deletions(self) -> list[dict]:
        """Return deletion entries for this repository, oldest first."""
        return [e for e in self._read_entries() if e.get("action") == "deleted"]

    def _append(self, entry: dict) -> None:
        try:
            self.journal_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            line = json.dumps(entry, sort_keys=True)
            fd = os.open(
                self.journal_file,
                os.O_WRONLY | os.O_CREAT | os.O_APPEND,
                0o600,
            )
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                if HAS_FCNTL:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX)
                try:
                    f.write(line + "\n")
                    f.flush()
                    os.fsync(f.fileno())
                finally:
                    if HAS_FCNTL:
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            logger.debug(f"Journaled {entry['action']} of {entry['branch']} ({entry.get('sha')})")
        except Exception as e:  # noqa: BLE001 - journaling is best-effort, see docstring
            # Journaling is best-effort; never let it break a deletion or restore
            logger.warning(f"Could not write deletion journal: {e}")

    def _read_entries(self) -> list[dict]:
        """Read all entries for this repository, skipping corrupt lines."""
        if not self.journal_file.exists():
            return []
        entries = []
        try:
            with open(self.journal_file, encoding="utf-8") as f:
                if HAS_FCNTL:
                    fcntl.flock(f.fileno(), fcntl.LOCK_SH)
                try:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                        except json.JSONDecodeError:
                            logger.debug("Skipping corrupt journal line")
                            continue
                        if not isinstance(entry, dict):
                            logger.debug("Skipping non-object journal line")
                            continue
                        branch = entry.get("branch")
                        sha = entry.get("sha")
                        if (
                            entry.get("repo") == self.repo_path
                            and isinstance(branch, str)
                            and branch
                            and isinstance(sha, str)
                            and sha
                        ):
                            entries.append(entry)
                finally:
                    if HAS_FCNTL:
                        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except Exception as e:  # noqa: BLE001 - journal file is untrusted disk state
            # Deliberately broad: reading is best-effort, matching _append's contract;
            # a corrupt or locked journal must degrade to "no entries", not crash.
            logger.warning(f"Could not read deletion journal: {e}")
        return entries
