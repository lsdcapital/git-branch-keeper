"""Tests for terminal link formatting."""

from rich.style import Style

from git_branch_keeper.formatters.links import format_pr_link, format_pr_text


def test_pr_number_is_clickable_and_prefixed() -> None:
    assert (
        format_pr_link("42", "https://github.com/acme/repo")
        == "[link=https://github.com/acme/repo/pull/42]#42[/link]"
    )


def test_pr_number_is_still_identifiable_without_github_url() -> None:
    assert format_pr_link("42", None) == "#42"


def test_target_pr_count_keeps_aggregate_link() -> None:
    assert (
        format_pr_link("target:3", "https://github.com/acme/repo")
        == "[link=https://github.com/acme/repo/pulls]3[/link]"
    )


def test_tui_pr_text_carries_native_link_and_click_action() -> None:
    url = "https://github.com/acme/repo/pull/42"
    pr_text = format_pr_text("42", "https://github.com/acme/repo")

    assert pr_text.plain == "#42"
    assert isinstance(pr_text.style, Style)
    assert pr_text.style.link == url
    assert pr_text.style.meta["@click"] == ("app.open_pr", (url,))


def test_github_url_parsing_strips_credentials_and_handles_ssh_aliases() -> None:
    from git_branch_keeper.utils.remotes import github_base_url_from_remote, parse_github_repo

    assert (
        github_base_url_from_remote(
            "https://x-access-token:ghp_SECRET@github.com/org/my.github.io.git"
        )
        == "https://github.com/org/my.github.io"
    )
    assert parse_github_repo("git@github.com-work:org/repo.git") == "org/repo"
    assert (
        github_base_url_from_remote("ssh://git@github.com/org/repo.git")
        == "https://github.com/org/repo"
    )
    assert parse_github_repo("file:///etc/passwd#github.com") is None
    assert parse_github_repo("https://evil.com/github.com/org/repo") is None


def test_format_pr_link_rejects_non_http_and_escapes_markup() -> None:
    from rich.text import Text

    assert format_pr_link("42", "file:///etc/passwd") == "#42"
    escaped = format_pr_link("42][/]", "https://github.com/acme/repo")
    rendered = Text.from_markup(escaped)
    assert rendered.plain == "#42][/]"
    assert "%5D" in escaped
