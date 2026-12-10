"""Custom exceptions for git-branch-keeper"""

from __future__ import annotations

import git
import urllib3.exceptions
from github import GithubException

#: Exceptions raised when a git query or command fails, rather than when GBK
#: itself is buggy. Caught wherever GBK deliberately falls back to another
#: strategy or a safe default instead of aborting the run:
#:
#: - ``git.GitError``     - non-zero git exit, missing path, invalid repository
#: - ``git.exc.ODBError`` - object database could not resolve a ref
#: - ``LookupError``      - ``repo.refs[name]`` raises IndexError for unknown refs
#: - ``ValueError``       - ``repo.remote(name)`` raises this for unknown remotes
#:
#: Deliberately excludes AttributeError/TypeError/RuntimeError so genuine bugs
#: in GBK surface instead of being silently swallowed as "git failed".
GIT_ERRORS = (git.GitError, git.exc.ODBError, LookupError, ValueError)

#: Exceptions raised when a GitHub API call fails. Analysis can report unavailable
#: metadata, but destructive verification must raise GitHubAPIError and fail closed:
#:
#: - ``GithubException``            - the API answered with an error status
#: - ``OSError``                    - transport failure (``requests`` errors subclass this)
#: - ``urllib3.exceptions.HTTPError`` - connection-pool and timeout errors
GITHUB_ERRORS = (GithubException, OSError, urllib3.exceptions.HTTPError)


class GitBranchKeeperError(Exception):
    """Base exception for all git-branch-keeper errors."""


class GitHubAPIError(GitBranchKeeperError):
    """Exception raised for errors in GitHub API operations."""

    def __init__(self, operation: str, message: str | None = None):
        self.operation = operation
        self.message = message

        error_msg = f"GitHub API operation '{operation}' failed"
        if message:
            error_msg += f": {message}"

        super().__init__(error_msg)


class BranchMovedError(GitBranchKeeperError):
    """The branch tip is no longer the one that was validated for deletion.

    Raised through `GitOperations.delete_branch`'s fail-closed handler so the caller
    can report *why* the branch was kept, rather than a generic failure.
    """


class LocalDeletionRefusedError(GitBranchKeeperError):
    """`git branch -d` refused a branch GBK expected it to accept.

    Nothing was deleted. Raised through `GitOperations.delete_branch`'s fail-closed
    handler so the caller reports git's own reason rather than a generic failure.
    """


class UnsupportedRepositoryError(GitBranchKeeperError):
    """The repository uses a format GBK cannot analyse correctly (e.g. SHA-256 objects)."""
