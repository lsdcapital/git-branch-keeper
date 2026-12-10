"""Branch name -> git rev resolution.

GBK identifies a branch by its plain name (``feat/mermaid``) whether it exists locally,
on the remote, or both. Git does not: ``refs/heads/feat/mermaid`` and
``refs/remotes/origin/feat/mermaid`` are different refs, and a name that exists only on
the remote resolves to neither under its plain form.

Getting that wrong fails *silently*, which is why this indirection is mandatory rather
than cosmetic. ``GIT_ERRORS`` includes ``LookupError``, and ``IndexError`` subclasses it,
so ``repo.refs["feat/mermaid"]`` for a remote-only branch raises, is swallowed by the
surrounding ``except GIT_ERRORS``, and the branch degrades to age 0 / not-merged with
nothing but a debug log to show for it. Every git call that takes a branch name must go
through :meth:`BranchRefResolver.resolve` and hand git a rev string it can resolve.

Local and selected-remote refs are snapshotted once per analysis. Resolution happens
several times per branch and analysis is parallel, so scanning every remote ref for every
lookup would become quadratic. Discovery refreshes the snapshot; destructive operations
refresh it again immediately before acting.
"""

from __future__ import annotations

from dataclasses import dataclass
from threading import Lock

import git

from git_branch_keeper.exceptions import GIT_ERRORS
from git_branch_keeper.utils.logging import get_logger

logger = get_logger(__name__)


@dataclass(frozen=True)
class BranchRefState:
    """Live location, effective tip, and commit timestamp for one plain branch name."""

    tip_sha: str
    has_local: bool
    has_remote: bool
    remote_tip_sha: str | None = None
    committed_date: int | None = None


class BranchRefResolver:
    """Resolves plain branch names to revs git can act on."""

    def __init__(self, repo_path: str, remote_name: str = "origin"):
        self.repo_path = repo_path
        self.remote_name = remote_name
        self._snapshot: dict[str, BranchRefState] | None = None
        self._snapshot_generation = 0
        self._snapshot_lock = Lock()

    def _get_repo(self):
        """Fresh git.Repo per call, matching the thread-safety pattern used elsewhere."""
        return git.Repo(self.repo_path)

    def _scan_for_each_ref(self, repo) -> dict[str, BranchRefState] | None:
        """Read all local and selected-remote refs + commit dates in one git call."""
        local: dict[str, tuple[str, int | None]] = {}
        remote: dict[str, tuple[str, int | None]] = {}
        remote_prefix = f"refs/remotes/{self.remote_name}/"

        try:
            output = repo.git.for_each_ref(
                "--format=%(refname)%00%(objectname)%00%(committerdate:unix)",
                "refs/heads",
                f"refs/remotes/{self.remote_name}",
            )
        except GIT_ERRORS:
            return None

        if not isinstance(output, str):
            return None

        for line in output.splitlines():
            if not line:
                continue
            parts = line.split("\x00")
            if len(parts) < 2:
                continue
            refname, sha = parts[0], parts[1]
            ts: int | None = None
            if len(parts) >= 3 and parts[2].strip():
                try:
                    ts = int(parts[2].strip())
                except ValueError:
                    ts = None
            if refname.startswith("refs/heads/"):
                name = refname[len("refs/heads/") :]
                local[name] = (sha, ts)
            elif refname.startswith(remote_prefix):
                name = refname[len(remote_prefix) :]
                if name != "HEAD":
                    remote[name] = (sha, ts)

        return {
            name: BranchRefState(
                tip_sha=local[name][0] if name in local else remote[name][0],
                has_local=name in local,
                has_remote=name in remote,
                remote_tip_sha=remote[name][0] if name in remote else None,
                committed_date=local[name][1] if name in local else remote[name][1],
            )
            for name in local.keys() | remote.keys()
        }

    def _scan(self, repo) -> dict[str, BranchRefState]:
        """Read local and selected-remote refs once, with the local tip winning."""
        batched = self._scan_for_each_ref(repo)
        if batched is not None:
            return batched

        local: dict[str, tuple[str, int | None]] = {}
        for head in repo.heads:
            try:
                commit = head.commit
                local[head.name] = (commit.hexsha, getattr(commit, "committed_date", None))
            except GIT_ERRORS as e:
                logger.debug(f"[refs] Skipping unreadable local ref {head.name}: {e}")

        remote: dict[str, tuple[str, int | None]] = {}
        prefix = f"{self.remote_name}/"

        try:
            for ref in repo.remote(self.remote_name).refs:
                if not ref.name.startswith(prefix):
                    continue
                name = ref.name[len(prefix) :]
                if name != "HEAD":
                    try:
                        commit = ref.commit
                        remote[name] = (commit.hexsha, getattr(commit, "committed_date", None))
                    except GIT_ERRORS as e:
                        logger.debug(f"[refs] Skipping unreadable remote ref {ref.name}: {e}")
        except GIT_ERRORS as e:
            # A repository without the selected remote still has a perfectly useful
            # local snapshot.
            logger.debug(f"[refs] Could not enumerate {self.remote_name} refs: {e}")

        return {
            name: BranchRefState(
                tip_sha=local[name][0] if name in local else remote[name][0],
                has_local=name in local,
                has_remote=name in remote,
                remote_tip_sha=remote[name][0] if name in remote else None,
                committed_date=local[name][1] if name in local else remote[name][1],
            )
            for name in local.keys() | remote.keys()
        }

    def snapshot(self, repo=None, *, refresh: bool = False) -> dict[str, BranchRefState]:
        """Return a shared ref snapshot, rescanning only at explicit boundaries.

        Uses single-flight locking so concurrent worker threads share one scan
        instead of repeating ``git for-each-ref`` on cold start.
        """
        with self._snapshot_lock:
            if self._snapshot is not None and not refresh:
                return self._snapshot

            gen = self._snapshot_generation
            owns_repo = repo is None
            try:
                active_repo = repo or self._get_repo()
                try:
                    scanned = self._scan(active_repo)
                finally:
                    if owns_repo and hasattr(active_repo, "close"):
                        active_repo.close()
            except GIT_ERRORS as e:
                logger.debug(f"[refs] Could not build ref snapshot: {e}")
                scanned = {}

            if self._snapshot_generation == gen:
                self._snapshot = scanned
            return scanned

    def invalidate(self) -> None:
        """Discard the snapshot after a ref-mutating operation."""
        with self._snapshot_lock:
            self._snapshot_generation += 1
            self._snapshot = None

    def drop_ref(self, branch_name: str, *, local: bool = False, remote: bool = False) -> None:
        """Update the cached snapshot in-memory after deleting a local and/or remote ref.

        Avoids forcing a full 400+ ref ``git for-each-ref`` rescan on every branch
        during a batch deletion while keeping ``has_local`` / ``has_remote`` accurate.
        """
        with self._snapshot_lock:
            if self._snapshot is None or branch_name not in self._snapshot:
                return
            state = self._snapshot[branch_name]
            new_local = False if local else state.has_local
            new_remote = False if remote else state.has_remote
            if not new_local and not new_remote:
                del self._snapshot[branch_name]
                return
            new_remote_tip = None if not new_remote else state.remote_tip_sha
            new_tip = state.tip_sha if new_local else (new_remote_tip or state.tip_sha)
            self._snapshot[branch_name] = BranchRefState(
                tip_sha=new_tip,
                has_local=new_local,
                has_remote=new_remote,
                remote_tip_sha=new_remote_tip,
                committed_date=state.committed_date,
            )

    def has_local(self, branch_name: str, repo=None, *, refresh: bool = False) -> bool:
        """Whether ``refs/heads/<branch_name>`` exists."""
        state = self.snapshot(repo, refresh=refresh).get(branch_name)
        return bool(state and state.has_local)

    def has_remote(self, branch_name: str, repo=None, *, refresh: bool = False) -> bool:
        """Whether ``refs/remotes/<remote>/<branch_name>`` exists."""
        state = self.snapshot(repo, refresh=refresh).get(branch_name)
        return bool(state and state.has_remote)

    def is_remote_only(self, branch_name: str, repo=None, *, refresh: bool = False) -> bool:
        """Whether the branch exists on the remote but has no local head."""
        state = self.snapshot(repo, refresh=refresh).get(branch_name)
        return bool(state and state.has_remote and not state.has_local)

    def resolve(self, branch_name: str, repo=None, *, refresh: bool = False) -> str:
        """Return a canonical full ref git can resolve unambiguously for this branch name.

        Returns ``refs/heads/<branch_name>`` when a local head exists, else
        ``refs/remotes/<remote>/<branch_name>`` when a remote-tracking ref exists.
        Full qualification prevents ``refs/tags/<name>`` (which git resolves ahead of
        branches) from shadowing a branch.

        The local head wins when both exist: it is what the user can check out, delete,
        and lose work on, and its tip may be ahead of the remote.

        A name that is neither local nor remote is returned unchanged, so callers fail
        the same way they did before this indirection existed rather than against a
        fabricated ``origin/`` ref that never existed.
        """
        state = self.snapshot(repo, refresh=refresh).get(branch_name)
        if state and state.has_local:
            return f"refs/heads/{branch_name}"
        if state and state.has_remote:
            return f"refs/remotes/{self.remote_name}/{branch_name}"
        return branch_name

    def remote_only_branch_names(self, repo=None, *, refresh: bool = True) -> list[str]:
        """Plain names of branches that exist on the remote but not locally.

        ``<remote>/HEAD`` is excluded: it is a symbolic pointer to the default branch,
        not a branch of its own, and would otherwise show up as a phantom row named
        ``HEAD``.
        """
        states = self.snapshot(repo, refresh=refresh)
        return sorted(
            name for name, state in states.items() if state.has_remote and not state.has_local
        )
