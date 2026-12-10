"""Helpers for working with git remotes."""

from __future__ import annotations

import re
from urllib.parse import urlparse

from git_branch_keeper.exceptions import GIT_ERRORS
from git_branch_keeper.utils.logging import get_logger

logger = get_logger(__name__)

DEFAULT_REMOTE = "origin"

# Matches SCP-style GitHub SSH remotes, including SSH config host aliases like
# `git@github.com-work:org/repo.git`.
_SCP_GITHUB_RE = re.compile(
    r"^[^@\s]+@github\.com(?:-[A-Za-z0-9_.-]+)?:(?P<path>[^/\s]+/[^/\s]+?)(?:\.git)?/?$"
)


def parse_github_repo(remote_url: str | None) -> str | None:
    """Return ``owner/repo`` for a GitHub remote URL, or None for non-GitHub/invalid URLs.

    Strips any embedded HTTP(S) credentials and rejects non-GitHub hosts, unsafe
    schemes (e.g. ``file://``), and malformed paths.
    """
    if not remote_url or not isinstance(remote_url, str):
        return None
    url = remote_url.strip()
    if not url:
        return None

    scp_match = _SCP_GITHUB_RE.match(url)
    if scp_match:
        candidate = scp_match.group("path")
    else:
        parsed = urlparse(url)
        if parsed.scheme not in ("https", "http", "ssh"):
            return None
        host = (parsed.hostname or "").lower()
        if host != "github.com" and not (parsed.scheme == "ssh" and host.startswith("github.com-")):
            return None
        candidate = parsed.path.strip("/").removesuffix(".git")

    parts = [part for part in candidate.split("/") if part]
    if len(parts) != 2 or any(
        part in (".", "..") or any(c.isspace() for c in part) for part in parts
    ):
        return None
    return f"{parts[0]}/{parts[1]}"


def github_base_url_from_remote(remote_url: str | None) -> str | None:
    """Return a clean ``https://github.com/owner/repo`` URL without credentials, or None."""
    repo_slug = parse_github_repo(remote_url)
    if not repo_slug:
        return None
    return f"https://github.com/{repo_slug}"


def detect_remote_name(repo) -> str:
    """Determine which remote to operate on.

    Preference order, chosen to keep the common case identical to before:
    1. "origin" if it exists (the overwhelming default).
    2. The sole remote, if the repo has exactly one with a different name.
    3. "origin" as a harmless fallback (downstream lookups fail gracefully).

    Args:
        repo: A git.Repo instance.

    Returns:
        The remote name to use.
    """
    try:
        names = [remote.name for remote in repo.remotes]
    except GIT_ERRORS as e:
        logger.debug(f"Could not enumerate remotes: {e}")
        return DEFAULT_REMOTE

    if DEFAULT_REMOTE in names:
        return DEFAULT_REMOTE
    if len(names) == 1:
        logger.debug(f"No 'origin' remote; using sole remote '{names[0]}'")
        return names[0]
    if len(names) > 1:
        logger.debug(
            f"No 'origin' remote and multiple remotes {names}; "
            f"falling back to '{DEFAULT_REMOTE}' (set one explicitly if this is wrong)"
        )
    return DEFAULT_REMOTE


def get_remote_url(repo, remote_name: str):
    """Return the URL of the named remote, or None if it does not exist.

    Args:
        repo: A git.Repo instance.
        remote_name: Name of the remote.

    Returns:
        The remote URL string, or None.
    """
    try:
        return repo.remote(remote_name).url
    except (*GIT_ERRORS, AttributeError):
        # Unknown remote (ValueError), missing url option (AttributeError), or unreadable config.
        return None
