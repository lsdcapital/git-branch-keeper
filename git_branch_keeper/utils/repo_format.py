"""Guard against repository formats GitPython cannot read correctly."""

from __future__ import annotations

from git_branch_keeper.exceptions import GIT_ERRORS, UnsupportedRepositoryError
from git_branch_keeper.utils.logging import get_logger

logger = get_logger(__name__)

#: Object formats GBK can analyse. GitPython 3.2.x assumes 40-character SHA-1 ids:
#: on a SHA-256 repo it does not raise, it resolves refs wrongly, so every branch
#: silently reads as "active" with unknown age. Refusing is the only safe answer
#: until GitPython ships its git-CLI backend (SHA-1 and SHA-256); then add "sha256"
#: here and drop the xfail in tests/test_repo_format.py.
SUPPORTED_OBJECT_FORMATS = frozenset({"sha1"})


def get_object_format(repo) -> str:
    """Return the repository's object format ("sha1" or "sha256")."""
    try:
        return str(repo.git.rev_parse("--show-object-format")).strip() or "sha1"
    except GIT_ERRORS as e:
        # git < 2.29 has no --show-object-format and cannot read SHA-256 repos either.
        logger.debug(f"Could not query object format, assuming sha1: {e}")
        return "sha1"


def ensure_supported_object_format(repo) -> None:
    """Raise UnsupportedRepositoryError unless GBK can analyse this repository."""
    object_format = get_object_format(repo)
    if object_format not in SUPPORTED_OBJECT_FORMATS:
        raise UnsupportedRepositoryError(
            f"This repository uses {object_format} object ids, which git-branch-keeper "
            "does not support yet (GitPython only reads SHA-1 repositories). "
            "Its results would be wrong, so nothing was analysed."
        )
