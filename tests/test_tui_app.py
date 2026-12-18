"""Harness tests that actually mount the TUI via Textual's run_test pilot.

Pre-populating `branches` makes on_mount skip all background/cache loading, so
these tests are deterministic - they verify the app composes, renders rows, and
responds to key bindings without a real data-load worker.
"""

from pathlib import Path

import git
import pytest
from rich.text import Text
from textual.coordinate import Coordinate
from textual.widgets import Button, DataTable, Static

from git_branch_keeper.config import Config
from git_branch_keeper.core import BranchKeeper
from git_branch_keeper.models.branch import (
    BranchAnalysisProgress,
    BranchAnalysisResult,
    BranchDetails,
    BranchStatus,
)
from git_branch_keeper.ui.app import BranchKeeperApp
from git_branch_keeper.ui.screens import ConfirmationPrompt, ConfirmScreen


def _branch(
    name,
    status=BranchStatus.MERGED,
    *,
    is_worktree=False,
    in_worktree=False,
    wt=None,
    has_remote=False,
    has_local=True,
):
    return BranchDetails(
        name=name,
        last_commit_date="2024-01-01",
        age_days=10,
        status=status,
        modified_files=False,
        untracked_files=False,
        staged_files=False,
        has_remote=has_remote,
        has_local=has_local,
        sync_status="local-only",
        is_worktree=is_worktree,
        in_worktree=in_worktree,
        worktree_path=wt,
    )


def _status_text(app):
    """Return the three logical status rows as plain text."""
    rows = []
    for row_id in ("status-scope", "status-summary", "status-dynamic"):
        content = app.query_one(f"#{row_id}").content
        rows.append(content.plain if isinstance(content, Text) else str(content))
    return "\n".join(rows)


@pytest.fixture
def isolated_home(temp_dir, monkeypatch):
    """Redirect Path.home() so undo journals do not touch the real home dir."""
    fake_home = temp_dir / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    return fake_home


@pytest.fixture
def make_app(git_repo):
    def _make(branches, cleanup_mode=False, view="all", dry_run=True):
        keeper = BranchKeeper(
            git_repo.working_dir,
            Config(interactive=True, dry_run=dry_run, main_branch="main"),
        )
        return BranchKeeperApp(keeper, branches=branches, cleanup_mode=cleanup_mode, view=view)

    return _make


async def test_app_mounts_and_renders_rows(make_app):
    app = make_app([_branch("feature/a"), _branch("feature/b")])
    async with app.run_test() as pilot:
        table = app.query_one(DataTable)
        assert table.row_count == 2
        # Status bar reflects the totals
        status = _status_text(app)
        assert "Delete scope: LOCAL ONLY [d]" in status
        assert "Total: 2" in status
        await pilot.pause()


async def test_header_shows_repository_path_next_to_name(make_app, git_repo):
    app = make_app([_branch("feature/a")])

    async with app.run_test() as pilot:
        await pilot.pause()

        header_title = app.query_one("HeaderTitle", Static)
        assert app.sub_title == git_repo.working_dir
        assert str(header_title.content) == f"Git Branch Keeper — {git_repo.working_dir}"


async def test_status_feedback_stays_on_fixed_third_line(make_app):
    app = make_app([_branch("feature/a")])

    async with app.run_test(size=(55, 24)) as pilot:
        status = app.query_one("#status-bar")
        await pilot.pause()
        initial_height = status.region.height

        app._set_status_message("Branch data refreshed", severity="success")
        await pilot.pause()

        content = app.query_one("#status-dynamic").content
        assert isinstance(content, Text)
        lines = _status_text(app).split("\n")
        assert len(lines) == 3
        assert lines[0] == "View: All [v] | Delete scope: LOCAL ONLY [d]"
        assert lines[1].startswith("Total: 1 | Protected:")
        assert lines[2] == "✓ Branch data refreshed"
        assert status.region.height == initial_height == 5


async def test_remote_cleanup_marks_candidates_before_single_deletion_confirmation(
    make_app, monkeypatch
):
    branch = _branch("feature/a", has_remote=True)
    branch.tip_sha = "abc123"
    app = make_app([branch])
    monkeypatch.setattr(
        app.keeper, "prepare_owned_remote_cleanup", lambda rows, **kwargs: {"feature/a": "abc123"}
    )
    from unittest.mock import Mock

    delete = Mock()
    monkeypatch.setattr(app.keeper, "perform_deletion", delete)
    async with app.run_test() as pilot:
        await pilot.press("d")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.keeper.delete_remote is True
        assert app.keeper.owned_remote_only is True
        assert not isinstance(app.screen, ConfirmScreen)
        assert app.marked_branches == {branch.name}
        delete.assert_not_called()
        assert "LOCAL + MY MERGED REMOTES" in _status_text(app)
        assert "press Enter" in _status_text(app)
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        assert app.screen.prompt.question == "Delete 1 local and 1 remote branches?"
        delete.assert_not_called()
        await pilot.click("#no")
        await pilot.press("d")
        assert app.keeper.delete_remote is False
        assert app.keeper.owned_remote_tips == {}


async def test_delete_confirmation_summarizes_local_only_impact(make_app):
    app = make_app([_branch("feature/a", has_remote=True)], dry_run=False)

    async with app.run_test() as pilot:
        app.marked_branches.add("feature/a")
        app.action_delete_marked()
        await pilot.pause()

        assert isinstance(app.screen, ConfirmScreen)
        prompt = app.screen.prompt
        assert prompt.question == "Delete 1 local and 0 remote branches?"
        assert prompt.description is None
        assert prompt.sections[0].body == "• feature/a · local"
        assert prompt.confirm_label == "Delete 1"
        assert prompt.default_confirm is True
        assert [section.title for section in app.screen.prompt.sections] == [
            "Branches",
        ]
        assert app.screen.focused is not None
        assert app.screen.focused.id == "yes"
        assert "press d" not in app.screen.message


async def test_delete_confirmation_summarizes_local_and_remote_impact(make_app):
    app = make_app([_branch("feature/a", has_remote=True)])
    app.keeper.delete_remote = True

    async with app.run_test() as pilot:
        app.marked_branches.add("feature/a")
        app.action_delete_marked()
        await pilot.pause()

        assert isinstance(app.screen, ConfirmScreen)
        assert app.screen.prompt.description is None
        assert app.screen.prompt.sections[0].body == "• feature/a · local + origin"


async def test_delete_scope_cannot_change_behind_confirmation(make_app):
    """The confirmed scope and the scope used for deletion must not diverge."""
    app = make_app([_branch("feature/a", has_remote=True)])

    async with app.run_test() as pilot:
        app.marked_branches.add("feature/a")
        app.action_delete_marked()
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        original_description = app.screen.prompt.description

        await pilot.press("d")
        await pilot.pause()

        assert app.keeper.delete_remote is False
        assert isinstance(app.screen, ConfirmScreen)
        assert app.screen.prompt.description == original_description


async def test_clear_marks_binding_empties_marks(make_app):
    app = make_app([_branch("feature/a")])
    async with app.run_test() as pilot:
        app.marked_branches.add("feature/a")
        await pilot.press("c")  # action_clear_marks
        assert app.marked_branches == set()


async def test_mark_all_deletable_marks_merged_branch(make_app):
    app = make_app([_branch("feature/a"), _branch("feature/b")])
    async with app.run_test() as pilot:
        await pilot.press("a")  # action_mark_all_deletable
        await pilot.pause()
        assert "feature/a" in app.marked_branches
        assert "feature/b" in app.marked_branches


async def test_cleanup_mode_auto_marks_merged_remote_only_branch(make_app):
    app = make_app(
        [_branch("feature/remote-only", has_remote=True, has_local=False)],
        cleanup_mode=True,
    )
    app.keeper.delete_remote = True

    async with app.run_test() as pilot:
        await pilot.pause()

        assert app.marked_branches == {"feature/remote-only"}


async def test_initial_load_uses_table_loader_when_no_cached_rows(make_app, monkeypatch):
    app = make_app(None)
    called = False

    def fake_cached_analysis(*args, **kwargs):
        return BranchAnalysisResult(
            local_branch_names=["main"],
            branches_to_process=["main"],
            is_complete=False,
        )

    def fake_load_initial_data():
        nonlocal called
        called = True

    monkeypatch.setattr(app.keeper, "get_cached_analysis_fast", fake_cached_analysis)
    monkeypatch.setattr(app, "load_initial_data", fake_load_initial_data)

    async with app.run_test() as pilot:
        await pilot.pause()

        table = app.query_one(DataTable)
        assert called is True
        assert app.is_refreshing is True
        assert table.loading is True
        status = _status_text(app)
        assert "Refreshing" in status


async def test_refresh_binding_shows_immediate_feedback(make_app, monkeypatch):
    app = make_app([_branch("feature/a")])
    called = False

    def fake_refresh_data():
        nonlocal called
        called = True

    monkeypatch.setattr(app, "refresh_data", fake_refresh_data)

    async with app.run_test() as pilot:
        await pilot.press("r")
        await pilot.pause()

        table = app.query_one(DataTable)
        assert called is True
        assert app.is_refreshing is True
        assert table.loading is False
        status = _status_text(app)
        assert "Refreshing" in status
        assert "Starting" in status
        assert "actions paused" in status


async def test_marking_is_paused_while_refreshing(make_app):
    app = make_app([_branch("feature/a")])

    async with app.run_test(size=(55, 24)) as pilot:
        app._set_refreshing(True)
        await pilot.press("space")
        await pilot.pause()

        assert app.marked_branches == set()
        status = _status_text(app)
        assert "marking paused" in status
        dynamic_status = app.query_one("#status-dynamic")
        content = dynamic_status.content
        assert isinstance(content, Text)
        assert content.plain.startswith("⚠ Refreshing in progress")
        assert "⟳" not in content.plain
        assert "marking paused" in dynamic_status.render_line(0).text


async def test_refresh_progress_shows_counts_and_percent(make_app):
    app = make_app([_branch("feature/a")])

    async with app.run_test() as pilot:
        app._set_refreshing(True)
        app._set_analysis_progress(
            BranchAnalysisProgress(
                phase="Processing branches",
                current=3,
                total=10,
            )
        )
        await pilot.pause()

        status = _status_text(app)
        assert "Processing branches 3/10 (30%)" in status


async def test_deletion_progress_uses_delete_label(make_app):
    app = make_app([_branch("feature/a")])

    async with app.run_test() as pilot:
        app._set_refreshing(True, operation_label="Deleting")
        app._set_analysis_progress(
            BranchAnalysisProgress(
                phase="Cleaning up",
                current=1,
                total=2,
                message="Deleted feature/a",
            )
        )
        await pilot.pause()

        status = _status_text(app)
        assert "Deleting" in status
        assert "Deleted feature/a 1/2 (50%)" in status


async def test_refresh_shows_activity_without_claiming_completed_branches(make_app):
    app = make_app([_branch("feature/a")])
    async with app.run_test() as pilot:
        app._set_refreshing(True)
        for elapsed in (1, 2):
            app._set_analysis_progress(
                BranchAnalysisProgress(
                    phase="Processing branches",
                    current=0,
                    total=14,
                    message=f"Branches · 8 running · 6 queued · {elapsed}s elapsed",
                )
            )
            await pilot.pause()
            status = _status_text(app)
            assert f"{elapsed}s elapsed" in status
            assert "8 running · 6 queued" in status
            assert "0/14 (0%)" in status
        assert not app.query_one(DataTable).loading


async def test_apply_refresh_result_preserves_scroll_position(make_app):
    branches = [_branch(f"feature/{index:02d}") for index in range(60)]
    refreshed = [_branch(f"feature/{index:02d}", status=BranchStatus.STALE) for index in range(60)]
    app = make_app(branches)

    async with app.run_test(size=(120, 16)) as pilot:
        table = app.query_one(DataTable)
        table.focus()
        await pilot.pause()

        table.cursor_coordinate = Coordinate(25, 0)
        table.scroll_to(y=20, animate=False, force=True, immediate=True)
        await pilot.pause()
        scroll_y = table.scroll_y

        app._apply_analysis_result(
            BranchAnalysisResult(branches=refreshed),
            preserve_marks=True,
            preserve_view=True,
        )
        await pilot.pause()

        assert table.scroll_y == scroll_y
        assert table.cursor_row == 25


async def test_toggle_mark_does_not_reset_scroll_position(make_app):
    branches = [_branch(f"feature/{index:02d}") for index in range(60)]
    app = make_app(branches)

    async with app.run_test(size=(120, 16)) as pilot:
        table = app.query_one(DataTable)
        table.focus()
        await pilot.pause()

        table.cursor_coordinate = Coordinate(25, 0)
        table.scroll_to(y=20, animate=False, force=True, immediate=True)
        await pilot.pause()
        scroll_y = table.scroll_y
        assert scroll_y > 0

        marked_branch = app.branches[25].name
        await pilot.press("space")
        await pilot.pause()

        assert marked_branch in app.marked_branches
        assert table.scroll_y == scroll_y


async def test_undo_recent_deletion_binding_restores_latest_batch(
    make_app, git_repo, isolated_home, monkeypatch
):
    repo = git_repo

    repo.git.checkout("-b", "feature/deleted-one")
    sha_one = repo.head.commit.hexsha
    repo.git.checkout("main")
    repo.git.checkout("-b", "feature/deleted-two")
    sha_two = repo.head.commit.hexsha
    repo.git.checkout("main")
    repo.delete_head("feature/deleted-one", force=True)
    repo.delete_head("feature/deleted-two", force=True)

    app = make_app([_branch("main", BranchStatus.ACTIVE)])
    monkeypatch.setattr(app, "refresh_data", lambda: None)
    batch_id = app.keeper.git_service.deletion_journal.new_batch_id()
    app.keeper.git_service.deletion_journal.record_deletion(
        "feature/deleted-one",
        sha_one,
        had_remote=False,
        remote_deleted=False,
        batch_id=batch_id,
    )
    app.keeper.git_service.deletion_journal.record_deletion(
        "feature/deleted-two",
        sha_two,
        had_remote=False,
        remote_deleted=False,
        batch_id=batch_id,
    )

    async with app.run_test() as pilot:
        await pilot.press("u")
        await pilot.pause()
        await pilot.press("y")
        await pilot.pause()

    restored_repo = git.Repo(repo.working_dir)
    assert restored_repo.heads["feature/deleted-one"].commit.hexsha == sha_one
    assert restored_repo.heads["feature/deleted-two"].commit.hexsha == sha_two
    restored_repo.close()


async def test_startup_refresh_marks_branch_that_became_deletable(make_app):
    """A branch merged since the last run must still get its auto-mark.

    Startup paints cached rows first, then replaces them with a fresh analysis
    while preserving marks. Regression guard: the branch was `active` in the
    cache, so the first pass never offered it, and preserving marks alone would
    leave it rendered as `merged` but unmarked until the next launch.
    """
    cached = [_branch("feature/x", status=BranchStatus.ACTIVE)]
    app = make_app(cached, cleanup_mode=True)

    async with app.run_test() as pilot:
        app._apply_analysis_result(
            BranchAnalysisResult(branches=cached, deletable_branches=[], is_complete=False)
        )
        assert app.marked_branches == set()

        refreshed = [_branch("feature/x", status=BranchStatus.MERGED)]
        app._apply_analysis_result(
            BranchAnalysisResult(branches=refreshed, deletable_branches=list(refreshed)),
            preserve_marks=True,
            preserve_view=True,
            mark_newly_deletable=True,
        )
        await pilot.pause()

        assert app.marked_branches == {"feature/x"}


async def test_startup_refresh_keeps_user_unmark_of_already_offered_branch(make_app):
    """Re-marking must be limited to branches the user was never offered."""
    merged = [_branch("feature/x", status=BranchStatus.MERGED)]
    app = make_app(merged, cleanup_mode=True)

    async with app.run_test() as pilot:
        app._apply_analysis_result(
            BranchAnalysisResult(branches=merged, deletable_branches=list(merged))
        )
        assert app.marked_branches == {"feature/x"}

        app._unmark_with_hierarchy("feature/x")

        refreshed = [_branch("feature/x", status=BranchStatus.MERGED)]
        app._apply_analysis_result(
            BranchAnalysisResult(branches=refreshed, deletable_branches=list(refreshed)),
            preserve_marks=True,
            preserve_view=True,
            mark_newly_deletable=True,
        )
        await pilot.pause()

        assert app.marked_branches == set()


async def test_manual_refresh_never_re_marks(make_app):
    """`r` preserves marks verbatim - an unmark there is a deliberate choice."""
    cached = [_branch("feature/x", status=BranchStatus.ACTIVE)]
    app = make_app(cached, cleanup_mode=True)

    async with app.run_test() as pilot:
        app._apply_analysis_result(BranchAnalysisResult(branches=cached, deletable_branches=[]))

        refreshed = [_branch("feature/x", status=BranchStatus.MERGED)]
        app._apply_analysis_result(
            BranchAnalysisResult(branches=refreshed, deletable_branches=list(refreshed)),
            preserve_marks=True,
            preserve_view=True,
        )
        await pilot.pause()

        assert app.marked_branches == set()


async def test_status_bar_deletable_excludes_the_checked_out_branch(make_app, git_repo):
    """ "Deletable" must mean "what pressing `a` would mark".

    Counting rows with `is_deletable` instead of asking the planner advertised
    the current branch as a candidate. That is not hypothetical: running GBK from
    a linked worktree makes the checked-out branch a merged feature branch, and
    the status bar then read `Deletable: 1 | Marked: 0` forever.
    """
    git_repo.git.checkout("-b", "feature/current")
    app = make_app([_branch("main", status=BranchStatus.ACTIVE), _branch("feature/current")])

    async with app.run_test() as pilot:
        await pilot.press("a")
        await pilot.pause()

        status = _status_text(app)
        assert "Deletable: 0" in status
        assert "Marked: 0" in status
        assert app.marked_branches == set()


async def test_status_bar_counts_a_branch_and_its_worktree_as_one_candidate(make_app):
    """Rows are keyed by name+path, marks by name - the counts follow the marks."""
    rows = [
        _branch("main", status=BranchStatus.ACTIVE),
        _branch("feature/wt", in_worktree=True, wt="/tmp/wt"),
        _branch("feature/wt", is_worktree=True, wt="/tmp/wt"),
    ]
    app = make_app(rows)

    async with app.run_test() as pilot:
        await pilot.press("a")
        await pilot.pause()

        status = _status_text(app)
        assert "Total: 3" in status  # rows
        assert "Deletable: 1" in status  # names
        assert "Marked: 1" in status
        assert app.marked_branches == {"feature/wt"}


async def test_status_bar_blocks_remote_only_candidates_until_opt_in(make_app):
    rows = [
        _branch("main", status=BranchStatus.ACTIVE),
        _branch("feature/gone", has_remote=True, has_local=False),
        _branch("feature/also-gone", has_remote=True, has_local=False),
    ]
    app = make_app(rows)

    async with app.run_test() as pilot:
        await pilot.pause()

        status = _status_text(app)
        assert "Deletable: 0" in status
        assert "Blocked: 2" in status

        app.keeper.delete_remote = True
        app._update_status()
        await pilot.pause()

        status = _status_text(app)
        assert "Deletable: 2" in status
        assert "Blocked:" not in status


async def test_delete_confirmation_calls_out_remote_only_deletion(make_app):
    app = make_app([_branch("feature/gone", has_remote=True, has_local=False)])
    app.keeper.delete_remote = True

    async with app.run_test() as pilot:
        app.marked_branches.add("feature/gone")
        app.action_delete_marked()
        await pilot.pause()

        assert isinstance(app.screen, ConfirmScreen)
        prompt = app.screen.prompt
        assert prompt.description is None
        assert prompt.sections[0].title == "Branches"
        assert prompt.sections[0].body == "• feature/gone · origin"
        assert prompt.warning is None
        assert prompt.default_confirm is True
        assert app.screen.focused is not None
        assert app.screen.focused.id == "yes"
        assert "toggle" not in app.screen.message


async def test_delete_confirmation_keeps_force_risk_compact(make_app):
    app = make_app([_branch("feature/risky")])

    async with app.run_test() as pilot:
        app.force_marked_branches.add("feature/risky")
        app.action_delete_marked()
        await pilot.pause()

        assert app.screen.prompt.warning is None
        assert app.screen.prompt.sections[0].body == "• feature/risky · local · force"


async def test_status_bar_omits_blocked_when_there_is_nothing_to_explain(make_app):
    """The figure earns its width only when it resolves a contradiction."""
    app = make_app([_branch("main", status=BranchStatus.ACTIVE), _branch("feature/a")])

    async with app.run_test() as pilot:
        await pilot.pause()

        status = _status_text(app)
        assert "Deletable: 1" in status
        assert "Blocked:" not in status


async def test_blocked_and_deletable_do_not_double_count(make_app):
    """A branch the planner unblocks by removing its worktree is not also blocked."""
    rows = [
        _branch("main", status=BranchStatus.ACTIVE),
        _branch("feature/wt", in_worktree=True, wt="/tmp/wt"),
        _branch("feature/wt", is_worktree=True, wt="/tmp/wt"),
    ]
    app = make_app(rows)

    async with app.run_test() as pilot:
        await pilot.pause()

        status = _status_text(app)
        assert "Deletable: 1" in status
        assert "Blocked:" not in status


async def test_quit_binding_exits(make_app):
    app = make_app([_branch("feature/a")])
    async with app.run_test() as pilot:
        await pilot.press("q")
        await pilot.pause()
    # Exiting cleanly (no exception raised on context exit) is the assertion here.


async def test_confirm_screen_focuses_the_safe_option(make_app):
    """Focus starts on Cancel, never on the destructive button."""
    app = make_app([_branch("feature/a")])
    async with app.run_test() as pilot:
        app.push_screen(ConfirmScreen("Delete 1 branch?", dialog_title="Confirm deletion"))
        await pilot.pause()

        assert isinstance(app.screen, ConfirmScreen)
        assert app.screen.focused is not None
        assert app.screen.focused.id == "no"


@pytest.mark.parametrize(
    ("key", "expected"),
    [("escape", False), ("enter", False), ("n", False), ("y", True)],
)
async def test_confirm_screen_key_semantics(make_app, key, expected):
    """Enter activates the focused (Cancel) button; "y" is the only confirm key."""
    app = make_app([_branch("feature/a")])
    results: list[bool] = []
    async with app.run_test() as pilot:
        app.push_screen(ConfirmScreen("Delete 1 branch?"), results.append)
        await pilot.pause()
        await pilot.press(key)
        await pilot.pause()

    assert results == [expected]


@pytest.mark.parametrize(
    ("key", "expected"),
    [("escape", False), ("enter", True), ("n", False), ("y", True)],
)
async def test_default_confirm_key_semantics(make_app, key, expected):
    """Deletion checkpoints focus confirm, so Enter and Y complete the action."""
    app = make_app([_branch("feature/a")])
    results: list[bool] = []
    prompt = ConfirmationPrompt(
        title="Confirm deletion",
        question="Delete 1 branch?",
        confirm_label="Delete 1",
        default_confirm=True,
    )
    async with app.run_test() as pilot:
        app.push_screen(ConfirmScreen(prompt), results.append)
        await pilot.pause()
        await pilot.press(key)
        await pilot.pause()

    assert results == [expected]


async def test_confirm_screen_buttons_share_one_row_with_cancel_first(make_app):
    """Confirmation actions stay compact, ordered, and visually action-specific."""
    app = make_app([_branch("feature/a")])
    async with app.run_test() as pilot:
        app.push_screen(ConfirmScreen("Delete 1 branch?", confirm_label="Delete"))
        await pilot.pause()

        cancel = app.screen.query_one("#no", Button)
        delete = app.screen.query_one("#yes", Button)
        dialog = app.screen.query_one("#confirm-dialog")
        assert cancel.region.y == delete.region.y  # side by side, not stacked
        assert cancel.region.x < delete.region.x  # Cancel left of Delete
        assert cancel.region.height == delete.region.height == 1
        assert str(cancel.label) == "Cancel"
        assert str(delete.label) == "Delete"
        assert dialog.border_subtitle == " Esc/Enter Cancel · Y Delete "
        assert cancel.region.bottom <= app.screen.size.height
        assert delete.region.bottom <= app.screen.size.height


async def test_confirm_screen_renders_sections_as_literal_structured_content(make_app):
    """Raw branch names stay literal while scope and selection remain separate."""
    app = make_app([_branch("feature/[wip]", has_remote=True)], dry_run=False)
    async with app.run_test() as pilot:
        app.marked_branches.add("feature/[wip]")
        app.action_delete_marked()
        await pilot.pause()

        titles = [
            str(widget.content)
            for widget in app.screen.query(".confirm-section-title").results(Static)
        ]
        bodies = [
            str(widget.content)
            for widget in app.screen.query(".confirm-section-body").results(Static)
        ]

        assert titles == ["Branches"]
        assert "feature/[wip]" in bodies[-1]


async def test_large_delete_confirmation_keeps_full_selection_scrollable(make_app):
    """Large batches stay compact while every selected name remains inspectable."""
    branches = [_branch(f"feature/cleanup-{index:02}") for index in range(48)]
    app = make_app(branches)

    async with app.run_test(size=(80, 27)) as pilot:
        app.marked_branches.update(branch.name for branch in branches)
        app.action_delete_marked()
        await pilot.pause()

        prompt = app.screen.prompt
        body = app.screen.query_one("#confirm-message")
        assert prompt.question == "Delete 48 local and 0 remote branches?"
        assert prompt.description is None
        assert "feature/cleanup-00" in prompt.sections[0].body
        assert "feature/cleanup-47" in prompt.sections[0].body
        assert body.virtual_size.height > body.region.height
        assert app.screen.focused is not None
        assert app.screen.focused.id == "yes"


async def test_typical_delete_confirmation_fits_without_scrolling(make_app):
    """A normal batch keeps its complete impact and branch list visible."""
    branches = [_branch(f"feature/cleanup-{index}") for index in range(4)]
    app = make_app(branches)

    async with app.run_test(size=(80, 27)) as pilot:
        app.marked_branches.update(branch.name for branch in branches)
        app.action_delete_marked()
        await pilot.pause()

        body = app.screen.query_one("#confirm-message")
        assert body.max_scroll_y == 0
        assert app.screen.query_one("#confirm-actions").region.bottom <= app.screen.size.height


async def test_opening_enter_does_not_confirm_the_new_modal(make_app):
    """The Enter that opens the checkpoint must not activate its default button."""
    app = make_app([_branch("feature/a")])

    async with app.run_test() as pilot:
        app.marked_branches.add("feature/a")
        await pilot.press("enter")
        await pilot.pause()

        assert isinstance(app.screen, ConfirmScreen)
        assert app.screen.focused is not None
        assert app.screen.focused.id == "yes"


async def test_restore_confirmation_reuses_structure_with_safe_action_variant(make_app):
    """Restore gets the same anatomy without inheriting deletion's danger styling."""
    app = make_app([_branch("feature/a")])
    entries = [
        {
            "branch": "feature/a",
            "sha": "a" * 40,
            "timestamp": "2026-07-29T10:00:00Z",
            "remote_deleted": True,
        }
    ]

    async with app.run_test() as pilot:
        prompt = app._build_restore_confirmation_prompt(entries)
        app.push_screen(ConfirmScreen(prompt))
        await pilot.pause()

        confirm = app.screen.query_one("#yes", Button)
        assert prompt.danger is False
        assert confirm.variant == "primary"
        assert app.screen.focused is not None
        assert app.screen.focused.id == "no"
        assert [section.title for section in prompt.sections] == [
            "Restore selection (1)",
            "Restore scope: LOCAL ONLY",
            "Remote branches stay deleted",
        ]


async def test_force_mark_unstarted_remote_branch_and_confirm(make_app, monkeypatch):
    app = make_app(
        [_branch("feature/unused", BranchStatus.UNSTARTED, has_remote=True, has_local=False)],
        dry_run=False,
    )
    async with app.run_test() as pilot:
        await pilot.press("f")
        assert not app.force_marked_branches
        app.keeper.delete_remote = True  # Explicit broad --remote scope
        await pilot.press("f")
        assert app.force_marked_branches == {"feature/unused"}
        app.action_delete_marked()
        await pilot.pause()
        assert isinstance(app.screen, ConfirmScreen)
        assert app.screen.prompt.warning is None
        assert "origin · force" in app.screen.prompt.sections[0].body
        assert "feature/unused" in app.screen.prompt.sections[0].body
        from unittest.mock import Mock

        deletion = Mock(return_value=(["feature/unused"], [], [], []))
        monkeypatch.setattr(app.keeper, "perform_deletion", deletion)
        await pilot.press("enter")
        await app.workers.wait_for_complete()
        assert deletion.call_args.kwargs["allow_unmerged_remote"] is True
        assert deletion.call_args.args[0][0].name == "feature/unused"
        assert app.branches == []


async def test_owned_scope_confirmation_counts_only_selected_remotes(make_app):
    own = _branch("feature/mine", has_remote=True)
    own.tip_sha = "abc123"
    other = _branch("feature/theirs", has_remote=True)
    app = make_app([own, other])
    app.keeper.delete_remote = app.keeper.owned_remote_only = True
    app.keeper.owned_remote_tips = {own.name: own.tip_sha}
    async with app.run_test() as pilot:
        app.marked_branches.update([own.name, other.name])
        app.action_delete_marked()
        await pilot.pause()
        assert app.screen.prompt.question == "Delete 2 local and 1 remote branches?"
        assert "feature/mine · local + origin" in app.screen.prompt.sections[0].body
        assert "feature/theirs · local\n" in app.screen.prompt.sections[0].body + "\n"


async def test_owned_scope_cannot_force_mark_unselected_remote(make_app):
    other = _branch("feature/theirs", has_remote=True, has_local=False)
    app = make_app([other])
    app.keeper.delete_remote = app.keeper.owned_remote_only = True
    async with app.run_test() as pilot:
        await pilot.press("f")
        assert not app.force_marked_branches
        assert "outside your verified" in _status_text(app)


async def test_scope_without_identity_keeps_local_only(make_app):
    app = make_app([_branch("feature/a", has_remote=True)])
    async with app.run_test() as pilot:
        await pilot.press("d")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert not app.keeper.delete_remote
        assert "Cannot verify your GitHub account" in _status_text(app)


async def test_default_view_is_local_and_retains_hidden_remote_rows(git_repo):
    keeper = BranchKeeper(git_repo.working_dir, Config(dry_run=True, main_branch="main"))
    local = _branch("feature/local")
    remote = _branch("feature/remote", has_local=False, has_remote=True)
    app = BranchKeeperApp(keeper, branches=[local, remote], cleanup_mode=True)
    async with app.run_test() as pilot:
        assert app.branch_view == "local"
        assert app.query_one(DataTable).row_count == 1
        assert app.marked_branches == {local.name}
        await pilot.press("v")
        assert app.branch_view == "remote"
        assert app.branches == [remote]
        assert app.marked_branches == set()
        assert app.keeper.delete_remote is False
        assert app.query_one(DataTable).get_cell(remote.name, "cleanup").plain == (
            "space or d for remote cleanup"
        )


async def test_view_buttons_filter_without_duplicating_paired_refs(make_app):
    local = _branch("feature/local")
    both = _branch("feature/both", has_remote=True)
    remote = _branch("feature/remote", has_local=False, has_remote=True)
    worktree = _branch("feature/both", is_worktree=True, wt="/tmp/example", has_remote=True)
    app = make_app([local, both, remote, worktree], view="local")
    async with app.run_test() as pilot:
        assert len(app.branches) == 3
        await pilot.click("#view-remote")
        assert app.branches == [both, remote]
        assert app.focused is app.query_one(DataTable)
        await pilot.click("#view-all")
        assert len(app.branches) == 4
        assert len([b for b in app.branches if b.name == both.name and not b.is_worktree]) == 1
        assert app.keeper.delete_remote is False
        await pilot.click("#view-local")
        assert remote not in app.branches


async def test_table_keeps_focus_over_view_buttons(make_app):
    app = make_app([_branch("feature/a")], view="local")
    async with app.run_test() as pilot:
        table = app.query_one(DataTable)
        assert app.focused is table
        await pilot.press("tab")
        assert app.focused is table

        # The cold-start loader drops focus; ending the load must restore it.
        app._set_refreshing(True, show_initial_loader=True)
        await pilot.pause()
        app._set_refreshing(False)
        await pilot.pause()
        assert app.focused is table


async def test_revisiting_a_loaded_view_does_not_reanalyze(make_app, monkeypatch):
    local = _branch("a-local")
    remote = _branch("b-remote", has_local=False, has_remote=True)
    app = make_app([local, remote], view="local")
    loads = []
    monkeypatch.setattr(app, "load_initial_data", lambda: loads.append(app.branch_view))
    app._loaded_views = set()
    async with app.run_test() as pilot:
        app._apply_analysis_result(BranchAnalysisResult(branches=[local]), preserve_view=True)
        await pilot.press("v")
        assert loads == ["remote"]
        app._apply_analysis_result(BranchAnalysisResult(branches=[remote]), preserve_view=True)
        await pilot.press("v", "v", "v", "v")
        # All is Local + Remote, and neither is re-read on a revisit.
        assert loads == ["remote"]

        # `r` makes rows retained for other views older than this one.
        app._apply_analysis_result(
            BranchAnalysisResult(branches=[remote]),
            preserve_view=True,
            invalidate_other_views=True,
        )
        assert app._loaded_views == {"remote"}


async def test_scoped_result_replaces_stale_row_retained_from_other_view(make_app):
    remote_only = _branch("feature/x", has_local=False, has_remote=True)
    app = make_app([_branch("a-local"), remote_only], view="local")
    async with app.run_test():
        # Since the Remote view was read, feature/x was checked out locally.
        checked_out = _branch("feature/x", has_remote=True)
        app._apply_analysis_result(
            BranchAnalysisResult(branches=[_branch("a-local"), checked_out]),
            preserve_view=True,
        )
        rows = [b for b in app._all_branches if b.name == "feature/x"]
        assert rows == [checked_out]


async def test_view_round_trip_restores_column_widths(make_app):
    local = _branch("feature/short")
    remote = _branch("feature/" + "long-remote-name-" * 3, has_local=False, has_remote=True)
    app = make_app([local, remote], view="local")
    async with app.run_test(size=(200, 24)) as pilot:
        table = app.query_one(DataTable)
        local_width = table.columns["branch"].get_render_width(table)
        await pilot.click("#view-remote")
        assert table.columns["branch"].get_render_width(table) > local_width
        await pilot.click("#view-local")
        assert table.columns["branch"].get_render_width(table) == local_width


async def test_scoped_analysis_keeps_one_sort_order_across_views(make_app):
    both = _branch("c-both", has_remote=True)
    local = _branch("a-local")
    remote = _branch("b-remote", has_local=False, has_remote=True)
    app = make_app([both, local, remote], view="local")
    async with app.run_test() as pilot:
        # A remote-scoped result is appended after the retained local rows.
        await pilot.click("#view-remote")
        app._apply_analysis_result(
            BranchAnalysisResult(branches=[both, remote], is_complete=False),
            preserve_view=True,
        )
        await pilot.click("#view-local")
        assert [b.name for b in app.branches] == ["a-local", "c-both"]
        await pilot.click("#view-all")
        assert [b.name for b in app.branches] == ["a-local", "b-remote", "c-both"]


async def test_filtered_cursor_marks_visible_row_and_switch_clears_force_marks(make_app):
    local = _branch("a-local")
    remote = _branch("z-remote", has_local=False, has_remote=True)
    app = make_app([local, remote], view="remote")
    app.keeper.delete_remote = True
    async with app.run_test() as pilot:
        await pilot.press("f")
        assert app.force_marked_branches == {remote.name}
        await pilot.press("v")
        assert app.branch_view == "all"
        assert app.force_marked_branches == set()
        assert app.keeper.delete_remote is True
        await pilot.press("v", "a")
        assert app.branch_view == "local"
        assert app.marked_branches == {local.name}
        app.action_delete_marked()
        await pilot.pause()
        assert app.screen.prompt.question == "Delete 1 local and 0 remote branches?"
        assert remote.name not in app.screen.prompt.sections[0].body


async def test_view_and_visible_selection_survive_refresh(make_app):
    local = _branch("a-local")
    remote = _branch("z-remote", has_local=False, has_remote=True)
    app = make_app([local, remote], view="remote")
    app.keeper.delete_remote = True
    async with app.run_test() as pilot:
        await pilot.press("space")
        app._apply_analysis_result(
            BranchAnalysisResult(branches=[local, remote, _branch("new-local")]),
            preserve_marks=True,
            preserve_view=True,
        )
        assert app.branch_view == "remote"
        assert app.branches == [remote]
        assert app.marked_branches == {remote.name}
        app._set_refreshing(True)
        await pilot.press("v")
        assert app.branch_view == "remote"
        app._set_refreshing(False)


async def test_local_view_does_not_enable_remote_cleanup(make_app):
    app = make_app([_branch("feature/both", has_remote=True)], view="local")
    async with app.run_test() as pilot:
        await pilot.press("d")
        assert app.keeper.delete_remote is False
        assert "Switch to Remote or All" in _status_text(app)


@pytest.mark.parametrize("fails", [False, True])
def test_local_deletion_limits_scope_and_restores_opt_in(make_app, monkeypatch, fails):
    app = make_app([_branch("feature/both", has_remote=True)], view="local")
    app.keeper.delete_remote = True

    def perform(*args, **kwargs):
        assert app.keeper.delete_remote is False
        if fails:
            raise RuntimeError("deletion failed")
        return ([], [], [], [])

    monkeypatch.setattr(app.keeper, "perform_deletion", perform)
    if fails:
        with pytest.raises(RuntimeError, match="deletion failed"):
            app._perform_view_deletion([], [])
    else:
        assert app._perform_view_deletion([], []) == ([], [], [], [])
    assert app.keeper.delete_remote is True


async def test_remote_status_explains_history_and_scope(make_app):
    merged = _branch("merged", has_local=False, has_remote=True)
    stale = _branch("stale", BranchStatus.STALE, has_local=False, has_remote=True)
    ambiguous = _branch("ambiguous", BranchStatus.UNSTARTED, has_local=False, has_remote=True)
    app = make_app([merged, stale, ambiguous], view="remote")
    async with app.run_test() as pilot:
        table = app.query_one(DataTable)
        assert table.get_cell(merged.name, "status").plain == "merged"
        assert table.get_cell(merged.name, "cleanup").plain == "space or d for remote cleanup"
        assert table.get_cell(stale.name, "status").plain == "stale"
        assert table.get_cell(stale.name, "cleanup").plain == "merge not confirmed"
        assert table.get_cell(ambiguous.name, "status").plain == "already in main"
        assert table.get_cell(ambiguous.name, "cleanup").plain == "merge history unclear"
        app.keeper.delete_remote = app.keeper.owned_remote_only = True
        app._refresh_branch_rows()
        assert table.get_cell(merged.name, "cleanup").plain == "outside selected remote scope"
        await pilot.pause()


async def test_local_empty_view_can_switch_to_existing_remote_data(make_app):
    remote = _branch("remote", has_local=False, has_remote=True)
    app = make_app([remote], view="local")
    async with app.run_test() as pilot:
        assert "No branches in Local view" in _status_text(app)
        assert app.query_one(DataTable).row_count == 0
        await pilot.press("v")
        assert app.query_one(DataTable).row_count == 1
        assert app.branches == [remote]


async def test_remote_cleanup_marks_only_verified_safe_candidates(make_app, monkeypatch):
    own = _branch("own", has_local=False, has_remote=True)
    other = _branch("other", has_local=False, has_remote=True)
    dirty = _branch("dirty", has_remote=True)
    dirty.untracked_files = True
    current = _branch("main", has_remote=True)
    local = _branch("local")
    forced_local = _branch("forced-local")
    app = make_app([own, other, dirty, current, local, forced_local])
    for row in [own, dirty, current]:
        row.tip_sha = "abc123"
    monkeypatch.setattr(
        app.keeper,
        "prepare_owned_remote_cleanup",
        lambda rows, **kwargs: {row.name: row.tip_sha for row in [own, dirty, current]},
    )
    async with app.run_test() as pilot:
        app.marked_branches.add(local.name)
        app.force_marked_branches.update([own.name, forced_local.name])
        await pilot.press("d")
        await app.workers.wait_for_complete()
        assert app.marked_branches == {local.name, own.name}
        assert app.force_marked_branches == {forced_local.name}
        assert "2 blocked" in _status_text(app)
        assert not isinstance(app.screen, ConfirmScreen)
        await pilot.press("d")
        assert app.marked_branches == {local.name}
        assert app.force_marked_branches == {forced_local.name}
        assert app.keeper.delete_remote is False


@pytest.mark.parametrize("fails", [False, True])
async def test_remote_cleanup_without_candidates_keeps_selection_and_scope(
    make_app, monkeypatch, fails
):
    local = _branch("local")
    app = make_app([local, _branch("remote", has_local=False, has_remote=True)])

    def prepare(*args, **kwargs):
        if fails:
            raise RuntimeError("Cannot verify ownership")
        return {}

    monkeypatch.setattr(app.keeper, "prepare_owned_remote_cleanup", prepare)
    async with app.run_test() as pilot:
        app.marked_branches.add(local.name)
        await pilot.press("d")
        await app.workers.wait_for_complete()
        assert app.marked_branches == {local.name}
        assert app.keeper.delete_remote is False
        assert app.keeper.owned_remote_tips == {}
        assert not isinstance(app.screen, ConfirmScreen)
        assert not app.is_refreshing
        assert ("Cannot verify ownership" if fails else "No unchanged merged") in _status_text(app)


async def test_startup_and_refresh_defer_remote_work_until_remote_view(git_repo, monkeypatch):
    from unittest.mock import Mock

    keeper = BranchKeeper(git_repo.working_dir, Config(dry_run=True, main_branch="main"))
    local = _branch("feature/local")
    remote = _branch("feature/remote", has_local=False, has_remote=True)
    analyzed_views = []
    cached_views = []

    def cached(**kwargs):
        cached_views.append(kwargs["view"])
        return BranchAnalysisResult(is_complete=False)

    def analyze(**kwargs):
        view = kwargs["view"]
        analyzed_views.append(view)
        rows = {"local": [local], "remote": [remote], "all": [local, remote]}[view]
        return BranchAnalysisResult(branches=rows)

    sync = Mock(return_value=(True, None))
    monkeypatch.setattr(keeper, "get_cached_analysis_fast", cached)
    monkeypatch.setattr(keeper, "analyze_branches", analyze)
    monkeypatch.setattr(keeper, "sync_remote_refs", sync)
    app = BranchKeeperApp(keeper)
    async with app.run_test() as pilot:
        await app.workers.wait_for_complete()
        assert cached_views == ["local"]
        assert analyzed_views == ["local"]
        assert app.branches == [local]
        sync.assert_not_called()

        await pilot.press("r")
        await app.workers.wait_for_complete()
        assert analyzed_views == ["local", "local"]
        sync.assert_not_called()

        await pilot.press("v")
        await app.workers.wait_for_complete()
        assert analyzed_views[-1] == "remote"
        assert app.branches == [remote]
        assert not app.keeper.delete_remote
        await pilot.press("r")
        await app.workers.wait_for_complete()
        sync.assert_called_once()
        assert analyzed_views[-1] == "remote"

        await pilot.press("v")
        await app.workers.wait_for_complete()
        assert analyzed_views[-1] == "all"
        assert app.branches == [local, remote]
        count = len(analyzed_views)
        await pilot.press("v", "v")
        await app.workers.wait_for_complete()
        assert app.branches == [remote]
        assert len(analyzed_views) == count


async def test_dry_run_deletion_keeps_rows_and_says_nothing_changed(make_app):
    """--dry-run runs every guard but deletes nothing, so the TUI must not claim it did.

    It used to drop the rows and offer "press u to undo" for deletions that never
    happened.
    """
    app = make_app([_branch("feature/a"), _branch("feature/b")])
    assert app.keeper.dry_run

    async with app.run_test() as pilot:
        await pilot.pause()
        app.marked_branches.add("feature/a")
        app._perform_view_deletion = lambda *a, **k: (["feature/a"], [], [], [])

        prompt = app._build_delete_confirmation_prompt([app.branches[0]])
        assert "dry run" in prompt.title.lower()

        app.delete_marked_items([], [], [app.branches[0]], [], "batch")
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert [b.name for b in app.branches] == ["feature/a", "feature/b"]
        assert "feature/a" in app.marked_branches
        status = _status_text(app)
        assert "Dry run: would remove 0 worktrees and delete 1 branches" in status
        assert "undo" not in status


async def test_space_on_merged_remote_only_row_verifies_ownership_and_marks(make_app, monkeypatch):
    """Space marks a remote-only branch like a local one, gated on PR ownership."""
    mine = _branch("feature/mine", has_local=False, has_remote=True)
    mine.tip_sha = "abc123"
    other = _branch("feature/other", has_local=False, has_remote=True)
    other.tip_sha = "def456"
    app = make_app([mine, other], view="remote")
    checked = []

    def prepare(rows, **kwargs):
        checked.append([row.name for row in rows])
        return {mine.name: mine.tip_sha} if rows[0].name == mine.name else {}

    monkeypatch.setattr(app.keeper, "prepare_owned_remote_cleanup", prepare)
    async with app.run_test() as pilot:
        table = app.query_one(DataTable)
        table.cursor_coordinate = Coordinate(app.branches.index(mine), 0)
        await pilot.press("space")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert checked == [[mine.name]]
        assert app.marked_branches == {mine.name}
        assert app.keeper.delete_remote is True
        assert app.keeper.owned_remote_only is True
        assert app.keeper.owned_remote_tips == {mine.name: mine.tip_sha}
        assert "LOCAL + MY MERGED REMOTES" in _status_text(app)

        # Within the owned scope, Space on another row checks that row alone and
        # keeps the existing selection when it is not the user's.
        table.cursor_coordinate = Coordinate(app.branches.index(other), 0)
        await pilot.press("space")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert checked[-1] == [other.name]
        assert app.marked_branches == {mine.name}
        assert app.keeper.owned_remote_tips == {mine.name: mine.tip_sha}
        assert "Not an unchanged merged PR of yours" in _status_text(app)

        # Space again on a marked row unmarks without another check.
        table.cursor_coordinate = Coordinate(app.branches.index(mine), 0)
        await pilot.press("space")
        await pilot.pause()
        assert app.marked_branches == set()
        assert len(checked) == 2


async def test_space_on_unverified_remote_only_row_keeps_scope_off(make_app, monkeypatch):
    remote = _branch("feature/theirs", has_local=False, has_remote=True)
    remote.tip_sha = "abc123"
    app = make_app([remote], view="remote")
    monkeypatch.setattr(app.keeper, "prepare_owned_remote_cleanup", lambda rows, **kwargs: {})
    async with app.run_test() as pilot:
        await pilot.press("space")
        await app.workers.wait_for_complete()
        await pilot.pause()
        assert app.marked_branches == set()
        assert app.keeper.delete_remote is False
        assert app.keeper.owned_remote_tips == {}
        assert "remote kept" in _status_text(app)


async def test_space_on_stale_remote_only_row_skips_ownership_check(make_app, monkeypatch):
    stale = _branch("feature/stale", BranchStatus.STALE, has_local=False, has_remote=True)
    stale.tip_sha = "abc123"
    app = make_app([stale], view="remote")

    def prepare(rows, **kwargs):
        raise AssertionError("only merged rows are verified")

    monkeypatch.setattr(app.keeper, "prepare_owned_remote_cleanup", prepare)
    async with app.run_test() as pilot:
        await pilot.press("space")
        await pilot.pause()
        assert app.marked_branches == set()
        assert "Only merged remote branches can be marked" in _status_text(app)
