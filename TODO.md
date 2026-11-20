# TODO

## Next: multi-agent orchestration bake-off

**Goal.** Pick a coordination layer for running many Claude Code agents, each
inside its own `claude-sandbox` container, with a board-style UX and automatic
task dispatch. Many frameworks claim to do this; evaluate them against one
rubric before building anything.

**Hard constraints** (from the sandbox model; see `README.md`):

- Agent process runs **inside** a sandbox container launched by
  `run_claude_docker.sh`, never as a bare host process. Isolation, headroom,
  host-side fiss-mcp, codegraph, plugin pins, per-instance state must survive.
- Auth reuses the sandbox's own `.credentials.json` mount. Host `~/.claude` is
  never mounted.
- Host is a headless GCP VM. Framework needs a server/remote mode, or its
  desktop client must drive agents on the VM over SSH.

**Rubric** (score each candidate; evidence goes in `JOURNAL.md`):

| # | Criterion | Why it matters |
|---|---|---|
| 1 | Where does the agent process run? Container-native, SSH-remote, or host-spawn only | Host-spawn = disqualified (multica) |
| 2 | Status/telemetry crosses the container boundary | Hooks that POST to host loopback are dead inside a container |
| 3 | Git/worktree model works with the `/workspace` bind mount and one container per agent | Host-absolute `gitdir:` paths break inside the container |
| 4 | Headless-host story | `orca serve` needs Electron libs + Xvfb; others differ |
| 5 | Board UX + auto-dispatch quality | The actual want |
| 6 | Integration effort: LOC, image rebuild, launcher refactor | Rebuild is ~36 min; launcher is 1000 lines |
| 7 | License, telemetry, maintenance velocity | |

**Candidates**

| Tool | Status | Notes |
|---|---|---|
| [stablyai/orca](https://github.com/stablyai/orca) | Evaluated 2026-09-18, **fits** | Use its `environmentRecipes` (per-workspace SSH environment). Plan below. MIT. |
| [multica-ai/multica](https://github.com/multica-ai/multica) | Evaluated 2026-09-02, **no fit as-is** | Daemon spawns agent CLI as bare host process. License NOASSERTION. |
| Claude Code Agent Teams (native) | Unscreened | Launcher already forwards `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS`. Single-container, in-process teammates. No board. |
| Others | Unscreened | Add here as found. Screen against criterion 1 first; it kills most of them fast. |

**Method.** One journal entry per candidate with file:line evidence, same
structure as the orca entries (2026-09-18T17:55Z, 18:20Z). Fill the table.
Prototype only the top one or two.

### Orca integration plan (ready to build)

Orca's per-workspace environment recipe makes each sandbox container the
execution host for one workspace. Orca dials in over its SSH relay, deploys the
relay and its managed Claude hooks inside the container, creates the worktree
inside, spawns `claude` in a container PTY. Full status fidelity, no path
mismatch. References: `skill-guides/orca-per-workspace-env.md` and
`references/{docker-ssh,ssh-host,failure-modes}.md` in the orca repo.

Sandbox changes:

1. **Image:** add `openssh-server`. Entrypoint branch: `ssh-keygen -A`, write
   `ORCA_SSH_PUBLIC_KEY` to `authorized_keys`, key-only auth, `exec sshd -D`.
2. **Launcher daemon mode:** `docker run -d -p 127.0.0.1::22` instead of
   `--rm -it`. `start_script.sh` does its normal setup then execs sshd instead
   of `claude`. Persist exported env (headroom `ANTHROPIC_BASE_URL`, `FISS_*`,
   `PATH`) to a profile-sourced file so SSH login shells see it.
3. **Host helpers:** fiss-mcp and vertex proxy currently die with the
   launcher's EXIT trap. Daemon mode tracks them by per-instance pidfile;
   `destroy` kills them.
4. **Recipe scripts:** `scripts/orca-vm/create.sh` maps `ORCA_VM_INSTANCE_ID`
   to `CLAUDE_SANDBOX_INSTANCE`, launches daemon mode, reads the published
   port via `docker port`, reads the container host key via `docker exec` into
   `known_hosts`, prints
   `{schemaVersion:1, connection:{type:"ssh", projectRoot:"/workspace/<repo>", target:{label, host:"127.0.0.1", port, username:"claude", identityFile, identitiesOnly:true}}}`.
   `destroy.sh` reads `recipeResult.userData.resourceId`, runs `docker rm -f`,
   kills host helpers. Register both in `orca.yaml` under `environmentRecipes`.
5. **Validate:** `orca vm recipe doctor <id> --repo-path <repo> --json`, then
   `--provision` loop.

Placement: orca puts SSH-host worktrees in sibling dirs
(`<repo>/../<repo>-<name>`), so with `projectRoot=/workspace/<repo>` they land
on the bind mount and persist on the host after destroy. Alternative:
`checkoutMode: provisioned-root` (schema 2) for a fresh clone per container.

Open items: orca writes managed hooks into the container's
`~/.claude/settings.json`, which is the shared
`claude-sandbox-shared/.claude/settings.json`. Guarded no-ops elsewhere, but
consider a per-instance overlay in daemon mode. Relay deploy inside a sysbox
container is untested. Desktop-on-laptop needs `jumpHost` through the VM.

Estimate: Dockerfile + entrypoint ~30 lines, launcher daemon mode ~80,
start_script branch ~20, recipe scripts ~80, `orca.yaml`. Plus rebuild.

## Env migration backlog (survey 2026-11-02, nothing migrated)

**Target format** (commit `6b67260`, `envs/env.example.sh`, `scripts/split_env.sh`,
`persistent-states/README.md`): one env per workspace; `CLAUDE_SANDBOX_INSTANCE`
= workspace basename; exactly one active
`CLAUDE_SANDBOX_PROJECTS_DIR="${__ENV_SCRIPT_DIR}/workspace/${CLAUDE_SANDBOX_INSTANCE}"`;
`persistent-states/<INSTANCE>` 1:1; template block order with `####` separators;
`CLAUDE_NOTIFY_FROM=CSB_${HOSTNAME}_${CLAUDE_SANDBOX_INSTANCE}`. Field-level sync
is already clean: `scripts/sync_env_template.py` dry-run reports every file up
to date. Note `${__ENV_SCRIPT_DIR}` resolves to `/juffowup2/claude_projects` on
the host, so the absolute `/juffowup2/claude_projects/workspace/<x>` paths below
are the same dirs as `workspace/<x>`, not an external disk.

| Tier | Env | Instance | Active workspace | Sessions | What is off |
|---|---|---|---|---|---|
| 0 done | `env.NOMADIC.sh` | NOMADIC | workspace/NOMADIC | 1 | nothing |
| 0 done | `env.mad4hatter_wdl.sh` | mad4hatter_wdl | workspace/mad4hatter_wdl | 1 | nothing |
| 1 cosmetic | `env.DISK_CLEANUP.sh` | DISK_CLEANUP | workspace/DISK_CLEANUP | 1 | literal path, old block order, literal NOTIFY_FROM; keep `CLAUDE_SANDBOX_RO_MOUNTS` |
| 1 cosmetic | `env.GATK_MAIN_WORKSPACE.sh` | GATK_MAIN_WORKSPACE | workspace/GATK_MAIN_WORKSPACE | 2 | same |
| 1 cosmetic | `env.SenegalMalariaPaper.sh` | SenegalMalariaPaper | workspace/SenegalMalariaPaper | 1 | same |
| 1 cosmetic | `env.malaria_reports.sh` | malaria_reports | workspace/malaria_reports | 1 | same; keep `CLAUDE_JOURNAL_AUDIT*` |
| 1 cosmetic | `env.malaria_somatic.sh` | malaria_somatic | workspace/malaria_somatic | 1 | same; keep `CLAUDE_SANDBOX_RO_MOUNTS` |
| 1 cosmetic | `env.software_usage_tracking.sh` | software_usage_tracking | workspace/software_usage_tracking | 1 | same |
| 1 cosmetic | `env.GATK.sh` | GATK | workspace/GATK (absolute form) | 2 | same, plus `HEADROOM`/`FISS_MCP`/`FISS_MCP_ALLOW_WRITES` exported twice (lines 21,55,56 and 145-147, same values) |
| 1 rename file | `env.fiss_mcp.sh` | fiss-mcp | workspace/fiss-mcp | 2 | filename says `fiss_mcp`, instance says `fiss-mcp`; `start_sandbox.sh` derives the area from the filename and prints `claude-sandbox-fiss_mcp` attach/stop hints that do not match the real container. Rename to `env.fiss-mcp.sh`. |
| 2 decide name | `env.HVP.sh` | HVP | workspace/human_virome_project | 1 | instance and dir disagree. Rename instance to `human_virome_project` (move `persistent-states/HVP`) or rename the dir. |
| 3 collision | `env.juffo_backups.sh` | **main** | /juffowupML | shares main's | reuses instance `main`: same state dir and container name as `env.main.sh`, cannot run concurrently, its sessions are mixed into `persistent-states/main`. Needs its own instance name; workspace is outside `workspace/`. |
| 4 pool split | `env.B.sh` | B | workspace/long-read-pipelines | 2 current | 10 stacked `PROJECTS_DIR` lines (last wins). `scripts/split_env.sh B` dry-run. |
| 4 pool split | `env.WHB.sh` | WHB | workspace/niare_reproduced | 8 current | 14 stacked lines. `scripts/split_env.sh WHB`. |
| 4 pool split | `env.main.sh` | main | repo root itself | 17 current | 7 stacked lines, active target is this checkout (`claude-sandbox-dev` sessions). Also hosts juffo_backups. `scripts/split_env.sh main`. |

`split_env.sh` writes one env per path the pool ever pointed at and never
touches sessions. Session moves out of `persistent-states/{B,WHB,main}` are
manual; attribution is already drafted in `SESSION_ARCHIVE/CLASSIFIED.md`
(unattributed rows: 2 WHB, 1 GATK, 2 shared).

**Shared-layout session pool.** `claude-sandbox-shared/.claude/projects/-workspace/`
holds 170 jsonl files, 44 MB, from before the per-instance `projects/` overlay
(commit `c21e7ab`). Bound to no instance; 13 classified in `CLASSIFIED.md`, the
rest are mostly agent shards and sidecars. Decide: leave for `find_session.sh`,
archive, or distribute into `persistent-states/<instance>/.claude/projects/`.

**Workspace dirs with no dedicated env (24).** All reachable only through pool
history, so a pool split creates most of them automatically:
GATK_EXPLORE, GenomicsDB, LXH2, ProtBindScreen, TESTING_AREA,
annual_evaluation_drafter, bwa-mem2-gpu, chr9_deletions, citi_training,
dimensional_stack_visualization, dotfiles, egpu_setup, gCNV_Calling,
gambia-joint-call, homomorphic_encryption, lr_malaria, meal-plans-and-shopping,
pybirdbuddy, riker_vs_picard, server_dashboard, terra_backups, terra_pf7_pf8,
terra_sr_malaria_validation, werner_herzbot. Never referenced by any env:
TESTING_AREA, dotfiles.

**Leftovers, not migration.** Ten `envs/*.sh.bak` from the 2026-09-04 sync run;
stray `workspace/.claude/settings.local.json` (2026-04-23);
`SAVED_SNAPSHOTS/homomorphic_encryption` (2026-04-26).

**Order suggestion.** DISK_CLEANUP first (user's pick, tier 1, one session),
then the rest of tier 1 in one pass, fiss-mcp rename, HVP decision,
juffo_backups un-collide, then pools B, WHB, main last.

### Pinned 2026-11-20 — housekeeping paused mid-WHB-split

State on disk: `envs/env.chr9_deletions.sh` + `persistent-states/chr9_deletions/`
exist (session `0b0caa40` moved, memory dir empty). WHB still holds
`b3df111c` (niare_reproduced), `d7bba19b` (terra_sr_malaria_validation), five
test pings, `bridge-pointer.json`, and the memory dir for five projects.
`scripts/activity_digest.py` is committed but the crontab is not installed on
the host and no `SESSION_BACKUPS/` exists yet.

Resume with (host, repo root):

```bash
W=persistent-states/WHB/.claude/projects/-workspace

scripts/split_env.sh WHB --only niare_reproduced --go
T=persistent-states/niare_reproduced/.claude/projects/-workspace; mkdir -p "$T/memory"
mv "$W"/b3df111c-5481-4bea-9522-b852712814d5{.jsonl,} "$T/"

scripts/split_env.sh WHB --only terra_sr_malaria_validation --go
T=persistent-states/terra_sr_malaria_validation/.claude/projects/-workspace; mkdir -p "$T/memory"
mv "$W"/d7bba19b-a03d-4afa-b1a5-54b846e9be43{.jsonl,} "$T/"

GENERIC="feedback_acks.md feedback_email.md feedback_no_email_on_slides.md user_name.md"
for inst in chr9_deletions niare_reproduced terra_sr_malaria_validation; do
  M=persistent-states/$inst/.claude/projects/-workspace/memory; mkdir -p "$M"
  for f in $GENERIC; do cp -n "$W/memory/$f" "$M/"; done
done
cp -n "$W/memory/project_chr9_gdv1_genotyping.md" persistent-states/chr9_deletions/.claude/projects/-workspace/memory/
for inst in chr9_deletions niare_reproduced terra_sr_malaria_validation; do
  M=persistent-states/$inst/.claude/projects/-workspace/memory
  ( cd "$M" && for f in *.md; do [ "$f" = MEMORY.md ] || grep -F "($f)" "$OLDPWD/$W/memory/MEMORY.md"; done ) > "$M/MEMORY.md"
done
```

Remaining WHB memory owners, copy when their envs exist: fidock files →
lr_malaria (likely); gatk_perf / genomicsdb_perf / genomicsdb_bench →
GenomicsDB; riker_vs_picard → riker_vs_picard. Then retire `env.WHB.sh`.
After WHB: install the digest crontab (README) and run the daily line once by
hand; then pools B and main (main's repo-root entry needs a hand-made env).
