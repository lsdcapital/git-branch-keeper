"""Tests for machine-readable JSON output."""

import json
import sys
from pathlib import Path

import git
import pytest

from git_branch_keeper.cli.main import main
from git_branch_keeper.core import BranchKeeper
from git_branch_keeper.formatters.json_output import (
    _deletion_scope,
    _pr_status,
    _recommended_actions,
    analysis_to_dict,
    schema_to_dict,
)
from git_branch_keeper.models.branch import BranchAnalysisResult, BranchDetails, BranchStatus


def test_analysis_to_dict_is_json_serializable(git_repo, mock_config, temp_dir, monkeypatch):
    """The shared analysis model should serialize to stable JSON data."""
    fake_home = temp_dir / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)

    keeper = BranchKeeper(git_repo.working_dir, mock_config, tui_mode=True)
    analysis = keeper.analyze_branches(show_progress=False)
    payload = analysis_to_dict(keeper, analysis)

    encoded = json.dumps(payload)
    decoded = json.loads(encoded)

    assert decoded["ok"] is True
    assert decoded["operation"] == "branch.scan"
    assert decoded["mode"] == "read-only"
    assert decoded["schema_version"] == 5
    assert decoded["branches"]
    branch = decoded["branches"][0]
    assert "is_current_branch" in branch
    assert "last_commit_at" in branch
    assert "last_commit_date" not in branch
    assert "pr" in branch
    assert "pr_status" not in branch
    assert "comparison_to_main" in branch
    assert "merge_detection" in branch
    assert branch["deletion"]["blockers"] is not None
    assert all(
        "code" in blocker and "message" in blocker for blocker in branch["deletion"]["blockers"]
    )


def test_pr_status_includes_provider_metadata():
    """Structured JSON PR output includes PR head/merge metadata when available."""
    branch = BranchDetails(
        name="feature/pr",
        last_commit_date="2024-01-01",
        age_days=1,
        status=BranchStatus.MERGED,
        modified_files=False,
        untracked_files=False,
        staged_files=False,
        has_remote=True,
        sync_status="merged-pr",
        pr_details={
            "number": 35,
            "url": "https://github.com/acme/repo/pull/35",
            "head_sha": "abc123",
            "merge_commit_sha": "def456",
            "head_matches_local": True,
            "local_head_sha": "abc123",
        },
    )

    pr = _pr_status(branch, github_enabled=True, github_disabled_reason="")

    assert pr["status"] == "merged"
    assert pr["number"] == 35
    assert pr["head_sha"] == "abc123"
    assert pr["merge_commit_sha"] == "def456"
    assert pr["head_matches_local"] is True


def test_schema_to_dict_is_json_serializable():
    """Agents can inspect command capabilities and schema shape."""
    payload = schema_to_dict()
    decoded = json.loads(json.dumps(payload))

    assert decoded["ok"] is True
    assert decoded["schema_version"] == 5
    assert decoded["application"] == "git-branch-keeper"
    assert "branch.scan" in {command["name"] for command in decoded["capabilities"]["commands"]}
    assert "is_current_branch" in decoded["branch_scan_result"]["branch_fields"]
    assert "delete_remote_branch" in decoded["branch_scan_result"]["action_types"]


def test_merged_remote_only_json_action_requires_remote_flag():
    branch = BranchDetails(
        name="feature/remote-only",
        last_commit_date="2024-01-01",
        age_days=10,
        status=BranchStatus.MERGED,
        modified_files=False,
        untracked_files=False,
        staged_files=False,
        has_remote=True,
        has_local=False,
        sync_status="remote-only",
        tip_sha="a" * 40,
    )
    analysis = BranchAnalysisResult(
        branches=[branch],
        deletable_branches=[branch],
    )

    actions = _recommended_actions(analysis, delete_remote=False, remote_name="upstream")

    assert _deletion_scope(branch, delete_remote=False) == "none"
    assert actions == []

    actions = _recommended_actions(analysis, delete_remote=True, remote_name="upstream")

    assert _deletion_scope(branch, delete_remote=True) == "remote-only"
    assert actions == [
        {
            "expected_sha": "a" * 40,
            "type": "delete_remote_branch",
            "branch": "feature/remote-only",
            "reason": "merged",
            "scope": "remote-only",
            "destructive": True,
            "requires_confirmation": True,
            "commands": [
                {
                    "argv": [
                        "git",
                        "push",
                        "--force-with-lease=refs/heads/feature/remote-only:" + "a" * 40,
                        "--",
                        "upstream",
                        ":refs/heads/feature/remote-only",
                    ],
                    "shell": "git push --force-with-lease=refs/heads/feature/remote-only:"
                    + "a" * 40
                    + " -- upstream :refs/heads/feature/remote-only",
                }
            ],
        }
    ]


def test_cli_json_scan_outputs_clean_json(git_repo, temp_dir, monkeypatch, capsys):
    """--output json should print machine-readable scan results to stdout."""
    fake_home = temp_dir / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.chdir(git_repo.working_dir)
    monkeypatch.setattr(
        sys,
        "argv",
        ["git-branch-keeper", "--output", "json", "--no-interactive"],
    )

    assert main() == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)

    assert captured.err == ""
    assert payload["ok"] is True
    assert payload["operation"] == "branch.scan"
    assert payload["repo"]["path"] == git_repo.working_dir


def test_cli_json_scan_is_read_only(git_repo_with_branches, temp_dir, monkeypatch, capsys):
    """JSON scan mode should not run cleanup, even with cleanup-related CLI defaults."""
    fake_home = temp_dir / "home"
    fake_home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.chdir(git_repo_with_branches.working_dir)

    before = {head.name for head in git_repo_with_branches.heads}
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "git-branch-keeper",
            "--output",
            "json",
            "--no-interactive",
            "--filter",
            "merged",
        ],
    )

    assert main() == 0
    payload = json.loads(capsys.readouterr().out)
    after = {head.name for head in git_repo_with_branches.heads}

    assert payload["mode"] == "read-only"
    assert before == after


def test_cli_schema_command_outputs_json(monkeypatch, capsys):
    """schema command should be machine-readable."""
    monkeypatch.setattr(sys, "argv", ["git-branch-keeper", "schema", "--output", "json"])

    assert main() == 0
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is True
    assert payload["application"] == "git-branch-keeper"


def test_unsupported_json_command_returns_json_error(monkeypatch, capsys):
    """Commands without JSON support should still honor the JSON contract."""
    monkeypatch.setattr(sys, "argv", ["git-branch-keeper", "undo", "--output", "json"])

    assert main() == 2
    payload = json.loads(capsys.readouterr().out)

    assert payload["ok"] is False
    assert payload["error"]["code"] == "JSON_UNSUPPORTED_FOR_COMMAND"


def test_json_local_delete_commands_are_leased_and_work(git_repo):
    """Commands run later must fail if the branch moved, and succeed if it did not."""
    git_repo.git.checkout("-b", "feature/x")
    git_repo.git.commit("--allow-empty", "-m", "work")
    git_repo.git.push("origin", "feature/x")
    git_repo.git.checkout("main")
    tip = git_repo.heads["feature/x"].commit.hexsha
    branch = BranchDetails(
        name="feature/x",
        last_commit_date="2024-01-01",
        age_days=10,
        status=BranchStatus.MERGED,
        modified_files=False,
        untracked_files=False,
        staged_files=False,
        has_remote=True,
        has_local=True,
        sync_status="synced",
        tip_sha=tip,
    )
    analysis = BranchAnalysisResult(branches=[branch], deletable_branches=[branch])
    [action] = _recommended_actions(analysis, delete_remote=True, remote_name="origin")
    shells = [c["shell"] for c in action["commands"]]
    assert all("branch -D" not in c and "--delete" not in c for c in shells)

    git_repo.git.checkout("feature/x")
    git_repo.git.commit("--allow-empty", "-m", "arrived after the scan")
    git_repo.git.push("origin", "feature/x")
    git_repo.git.checkout("main")
    for command in action["commands"]:
        with pytest.raises(git.exc.GitCommandError):
            git_repo.git.execute(command["argv"])
    assert "feature/x" in [h.name for h in git_repo.heads]
    assert "origin/feature/x" in [r.name for r in git_repo.remote().refs]

    git_repo.git.update_ref("refs/heads/feature/x", tip)
    git_repo.git.push("origin", "+feature/x")
    for command in action["commands"]:
        git_repo.git.execute(command["argv"])
    git_repo.git.fetch("--prune")
    assert "feature/x" not in [h.name for h in git_repo.heads]
    assert "origin/feature/x" not in [r.name for r in git_repo.remote().refs]


def test_recommended_actions_remove_worktree_before_branch_delete(git_repo, tmp_path):
    """remove_worktree must precede branch deletion in recommended_actions."""
    git_repo.git.checkout("-b", "feature/wt-merged")
    git_repo.git.commit("--allow-empty", "-m", "work")
    git_repo.git.checkout("main")
    git_repo.git.merge("--no-ff", "feature/wt-merged", "-m", "merge")
    wt = tmp_path / "wt-merged"
    git_repo.git.worktree("add", str(wt), "feature/wt-merged")

    keeper = BranchKeeper(
        git_repo.working_dir,
        {
            "main_branch": "main",
            "protected_branches": ["main"],
            "stale_days": 30,
            "ignore_patterns": [],
            "github_token": None,
            "remote_branches": False,
            "refresh": True,
        },
    )
    analysis = keeper.analyze_branches(show_progress=False)
    payload = analysis_to_dict(keeper, analysis)
    actions = [
        a["type"]
        for a in payload["recommended_actions"]
        if a["branch"] == "feature/wt-merged" or a.get("worktree_path") == str(wt)
    ]
    assert "remove_worktree" in actions
    assert "delete_local_branch" in actions
    assert actions.index("remove_worktree") < actions.index("delete_local_branch")
