"""Undo command - restore branches recorded in the deletion journal."""

from __future__ import annotations

import shlex

import git
from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from git_branch_keeper.exceptions import GIT_ERRORS, UnsupportedRepositoryError
from git_branch_keeper.services.deletion_journal import DeletionJournal
from git_branch_keeper.services.undo_service import (
    pick_entry,
    pick_latest_batch,
    restore_entries,
    restore_entry,
)
from git_branch_keeper.utils.logging import get_logger
from git_branch_keeper.utils.repo_format import ensure_supported_object_format

console = Console()
logger = get_logger(__name__)

__all__ = ["pick_entry", "restore_entry", "run_undo"]


def _print_deletion_list(deletions: list[dict]) -> None:
    table = Table(title="Recent deletions (most recent first)")
    table.add_column("When")
    table.add_column("Branch")
    table.add_column("SHA")
    table.add_column("Batch")
    table.add_column("Remote deleted")
    for entry in reversed(deletions[-20:]):
        table.add_row(
            Text(str(entry.get("timestamp", "?"))),
            Text(str(entry["branch"])),
            Text(str(entry["sha"])[:12]),
            Text(str(entry.get("batch_id", "?"))[-12:]),
            Text("yes" if entry.get("remote_deleted") else "no"),
        )
    console.print(table)


def run_undo(
    repo_path: str, target: str | None = None, list_only: bool = False, force: bool = False
) -> int:
    """Entry point for `git-branch-keeper undo`.

    Args:
        repo_path: Repository to restore branches in
        target: Specific branch name to restore (default: most recent deletion)
        list_only: Just show recent deletions, restore nothing
        force: Skip the confirmation prompt (never pushes to the remote)

    Returns:
        Process exit code
    """
    journal = DeletionJournal(repo_path)
    deletions = journal.deletions()

    if not deletions:
        console.print("[yellow]No recorded deletions for this repository.[/yellow]")
        return 1

    if list_only:
        _print_deletion_list(deletions)
        return 0

    try:
        repo = git.Repo(repo_path, search_parent_directories=True)
        ensure_supported_object_format(repo)
    except UnsupportedRepositoryError as e:
        console.print(f"[red]{escape(str(e))}[/red]")
        return 1
    except GIT_ERRORS as e:
        console.print(f"[red]Could not open repository: {escape(str(e))}[/red]")
        return 1

    try:
        if target:
            entry = pick_entry(deletions, repo, target)
            if entry is None:
                console.print(
                    f"[yellow]No recorded deletion found for branch {escape(target)}.[/yellow]"
                )
                console.print(
                    "[dim]Use 'git-branch-keeper undo --list' to see recent deletions.[/dim]"
                )
                return 1
            entries = [entry]
        else:
            entries = pick_latest_batch(deletions, repo)
            if not entries:
                console.print(
                    "[yellow]All recorded deletions already exist as local branches - "
                    "nothing to restore.[/yellow]"
                )
                console.print(
                    "[dim]Use 'git-branch-keeper undo --list' to see recent deletions.[/dim]"
                )
                return 1
    finally:
        repo.close()

    batch_id = entries[0].get("batch_id")
    if len(entries) == 1:
        entry = entries[0]
        console.print(
            f"Restore branch [bold]{escape(entry['branch'])}[/bold] at {escape(entry['sha'][:12])} "
            f"(deleted {escape(str(entry.get('timestamp', 'unknown time')))})"
        )
    else:
        console.print(
            f"Restore [bold]{len(entries)} branches[/bold] from deletion batch "
            f"[dim]{escape(str(batch_id))}[/dim]:"
        )
        for entry in entries:
            console.print(f"  • {escape(entry['branch'])} at {escape(entry['sha'][:12])}")

    if not force:
        try:
            response = console.input("Proceed? [y/N] ")
        except EOFError:
            console.print(
                "[red]Cannot prompt without an interactive terminal; pass --force to restore.[/red]"
            )
            return 1
        if response.lower() != "y":
            console.print("[yellow]Restore cancelled[/yellow]")
            return 1

    include_remote = False
    remote_deleted_entries = [entry for entry in entries if entry.get("remote_deleted")]
    if remote_deleted_entries and not force:
        try:
            response = console.input(
                "One or more remote branches were also deleted. Push restored remote "
                "branches back too? [y/N] "
            )
        except EOFError:
            console.print(
                "[red]Cannot prompt without an interactive terminal; pass --force to restore locally.[/red]"
            )
            return 1
        include_remote = response.lower() == "y"

    restored, failed = restore_entries(repo_path, entries, journal, include_remote=include_remote)
    for branch_name in restored:
        console.print(f"[green]✓ Restored branch {escape(branch_name)}[/green]")

    restored_set = set(restored)
    restored_remote_entries = [
        entry for entry in remote_deleted_entries if entry["branch"] in restored_set
    ]
    if restored_remote_entries and not include_remote:
        console.print("[dim]To restore remote branches manually:[/dim]")
        for entry in restored_remote_entries:
            cmd = shlex.join(
                [
                    "git",
                    "push",
                    "--",
                    entry.get("remote", "origin"),
                    f"{entry['sha']}:refs/heads/{entry['branch']}",
                ]
            )
            console.print(f"[dim]  {escape(cmd)}[/dim]")

    if failed:
        console.print(f"[red]Failed to restore {len(failed)} branch(es):[/red]")
        for branch_name, error in failed:
            console.print(f"[red]  • {escape(branch_name)}: {escape(str(error))}[/red]")
        return 1

    return 0
