# Safety Guide for git-branch-keeper

This document provides comprehensive safety information for using `git-branch-keeper`, including known risks, best practices, and recovery procedures.

## 🔒 Safety Philosophy

`git-branch-keeper` is designed with safety in mind, but **branch deletion is irreversible**. This guide helps you understand the risks and use the tool safely.

## 🎯 Quick Safety Checklist

Before using `git-branch-keeper` for the first time:

- [ ] Read this entire safety guide
- [ ] Run with `--dry-run` first to preview changes
- [ ] Configure `protected_branches` in your config file
- [ ] Understand the difference between TUI and CLI modes
- [ ] Never use `--force` unless you're absolutely certain
- [ ] Set up GitHub auth (optional, but adds PR protection for GitHub repos; use a token or `gh auth login`)

## 🚦 Safety Levels by Mode

### ✅ SAFE Modes

**1. Interactive TUI (Default)**
```bash
git-branch-keeper
git-branch-keeper --filter merged
```
- **Behavior**: Opens interactive interface, you manually select branches to delete
- **Confirmations**: Yes, you choose what to delete
- **Recommended for**: Day-to-day use, exploring branch status

**2. Plain CLI Report**
```bash
git-branch-keeper --cli --filter merged
```
- **Behavior**: Shows matching branches in plain CLI output, makes NO changes
- **Confirmations**: N/A (read-only)
- **Recommended for**: Scripting, quick checks, automation-safe reports

**3. Dry Run Mode**
```bash
git-branch-keeper --cli --filter merged --dry-run
```
- **Behavior**: Shows what WOULD be deleted, makes NO changes
- **Confirmations**: N/A (read-only)
- **Recommended for**: First run, testing filters, verifying configuration

### ⚠️ CAUTION Modes

**4. CLI Cleanup Mode**
```bash
git-branch-keeper --cli --filter merged --delete
```
- **Behavior**: **DELETES branches** matching filter, with confirmation prompts
- **Confirmations**: Yes, but requires attention
- **Recommended for**: Manual cleanup after testing with dry-run first
- **Risk**: Destructive if you confirm without reviewing

### 🔴 DANGEROUS Modes

**5. Force Mode**
```bash
git-branch-keeper --cli --filter merged --delete --force
```
- **Behavior**: **IMMEDIATELY DELETES** branches without ANY confirmation
- **Confirmations**: NONE
- **Recommended for**: Never use unless you're 100% certain
- **Risk**: No second chances at the prompt. Local deletions are journaled and restorable with `git-branch-keeper undo`; combined with `--remote`, the remote branch is also deleted and is much harder to recover.
- **Still enforced**: `--force` only skips the prompt. Branches and worktrees with uncommitted changes are left alone, and so are protected branches, open PRs, and branches that moved since analysis.

> **Remote deletion is opt-in.** By default every mode (including `--force`) deletes **local-only** and keeps the remote branch. Add `--remote` to also delete it on `origin`.

## ⚠️ Known Risks

Based on the project's [docs/TODO.md](docs/TODO.md), here are documented data loss risks:

### 🔴 Critical Risks

1. **Local branch deleted before checking remote protection**
   - **Risk**: Branch deleted locally before confirming remote protection status
   - **Mitigation**: Tool checks remote protection before deletion
   - **Your action**: Verify `protected_branches` config

2. **Merge detection false positives**
   - **Risk**: Non-merged branch incorrectly identified as merged
   - **Mitigation**: Tool uses multiple merge detection strategies
   - **Your action**: Always preview with `--dry-run` first

3. **Branch checkout without proper isolation**
   - **Risk**: Status checks might affect working directory
   - **Mitigation**: Tool inspects existing working trees directly without switching branches or creating temporary checkouts
   - **Your action**: Commit or stash changes before running

### 🟠 High Risks

4. **Accidental cleanup request**
   - **Risk**: Passing `--delete`, deprecated `--cleanup`, or legacy `--force` enables cleanup
   - **Mitigation**: Plain CLI mode is read-only by default; dry-run never prompts or changes data
   - **Your action**: Use `--cli` for reports and `--dry-run` before any cleanup

5. **Force mode skips confirmation**
   - **Risk**: Nothing asks before deleting every candidate
   - **Mitigation**: `--force` no longer skips the uncommitted-changes check - dirty
     worktrees are never removed and dirty branches never deleted. Only an explicit
     per-row TUI force-mark (`f`) overrides that, and it names each branch first
   - **Your action**: Run `--dry-run` first; exit code 1 means something failed

6. **Stale branch detection could catch temporarily inactive feature branches**
   - **Risk**: Long-running feature branches marked as stale
   - **Mitigation**: Configurable `stale_days` threshold (default: 30)
   - **Your action**: Adjust `stale_days` or use `ignore_patterns`

7. **Main branch detection could fail if named unconventionally**
   - **Risk**: Main branch not properly detected
   - **Mitigation**: Configurable `main_branch` setting
   - **Your action**: Set `main_branch` in config if not "main" or "master"

### 🟡 Medium Risks

8. **PR data might be stale if cache not refreshed**
   - **Risk**: Open PRs not detected if cache is old
   - **Mitigation**: Cache entries record the branch tip SHA and are re-analysed as
     soon as the branch moves, so commits added after a merge can never be deleted
     on the strength of an older "merged" result. GBK also re-verifies merge status
     against live git immediately before deleting anything.
   - **Your action**: Use `--refresh` to bypass the cache entirely if in doubt

9. **Sync status could be wrong if remote changed since last fetch**
   - **Risk**: Remote changes not reflected in sync status
   - **Mitigation**: Tool shows last known status
   - **Your action**: Run `git fetch` before running tool

10. **Pattern matching could accidentally include/exclude branches**
    - **Risk**: Glob patterns might match unintended branches
    - **Mitigation**: Test patterns with `--dry-run`
    - **Your action**: Verify `ignore_patterns` with dry run

## 🛡️ Built-in Protections

The tool automatically protects:

1. **Protected branches**: Branches in `protected_branches` config (default: `main`, `master`)
2. **Current branch**: The branch you're currently on
3. **Branches with open PRs**: If GitHub auth is available (GitHub repos only)
4. **Active worktrees**: Branches checked out in git worktrees
5. **Ignored patterns**: Branches matching `ignore_patterns` glob patterns
6. **Remote branches**: Kept by default — deletion is local-only unless you pass `--remote`

## 📋 Recommended Workflows

### First-Time Use

```bash
# Step 1: Preview what exists
git-branch-keeper --filter all

# Step 2: Preview what would be deleted
git-branch-keeper --cli --filter merged --dry-run

# Step 3: Review output carefully, then decide:
#   Option A: Use interactive mode (safest)
git-branch-keeper --filter merged

#   Option B: Use CLI cleanup mode with confirmation
git-branch-keeper --cli --filter merged --delete

#   Option C: Never use force mode on first run!
```

### Regular Maintenance

```bash
# Weekly cleanup: Use interactive TUI
git-branch-keeper

# Monthly cleanup: Preview first, then clean
git-branch-keeper --cli --filter merged --dry-run
git-branch-keeper --cli --filter merged --delete
```

### Automated Scripts

```bash
#!/bin/bash
# ALWAYS include dry-run in scripts for verification
git fetch --all  # Update remote info
git-branch-keeper --cli --filter merged --dry-run

# Then manually review and run:
# git-branch-keeper --cli --filter merged --delete
```

**⚠️ NEVER use `--force` in automated scripts!**

## 🔧 Configuration Best Practices

### Essential Configuration

Create `git-branch-keeper.json` in your project root:

```json
{
  "protected_branches": ["main", "master", "develop", "staging", "production"],
  "ignore_patterns": [
    "release/*",
    "hotfix/*",
    "dependabot/*"
  ],
  "stale_days": 60,
  "github_token": null
}
```

### Explanation

- **protected_branches**: Critical branches that should NEVER be deleted
- **ignore_patterns**: Glob patterns for branches to skip (releases, automated PRs, etc.)
- **stale_days**: Be generous with this value (30-90 days recommended)
- **github_token**: Optional; set via `GITHUB_TOKEN`/`GH_TOKEN`, config, or use `gh auth login` (don't commit tokens to git!)

## 🚨 Emergency: Branch Deleted by Mistake

### Use the built-in undo (easiest)

Every deletion made by `git-branch-keeper` is recorded in `~/.git-branch-keeper/deletions.jsonl` with the branch's tip SHA. To restore:

```bash
# Restore the most recently deleted branch
git-branch-keeper undo

# Restore a specific branch
git-branch-keeper undo <branch-name>

# See what was deleted recently
git-branch-keeper undo --list
```

If the remote branch was also deleted, `undo` will offer to push it back. This works as long as the commit objects still exist (git keeps unreachable objects for ~90 days by default).

### Manual recovery (if the journal doesn't have it)

### If you JUST deleted a branch:

1. **Find the commit SHA immediately**:
   ```bash
   git reflog
   ```
   Look for the last commit on the deleted branch

2. **Recreate the branch**:
   ```bash
   git branch <branch-name> <commit-sha>
   ```

3. **Push to remote if it was there**:
   ```bash
   git push origin <branch-name>
   ```

### If it's been a while:

- Git keeps deleted branch refs for ~30 days in `reflog`
- After that, commits may be garbage collected
- **This is why dry-run is so important!**

## 📞 When Things Go Wrong

### Tool seems to hang

- Check if there are many branches (parallel processing takes time)
- Use `--sequential` flag for debugging
- Enable `--debug` to see what's happening

### "GitHub token required" error

- Tool now works without GitHub auth (as of recent update)
- If you see this error, you may be on an older version
- GitHub integration is optional - the tool works without it
- For PR-aware protection, set `GITHUB_TOKEN`/`GH_TOKEN`, configure `github_token`, or run `gh auth login`

### Branches marked as merged incorrectly

- Tool uses multiple merge detection strategies
- Some edge cases (complex rebases, manual merges) can be tricky
- Always preview with `--dry-run` first
- Report issues at: https://github.com/lsdcapital/git-branch-keeper/issues

## ✅ Safety Checklist for Each Use

Before running a cleanup:

- [ ] Run `git fetch --all` to update remote info
- [ ] Run with `--dry-run` first to preview
- [ ] Review the list of branches to be deleted carefully
- [ ] Verify protected branches are not in the list
- [ ] Check that no branches with open PRs are selected (if using GitHub)
- [ ] Ensure you're not on a branch that will be deleted
- [ ] Have a backup plan (know how to use `git reflog`)

## 🎓 Understanding the Output

### TUI Mode

- `✓` = Branch marked for deletion (or `✓!` when force-marked)
- `★` = Protected branch
- `→` = Current branch
- `⎇` = Checked out in another worktree
- Colors indicate status: green = active, cyan = merged, yellow = stale/blocked, blue = unstarted, red = eligible for cleanup

### CLI Mode

Look for these indicators in the table and summary:
- `merged` - Confirmed merged into main
- `stale` - Inactive beyond `stale_days` (review carefully)
- `active` - Recent commits, not yet merged
- `unstarted` - No unique commits on the branch
- Red = Eligible for cleanup, Yellow = Blocked from cleanup

## 📚 Additional Resources

- **README.md**: Installation and basic usage
- **CLAUDE.md**: Developer guide and architecture
- **docs/TODO.md**: Known issues and future improvements
- **GitHub Issues**: Report bugs and request features

## 💡 Pro Tips

1. **Start conservatively**: Use `stale_days: 90` until you're comfortable
2. **Use ignore patterns**: Liberally add patterns for any branch naming conventions
3. **Enable GitHub integration**: The extra PR protection is worth it
4. **Check reflog often**: `git reflog` is your safety net
5. **Document your patterns**: Keep notes in your repo README (standard JSON does not allow comments)
6. **Test filters**: Use `--filter` and `--dry-run` to test pattern matching
7. **Trust the TUI**: Interactive mode is the safest way to clean up

## 🤝 Contributing to Safety

Found a new risk or have a safety improvement?
- Open an issue at the GitHub repository
- Submit a PR to update this document
- Share your safety practices with the community

---

**Remember**: When in doubt, use `--dry-run` first!
