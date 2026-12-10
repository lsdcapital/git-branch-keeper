"""Configuration handling for git-branch-keeper"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

MAX_WORKERS = 64
MAX_SQUASH_SCAN_LIMIT = 100_000

_UNRESOLVED_ENV_VAR_RE = re.compile(r"\$(?:\{[A-Za-z_][A-Za-z0-9_]*\}|[A-Za-z_][A-Za-z0-9_]*)")

_KNOWN_CONFIG_FIELDS = frozenset(
    {
        "protected_branches",
        "ignore_patterns",
        "main_branch",
        "status_filter",
        "include_remote_branches",
        "stale_days",
        "interactive",
        "dry_run",
        "force",
        "delete_remote",
        "verbose",
        "debug",
        "refresh",
        "sequential",
        "workers",
        "squash_scan_limit",
        "github_token",
        "max_prs_to_fetch",
        "sort_by",
        "sort_order",
    }
)


def _is_strict_int(value: object) -> bool:
    """Return True for integers, excluding booleans (bool subclasses int in Python)."""
    return isinstance(value, int) and not isinstance(value, bool)


@dataclass
class Config:
    """Configuration for git-branch-keeper with validation."""

    # Branch filtering
    protected_branches: list[str] = field(default_factory=lambda: ["main", "master"])
    ignore_patterns: list[str] = field(default_factory=list)
    main_branch: str = "main"
    status_filter: str = "all"  # all, merged, stale, unstarted
    # Analyze branches that exist only on the remote. On by default for visibility;
    # deleting any remote ref still requires the separate delete_remote opt-in.
    include_remote_branches: bool = True

    # Stale branch threshold
    stale_days: int = 30

    # Execution modes
    interactive: bool = True
    dry_run: bool = False  # Only applies when a cleanup/delete action is requested
    force: bool = False
    # Explicit opt-in for every remote mutation: both matching remotes for local
    # branches and positively merged remote-only refs.
    delete_remote: bool = False
    verbose: bool = False
    debug: bool = False
    refresh: bool = False  # Force refresh, bypass cache
    sequential: bool = False  # Force sequential processing (disable parallelism)
    workers: int | None = None  # Number of parallel workers (None = auto-detect)
    squash_scan_limit: int = 500  # First-parent main commits to scan for squash patch-id

    # GitHub integration
    github_token: str | None = field(default=None, repr=False)
    max_prs_to_fetch: int = 500

    # Sorting options
    sort_by: str = "age"  # name, age, date, status
    sort_order: str = "asc"  # asc, desc

    def __post_init__(self):
        """Validate configuration after initialization."""
        self._validate_booleans()
        self._validate_stale_days()
        self._validate_status_filter()
        self._validate_main_branch()
        self._validate_protected_branches()
        self._validate_ignore_patterns()
        self._validate_workers()
        self._validate_github_token()
        self._validate_max_prs()
        self._validate_sort_by()
        self._validate_sort_order()
        self._validate_squash_scan_limit()

    def _validate_booleans(self):
        """Validate boolean flags are actual booleans (not truthy strings like 'false')."""
        for attr in (
            "include_remote_branches",
            "interactive",
            "dry_run",
            "force",
            "delete_remote",
            "verbose",
            "debug",
            "refresh",
            "sequential",
        ):
            value = getattr(self, attr)
            if not isinstance(value, bool):
                raise TypeError(f"{attr} must be a boolean, got {type(value).__name__}")

    def _validate_stale_days(self):
        """Validate stale_days is a positive integer."""
        if not _is_strict_int(self.stale_days):
            raise TypeError(f"stale_days must be an integer, got {type(self.stale_days).__name__}")
        if self.stale_days <= 0:
            raise ValueError(f"stale_days must be positive, got {self.stale_days}")

    def _validate_status_filter(self):
        """Validate status_filter is one of allowed values."""
        allowed = ["all", "merged", "stale", "unstarted"]
        if not isinstance(self.status_filter, str) or self.status_filter not in allowed:
            raise ValueError(f"status_filter must be one of {allowed}, got '{self.status_filter}'")

    def _validate_main_branch(self):
        """Validate main_branch is a non-empty string."""
        if not isinstance(self.main_branch, str):
            raise TypeError(f"main_branch must be a string, got {type(self.main_branch).__name__}")
        if not self.main_branch.strip():
            raise ValueError("main_branch cannot be empty")
        self.main_branch = self.main_branch.strip()

    def _validate_protected_branches(self):
        """Validate protected_branches is a list of strings."""
        if not isinstance(self.protected_branches, list) or not all(
            isinstance(value, str) for value in self.protected_branches
        ):
            raise ValueError("protected_branches must be a list of strings")

        # Copy so caller-owned lists are not mutated when ensuring main_branch is included
        self.protected_branches = list(self.protected_branches)
        if self.main_branch not in self.protected_branches:
            self.protected_branches.append(self.main_branch)

    def _validate_ignore_patterns(self):
        """Validate ignore_patterns is a list of strings."""
        if not isinstance(self.ignore_patterns, list) or not all(
            isinstance(value, str) for value in self.ignore_patterns
        ):
            raise ValueError("ignore_patterns must be a list of strings")
        self.ignore_patterns = list(self.ignore_patterns)

    def _validate_workers(self):
        """Validate workers is None or a bounded positive integer."""
        if self.workers is None:
            return
        if not _is_strict_int(self.workers):
            raise TypeError(f"workers must be an integer, got {type(self.workers).__name__}")
        if self.workers <= 0 or self.workers > MAX_WORKERS:
            raise ValueError(f"workers must be between 1 and {MAX_WORKERS}, got {self.workers}")

    def _validate_github_token(self):
        """Validate github_token is None or a string."""
        if self.github_token is not None and not isinstance(self.github_token, str):
            raise TypeError(
                f"github_token must be a string or null, got {type(self.github_token).__name__}"
            )

    def _validate_max_prs(self):
        """Validate max_prs_to_fetch is a positive integer."""
        if not _is_strict_int(self.max_prs_to_fetch):
            raise TypeError(
                f"max_prs_to_fetch must be an integer, got {type(self.max_prs_to_fetch).__name__}"
            )
        if self.max_prs_to_fetch <= 0:
            raise ValueError(f"max_prs_to_fetch must be positive, got {self.max_prs_to_fetch}")

    def _validate_sort_by(self):
        """Validate sort_by is one of allowed values."""
        allowed = ["name", "age", "date", "status"]
        if not isinstance(self.sort_by, str) or self.sort_by not in allowed:
            raise ValueError(f"sort_by must be one of {allowed}, got '{self.sort_by}'")

    def _validate_sort_order(self):
        """Validate sort_order is one of allowed values."""
        allowed = ["asc", "desc"]
        if not isinstance(self.sort_order, str) or self.sort_order not in allowed:
            raise ValueError(f"sort_order must be one of {allowed}, got '{self.sort_order}'")

    def _validate_squash_scan_limit(self):
        """Validate squash_scan_limit is a bounded positive integer."""
        if not _is_strict_int(self.squash_scan_limit):
            raise TypeError(
                f"squash_scan_limit must be an integer, got {type(self.squash_scan_limit).__name__}"
            )
        if self.squash_scan_limit <= 0 or self.squash_scan_limit > MAX_SQUASH_SCAN_LIMIT:
            raise ValueError(
                f"squash_scan_limit must be between 1 and {MAX_SQUASH_SCAN_LIMIT}, "
                f"got {self.squash_scan_limit}"
            )

    def to_dict(self) -> dict:
        """Convert config to dictionary for backward compatibility."""
        return {
            "protected_branches": self.protected_branches,
            "ignore_patterns": self.ignore_patterns,
            "main_branch": self.main_branch,
            "status_filter": self.status_filter,
            "include_remote_branches": self.include_remote_branches,
            "stale_days": self.stale_days,
            "interactive": self.interactive,
            "dry_run": self.dry_run,
            "force": self.force,
            "delete_remote": self.delete_remote,
            "verbose": self.verbose,
            "debug": self.debug,
            "refresh": self.refresh,
            "sequential": self.sequential,
            "workers": self.workers,
            "squash_scan_limit": self.squash_scan_limit,
            "github_token": self.github_token,
            "max_prs_to_fetch": self.max_prs_to_fetch,
            "sort_by": self.sort_by,
            "sort_order": self.sort_order,
        }

    def get(self, key: str, default=None):
        """Get config value by key for backward compatibility."""
        return getattr(self, key, default)

    @classmethod
    def from_dict(cls, config_dict: dict) -> Config:
        """Create Config from dictionary."""
        filtered = {k: v for k, v in config_dict.items() if k in _KNOWN_CONFIG_FIELDS}
        return cls(**filtered)


def _read_config_file(candidate: Path, *, allow_token: bool) -> dict:
    """Load and validate a single JSON config file."""
    with candidate.open(encoding="utf-8") as source:
        data = json.load(source)
    if not isinstance(data, dict):
        raise TypeError(f"Configuration must be a JSON object: {candidate}")

    unknown_keys = sorted(set(data) - _KNOWN_CONFIG_FIELDS)
    if unknown_keys:
        raise ValueError(f"Unknown configuration key(s) in {candidate}: {', '.join(unknown_keys)}")

    for key in ("protected_branches", "ignore_patterns"):
        if key in data and (
            not isinstance(data[key], list)
            or not all(isinstance(value, str) for value in data[key])
        ):
            raise ValueError(f"{key} must be a list of strings")

    if "github_token" in data:
        if not allow_token:
            # Repo-local config files are untrusted (they may be committed in a
            # cloned repository). Never expand environment variables or read
            # credentials from them.
            data.pop("github_token", None)
        elif data["github_token"] is not None:
            if not isinstance(data["github_token"], str):
                raise TypeError("github_token must be a string or null")
            expanded = os.path.expandvars(data["github_token"])
            if _UNRESOLVED_ENV_VAR_RE.search(expanded):
                raise ValueError("Unresolved environment variable in github_token")
            data["github_token"] = expanded

    return data


def load_config(path: str | None = None) -> dict:
    """Load configuration files; malformed protection rules must stop startup.

    When no explicit ``--config`` path is given, loads ``~/.git-branch-keeper.json``
    (trusted user config) and overlays ``./git-branch-keeper.json`` (repo-local
    config). Repo-local config cannot set ``github_token`` (preventing env-var
    exfiltration from cloned repositories) and can only add to—never strip—the
    user's ``protected_branches``.
    """
    if path:
        return _read_config_file(Path(path), allow_token=True)

    user_path = Path.home() / ".git-branch-keeper.json"
    repo_path = Path.cwd() / "git-branch-keeper.json"

    user_data = _read_config_file(user_path, allow_token=True) if user_path.exists() else {}
    repo_data = _read_config_file(repo_path, allow_token=False) if repo_path.exists() else {}

    if not repo_data:
        return user_data
    if not user_data:
        return repo_data

    merged = {**user_data, **repo_data}
    if "protected_branches" in user_data or "protected_branches" in repo_data:
        merged["protected_branches"] = list(
            dict.fromkeys(
                user_data.get("protected_branches", []) + repo_data.get("protected_branches", [])
            )
        )
    return merged
