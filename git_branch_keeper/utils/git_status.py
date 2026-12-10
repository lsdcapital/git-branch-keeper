"""Shared Git porcelain status parsing utilities."""

from __future__ import annotations


def parse_git_status_porcelain(status_output: str) -> dict[str, bool]:
    """Parse ``git status --porcelain`` output into modified/untracked/staged flags.

    Shared by ``WorktreeService`` and ``BranchQueries`` so worktree and branch
    status detection stay consistent across all status codes (including ``U``
    unmerged and ``T`` typechange).
    """
    has_modified = False
    has_untracked = False
    has_staged = False

    for line in status_output.splitlines():
        if len(line) < 2:
            continue

        index_status = line[0]
        worktree_status = line[1]

        if line.startswith("??"):
            has_untracked = True
            continue
        if line.startswith("!!"):
            continue

        if index_status != " ":
            has_staged = True
        if worktree_status != " ":
            has_modified = True

    return {
        "modified": has_modified,
        "untracked": has_untracked,
        "staged": has_staged,
    }
