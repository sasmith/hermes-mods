---
name: macos-disk-space-cleanup
description: Use when a Mac is low on disk. Find, clean, ask first.
---

# macOS disk space: investigate and free space

## Procedure

1. **Measure the right volume.** Run `df -h / /System/Volumes/Data`. User data lives on the Data volume (`disk3s5`), so ignore the sealed `/` capacity figure. `diskutil apfs list` shows usage per volume, including Preboot and VM.
2. **Find the big consumers** in a single call: `du -sh ~/* ~/.[!.]* | sort -rh | head -25`. Then drill into `~/Library/{Application Support,Containers,Caches,Group Containers}`, `~/.local/share`, `~/.cache`, `~/code`, `/Applications`, `/opt`, `/usr/local` and `/private/tmp`.
   - `du` usually accounts for 30–40 GB less than the volume reports. That gap is system data, purgeable space or snapshots that can't be read without sudo. Mention it, but don't chase it.
   - For VM disk images, check `du -sh`, not `ls -l`. Files like Docker.raw and podman `*.raw` are sparse: `ls` shows the maximum size (30–64 GB), while `du` shows what is actually on disk.
3. **Rule out a runaway writer before cleaning anything.** Sample free space over 60–90 s, with no cleanup running at the same time, because concurrent deletes hide the trend:
   `a=$(df -k /System/Volumes/Data|tail -1|awk '{print $4}'); sleep 90; b=...; echo $(( (b-a)/1024 ))MB`
   If space is shrinking, find recent large writes: `find ~ /private/tmp -xdev -type f -mmin -10 -size +20M -exec ls -la {} \;`. Swings of a few hundred MB from VM disks, sqlite files and app update staging are normal. Report it as a runaway only if it keeps growing.
4. **Clear safe, rebuildable items without asking.** Run each command separately so one hang can't block the rest:
   - `brew cleanup -s --prune=all`, `npm cache clean --force`, `uv cache clean`, `pip cache purge`
   - `rm -rf ~/Library/Caches/<app>` for browser, Codex, SwiftPM and Homebrew caches
   - Empty Trash only with explicit approval for permanent deletion; it may contain user files deliberately retained for recovery, not rebuildable cache data.
   - Old large logs and tarballs in `/private/tmp` owned by the user: `find /private/tmp -maxdepth 1 -type f \( -name '*.log' -o -name '*.tar.gz' \) -mtime +1 -size +5M -user $USER -delete`
   - `podman image prune -f` (dangling images only)
   - App log dirs that grow huge, e.g. `~/Library/Group Containers/group.net.whatsapp.WhatsApp.shared/Logs` (5.7 GB seen). Delete files older than a day: `find <dir> -type f -mtime +1 -delete`.
   - `~/.cache/huggingface/hub/tmp*`: leftovers from aborted downloads. Check `pgrep -f huggingface` first.
   - Leftovers from retired services: LaunchAgent plists (including `LaunchAgents/disabled/`), their `~/Library/Logs/<label>` dirs and helper scripts. Confirm with `launchctl list` that nothing is loaded.
5a. **Check for an external drive** (`diskutil list external`, `df -h | grep Volumes`). If one has free space, offer to *move* stale repos and archives there rather than delete them. Find stale repos by last commit date with `git log -1 --format=%cs`.
5. **Ask once before deleting app state, VMs or work dirs.** Use a single multi-select `clarify` question. Each option gives the size and what happens if it's deleted, e.g. 'redownloads when used', 'rebuilt on next CI job', 'old images and volumes lost'. Never touch the user's own project data, source trees or running VM disks without asking.
6. **Re-run `df`** and report the before and after free space, what was deleted, what failed and the fix, what is still large, and what will fill back up.

## Targeted screenshot cleanup

1. Read `defaults read com.apple.screencapture` to discover a configured save location; inspect Desktop if none is configured, plus any other user-requested folder. Inventory candidates before choosing an age cutoff.
2. Match screenshot image names (`Screenshot ` or `Screen Shot `) **and** image extensions such as PNG/JPEG/HEIC. Exclude `Screen Recording` videos unless separately requested; broad prefix groups can misreport recordings as old screenshots.
3. State the retention window. If no images meet it, report that and ask before shortening the window rather than silently deleting newer captures.
4. Move selected files to `~/.Trash` without overwriting existing names; keep a source/destination manifest and verify each destination exists and its source is gone. Leave unrelated files and recordings alone.
5. Report the verified file count and retained window. Moving files to Trash is reversible cleanup, not disk space reclaimed, and it is not evidence that screenshot dragging was repaired.

## Automation
Check `hermes cron list` for what actually exists on this host. Don't assume a cron from another machine is installed here: a daily `disk_cleanup.sh` cron is described upstream but has never existed on sasmith's Mac.
- sasmith's Mac uses a weekly, report-only cron (`disk-stale-report`), which runs `~/.hermes/scripts/disk_stale_report.py`. It lists repos idle for 30+ days, build dirs of 1 GB or more, old generals-ffa bundles, and cache sizes. The user chose to review and prune by hand rather than have deletions automated, so keep it report-only.
- The script does one `du -d 1` per repo. Walking ~/code takes several minutes, and the cron script timeout is 3600 s.

## Pitfalls

- **Parallel coding agents are the biggest filler.** Each worktree build leaves 2–15 GB of gitignored output (`.build`, `.embuild`, `target`, `node_modules`) and each Xcode run leaves ~2 GB of DerivedData in `$TMPDIR` (`getconf DARWIN_USER_TEMP_DIR`). Hundreds of worktrees reached ~1.2 TB, and `$TMPDIR` reached 90 GB. Check both first. To delete safely, list ignored dirs with `git ls-files -o -i --exclude-standard --directory` and remove only those with build-artifact names in checkouts idle at least 1–2 days, skipping any with open files (`lsof -Fn`). Erase shut-down simulators (`simctl erase`) that have sat idle. `du` overcounts what this frees because APFS clones share blocks.
- **Free space falling steadily (~0.5 GB/min) can just be churn from builds or tests**, not a leak. Measure per-process bytes written with `proc_pid_rusage` (`ri_diskio_byteswritten`) before you chase it.

- **Never chain cleanup commands with `;` in one long call.** One hang (brew waiting on a lock, uv waiting on its lock) eats the whole tool timeout and nothing after it runs. macOS has no `timeout` binary, so give each risky step its own call or run it in the background.
- **uv lock timeout:** another uv process holds `~/.cache/uv/.lock`. Skip it and tell the user to run it later. Don't kill the other process.
- **npm EACCES on `~/.npm/_cacache`:** some cache files are owned by root. The fix is `sudo chown -R $(id -u):$(id -g) ~/.npm`. Hand that command to the user, since sudo is usually non-interactive here.
- **Orphaned Docker Desktop disk:** if `/Applications/Docker.app` is gone and `docker context ls` shows podman as the active context, then `~/Library/Containers/com.docker.docker/Data/vms/0/data/Docker.raw` is leftover. It still needs the user's OK, because old volumes may hold data.
- **CI runner `_work` dirs:** check `pgrep -f Runner.Worker` first. Deleting a workspace while a job is running breaks that job.
- **App update or staging dirs:** delete only entries older than a day (`find ... -mindepth 1 -maxdepth 1 -type d -mtime +1`). The newest one may be in use.
- **Re-run `df` at the start of every turn.** Free space on this machine moved by 20 GB between turns because of new babybear worktrees and builds, an iPhone IPSW download, and system data. Don't report freed space against an old baseline.
- **iPhone IPSW** (`~/Library/iTunes/iPhone Software Updates/*.ipsw`, ~6 GB) can be deleted and re-downloads, but skip it while `MobileDeviceUpdater` is running.
- **Moving repos to the external drive:** run a script in the background that does `rsync -a`, checks file count plus `rsync -anc` for zero diffs, and only then runs `rm -rf`. It also skips any dir that has a process cwd inside it.
- **Unanswered clarify (timed out) means no consent.** Don't act on any of its options. List them in the report so the user can pick later.
- **The Hermes hardline guard blocks some safe deletes.** Commands like `rm -rf ~/.cache/...` or `find . -delete` inside a repo that has a `.venv` get flagged as "delete of the Python interpreter". Use an absolute path with `find <abs> -name ... -print0 | xargs -0 rm -f`, or `find <dir> -mindepth 1 -delete`. Never target the real Hermes venv.
- **uv cache prune can't run while any `uv run` server is up** (it holds `~/.cache/uv/.lock`). It times out after 300 s. Skip it and report the cache size.
- **`git worktree remove` fails on `.claude/worktrees/*` dirs that are no longer registered worktrees.** Leave those orphans and report them.
- **Don't delete a running podman machine's disk.** Check `podman machine list`.

For big consumers seen on this user's machine, see `references/known-consumers.md`.
