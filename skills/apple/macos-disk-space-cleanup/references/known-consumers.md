# Large disk consumers seen on this machine (228 GB disk)

Check sizes before acting, since they change.

| Path | Typical size | Safe to delete? |
|---|---|---|
| `~/Library/Application Support/Claude/vm_bundles` | ~10 GB | Ask first. Claude desktop's VM bundle; redownloads when used |
| `~/Library/Containers/com.docker.docker/.../Docker.raw` | ~7 GB on disk | Ask first. Orphaned: Docker Desktop is uninstalled and docker runs through podman |
| `~/.local/share/containers/podman/machine` | ~7 GB | Keep. This is the running podman VM |
| `~/.local/share/babybear-ci-runner{,-2}/_work` | 3–5 GB each | Ask first. Rebuilt on each CI job; check for `Runner.Worker` before deleting |
| `~/Library/Application Support/BabyBear/{shared,rollout-staging,pod/updates}` | 6 / 2 / 1 GB | `shared` is live app data. Only old staging dirs in `pod/updates` can be cleaned |
| `~/Library/Application Support/Google/Chrome` | ~7 GB | User's Chrome profile; leave it |
| `~/.cache/{huggingface,codex-runtimes,puppeteer}` | ~3 GB | Ask first. Can be redownloaded |
| `~/code/generals-ffa/build/bundle-*.tgz` | 30+ GB | Slurm submit tarballs (`slurm/submit.sh` scp's them to the cluster). Ones older than 7 days were deleted with the user's OK |
| `~/Library/Application Support/Autodesk/webdeploy/production/<hash>` | ~9 GB per version | Fusion keeps old versions. Keep the one `Autodesk Fusion.app` symlinks to; older ones were deleted with the user's OK |
| `~/Library/pnpm/store` | 16 GB, down to 3 GB after prune | `pnpm store prune` is safe |
| `~/.cache/uv` | ~28 GB | `uv cache prune`; it gets blocked by long-running `uv run` dev servers |
| `~/code/<repo>/.claude/worktrees` | 4–9 GB each | Claude Code agent worktrees. Ask first |
| `~/code` | ~130 GB | User's source code. Never delete it; at most suggest pruning build dirs |
| `~/.hermes.empty-bak-*` | <1 GB | Ask first. Hermes backup |
