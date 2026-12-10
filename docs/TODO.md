# TODO — Review Findings (2026-12-10)

Findings from a full repository review across deletion safety, merge detection,
GitHub integration, caching/undo, config security, TUI/CLI/JSON, packaging/CI,
docs, and tests. Grouped into issue-sized buckets for triage before opening
GitHub issues or PRs. Check the box and note the fixing commit/test when done.

## 1. Deletion safety & ref resolution 🔴 High

- [x] **1.1 Qualify all refs (`refs/heads/`, `refs/remotes/`) and pass `--` to Git CLI**
  - `services/git/refs.py:127-142`, `services/git/merge_detector.py:191-207`,
    `services/git/branch_queries.py:80, 93, 146-148`, `services/git/worktrees.py:347-351, 523, 534`.
  - `BranchRefResolver.resolve()` returns short names (`feat` / `origin/feat`). Git CLI
    resolves `refs/tags/<name>` before branches while GitPython's `repo.refs[name]`
    resolves branches first, allowing a same-named tag (`refs/tags/origin/feat`) to make
    an unmerged remote-only branch pass `git cherry` and be deleted. Missing `--` before
    positional refs/paths also exposes path ambiguity and `-flag` option injection.
  - Fix: return canonical `refs/heads/...` / `refs/remotes/...` from `resolve()` (and
    resolve `main_branch` through it), replace `repo.refs[rev]` with `repo.commit(full_ref)`,
    remove the broken `if self.is_tag(branch_name)` guard, and pass `--` in `git diff`,
    `git reflog`, and `git worktree add/remove`.

- [x] **1.2 Close TOCTOU & checkout-safety gaps in both local deletion paths**
  - `services/git/operations.py:391-438, 504-514, 528-546`, `core/branch_keeper.py:504-549`.
  - `repo.delete_head` (`git branch -d`) runs after multi-second remote/merge checks
    without comparing `expected_sha` (deleting new upstream-reachable commits while
    journaling the stale SHA). Conversely, `git update-ref -d` bypasses Git's `HEAD` and
    worktree checkout guards, and `GitOperations.delete_branch()` performs no fresh
    `HEAD`/worktree check before mutating the ref.
  - Fix: re-check `HEAD` and `worktree_service.find_worktree_for_branch(..., refresh=True)`
    immediately before deleting the ref, always compare-and-delete against `deleted_sha`,
    and include local deletion inside the `try/finally` journaling block.

- [x] **1.3 Enforce protected-branch guards in local deletion & read validated `self.config` in `BranchKeeper.__init__`**
  - `core/branch_keeper.py:90-124, 356-557, 1738-1771`, `services/git/operations.py:349-527`.
  - `BranchKeeper.__init__` builds `self.config = Config.from_dict(config)` (which strips
    `main_branch` and appends it to `protected_branches`), then reads raw `config.get(...)`
    instead of `self.config` — leaving custom `main_branch` (e.g. `develop`) unprotected.
    Local `delete_branch()` and `perform_deletion()` also lack an explicit
    `is_protected_name` guard.
  - Fix: read all attributes in `BranchKeeper.__init__` from `self.config`, and refuse
    protected/`main_branch` targets at the top of `BranchKeeper.delete_branch()`,
    `perform_deletion()` (branches and worktrees), and `GitOperations.delete_branch()`.

- [x] **1.4 Harden `git cherry` (`_check_patch_equivalent`) against whitespace and merge commits**
  - `services/git/merge_detector.py:616-673` (compare `242-249`).
  - Squash detection enforces `git patch-id --verbatim`, but `git cherry` strips all
    whitespace and ignores merge commits (`--no-merges`), allowing whitespace-only
    behavioral changes or manual conflict-resolution edits in merge commits to pass as
    `MERGED`.
  - Fix: skip `_check_patch_equivalent()` when `rev-list --merges --count main..rev > 0`,
    and verify verbatim patch-ids before accepting `git cherry` `-` lines as deletion proof.

- [x] **1.5 Check live filesystem state before `force=True` worktree removal; stop global `worktree prune --expire=now` in read-only queries**
  - `core/branch_keeper.py:681-704, 1616, 1757-1762`, `services/git/worktrees.py:213-264, 337, 518-524`.
  - `perform_deletion()` elevates to `force=True` (`git worktree remove --force`) based on
    `"[ORPHANED]" in wt.notes` rather than live filesystem state (breaks if a path contains
    `[ORPHANED]` or was remounted/recreated before confirm). Meanwhile read-only
    `get_worktree_info()` runs `git worktree prune --expire=now`, globally pruning
    temporarily unmounted user worktrees and racing with concurrent
    `create_temporary_worktree()` threads.
  - Fix: set `worktree_is_orphaned` explicitly and verify `not os.path.lexists(path)` at
    execution time; remove global `worktree prune --expire=now` from read-only queries and
    track active process-owned temp worktrees under a lock.

## 2. GitHub PR safety, concurrency & API cost 🔴 High

- [x] **2.1 Fix `merged_pr_is_proof()` false positive when a branch has both a historical merged PR and an active open PR**
  - `services/git/github.py:268-292`, `services/branch_status_service.py:21-32, 77-94`,
    `core/branch_keeper.py:2015-2020, 2074, 2148-2154`.
  - `pr_data["merged"]` is `bool(merged_pr_list)` while `head_sha`/`base_ref` come from
    `selected_pr` (which prefers `open_pr_list`). A reused branch with an old merged PR and
    a new open PR targeting `main` at the local tip gets `merged=True`, `head_matches_local=True`,
    `base_ref=main`, and `count=1`; `BranchStatusService` checks `merged_pr_is_proof()` before
    `count > 0`, classifying an open-PR branch as `MERGED`. Also `sync_status = MERGED_PR`
    at `branch_keeper.py:2148` does not use `merged_pr_is_proof()`.
  - Fix: require `count == 0` and `bool(merged_at)` in `merged_pr_is_proof()`, keep open-PR
    and merged-PR metadata separate in `github.py`, check `is_protected_name` and `count > 0`
    first, and reuse `merged_pr_is_proof()` for `SyncStatus.MERGED_PR`.

- [x] **2.2 Fix PyGithub cross-thread connection race**
  - `services/git/github.py:93-123, 259, 265-267, 322, 353-357`, `core/branch_keeper.py:1434-1448`.
  - A single `Github`/`Repository` instance is shared across up to 8–10 worker threads;
    PyGithub's persistent `HTTPSRequestsConnectionClass` mutates unlocked `self.url` /
    `self.headers` between `request()` and `getresponse()`, risking cross-branch PR
    response corruption (and silent loss of open-PR protection).
  - Fix: use `threading.local()` per-thread clients (tracked and closed in `close()`) or
    serialize PyGithub requests with a lock.

- [x] **2.3 Strip credentials & validate hosts/schemes in GitHub URL parsing and link formatting**
  - `core/branch_keeper.py:133, 1494-1507`, `services/git/github.py:108-118`,
    `formatters/links.py:20-115`, `ui/app.py:990-993`.
  - `_get_github_base_url()` leaks embedded HTTPS remote tokens
    (`https://x-access-token:ghp_...@github.com/...`) into CLI links, TUI `open_url`, and
    JSON output, uses `.replace(".git", "")` (corrupting names like `my.github.io`), accepts
    any URL containing `"github.com"`, and crashes on SSH host aliases
    (`git@github.com-work:org/repo.git`). `links.py` interpolates `[link={url}]{display}[/link]`
    unescaped.
  - Fix: centralize strict URL parsing (`urlparse` + SCP regex, hostname check, strip
    userinfo, `.removesuffix(".git")`), validate `http`/`https` in `action_open_pr`, and
    render links with `rich.text.Text` + `Style(link=url)`.

- [x] **2.4 Eliminate GitHub API amplification & fix analysis/ownership edge cases**
  - `services/git/github.py:229-243, 254-272, 318-320`, `core/branch_keeper.py:256, 2054-2157`.
  - Protected branches query `get_pulls(state="all", base=branch_name)` on every run and
    discard non-open PRs; non-protected branches call `bool(pr.merged)`, triggering N+1
    per-PR HTTP fetches (`pr.merged_at is not None` avoids this).
  - Also: surface `setup_failed` during `get_pr_data_for_branch()` instead of returning `{}`;
    compare `head_repo` case-insensitively in `_owned_merged_pr()`; sort merged PRs by
    `merged_at`; check `is_protected_name` at `branch_keeper.py:2054`; avoid running full
    squash scans inside `get_branch_sync_status()` for branches already resolved by PR data.

## 3. Config security & validation 🔴 High

- [x] **3.1 Restrict repo-local `git-branch-keeper.json` from stealing env vars or stripping protections**
  - `config.py:168-196`, `services/git/github.py:70-77`, `cli/main.py:81-115`.
  - Auto-loading `./git-branch-keeper.json` before `~/.git-branch-keeper.json` shadows the
    user's config and runs `os.path.expandvars` on `github_token` (with higher priority than
    `GITHUB_TOKEN`/`GH_TOKEN`). A malicious repo can exfiltrate arbitrary env vars
    (`"$AWS_SECRET_ACCESS_KEY"`), clear `protected_branches`, or set extreme `workers` /
    `squash_scan_limit`.
  - Fix: ignore/disallow `github_token` (and arbitrary `expandvars`) in repo-local configs,
    give env vars higher precedence than config files, merge/union `protected_branches` with
    user/default protections instead of letting repo config wipe them, and cap `workers` /
    `squash_scan_limit`.

- [x] **3.2 Harden `Config` runtime validation, redact `repr`, and fix example config**
  - `config.py:11-107, 137-166, 185-195`, `git-branch-keeper.example.json:11`.
  - Missing type checks allow `"false"` as truthy bool, `true` as `stale_days=1`, non-int
    crashes, unvalidated `workers`, in-place mutation of caller's `protected_branches`, and
    silent dropping of unknown keys (e.g. typo `"protected_branch"`). `Config.__repr__`
    exposes plaintext `github_token`. `git-branch-keeper.example.json` ships placeholder
    `"github_token": "your-github-token-here"`, which fails closed and blocks deletions if
    copied verbatim.
  - Fix: enforce strict types on all fields in `Config.__post_init__`, warn/error on unknown
    keys, set `github_token: str | None = field(default=None, repr=False)`, and change
    `git-branch-keeper.example.json` to `"github_token": null`.

## 4. Cache locking & undo/journal reliability 🔴 High

- [x] **4.1 Fix cache file locking, shared `.tmp` race, and validation/deserialization mismatch**
  - `services/cache_service.py:42-82, 217-234, 257-258, 292-355, 434-499, 555-605, 646-754`.
  - Readers lock `<hash>.json` while writers lock `<hash>.tmp` (different inode) and open
    the fixed `.tmp` path with `"w"` *before* calling `flock`, truncating active writes.
    Missing `os.fsync()`. `_validate_cache_data` is looser than `deserialize_branch()`, so
    corrupt `stable: True` entries silently vanish from analysis results.
  - Fix: lock a dedicated `.lock` sibling file around reads and read-modify-write cycles
    (with `msvcrt` fallback on Windows), write via `NamedTemporaryFile` + `fsync` +
    `os.replace`, validate all required fields/types (treating non-deserializable rows as
    stale), and deduplicate `remove_branch_from_cache` / `remove_branches_from_cache`.

- [x] **4.2 Fix cache repo scoping, remote drift invalidation, and `main_tip_sha=None` hole**
  - `services/cache_service.py:42-52, 103-105, 154-191, 292-332`.
  - Cache hashes invocation path instead of `common_dir` (diverges across worktrees), omits
    `remote_name` and `remote_tip_sha` (misses remote pushes when local tip is unchanged),
    prunes remote-only entries when `--no-remote-branches` runs, and disables main-rewrite
    invalidation if `main_tip_sha` is `None`. `_branches_reachable_from` fails for
    remote-only `main_branch`.
  - Fix: key cache by canonical `common_dir`, store/validate `remote_name` and
    `remote_tip_sha`, never persist `stable=True` when `tip_sha`/`main_tip_sha` is `None`,
    only prune remote-only entries when `include_remote=True`, and resolve `main_branch` in
    `_branches_reachable_from`.

- [x] **4.3 Harden `undo_service` remote push, atomic ref creation, and `deletions.jsonl` resilience**
  - `services/undo_service.py:32-54, 82-125`, `services/deletion_journal.py:46-69, 77-163`.
  - `remote.push(...)` discards `PushInfoList` (silently reporting rejected pushes as
    success) and omits `--force-with-lease=refs/heads/<branch>:` (can overwrite recreated
    remotes). `repo.create_head()` raises uncaught `OSError` on D/F conflicts, skips
    `sha`/`branch_name` validation (allowing `refs/heads/main` bypass / leading `-`), and
    writes no reflog.
  - Non-dict JSON lines in `deletions.jsonl` abort parsing and hide all newer entries;
    `_repo_key` omits `search_parent_directories=True` (breaking `gbk undo` from subdirs);
    undoing a remote-only branch creates an unwanted local branch; `pick_latest_batch`
    breaks on legacy `batch_id=None` and ignores `"restored"` entries; `~/.git-branch-keeper/*`
    files use default umask instead of `0700`/`0600`.
  - Fix: push via `repo.git.push` with `--force-with-lease=refs/heads/<branch>:`, validate
    `sha`/`branch_name` and create refs with `git update-ref --create-reflog ... 0*40`,
    guard `isinstance(entry, dict)`, record `had_local`, use `search_parent_directories=True`,
    handle `batch_id=None` + `"restored"` entries, and enforce `0700`/`0600` + `fsync`.

## 5. TUI marking, refresh & deletion feedback 🔴 High

- [x] **5.1 Re-validate preserved marks on refresh & tighten marking/confirmation guards**
  - `ui/app.py:350-355, 732-824, 1215-1266`, `formatters/status.py:107-125, 193`.
  - Refresh preserves `force_marked_branches` solely by name, allowing a newly `ACTIVE`
    remote branch (or dirty worktree) to be force-deleted on confirm.
  - `_is_markable_status` and `_handle_delete_confirmation` accept `worktree_is_orphaned`
    without checking `status in (STALE, MERGED)`, allowing normal `Space` marking to delete
    `UNSTARTED` parent branches.
  - `_mark_with_hierarchy` omits `current_branch`, `in_worktree` (when no worktree row is
    visible), and `None` file-status checks.
  - Fix: re-validate all preserved marks in `_apply_analysis_result` (notifying if dropped),
    gate parent branch eligibility on `STALE`/`MERGED` separately from orphaned worktrees,
    enforce `current_branch`/`in_worktree`/unknown-status checks in `_mark_with_hierarchy`,
    and handle `BranchStatus.ACTIVE` explicitly in `format_deletion_reason`.

- [x] **5.2 Return structured results from `GitOperations.delete_branch()`, stop stdout corruption in TUI, and fix paired-branch row updates**
  - `services/git/operations.py:26, 398-524, 595-664`, `core/branch_keeper.py:472, 551-558`,
    `ui/app.py:1296-1373`.
  - `operations.py` prints unescaped Rich output directly to stdout via a module-level
    `Console` even in TUI mode; returns `True` when local delete succeeds and remote push
    fails (so TUI reports plain success); swallows `ValueError` reasons into a generic
    message; ignores GitHub PR merge proof for paired remote deletion; leaves stale tracking
    refs when `live_sha is None`.
  - In `All`/`Remote` views, deleting a paired branch locally-only removes the row
    completely even though the remote ref still exists (and partial worktree removal leaves
    parent `in_worktree` stale).
  - Fix: return a structured `BranchDeletionResult` (local/remote outcome + detail), stop
    direct `console.print` in `operations.py` under `tui_mode`, surface partial remote
    failures in the TUI, keep paired branches as `has_local=False` after local-only delete,
    and honor PR merge proof + discard stale tracking refs in `operations.py`.

- [x] **5.3 Fix TUI confirmation modal, `TabbedInfoScreen`, TUI undo, sorting, and worker races**
  - `ui/app.py:163-164, 217-227, 325-348, 446-456, 1167-1206, 1400-1513, 1558-1588, 1752-1767`,
    `ui/screens.py:367, 414, 541-596, 688, 751-775, 941, 954`, `core/branch_keeper.py:1175-1206`.
  - Confirmation modal counts stale paired branches as remote deletions and omits worktree
    removal paths (and force-worktree danger warnings).
  - `TabbedInfoScreen`: `border_title` parses raw `str` as markup (`Content(...)` prevents
    `MarkupError`); `_build_comparison_tab` breaks on remote-only branches and omits `--`;
    `_build_deletion_blockers` misses `current_branch`; `_build_info_tab` isn't scrollable;
    `compose()` runs sync git/temp-worktree commands on UI thread; `_build_diff_tab` reads
    untracked files unboundedly.
  - TUI undo (`u`) wipes its own status banner via `refresh_data()`, stacks modals, shows
    manual `git push` even on total failure without `shlex.join`, ignores `--dry-run`, and
    blocks the UI thread.
  - `sort_branches()` with `sort_order="desc"` on `name`/`date` puts protected branches
    last; view-switching can sort worktree rows above their parent and re-mark cleared
    selections; startup ignores configured `--sort-by`/`--sort-order`; progress ticks read
    `keeper.repo` concurrently with worker threads and `action_quit` closes `keeper` while
    worker threads are running.

## 6. CLI, signal handling & JSON output 🔴 High

- [x] **6.1 Remove import-time `SIGINT` handler and fix CLI TTY / lifecycle / arg-parsing bugs**
  - `core/branch_keeper.py:60-74`, `cli/main.py:78-197`, `cli/args.py:19-35, 98-107`,
    `cli/undo.py:113, 121`.
  - Importing `BranchKeeper` installs a `SIGINT` handler that prints plain text and calls
    `sys.exit(1)` immediately (breaking `cli/main.py`'s `KeyboardInterrupt` handler,
    corrupting `--json`, risking unjournaled deletions, and bypassing Textual teardown).
  - Auto-TUI checks only `sys.stdin.isatty()`, launching Textual into pipes/redirects;
    `--json` silently ignores `--delete`/`--force` and swallows `--refresh` errors;
    `cli/main.py` never calls `keeper.close()` and prints `--debug`/`--refresh` text before
    TUI starts; `cli/undo.py` crashes with empty `Error: ` on EOF stdin; `nargs="*"` on
    `--protected`/`--ignore` greedily consumes `undo`.

- [x] **6.2 Escape untrusted Rich markup & shell-quote undo restore commands**
  - `cli/main.py:150-151, 163-166`, `cli/undo.py:35-41, 83, 101, 110, 129-143`.
  - Raw `remote_sync_error`, `--debug` config values, and `undo` target/branch/error
    strings crash Rich with `MarkupError` on `[`/`[/]`. Manual `git push` instructions
    lack `shlex.join`, and `cli/undo.py:135` returns early on partial failure before
    printing remote restore commands for branches that did succeed.

- [x] **6.3 Fix JSON `recommended_actions` ordering, `--` separators, scope, and schema alignment**
  - `formatters/json_output.py:80-81, 97-189, 418-493, 510-582, 714-723`.
  - Emit `remove_worktree` actions *before* branch deletions (so `update-ref -d` doesn't
    corrupt an active worktree's `HEAD`).
  - Insert `--` in `git branch -d`, `git push`, and `git worktree remove`.
  - Stop recommending remote deletion for unmerged `STALE` paired branches under `--remote`,
    and avoid emitting empty/mismatched `commands` when `tip_sha` is `None`.
  - Align `schema_to_dict()` (`REMOTE_DELETION_DISABLED`, `CURRENT_BRANCH`), stop setting
    `deletion.deletable = true` on worktree rows and the current branch, and report
    `non_github_repository` instead of `missing_github_token` for non-GitHub repos.

## 7. Packaging, CI & Makefile 🔴 High

- [x] **7.1 Exclude `.claude/` and internal files from sdist; remove unused `MANIFEST.in`**
  - `.gitignore`, `pyproject.toml`, `MANIFEST.in`.
  - `dist/git_branch_keeper-0.2.0.tar.gz` bundles untracked `.claude/settings.local.json`,
    `.github/`, `CLAUDE.md`, `docs/TODO.md`, `Makefile`, and `uv.lock` because Hatchling
    ignores `MANIFEST.in` and `.claude/` is not gitignored.
  - Fix: add `.claude/` to `.gitignore`, configure `[tool.hatch.build.targets.sdist]`, and
    delete `MANIFEST.in`.

- [x] **7.2 Fix `release.yml`, `ci.yml`, `Makefile`, and `pyproject.toml` hygiene**
  - `.github/workflows/release.yml:7-57`, `.github/workflows/ci.yml:1-9, 88-92`,
    `Makefile:1-72`, `pyproject.toml:11, 20, 35-46`.
  - `release.yml`: pass `tag_name` to `softprops/action-gh-release` (fixing
    `workflow_dispatch`), require/validate `version_tag`, detect prereleases, and gate
    release behind test/lint checks.
  - `ci.yml`: add `fetch-depth: 0` in `build` (for `hatch-vcs`) and top-level
    `permissions: contents: read`.
  - `Makefile`: fix `.PHONY: type-check` vs `typecheck:`, drop `--fix` from `lint:`,
    expand `clean:` (`.ruff_cache`, `.coverage`, `htmlcov`), stop ratcheting runtime
    `dependencies` floors in `update-bounds`.
  - `pyproject.toml`: set `asyncio_default_fixture_loop_scope = "function"` (silences
    pytest warning) and migrate to PEP 639 `license = "MIT"`.

## 8. Test suite, logging & documentation sync 🔴 High / 🟠 Medium

- [x] **8.1 Repair misleading/vacuous tests and close high-value coverage gaps**
  - `tests/test_status_detection.py:1-255` (tests a local copy-pasted helper and zero
    production code — extract shared `parse_git_status_porcelain()` and test it).
  - `tests/test_edge_cases.py:48-72`, `tests/test_git_service.py:204-235`,
    `tests/test_remote_deletion.py:49` (protected-remote tests never pass
    `delete_remote=True` and mock `mock_remote.push` instead of `repo.git.push`).
  - Strengthen vacuous tests in `test_integration.py:94-110`, `test_edge_cases.py:17-30,
    78-104, 205-239`, `test_git_service.py:72-78, 129-134`, `test_github_service.py:204-231`;
    backdate `stale/old-branch` in `tests/conftest.py:111-118`; fix `FrozenDateTime`
    mutation in `test_cache_refresh.py:112`, `@patch.dict(clear=True)` in
    `test_github_service.py:37`, and duplicated `isolated_home` fixtures.
  - Add coverage for `cli/undo.py` (52%), `services/display_service.py` `show_summary=True`
    (52%), `cli/main.py` error/JSON paths (66%), and `ui/screens.py` (63%).

- [x] **8.2 Fix logging FD leak & handler bugs; fix `get_remote_url` and resource leaks**
  - `utils/logging.py:22-28, 57-73`, `utils/remotes.py:44-58`,
    `services/branch_status_service.py:127-129`, `services/git/branch_queries.py:599-629`,
    `core/branch_keeper.py:100, 1484-1490, 2217-2243, 2314-2322`.
  - Close removed handlers in `setup_logging()` (eliminates `ResourceWarning` in tests),
    restore `record.levelname` in `ColoredFormatter`, use `encoding="utf-8"` + `0o600` +
    append/rotating logs (don't enable debug file logging on `--json` unless `--debug`).
  - Handle URL-less remotes in `get_remote_url`; use `fnmatchcase` in
    `should_ignore_branch`; close `git.Repo` instances and wrap `ThreadPoolExecutor` in
    `try/finally`; fix `_process_single_branch()` treating worktree `{"error": ...}` as
    clean (and probing each worktree 4×); fix `get_divergence_info()` capping counts at 10
    and crashing on `bytes` commit messages; handle orphan branches in
    `get_comparison_to_main()`; clear auxiliary caches in `MergeDetector` and pass
    `--no-ext-diff` to `git diff`.

- [x] **8.3 Sync CLI/TUI legends and outdated documentation**
  - Code legends: `constants.py:78-90` (`LEGEND_TEXT` still shows `✓ = Has remote branch`,
    `✗ = Local only`, `@ = Current branch`, `M/U/S`) and `services/display_service.py:121-125`
    (`Yellow = Would be cleaned up` vs actual `Red`).
  - Docs: `README.md:96` (`r` shortcut contradicts line 43), `docs/usage.md:13-44, 117,
    151-161, 208-221` (wrong `--sort-order` default, missing `--json`/`schema`/`--workers`/
    `unstarted`, `undo` batch vs single-branch, `"${GITHUB_TOKEN}"` footgun),
    `SAFETY.md` (placeholder `yourusername` URL, JSON comments advice, stale colors/symbols,
    contradicted safety claims), `CONTRIBUTING.md` & `PULL_REQUEST_TEMPLATE.md` (stale
    module layout, "tests to be added", `mypy git_branch_keeper`), `RELEASE.md` (missing
    `PUBLISH_TO_PYPI` opt-in & `0.2.0`), `CHANGELOG.md`, `CLAUDE.md:339-341, 383-386`.

## 9. Structural cleanup & dead code 🟡 Low

- [x] **9.1 Consolidate duplicated status/blocker helpers and split `BranchKeeper`**
  - `git status --porcelain` parsing consolidated into `utils/git_status.py` (`parse_git_status_porcelain`),
    and deletion-blocker rules aligned across `BranchValidationService`, `ui/app.py`, `ui/screens.py`,
    and `formatters/json_output.py`.
  - *(Note: splitting `core/branch_keeper.py` and `ui/app.py` into smaller modules is deferred to a
    dedicated structural refactor PR to keep this hardening pass focused.)*

- [x] **9.2 Remove dead code & unused config/symbols**
  - Wired `max_prs_to_fetch` into `GitHubService.prefetch_pr_data()`, removed `_confirm_deletion`,
    `load_additional_data`, `has_cleanup_blockers`, `in_git_operation`, `github_api_url`, and
    unused exception classes in `exceptions.py` (`SyncStatus` members kept for compatibility).

## 10. Refresh performance (400+ branches / N+1) 🔴 High

Audit of refreshing a 400-branch repo revealed 7 major N+1 / O(N²) bottlenecks:

- [x] **10.1 Batch GitHub PR fetching (eliminate 400+ serialized REST calls)**
  - `core/branch_keeper.py:2223-2225`, `services/git/github.py:99, 271-324`.
  - `_process_single_branch` makes 1 REST call per branch behind `_api_lock` (60–120s cold,
    15–30s warm on 400 branches).
  - Fix: batch-fetch open PRs once (`state="open", per_page=100`), batch closed/merged PRs
    via GraphQL or paginated `state="closed"` with `ETag`, and index by `head.ref`/`base.ref`.

- [x] **10.2 Batch squash-merge scan (`git log -p | git patch-id --verbatim`) + single-flight locking**
  - `services/git/merge_detector.py:244-316, 461-468, 755-881`.
  - `_main_commit_signature` spawns up to `500 × git show` + `500 × git patch-id`,
    multiplied by W concurrent workers racing with no single-flight lock (1,000–8,000
    subprocesses).
  - Fix: run one `git log --first-parent -n <limit> -p --no-color <main> | git patch-id --verbatim`
    under a single-flight lock to build a `dict[patch_id, commit_sha]` (O(1) lookup per branch),
    add single-flight to `_is_on_main_first_parent`, and drop redundant `list(repo.iter_commits(...))`.

- [x] **10.3 Eliminate double execution in `_determine_branch_status()` / `get_branch_sync_status()`**
  - `core/branch_keeper.py:2108-2199`, `services/git/branch_queries.py:107-158`.
  - Branches already proven `MERGED` via PR or `UNSTARTED` still run `get_branch_sync_status()`
    (including uncached `is_unstarted_branch()` + full 500-commit squash scan) only to have
    `sync_status` overwritten immediately after. `_remote_sync_status` materializes all
    commits twice instead of `git rev-list --left-right --count`.
  - Fix: skip `get_branch_sync_status()` when `status in (MERGED, UNSTARTED)`, pass
    `skip_merge_check=True` for `ACTIVE`/`STALE`, and use `rev-list --left-right --count`.

- [x] **10.4 Batch `git for-each-ref` metadata + `--merged=<main>` + thread-local `git.Repo`**
  - `services/git/refs.py:56-105`, `services/git/branch_queries.py:61-178`,
    `services/git/merge_detector.py:519, 603`, `services/cache_service.py:45, 100`.
  - ~4,500–5,600 unclosed `git.Repo()` instantiations + ~800–1,200 per-branch reachability
    subprocesses + 2–5 full ref scans per refresh.
  - Fix: single `git for-each-ref` populating `tip_sha` + `committed_date` in `BranchRefState`
    (with single-flight lock, shared with `CacheService`), single `git for-each-ref --merged=<main>`
    for O(1) reachability, and `threading.local()` `git.Repo` reuse.

- [x] **10.5 Eliminate O(N²) TUI progress-tick stalls & 4× redundant worktree `git status`**
  - `ui/app.py:446-456, 835-915`, `core/branch_keeper.py:691, 1046-1078, 1475-1503, 2254-2280`.
  - `_set_analysis_progress` calls full `_update_status()` (~6N scans) on every branch tick
    (~960k checks for 400 branches); `_process_branches_parallel` scans `pending` twice per
    completion; `_process_single_branch` calls `get_branch_status_details()` for all 400
    branches even though `_apply_dynamic_worktree_status()` overwrites it immediately.
  - Fix: only update `#status-dynamic` during refresh, throttle progress ticks & track
    running/queued in O(1), remove `get_branch_status_details()` from `_process_single_branch`,
    and compute each worktree's `git status` once.

---

## Archive: Review Findings (2026-09-26)

Findings from a full review of deletion safety, merge detection, and the TUI/CLI layer.
Each item was traced in code; items marked *(repro)* were reproduced in a throwaway repo.
Ordered by severity. Check the box and add the fixing commit when done.

### 🔴 High — can delete unmerged work or misreport a deletion

- [x] **1. Whitespace-only commits make an unmerged branch look squash-merged** *(repro)*
  - `services/git/merge_detector.py:207`, `:277`, `:680` pass
    `--ignore-space-change --ignore-blank-lines` when building patch-id diffs.
  - A post-squash commit that only re-indents code (behavior change in Python/YAML)
    vanishes from the combined diff, so the branch exact-matches the squash commit.
    The deletion-time re-check uses the same flags, and `-D` is used because the branch
    is not an ancestor of HEAD.
  - Fix: drop both flags in all three places (`git patch-id` already normalizes
    intra-line whitespace). Add a regression test.
  - **Done:** flags dropped *and* `git patch-id --verbatim` — the default patch-id strips
    all whitespace, so a re-indent inside a file the branch adds still collided. Requires
    git ≥ 2.39 (README updated); older git disables squash detection rather than guess.
    Test: `test_merge_detection_accuracy.py::test_whitespace_only_commit_after_squash_is_not_merged`.

- [x] **2. (resolved: documented behavior) TUI force-mark deletes stale/unstarted remote-only branches without merge proof**
  - `ui/app.py:719` accepts `is_force` for remote-only rows; `ui/app.py:1230` passes
    `allow_unmerged_remote=True` → `verify_merge=None` at `core/branch_keeper.py:609`.
  - Contradicts CLAUDE.md: "Stale/unmerged ones are never deleted".
  - Related: `formatters/status.py:105` maps `UNSTARTED` → reason `"merged"`, and an
    unstarted branch is trivially reachable, so it passes the merge re-check; its
    worktree is then removed with `--force`, discarding uncommitted work.
  - **Conflict:** `docs/usage.md:119` documents this as intended ("`f` can force-mark
    stale, merged or unstarted remote-only branches without merge proof" under `--remote`),
    CLAUDE.md says the opposite. Decide which is right before changing code.
  - Independent of that decision: UNSTARTED should never get reason `"merged"` — the
    journal records a merge that never happened.
  - **Decided:** `docs/usage.md` is correct; CLAUDE.md was stale and now documents the
    override. **Done:** UNSTARTED deletes under reason `"unstarted"`. Test:
    `test_unstarted_branches.py::TestForceDeletedUnstartedBranch`.

- [x] **3. Merged PR accepted as proof regardless of base branch**
  - `services/branch_status_service.py:71`, `core/branch_keeper.py:1936`, `:1988`.
    Only `_owned_merged_pr` (`:244`) checks `base_ref == main_branch`.
  - Stacked PR merged into `feat-a` (which never lands) → reported merged/deletable.
  - Fix: require `base_ref == main_branch` everywhere a merged PR counts as proof.
  - **Done:** single rule `merged_pr_is_proof()` in `branch_status_service.py`, used by
    analysis, the status-service fallback, and the deletion-time recheck. Also closed a
    second hole: `_determine_branch_status` treated `head_matches_local=None` (no head SHA
    from the API) as a match. Stacked PRs now get a "PR #N merged into X, not main" note.

- [x] **4. Failed remote push can be reported as success** *(repro)*
  - `services/git/operations.py:457` searches all of `str(e)` for "protected"/"prohibited";
    that string includes the command line, i.e. the branch name.
  - `feature/protected-routes` with a rejected push → "protected, deleted local only".
  - Fix: match only `e.stderr`, against specific rejection text.

- [x] **5. Local branch deleted, then call returns failure** *(repro)*
  - `services/git/operations.py:434-466`: local delete happens before the remote push;
    any other push error re-raises → `False`, but the local branch is already gone.
    Cache/TUI keep showing a branch that no longer exists.
  - Fix: report partial success (local deleted, remote kept) instead of failure.
  - **Done (4+5):** any push failure after the local delete now prints git's stderr and
    returns True with `remote_deleted=false` journaled. Test:
    `test_remote_only_branches.py::test_rejected_remote_push_is_partial_success_not_failure`.
  - Follow-up: in the TUI, "remote kept" is only console output, so a user who asked for
    LOCAL + REMOTE sees a plain success. `delete_branch` should return a result object
    (like `RemoteDeletionResult`) so the TUI can surface it.

### 🟠 Medium

- [x] **6. Markup injection in TUI and CLI output** *(repro)*
  - `ui/screens.py` uses `markup=True` at 8 sites (667–912) for commit messages, diffs,
    file contents, notes. Nothing in the package escapes markup.
  - A diff containing `[/]` crashes the TUI; a commit message containing
    `[@click=app.delete_marked]` renders a link that runs app actions.
  - Also: table Notes/Sync cells (`ui/app.py:631`, `:634`), CLI output
    (`formatters/links.py:80,108`, `services/display_service.py:109`,
    `core/branch_keeper.py:1858,1888`).
  - Note: git forbids `[` in ref names, so CLAUDE.md's `feature/[wip]` example can't
    occur; the real vectors are commit text, paths, and git error output.
  - **Done:** info-screen tabs build `textual.content.Content` via `_m()` (trusted markup
    + `$var` substitution, never parsed) — plain `escape()` is defeated by a trailing
    backslash. Table Notes/Sync cells are `Text`. CLI prints `escape()` error/path values;
    branch URLs are percent-encoded. Tests: `test_tui_marking.py::TestInfoScreenRendersUntrustedTextLiterally`.

- [x] **7. `--dry-run` in the TUI reports deletions that never happened**
  - `cli/main.py:181` only disables auto-marking. Marking + confirming shows
    "deleted N branches (press u to undo)" while nothing was deleted.
  - **Done:** confirm dialog is titled "(dry run)"; afterwards rows and marks stay and the
    status bar says "Dry run: would … - nothing changed". Test:
    `test_tui_app.py::test_dry_run_deletion_keeps_rows_and_says_nothing_changed`.

- [x] **8. Every failure exits 0**
  - `process_branches` catches everything; `cli/main.py:188` returns 0. Partial deletion
    failures and `--cli --delete` without a TTY (swallowed `EOFError`) look like success.
  - **Done:** `process_branches()` returns success; any failed deletion or run error exits 1
    (declining the prompt still exits 0). No TTY at the prompt is now an explicit error
    suggesting `--force` / `--dry-run`. Tests in `test_cli_modes.py`.

- [x] **9. Stale-branch deletion has a window where new commits can be lost**
  - Tip compared once at `core/branch_keeper.py:356`, then seconds of GitHub calls,
    worktree refreshes, and a status probe before `-D`.
  - If `tip_sha` is `None` (old cache rows, failed resolution) the guard is skipped.
  - Fix: delete with `git update-ref -d refs/heads/<name> <expected-sha>`.
  - **Done:** `-D` fallback is `_force_delete_local_branch()` (compare-and-delete against
    the tip validated at the start of `delete_branch`, which also covers `tip_sha=None`
    rows within the call); raises `BranchMovedError` with the real reason. Tests in
    `test_delete_safety.py`. A `None` tip still means no check *between analysis and the
    call* — unavoidable without a recorded SHA.

- [x] **10. `protected_branches` is exact-match only**
  - `services/branch_validation_service.py:51`, `:80`. `--protected 'release/*'`
    protects nothing. Use fnmatch like `ignore_patterns`.
  - **Done:** `utils/patterns.py::is_protected_name()` at all ~24 sites. Test:
    `test_cli_modes.py::test_protected_glob_pattern_blocks_deletion`.

### 🟡 Low

- [x] **11.** Branch checked out from `origin/feat` has one `Created from refs/remotes/…`
  reflog entry → reported `UNSTARTED` after its PR merges (`merge_detector.py:534`).
  Safe direction, but hides a cleanup candidate.
- [x] **12.** Space can mark ACTIVE branches (`_mark_with_hierarchy` has no status check);
  they're silently dropped at confirm with no message.
- [x] **13.** `--force --remote` on a stale local+remote branch fails the whole deletion
  ("Git deletion failed") instead of deleting locally and keeping the remote
  (`operations.py:420-423`).
- [x] **14.** Cache validity ignores main (`cache_service.py:520`): switching `main_branch`
  or force-pushing main leaves stale MERGED rows. Display-only; deletion re-verifies.
- [x] **15.** Remote-only protected branches (e.g. `develop`) bypass `BranchRefResolver`
  and are labeled `LOCAL_ONLY` (`branch_queries.py:113-136`).
- [x] **16.** JSON `recommended_actions` emits bare `git branch -D` / `git push --delete`
  with no lease (`formatters/json_output.py:509-516`).
- [x] **17.** `get_merge_details` interpolates the branch name into a regex unescaped and
  unanchored (`branch_queries.py:524`); `foo` matches `org/foo-bar`.

#### Low-item notes

- #11: creation from a `refs/remotes/…` / `<remote>/…` source is not unstarted proof.
- #12: worse than reported — the ACTIVE branch's *worktree* row was also marked and removed
  at confirm (taking ignored files like `.env`). Marking now requires a cleanup candidate,
  and confirm only removes removable worktrees.
- #13: remote kept with "(not merged into main)"; local delete proceeds.
- #14: cache records `main_tip_sha`; discarded on main-branch switch or non-fast-forward.
- #15: one `_remote_sync_status()` helper checks location before ahead/behind.
- #16: commands leased to `expected_sha` (`update-ref -d` / `--force-with-lease`).
- #17: also fixed branch `x` matching a PR from `org/feature/x`.

### Carried over from the previous risk list

- [x] **Force mode skips the uncommitted-changes check** (`core/branch_keeper.py:415`).
  Documented as intentional; revisit whether `--force` should skip confirmation only,
  not safety checks.
  - **Done:** it was real data loss — `--cli --delete --force` ran `git worktree remove
    --force` on dirty worktrees of merged branches. `--force` now only skips the prompt;
    the per-row TUI force-mark remains the explicit override. Test:
    `test_cli_modes.py::test_cli_force_never_discards_uncommitted_worktree_files`.
- [x] **Dead stash helpers** — `stash_changes` / `restore_stashed_changes`
  (`services/git/operations.py:305-340`) have no callers. Remove.

Resolved since the previous list: squash heuristic demoted to advisory; status probe uses
a temp worktree instead of checkout; CLI read-only by default; remote auto-detection;
worktree TOCTOU; cache tied to `tip_sha`.

### Structural

- `core/branch_keeper.py` (2,239 lines) and `ui/app.py` (1,677) have roughly doubled since
  June. Most high-severity bugs sit on paths that accumulated flags
  (`allow_unmerged_remote`, `owned_remote_only`, `force_mode`). Consider splitting the
  deletion planner/executor out of `BranchKeeper`.
