"""GitHub link formatting utilities."""

from __future__ import annotations

from urllib.parse import quote, urlparse

from rich.markup import escape
from rich.style import Style
from rich.text import Text

from git_branch_keeper.formatters.branch import format_branch_name


def _valid_http_base_url(github_base_url: str | None) -> str | None:
    """Return a validated http(s) base URL without trailing slash, or None."""
    if not github_base_url:
        return None
    parsed = urlparse(github_base_url)
    if parsed.scheme not in ("https", "http") or not parsed.netloc:
        return None
    return github_base_url.rstrip("/")


def _escape_link_url(url: str) -> str:
    """Ensure brackets in a URL cannot break Rich's `[link=...]` markup tag."""
    return url.replace("[", "%5B").replace("]", "%5D")


def _pr_display_and_url(
    pr_status: str | None, github_base_url: str | None
) -> tuple[str, str | None]:
    """Return compact PR text and its destination URL."""
    if not pr_status:
        return "", None

    base_url = _valid_http_base_url(github_base_url)

    if pr_status.startswith("target:"):
        count = pr_status.split(":", 1)[1]
        url = f"{base_url}/pulls" if base_url else None
        return count, url

    number = pr_status.removeprefix("#")
    url = f"{base_url}/pull/{quote(number, safe='')}" if base_url else None
    return f"#{number}", url


def format_pr_link(pr_status: str | None, github_base_url: str | None) -> str:
    """
    Format PR status with optional link for CLI output.

    Args:
        pr_status: PR status string
        github_base_url: Base GitHub URL (if available)

    Returns:
        Formatted PR display string (may include Rich markup for links)
    """
    display, url = _pr_display_and_url(pr_status, github_base_url)
    if not display:
        return ""
    safe_display = escape(display)
    if not url:
        return safe_display
    return f"[link={_escape_link_url(url)}]{safe_display}[/link]"


def format_pr_text(pr_status: str | None, github_base_url: str | None) -> Text:
    """Format a PR as a directly clickable Textual/Rich renderable."""
    display, url = _pr_display_and_url(pr_status, github_base_url)
    if not url:
        return Text(display)

    style = Style(
        underline=True,
        link=url,
        meta={"@click": ("app.open_pr", (url,))},
    )
    return Text(display, style=style)


def _tree_url(github_base_url: str, branch_name: str) -> str:
    """Branch URL, percent-encoded: a `]` in the name would close the link tag early."""
    return f"{github_base_url}/tree/{quote(branch_name, safe='/')}"


def format_branch_link(
    branch_name: str, github_base_url: str | None, is_current: bool = False
) -> str:
    """
    Format branch name with optional GitHub link for CLI output.

    Args:
        branch_name: Branch name
        github_base_url: Base GitHub URL (if available)
        is_current: Whether this is the current branch

    Returns:
        Formatted branch name (may include Rich markup for link)
    """
    display_name = escape(format_branch_name(branch_name, is_current))
    base_url = _valid_http_base_url(github_base_url)

    if not base_url:
        return display_name

    return f"[link={_escape_link_url(_tree_url(base_url, branch_name))}]{display_name}[/link]"


def format_branch_link_with_indent(
    branch_name: str,
    github_base_url: str | None,
    is_worktree: bool = False,
    is_current: bool = False,
) -> str:
    """
    Format branch name with optional indent and GitHub link for CLI output.

    Args:
        branch_name: Branch name
        github_base_url: Base GitHub URL (if available)
        is_worktree: Whether this is a worktree entry
        is_current: Whether this is the current branch

    Returns:
        Formatted branch name (may include indent and Rich markup for link)
    """
    indent = "  └─ " if is_worktree else ""
    display_name = escape(format_branch_name(branch_name, is_current))
    base_url = _valid_http_base_url(github_base_url)

    if not base_url:
        return f"{indent}{display_name}"

    # Add indent before the link
    return (
        f"{indent}[link={_escape_link_url(_tree_url(base_url, branch_name))}]{display_name}[/link]"
    )
