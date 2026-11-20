<p align="center">
  <img src="assets/claude_docker_sandbox_logo.png" alt="Kmera Logo" width="600">
</p>

# Claude Code Sandbox

A Docker-based sandbox for running the [Claude Code](https://docs.claude.com/en/docs/claude-code/overview) CLI with local filesystem isolation. The container sees only a designated workspace directory and its own persistent state — the host's home directory, `/etc`, and everything else on the host remain invisible to the agent.

The image is a batteries-included dev environment, so `pip install`, `cargo install`, and `sudo apt install` work without network delay on launch.

# Features
Look, this uses a heavy docker image, and it's suited to my (Jonn's) needs.  Nevertheless you may find it useful.

Beyond the normal setup and build features, this sandbox has:
- Automated email notifications for prompts that take longer than <CONFIGURABLE> seconds to complete (default 120)
- A built-in, pre-configured [headroom](https://github.com/chopratejas/headroom) installation (runtime-disable-able)
- A built-in [fiss-mcp](https://github.com/broadinstitute/fiss-mcp) server for interacting with Terra. The server runs on the **host**, not inside the container, so the sandbox has no `gcloud` / `gsutil` / `google-cloud-*` libs and no `~/.config/gcloud` mount — the only path from inside the sandbox to Terra/GCP is the MCP tools the server exposes. Read-only by default; opt-in write mode via `FISS_MCP_ALLOW_WRITES=1`, which prints a loud red ASCII-art banner on the host **and** inside the container so it is impossible to miss (banner is pre-rendered, no `figlet` dependency).
- A built-in [CodeGraph](https://github.com/colbymchenry/codegraph) MCP server (stdio, in-container) that gives the agent a pre-indexed tree-sitter code graph — `codegraph_search`, `codegraph_callers`, `codegraph_callees`, `codegraph_impact`, etc. — instead of grep+Read chains. Maintainer benchmarks claim ~58% fewer tool calls and ~16% cheaper turns (directional, single-author). Index is auto-built on first session per workdir via a SessionStart hook and kept current by an in-process file watcher. Disable per-launch with `CODEGRAPH=0`.
- The [caveman](https://github.com/JuliusBrussee/caveman) compression plugin **vendored at v2.3.1** under `claude-sandbox-shared/.claude/plugins/marketplaces/caveman/`. No network round-trip at first session — fresh clones get the plugin source directly. Enabled by default at intensity `full` (tracked via `.caveman-active`), with the `[CAVEMAN]` chip wired into the statusline. Override per session with `/caveman lite|full|ultra` or `stop caveman`. Bump procedure in `claude-sandbox-shared/.claude/PLUGIN_PINS.md`.
- The [ponytail](https://github.com/DietrichGebert/ponytail) "lazy senior dev" plugin **vendored at v4.9.0** under `claude-sandbox-shared/.claude/plugins/marketplaces/ponytail/` — pushes the agent toward the smallest solution that works (YAGNI, stdlib first). Same vendoring model as caveman (no first-session network fetch), enabled by default, `[PONYTAIL]` chip in the statusline. Complements caveman: caveman shapes prose terseness, ponytail shapes code minimalism.
- Optional read-only reference mounts: point `CLAUDE_SANDBOX_RO_MOUNTS` at host directories and they appear under `/read-only-reference/<name>` inside the container, enforced read-only at the mount layer (`EROFS`, un-remountable without `CAP_SYS_ADMIN`). See [Read-only reference mounts](#read-only-reference-mounts).
- Optional `--shm-size` override via `CLAUDE_SANDBOX_SHM_SIZE` for workloads that need more than Docker's default 64 MB `/dev/shm` (Chromium/Playwright, PyTorch DataLoader). See [Shared memory](#shared-memory---shm-size).
- An interactive launcher (`start_sandbox.sh`) that lets you pick instance, resume an existing Claude session, and choose a workdir from an fzf menu, instead of hand-sourcing `envs/env.<INSTANCE>.sh` and running `run_claude_docker.sh` directly.
- A composite statusline showing model · effort, the active backend (`[CLAUDE.AI]` / `[VERTEX]`), live headroom savings (`[HR 2.0M]`, measured), and per-session caveman savings (`[CAVEMAN ⛏ 2.1M]`, estimated) plus plugin chips. See [Statusline badges](#statusline-badges).

I've tried to include everything I need for my typical work.

Runs on **Linux** and **macOS** (Apple Silicon or Intel). User-facing scripts (`./setup_host.sh`, `./run_claude_docker.sh`, `./start_sandbox.sh`) detect the OS via `uname` and dispatch internally; you never invoke an OS-specific script directly. See [macOS limitations](#macos-limitations) for what's degraded.

> **Tested configurations** —
> - **Ubuntu 24.04.2 LTS** (noble) and **Ubuntu 24.04.4 LTS** (noble) on x86_64 GCP VMs.
> - **macOS 15.7.7** (build 24G720, Darwin 24.6.0) on **Apple Silicon** (arm64, Docker Desktop).
>
> Other Linux distros listed in [Prerequisites](#prerequisites) should work via the same `setup_host.sh` codepath but haven't been driven end-to-end. macOS on **Intel** is in the same code path as Apple Silicon but is untested. Report what does and doesn't work.

## Quick start (fresh clone)

```bash
# 1. Install host prerequisites (sysbox runtime, postfix mynetworks,
#    fiss-mcp host venv).
./setup_host.sh

# 2. Build the image
# NOTE: This step takes ~2200s or 36 minutes.
cd docker && make && cd ..

# 3. Launch the default "main" shared-mode instance.
#    envs/env.example.sh defaults to in-repo workspace/ + context_reference/.
source envs/env.example.sh
./run_claude_docker.sh
```

First launch in any sandbox prompts `/login` inside the container. The resulting OAuth token persists into that sandbox's state dir (`claude-sandbox-shared/.claude/.credentials.json` in shared mode, `persistent-states/<INSTANCE>/.claude/.credentials.json` in per-instance mode), so subsequent launches of the same sandbox skip the login. No host-side Claude Code install is required, and credentials are not shared with the host's `~/.claude/`.

### Interactive launcher (alternative to step 3)

`start_sandbox.sh` opens an fzf menu: pick instance, optionally resume an existing Claude session, pick a workdir, launch. It seeds workdir candidates from any `envs/env.*.sh` plus every workdir you've previously picked (master registry at `workdirs.txt`). Sessions are annotated with their host workdir in the picker so you can tell two `main` sessions apart by what they were operating on.

```bash
./start_sandbox.sh
```

### Multi-instance mode

For a second concurrent instance, copy the template and change the instance name:

```bash
cp envs/env.example.sh envs/env.B.sh
$EDITOR envs/env.B.sh   # set CLAUDE_SANDBOX_INSTANCE=B (and PROJECTS_DIR if different)
source envs/env.B.sh && ./run_claude_docker.sh
```

`envs/env.*.sh` (other than `envs/env.example.sh`) is gitignored — your per-instance files won't accidentally land in commits.

For details on per-instance vs shared layouts and parallel launches, see [Mounts](#mounts).

## What's in the image

Base: `node:22-slim`.

- **Claude Code CLI** — `claude`, installed globally via npm.
- **Python 3** — venv at `/opt/claude-venv` (on `PATH`, writable by the sandbox user), preloaded with: `numpy`, `pandas`, `matplotlib`, `scipy`, `scikit-learn`, `seaborn`, `ipython`, `jupyter`, `requests`, `headroom-ai[proxy]`.
- **Rust** — stable toolchain (`rustc`, `cargo`, `rustup`) at `/usr/local/{cargo,rustup}`.
- **Java 17** — Eclipse Temurin JDK at `/opt/java/openjdk`, `JAVA_HOME` exported.
- **CodeGraph** — `codegraph` binary (self-contained bundle, vendored Node runtime) at `/usr/local/bin/codegraph` → `/opt/codegraph/current/bin/codegraph`. Version pinned via `CODEGRAPH_VERSION` in `docker/Dockerfile`; bump + `make rebuild` to refresh.
- **Dev tooling** — `git`, `curl`, `ripgrep`, `vim`, `build-essential`, `gh` (GitHub CLI, pinned via `GH_VERSION` in `docker/Dockerfile`).
- **Passwordless `sudo`** for the container's `claude` user. UID/GID are remapped at container start to match the host invoker (`HOST_UID` / `HOST_GID` env vars supplied by `run_claude_docker.sh`), so a single image is shareable across hosts with different user IDs — no rebuild needed.

Approximate image size: ~3 GB.

## Prerequisites

### Linux

- Docker 28.x. Docker 29.x is **not** compatible with sysbox-runc —
  containers fail with `namespace {"time" ""} does not exist`
  ([sysbox#1011](https://github.com/nestybox/sysbox/issues/1011),
  open as of 2026-06, no upstream fix). `setup_host.sh` pins docker-ce
  to the newest 5:28.* in the Docker apt repo and holds it.
- **Supported host OS** — `setup_host.sh` requires Docker's apt repo
  to ship a 28.x build for the host's release suite. Verified per Ubuntu LTS:

  | Ubuntu release | suite | docker-ce 28.x in repo? | Notes |
  |---|---|---|---|
  | 22.04 LTS | jammy | yes | works |
  | 24.04 LTS | noble | yes | works, sysbox-supported |
  | 24.10 | oracular | yes | works |
  | 25.04 | plucky | yes | works |
  | 25.10 | questing | yes | works |
  | **26.04 LTS** | **resolute** | **no** | **not supported** — Docker ships 29.x only AND sysbox-ce's distro-compat list does not include 26.04. `setup_host.sh` will exit with the "no docker-ce 28.x" error. Use a 24.04 LTS or 22.04 LTS host for now, or pull the 28.x `.deb` from the `noble` pool by hand (unsupported workaround). |

  Debian 10/11, Fedora 34-37, Rocky 8, Alma 8/9, CentOS Stream, Amazon
  Linux 2/2023 are sysbox-supported per upstream — `setup_host.sh` itself
  only knows the Debian/Ubuntu apt path, so other distros need an adapted
  setup script.

### macOS

- macOS 12 (Monterey) or newer, Apple Silicon or Intel.
- A Docker engine: **Docker Desktop** (default; `brew install --cask docker`) or **OrbStack** (`SANDBOX_DOCKER_ENGINE=orbstack ./setup_host.sh` — faster and lighter, proprietary).
- Homebrew. `./setup_host.sh` installs it if missing.
- `setup_host.sh` dispatches to `scripts/setup_host_macos.sh` automatically based on `uname -s`; you still invoke `./setup_host.sh`.

#### macOS limitations

- **No NVIDIA GPU access.** Apple Silicon has no NVIDIA hardware, Metal GPUs can't be exposed to Linux containers, and Docker's embedded VM has no path to either. CUDA-dependent workloads (PyTorch GPU, llama.cpp w/ CUDA, etc.) run only in CPU mode. The NVIDIA bug #1730 workaround block in `setup_host.sh` is skipped.
- **No sysbox-runc isolation by default.** sysbox is a Linux-kernel-namespaces runtime; not portable to macOS. Docker Desktop's Linux VM (via Apple Hypervisor.framework) provides roughly equivalent host-to-container isolation — a kernel exploit from inside a container hits the VM, not macOS. If you specifically need sysbox features (DinD with user-namespace remap), set up Colima with a sysbox-Lima base (out of scope for the default setup).
- **No DinD by default.** `run_claude_docker.sh` sets `SANDBOX_HAS_DIND=0` on macOS so the container's `start_script.sh` skips its inner dockerd. Docker-in-docker can be made to work on macOS but the nested-VM path is slow and weakly isolated; not worth the default.
- **Slower bind-mount I/O.** Host paths reach the container via virtio-fs through Docker Desktop's VM. Codegraph indexing on a large repo is noticeably slower than on Linux. OrbStack is measurably faster than Docker Desktop here.
- **No mail relay by default.** Linux's `setup_host.sh` configures host postfix with mynetworks so the in-container hook can send via SMTP. macOS has no stock outbound-MTA path; `setup_host_macos.sh` prints instructions for configuring `/etc/postfix/main.cf` with SMTP-AUTH against Gmail/SES/SendGrid, but does not automate it. Skip if you don't need email notifications.
- **Email notifications remain untested and may not work even after configuration.**

- No host-side Claude Code install required. Each sandbox prompts `/login` on its own first launch and stores the resulting OAuth token inside its own state dir (`claude-sandbox-shared/.claude/.credentials.json` in shared mode, `persistent-states/<INSTANCE>/.claude/.credentials.json` in per-instance mode). The host's `~/.claude/` is NOT mounted into the container.

## Build

```bash
cd docker
make             # cache-friendly build — use 99% of the time
make rebuild     # forced: --no-cache + --pull base image
make clean       # drop the local tags so the next `build` starts clean
```

Tags the image as `claude-sandbox:0.0.1` and `claude-sandbox:latest`. First build pulls the Temurin JDK image, the Rust toolchain, and a few hundred MB of Python wheels — expect several minutes.

Use `make rebuild` when you need a newer Claude Code from npm (the `RUN npm install -g @anthropic-ai/claude-code` layer is unpinned, so cache-friendly builds will not re-fetch it), when bumping `CODEGRAPH_VERSION` in the Dockerfile, when base-image security updates need to land, or when the cache feels stale.

## Run

The launcher script (`run_claude_docker.sh`) forwards any arguments to `claude` inside the container:

```bash
./run_claude_docker.sh                                     # fresh session
./run_claude_docker.sh --continue                          # resume most recent
./run_claude_docker.sh --resume <session-id>               # resume specific
```

### Sandbox defaults applied at launch

`run_claude_docker.sh` injects two flags into the args that reach `claude` in the container, each only if you didn't pass it yourself (an explicit flag always wins). This is done **host-side in the launcher**, not in the baked image, so changing these defaults needs no `make build`:

- **Session identity — auto-resume, else auto-name.** On launch the script looks for the most-recent session whose name matches `$CLAUDE_SANDBOX_INSTANCE`. If one exists it **resumes it** (`--resume <id>`); if not (first launch), it **starts fresh named after the instance** (`--name`). So repeated launches of an instance drop you back into the same conversation, and a brand-new instance just starts clean — no error either way. This is skipped if you pass your own `--name`/`-n`/`--resume`/`--continue`/`--session-id` (you win). **Note:** don't pass `-n <instance>` yourself anymore — it *disables* the auto-resume (you'd get a fresh named session instead). Just let `CLAUDE_SANDBOX_INSTANCE` drive it.
- **`--dangerously-skip-permissions`** — this is a disposable, filesystem-isolated sandbox built for unattended work, so permission prompts are skipped by default; you no longer type the flag every time. The agent runs tool calls inside the container **without prompting** — appropriate here because the container only sees the mounted workspace and its own state, never the host. To get prompts back, edit the `CLAUDE_DEFAULT_ARGS` block near the bottom of `run_claude_docker.sh`.

The launcher also forwards **`CLAUDE_CODE_DISABLE_AGENT_VIEW=1`** by default (via `-e`), so the live agent-activity view is off in every session. Override per instance by setting `export CLAUDE_CODE_DISABLE_AGENT_VIEW=0` in that `envs/env.<INSTANCE>.sh`.

To drop into a shell instead of `claude`, change the trailing `claude "$@"` in `docker/start_script.sh` to `/bin/bash`.

## Headroom proxy (token compression)

The image bundles [Headroom](https://github.com/chopratejas/headroom), a local HTTP proxy that compresses prompts, tool outputs, and history before forwarding to the Claude API. Off by default. Toggle per launch:

```bash
HEADROOM=1 ./run_claude_docker.sh                  # on
./run_claude_docker.sh                             # off
HEADROOM=1 ./run_claude_docker.sh --continue       # on + resume
HEADROOM_PORT=9000 HEADROOM=1 ./run_claude_docker.sh   # custom port
```

How it works: when `HEADROOM=1`, `start_script.sh` launches `headroom proxy` on `127.0.0.1:$HEADROOM_PORT` (default 8787) and exports `ANTHROPIC_BASE_URL` so `claude` routes through it. The proxy applies AST-aware code compression, JSON-output stripping, prompt-cache prefix alignment, and recovery-on-demand for dropped messages, then forwards to `api.anthropic.com` using the existing OAuth token. The proxy process and its compression state die with the container (only the downloaded model persists, in a shared host cache — see below). Stats: `curl http://127.0.0.1:8787/stats` from inside the container.

Trust model: the proxy reads every byte of every request — that's how compression works. It runs entirely inside the same container as `claude`, so it sees the same OAuth token Claude already has and no wider trust boundary is opened. Code is Apache-2.0; pin the version in `Dockerfile`. If you don't want a third-party dep in the request path, leave `HEADROOM` unset and traffic goes direct.

Per-instance default: add `export HEADROOM=1` to the matching `envs/env.<INSTANCE>.sh` to make it sticky for that sandbox.

### Model cache (why the first launch used to hang)

Headroom loads a token-compression model (kompress) during startup. The container's own `~/.cache/huggingface` is ephemeral — it dies with the `--rm` container — so on a fresh host every launch re-downloaded ~150 MB and raced the readiness probe, and the container died with `headroom: failed to come up`.

Fixed with a **persistent, shared** model cache:

- The launcher keeps one host directory, `hf-cache-runtime/`, bind-mounted into **every** instance's `~/.cache/huggingface`. The model is identical across instances and projects, so it's stored once and shared by all — not downloaded per instance.
- When `HEADROOM=1`, `run_claude_docker.sh` **prefetches the model into that cache before starting the container** (`ensure_headroom_model`). It's idempotent: a no-op if the model is already there, otherwise a one-time ~150 MB download via a throwaway container (no host Python/HuggingFace deps needed). First launch on a new host does this once; every launch after is a cache hit and headroom is up in ~2s.
- The readiness probe is 90s (was 25s) to cover a genuinely cold first download, and **headroom startup is now non-fatal**: if it still doesn't come up, the session launches *without* it (talking to the API directly) instead of dying.

`hf-cache-runtime/` is gitignored and regenerates on demand. Delete it to force a fresh model download. If the pinned headroom version ever changes the model it loads, update `HEADROOM_MODEL_REPO` near the top of `run_claude_docker.sh`.

**Faster first download (optional):** unauthenticated HuggingFace pulls are rate-limited. Set `HF_TOKEN` (a read token from <https://huggingface.co/settings/tokens>) in your `envs/env.<INSTANCE>.sh` and the one-time prefetch uses it — much faster on a cold cache. It's passed to the download container by name only (never printed, never baked into the image); unset means an anonymous download, which still works, just slower.

## Statusline badges

The statusline is a single wrapper, `claude-sandbox-shared/.claude/hooks/caveman-statusline.sh`, that composes several segments into one line (Claude Code allows only one `statusLine.command`). It re-runs after each response, so the dynamic numbers stay current. A typical line:

```
opus · xhigh  [CLAUDE.AI] [HR 2.0M] [CAVEMAN ⛏ 2.1M] [PONYTAIL]
```

Left to right:

| Segment | Meaning |
|---|---|
| `opus · xhigh` | Model display name · reasoning effort (`CLAUDE_EFFORT`). Dim gray. |
| `[CLAUDE.AI]` / `[VERTEX]` | **Active** backend, not merely available. See below. |
| `[HR <n>]` | Headroom is on; `<n>` = tokens it has saved (see below). Absent when `HEADROOM=0`. |
| `[CAVEMAN ⛏ <n>]` | Caveman plugin active; `<n>` = estimated tokens saved **this session**. |
| `[PONYTAIL]` | Ponytail plugin active. |

### Backend badge — `[CLAUDE.AI]` vs `[VERTEX]`

Shows which backend is *actually in use*, not just which is reachable. The launcher forwards `ANTHROPIC_TARGET_API_URL` whenever it spawned the host vertex_proxy, but a claude.ai OAuth login (`/login` with an enterprise account) overrides it — Claude Code then talks to claude.ai and ignores the proxy. `CLAUDE_CODE_USE_VERTEX` is read host-side only and never reaches the container, so it can't be the signal. The discriminator:

- **OAuth login active** (`~/.claude/.credentials.json` present + `oauthAccount` in `~/.claude.json`) → `[CLAUDE.AI]` (orange). Overrides the proxy.
- else **proxy URL set** (`ANTHROPIC_TARGET_API_URL`) → `[VERTEX]` (blue).
- else → no badge (plain `api.anthropic.com`).

### `[HR <n>]` — headroom savings (measured)

When `HEADROOM=1`, this shows the lifetime tokens headroom has actually removed, human-readable (`2.0M`, `674K`). This is a **real measurement**: headroom is a proxy every request passes through, so it counts tokens before vs after compression (`.savings.total_tokens` from `http://127.0.0.1:$HEADROOM_PORT/stats`). The wrapper caches the number for 2s so frequent renders don't hammer the proxy; if a poll fails it falls back to the last value, or a bare `[HR]` if there's no cache yet.

### `[CAVEMAN ⛏ <n>]` — caveman savings (per-session estimate)

`<n>` is the estimated output tokens caveman's terse style saved **in the current session**, refreshed after each response by the `caveman-stats-refresh.sh` Stop hook.

This is an **estimate, not a measurement**, and the distinction matters:

- Headroom is a proxy — you can measure exactly what it stripped.
- Caveman changes the model's *output* style. To measure its savings you'd need the un-caveman'd version of the same turns, which is never generated. For interactive sessions a true counterfactual is impossible (your next prompt depends on the previous answer, so a non-caveman replay diverges after turn one).
- So the number is modeled: `sum(this session's assistant output_tokens) × 0.65`, where `0.65` is caveman's benchmarked mean savings for `full` mode (`COMPRESSION['full']` in `caveman-stats.js`). Other modes have no benchmarked ratio, so no number is shown for them.

Treat `[HR]` as "tokens actually not sent" and `[CAVEMAN ⛏]` as "roughly what a terse style likely saved this session, per a fixed benchmark ratio." Opt out of the caveman number with `CAVEMAN_STATUSLINE_SAVINGS=0`.

### Adding a plugin badge

Append the plugin name to `STATUSLINE_PLUGINS=(ponytail)` in the wrapper. It probes the vendored marketplace copy (then the runtime cache) for `<name>-statusline.sh` and runs it. Caveman is rendered inline by the wrapper (not via the loop) so its savings number lands inside the brackets.

## CodeGraph MCP (in-container, stdio)

The image bakes the [CodeGraph](https://github.com/colbymchenry/codegraph) bundle into `/opt/codegraph` and symlinks `codegraph` onto `PATH`. Pinned via `ENV CODEGRAPH_VERSION=v0.9.9` in `docker/Dockerfile` — bump that line and `make rebuild` to land a newer release. The bundle ships its own Node runtime, so there is no Node/npm dependency at runtime.

On every container boot, `start_script.sh` registers `mcpServers.codegraph` in `~/.claude.json` (same idempotent jq pattern as fiss-mcp). Claude Code then spawns `codegraph serve --mcp` as a stdio subprocess per session; the subprocess dies with `claude`, so there is no orphan daemon. A file watcher inside the MCP server (inotify, 2 s debounce) keeps the SQLite index live as files change.

Auto-index per workdir: the SessionStart hook `claude-sandbox-shared/.claude/hooks/codegraph-init.sh` detached-spawns `codegraph init -i` when `/workspace` is a git repo **and** `/workspace/.codegraph/codegraph.db` is missing. Indexing runs in the background; the prompt does not block on it. MCP queries during the initial index return partial results. Subsequent sessions in the same workdir reuse the existing index, and the live watcher handles incremental updates. Skip indexing for a specific workdir by `touch /workspace/.codegraph-disable`.

```bash
./run_claude_docker.sh             # codegraph on (default)
CODEGRAPH=0 ./run_claude_docker.sh # disable MCP registration this launch
```

The agent gets MCP tools `codegraph_search`, `codegraph_callers`, `codegraph_callees`, `codegraph_impact`, `codegraph_explore`, `codegraph_node`, `codegraph_files`, and `codegraph_status` — designed to replace grep+Read chains for symbol lookup and call-tree navigation. The index lives in `/workspace/.codegraph/` so it persists across container restarts via the workdir bind mount. Add `.codegraph/` to your per-repo `.gitignore` so the SQLite file does not land in commits.

Resource cost: ~50 MB image bundle; idle MCP server ~80-150 MB RSS while a session is open; ~1-10 MB SQLite DB per 100k LOC; CPU spike only on file change. Initial index of a fresh medium-sized repo is seconds to a couple of minutes.

## fiss-mcp (Terra MCP server) — runs on the host

The launcher spawns [fiss-mcp](https://github.com/broadinstitute/fiss-mcp) as a host-side HTTP MCP server before starting the container, then advertises its URL to the container via `FISS_MCP_URL`. The in-container `start_script.sh` registers an HTTP MCP entry in `~/.claude.json` pointing at `http://host.docker.internal:<PORT>/mcp/`. When `run_claude_docker.sh` exits (or you ^C it), a bash `EXIT` trap kills the host process.

**Why host-side**: the container never sees `gcloud`, `gsutil`, `google-cloud-*` libs, `~/.config/gcloud`, or any service-account key file. The agent's only reachable path to Terra/GCP is the MCP tools the host server exposes — which are read-only by default. There is no shell-level bypass.

**Install**: `setup_host.sh` runs `host_fiss_mcp/install.sh` once. It clones fiss-mcp into `host_fiss_mcp/fiss-mcp/` (next to the script in this repo) and creates a venv at `host_fiss_mcp/venv/` — both gitignored — so everything is self-contained inside the checkout and isolated from any other Python install on the host. Requires Python 3.10+ on the host (apt-installed by `setup_host.sh` if missing). If you launch `run_claude_docker.sh` with `FISS_MCP=1` and the install dir is absent, the run script errors out and tells you to run `./setup_host.sh`.

The installer pins fiss-mcp to a specific release tag **and** verifies the resolved commit SHA against a recorded value. If the upstream tag has been moved, the install aborts rather than silently building a different version. A marker file in the venv encodes the pinned ref + SHA; a re-install runs automatically the next time you bump either constant in `host_fiss_mcp/install.sh`.

**Auth**: the host server inherits the host's gcloud credentials directly — no mount, no env var forwarding. Set up once on the host:

```bash
gcloud auth login                              # user creds (the Terra-registered identity)
gcloud auth application-default login          # ADC (FISS uses this)
```

On a GCE VM with a default service account, the metadata server is picked up automatically — but Terra is user-identity-based, so a workspace-registered Google account is generally required.

**Toggle and write-access:**

```bash
./run_claude_docker.sh                            # fiss-mcp on, read-only (default)
FISS_MCP=0 ./run_claude_docker.sh                 # off (no spawn, no registration)
FISS_MCP_ALLOW_WRITES=1 ./run_claude_docker.sh    # on, WRITE MODE (loud banner)
```

> **Warning**: `FISS_MCP_ALLOW_WRITES=1` lets the agent submit workflows, mutate workspace attributes, and spend money on your Terra/GCP account. Both `run_claude_docker.sh` and `start_script.sh` print a red ASCII-art banner (pre-rendered figlet output, no host or image dependency) when write mode is on, on the host and inside the container respectively, so the warning shows up no matter where you're reading the terminal.

**Ports**: each instance gets a deterministic port in `39000-39999` hashed from `CLAUDE_SANDBOX_INSTANCE`, so concurrent sandboxes don't collide. Override with `FISS_MCP_PORT=<port>` if the auto-pick clashes with something else on the host.

**Container connectivity**: `run_claude_docker.sh` adds `--add-host=host.docker.internal:host-gateway` so the container can reach the host on a stable name. Works with `sysbox-runc` because it's a Docker daemon flag, not a runtime concern.

**Bind address**: the host server binds **only** the docker bridge gateway IP (auto-detected via `docker network inspect bridge`), not `0.0.0.0` and not `127.0.0.1`. That's the same address the container reaches us at via `host.docker.internal`, so container ingress is unchanged — but the listener is not present on `eth0` / `wlan0` / any external interface, so no iptables fence is required to keep it off the host's outside-world network. If the bridge gateway can't be determined (broken docker setup), the launcher fails fast rather than silently widening the bind to `0.0.0.0`.

**Lifecycle**: trap on `EXIT INT TERM` kills the host fastmcp process. If the launcher is `kill -9`'d, the orphan can be reaped with `pkill -f run-server.py`. The MCP log lives at `${SANDBOX_HOME}/.claude/host_fiss_mcp.log`.

Per-instance default: set `FISS_MCP` / `FISS_MCP_ALLOW_WRITES` / `FISS_MCP_PORT` in `envs/env.<INSTANCE>.sh`.

### Data bridge — getting GCS files into the shell

Because fiss-mcp is a host process, its `download_gcs_file` writes to a **host** path, and its inline `read_gcs_object` expires the session on payloads more than a few MB. Neither reaches the agent's shell on its own. The bridge reuses the existing `/workspace` mount: `/workspace` is a read-write bind of the host's `CLAUDE_SANDBOX_PROJECTS_DIR`, and the container runs as the host UID, so a file the host process writes there is immediately readable in the shell with correct ownership.

When `FISS_MCP=1`, `start_script.sh` creates `/workspace/fiss_downloads/` and the launcher exports the mapping into the container:

| Var | Value | Use |
|---|---|---|
| `FISS_DOWNLOADS_HOST` | `$CLAUDE_SANDBOX_PROJECTS_DIR/fiss_downloads` | pass to `download_gcs_file`'s `local_path` |
| `FISS_DOWNLOADS` | `/workspace/fiss_downloads` | read the results here in the shell |
| `HOST_WORKSPACE_DIR` | `$CLAUDE_SANDBOX_PROJECTS_DIR` | host side of `/workspace`, for other host-path needs |

The agent-facing usage note lives in `claude-sandbox-shared/.claude/CLAUDE.md`. The download dir lives inside each workspace's own project tree (keyed off that env's `CLAUDE_SANDBOX_PROJECTS_DIR`), so pulled files stay with the project and don't cross between instances. It accumulates — clean `fiss_downloads/` when done.

This bridge does **not** put GCP credentials in the container; downloads still go through the read-only MCP tool. The isolation guarantee above is unchanged: there is still no shell-level auth to GCS. (Streaming/region-fetch of a remote object with the agent's *own* tools — e.g. `samtools view gs://…` without a full download — would require a credential in the container and is intentionally not provided.)

## Vertex AI mode (Google Cloud auth)

The sandbox can route `claude` traffic through [Google Vertex AI](https://cloud.google.com/vertex-ai/generative-ai/docs/partner-models/use-claude) instead of the default Anthropic API. Same security pattern as fiss-mcp: the gcloud-shaped pieces (access-token mint, GCP service-account or ADC creds) stay on the **host** — the container has no `gcloud`, no `google-cloud-*` libs, and no `~/.config/gcloud` mount. A small host-side script (`vertex_proxy.py`) accepts Anthropic-shape POST bodies, strips the incoming Authorization header, signs with a fresh `gcloud auth print-access-token`, and forwards to Vertex.

**Architecture (Option B — chained, compression-compatible):**

```
claude (Anthropic mode, in container)
   └─ ANTHROPIC_BASE_URL = headroom (when HEADROOM=1) or vertex_proxy (when HEADROOM=0)
        └─ headroom (in container, optional)
             └─ ANTHROPIC_TARGET_API_URL = vertex_proxy URL
                  └─ vertex_proxy.py (on host, gcloud token mint)
                       └─ Vertex AI
```

`claude` does **NOT** run in Vertex SDK mode. It stays in standard Anthropic mode, sending Anthropic-shape POST bodies. Vertex's `:rawPredict` endpoint accepts the Anthropic Messages body format unchanged, so no body translation is needed at any hop. The host proxy replaces the auth header — compression and routing stay orthogonal.

**Activate**: copy the template, edit your project id, source it, launch:

```bash
cp SET_VERTEX_MODE.example.sh SET_VERTEX_MODE.sh
$EDITOR SET_VERTEX_MODE.sh           # set ANTHROPIC_VERTEX_PROJECT_ID and CLOUD_ML_REGION
source SET_VERTEX_MODE.sh
./run_claude_docker.sh               # optionally HEADROOM=1 for compression
```

`SET_VERTEX_MODE.sh` is gitignored — your real project id won't accidentally land in a commit. To go back to default Anthropic-API (subscription) mode, `source UNSET_VERTEX_MODE.sh` (or open a fresh shell).

**Toggle**: per-launch, not mid-session. claude reads env at startup. Different `envs/env.<INSTANCE>.sh` files can pin different modes (one sandbox always Vertex, another always subscription).

| HEADROOM | USE_VERTEX | Flow |
|---|---|---|
| 0 | 0 | claude → api.anthropic.com (OAuth, no compression) |
| 1 | 0 | claude → headroom → api.anthropic.com (OAuth + compression) |
| 0 | 1 | claude → vertex_proxy → Vertex (gcloud token, no compression) |
| 1 | 1 | claude → headroom → vertex_proxy → Vertex (gcloud token + compression) |

**Requires gcloud on the host**: the proxy mints OAuth tokens via `gcloud auth print-access-token`. `setup_host.sh` checks for `gcloud` on `PATH` at install time and prints a warning if missing — it does **not** install gcloud automatically (picking a distribution channel is a host-policy decision). On a workstation, install the SDK from your distro or [Google's instructions](https://cloud.google.com/sdk/docs/install), then:

```bash
gcloud auth login
gcloud auth application-default login
```

The launcher refuses to start in Vertex mode if `gcloud` isn't on `PATH`, or if `ANTHROPIC_VERTEX_PROJECT_ID` / `CLOUD_ML_REGION` are unset.

**How the container is wired**: when `CLAUDE_CODE_USE_VERTEX=1` is present in the launching shell, `run_claude_docker.sh`:

1. Spawns `vertex_proxy.py` bound only to the docker bridge gateway IP, on a per-instance hashed port in `38000-38999` (disjoint from fiss-mcp's 39xxx range).
2. Waits for it to come up, registers a trap on `EXIT INT TERM` so the proxy dies with the launcher.
3. Forwards `ANTHROPIC_TARGET_API_URL=http://host.docker.internal:<port>` into the container — that env var is read by **headroom** (`--backend anthropic` mode, the default) and overrides its upstream from `api.anthropic.com` to the host proxy.
4. Also forwards `ANTHROPIC_MODEL` and `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS` (orthogonal to Vertex). Does **not** forward `CLAUDE_CODE_USE_VERTEX` itself — that's a launcher-side signal only.

When HEADROOM=0, `start_script.sh` instead sets `ANTHROPIC_BASE_URL=$ANTHROPIC_TARGET_API_URL` so `claude` bypasses the (absent) headroom and hits the host proxy directly.

**Bind address**: same model as fiss-mcp — bridge gateway IP only, never `0.0.0.0`. Launcher fails fast if the bridge IP can't be determined.

**Port override**: `VERTEX_PROXY_PORT=<port>` on the launcher line picks a specific port if the auto-pick clashes.

**Log**: `${SANDBOX_HOME}/.claude/host_vertex_proxy.log`. Tail this when debugging auth failures or upstream Vertex errors.

**fiss-mcp and Vertex are orthogonal** — you can run both simultaneously (separate processes, separate port ranges, separate trap cleanups) or either alone.

Per-instance default: add `source SET_VERTEX_MODE.sh` at the top of `envs/env.<INSTANCE>.sh` if you want a specific sandbox to always run in Vertex mode.

## Mounts

Two layout modes, picked per launch by `CLAUDE_SANDBOX_USE_SHARED`:

- **Per-instance (`=0` or unset)** — full Claude state lives in `$SANDBOX_HOME/.claude` for this one instance. Instances are fully independent. No shared dir touched.
- **Shared (`=1`)** — settings/skills/plugins/hooks/plans/tasks/sessions come from `$SHARED_HOME` (one copy across all shared-mode instances). `.claude.json` plus write-hot dirs (cache, file-history, backups, shell-snapshots, session-env, projects, history.jsonl) stay in `$SANDBOX_HOME` and bind-mount on top of the shared `.claude`. `.claude.json` and `projects/` are per-instance because they're rewritten on every change and hold per-project allowedTools/mcpServers/history/transcripts that would race if shared.

The example envs (`envs/env.example.sh`, `envs/env.B.sh`, `envs/env.WHB.sh`, `envs/env.GATK.sh`, `envs/env.main.sh`) all set `CLAUDE_SANDBOX_USE_SHARED=1` — shared is the de-facto default on this checkout. The code-level fallback (when neither set nor sourced) is per-instance.

### Per-instance mode (default)

| Host path | Container path | Purpose |
|---|---|---|
| `$PROJECTS_DIR` | `/workspace` | Read/write workspace. CWD on launch. |
| `$SANDBOX_HOME/.claude/` | `/home/claude/.claude` | All Claude state (settings, memory, sessions, plugins, caches, **OAuth token**). |
| `$SANDBOX_HOME/.claude.json` | `/home/claude/.claude.json` | Onboarding state, project history. |

The host's `~/.claude/` is NOT mounted. The OAuth token from `/login` lands at `$SANDBOX_HOME/.claude/.credentials.json` (inside the directory mount above) and stays scoped to this sandbox.

(fiss-mcp / Terra creds are **not** mounted — the MCP server runs on the host. See [fiss-mcp section](#fiss-mcp-terra-mcp-server--runs-on-the-host).)

### Shared mode (opt-in)

| Host path | Container path | Scope |
|---|---|---|
| `$PROJECTS_DIR` | `/workspace` | per-instance (caller-supplied) |
| `$SHARED_HOME/.claude/` | `/home/claude/.claude` | shared — settings, skills, plugins, hooks, projects, plans, tasks, sessions |
| `$SANDBOX_HOME/.claude.json` | `/home/claude/.claude.json` | per-instance — onboarding state, per-project allowedTools/mcpServers/history. Rewritten whole on every change, would race if shared. |
| `$SANDBOX_HOME/.claude/cache` | `/home/claude/.claude/cache` | per-instance |
| `$SANDBOX_HOME/.claude/file-history` | `/home/claude/.claude/file-history` | per-instance |
| `$SANDBOX_HOME/.claude/backups` | `/home/claude/.claude/backups` | per-instance |
| `$SANDBOX_HOME/.claude/shell-snapshots` | `/home/claude/.claude/shell-snapshots` | per-instance |
| `$SANDBOX_HOME/.claude/session-env` | `/home/claude/.claude/session-env` | per-instance |
| `$SANDBOX_HOME/.claude/projects` | `/home/claude/.claude/projects` | per-instance — Claude session transcripts (one jsonl per session, plus `.workdir` sidecar files written by `start_sandbox.sh` so the picker can show which host workdir each session ran against) |
| `$SANDBOX_HOME/.claude/history.jsonl` | `/home/claude/.claude/history.jsonl` | per-instance |

The OAuth token from `/login` lands inside the shared `.claude/` (at `$SHARED_HOME/.claude/.credentials.json`) and is therefore shared across every shared-mode sandbox on this host — log in once, every shared-mode instance reuses the token. The host's `~/.claude/` is NOT mounted.

`$SHARED_HOME` defaults to `claude-sandbox-shared/` next to `run_claude_docker.sh` (override: `CLAUDE_SANDBOX_SHARED`). `$SANDBOX_HOME` defaults to `persistent-states/${CLAUDE_SANDBOX_INSTANCE}/` (override: `CLAUDE_SANDBOX_HOME`). Both must be absolute paths.

Nothing else on the host is visible to the container.

### Adopting shared mode safely (no risk to existing instances)

Opt a sandbox into shared mode by adding `export CLAUDE_SANDBOX_USE_SHARED=1` to its `envs/env.<INSTANCE>.sh` (the bundled `envs/env.*.sh` files already do this). First launch on a fresh clone uses the tracked `claude-sandbox-shared/.claude/` (CLAUDE.md, settings.json, hooks, skills, **vendored caveman plugin source**, caveman defaults) directly; subsequent launches reuse it. Switch back to per-instance any time by removing that line — `run_claude_docker.sh` will seed a copy of the tracked settings + hooks into the per-instance dir on first launch (`seed_settings` / `seed_hooks`).

### Concurrency caveats (shared mode)

Hot dirs are per-instance — no race. Shared items are write-rare in practice, but two shared-mode instances writing the same file at the same time can interleave or last-write-wins:

- **Sessions**: each session is its own file (`sessions/<id>.json`). Two instances using the same session id concurrently would corrupt it. Sessions are uuid-named so practical overlap is near zero.
- **Plugin install/upgrade**: if you install a plugin in one instance while another reads `installed_plugins.json`, restart the second to pick it up cleanly.
- **Memory (`projects/`)**: per-file atomic writes; rare contention.

## Read-only reference mounts

Optional caller-supplied read-only bind mounts for reference datasets, shared corpora, system config — anything the agent should be able to read but never mutate. Set `CLAUDE_SANDBOX_RO_MOUNTS` in your `envs/env.<INSTANCE>.sh` to a **space-separated list of host directories** (no container path — the launcher picks one):

```bash
export CLAUDE_SANDBOX_RO_MOUNTS="/data/reference /srv/corpus /etc/shared-config"
```

Each entry shows up at `/read-only-reference/<name>` inside the container, where `<name>` is the host basename by default. On basename collision, the launcher prepends parent-dir segments joined by underscores until every name is unique:

| Host paths | Container paths |
|---|---|
| `/data/reference` `/srv/corpus` | `/read-only-reference/reference` `/read-only-reference/corpus` |
| `/a/b/data` `/x/y/data` | `/read-only-reference/b_data` `/read-only-reference/y_data` |
| `/a/x/foo` `/b/x/foo` `/c/x/foo` | `/read-only-reference/a_x_foo` `/read-only-reference/b_x_foo` `/read-only-reference/c_x_foo` |

Each accepted mount prints `ro-mount: <host> -> /read-only-reference/<name>` at launch.

**Validation** (CRITICAL ERROR on failure):
- Absolute paths only.
- Host path must already exist on disk — refuses to launch otherwise so Docker doesn't auto-create the source as a directory (same trap the `check_not_directory` guard protects against on the credentials side).

**Enforcement**: the `:ro` flag sets `MS_RDONLY` on the mount in the container's mount namespace. Every write attempt (`open(O_WRONLY)`, `unlink`, `rename` into the tree) returns `EROFS` at the syscall layer — file permissions and `sudo` don't help because the restriction is at the mount, not the inode. The sandbox does not run `--privileged` and does not grant `CAP_SYS_ADMIN`, so a `mount -o remount,rw` from inside also fails with `EPERM`. Host-side edits to the directory are visible to the container immediately (bind mount shares inodes); that's the operator's intentional channel for updating reference material.

The interactive launcher (`start_sandbox.sh`) shows a one-line `RO mounts` summary in each area's preview pane — count + first three basenames.

## Shared memory (`--shm-size`)

Docker's default `/dev/shm` is 64 MB, which is too small for Chromium/Playwright, PyTorch DataLoader workers, and other multi-process shared-memory consumers — they fail with `No space left on device` on `/dev/shm`. Set `CLAUDE_SANDBOX_SHM_SIZE` in your `envs/env.<INSTANCE>.sh` to raise it:

```bash
export CLAUDE_SANDBOX_SHM_SIZE=2g   # Docker size syntax: 512m, 2g, 4g, …
```

The launcher passes it through as `docker run --shm-size`. Unset → Docker's 64 MB default (the flag is omitted entirely).

## Email notifications

A hook (`notify-if-long.sh`) emails you when a prompt takes longer than a threshold (default 120 s) and when a session ends. Configure in your `envs/env.<INSTANCE>.sh`:

```bash
export CLAUDE_NOTIFY_EMAIL=you@example.com          # recipient; unset/empty disables
export CLAUDE_NOTIFY_FROM=claude-sandbox            # From header (optional)
export CLAUDE_NOTIFY_HOSTNAME=$(hostname -f)        # Message-ID host (optional)
```

Leave `CLAUDE_NOTIFY_EMAIL` unset to disable entirely. Requires a working outbound mail path on the host — automatic on Linux via `setup_host.sh` (postfix + mynetworks), manual on macOS (see the macOS prerequisites). Email delivery is best-effort and, per the prerequisites note, may not work even after configuration.

## Persistence

- **Per-instance mode** — everything in `$SANDBOX_HOME` (settings + state + sessions + caches), preserved across runs of that instance only.
- **Shared mode** — settings, skills, plugins, hooks, memory, sessions, plans, tasks, onboarding live in `$SHARED_HOME` (visible to all shared-mode instances). Cache, file-history, backups, shell-snapshots, session-env, history.jsonl stay per-instance.
- **Shared with the host**: OAuth credentials (single token refreshed by whichever process needs it first).
- **Ephemeral** (gone on `--rm` container exit): anything written outside the mounts — `pip install`, `cargo install`, `sudo apt install`, files in `/tmp`, etc. If you want these to persist, either rebuild the image with them baked in, or add the relevant directories (e.g. `/opt/claude-venv`, `/usr/local/cargo`) as additional mounts.

## Research journal reminder

`CLAUDE.md` asks the agent to keep an append-only research journal at `/workspace/JOURNAL.md`. That's passive prose, so it drifts. A hook (`journal-nudge.sh`, wired on `SessionStart`, `UserPromptSubmit`, and `Stop`) re-injects a terse reminder into context each turn — the same mechanism that keeps the caveman/ponytail modes active. It does **not** write journal entries itself: a shell hook only knows the timestamp and raw text, not the reasoning the journal wants, and per-prompt auto-append would violate the journal's own "meaningful steps only" rule. The agent still writes; the hook only raises salience.

**Optional raw audit log** (off by default): set `CLAUDE_JOURNAL_AUDIT=1` in your `envs/env.<INSTANCE>.sh` to also append a guaranteed `timestamp⇥ROLE⇥text` line per turn — a `USER` line (full, untruncated prompt) on submit and a `CLAUDE` line (full response, read from the transcript on `Stop`) — a mechanical capture of the whole conversation, distinct from the curated `JOURNAL.md`. Newlines are flattened so each turn is one grep-able line. Path defaults to `/workspace/.journal-audit.log` (a container path = the project dir); override with `CLAUDE_JOURNAL_AUDIT_FILE`. Both are bind-mounted/host-side — no rebuild to change.

## Session & env management scripts

Helpers under `scripts/` for finding, resuming, and reorganizing sessions and env files. Sessions are host-local files under `persistent-states/<INSTANCE>/.claude/projects/` (or `claude-sandbox-shared/…` in shared mode); these tools search every layout, including the pre-refactor `claude-sandbox-persistent-state-*` dirs.

- **`scripts/list_sessions.sh [instance]`** — list every session across all state-dir layouts, most-recent-first; optional instance filter.
- **`scripts/find_session.sh <name>`** — locate a session by name/content across all layouts and print its instance, uuid, and how to resume it. (`--resume` takes a uuid, not the display name — this maps name → uuid.)
- **`scripts/resume_session.sh <name> [--latest]`** — resume a session by **name**: resolves name → instance + uuid, sources that instance's env, and launches `run_claude_docker.sh --resume`. Ambiguous names list matches and bail unless `--latest`.
- **`scripts/migrate_env_layout.sh [--go]`** — one-shot migration of the old root-level layout (`env.<NAME>.sh`, `claude-sandbox-persistent-state-<INSTANCE>/`) to the current `envs/` + `persistent-states/` layout. Dry-run by default; merges on collision rather than stranding sessions.
- **`scripts/split_env.sh <pool> [--only NAME]... [--go]`** — break a "pool" env that stacks many workspaces (multiple `CLAUDE_SANDBOX_PROJECTS_DIR` lines) into one `envs/env.<workspace>.sh` per workspace. Each child is generated from the current `envs/env.example.sh` (today's layout) with the pool's active settings carried over, `CLAUDE_NOTIFY_FROM` retargeted, and the workspace path in template form when it is `workspace/<name>`. Skips workspaces another env already owns and paths whose basename is a variable. `--only` limits to named workspaces. Dry-run by default; never touches sessions.
- **`scripts/sync_env_template.py [--go]`** — back-fill fields (and their comments) from `envs/env.example.sh` into every other `envs/env.*.sh` that's missing them, at the matching position. Existing values are never modified; writes `.bak` backups. Run it after adding a new field to the template.
- **`scripts/sessions_db.py ingest|stats|snapshot|merge`** — SQLite store of every session on this host, mergeable across hosts. `ingest` builds/refreshes `SESSION_DB/sessions.db` (incremental; ~15 s cold, ~2 s warm). Tables: `hosts`, `accounts` (claude.ai email / org / plan tier, or Vertex project — stored once, never tokens), `instances`, `instance_logins`, `sessions`, `turns` (one row per human prompt or assistant text reply, with tool names, backend, token usage once per API message), `login_events`, `turns_fts` (FTS5), `summaries`, `ingest_state`. All keys are natural and include `host`, so `merge --into all.db hostA.db hostB.db` is a plain insert, idempotent. `snapshot --out` makes a consistent copy of a live db for transport. A db is pinned to one host id on first ingest and refuses a later ingest under a different one, since that would silently duplicate every session — which is easy to trigger by running inside a container, where `hostname` is the container's.

  **Per-turn account attribution.** The signed-in account can change at any prompt, so each turn is resolved against a per-instance timeline of `login_events` and tagged with the evidence used in `account_source`: `message_id` (Vertex/Bedrock, exact), `session_start` (a `session_context` email at or before the turn, exact), `instance_timeline`, `login_switch`, `instance_backfill` (inferred), `unknown_before_switch` (a `/login` sits between the turn and any known email, so `account_key` is deliberately NULL). Nothing is propagated across a `/login`, because the CLI records that the account changed but never to what. Filter on `account_source IN ('message_id','session_start')` for exact-only reporting.

  **Robust to splitting the shared state.** `ingest_state` is keyed by session id with a head fingerprint, so a transcript that moves between state dirs (a pool split, or shared → per-instance) is re-pointed rather than re-parsed or duplicated, its login evidence re-tags to the new instance, and attribution is recomputed. A stale leftover copy in `claude-sandbox-shared/` loses to the per-instance copy and cannot steal the session back.

  ```bash
  scripts/sessions_db.py ingest && scripts/sessions_db.py stats
  sqlite3 SESSION_DB/sessions.db "SELECT s.instance, substr(t.ts,1,10), substr(t.text,1,80)
     FROM turns_fts f JOIN turns t ON t.rowid=f.rowid JOIN sessions s USING(host,session_id)
     WHERE turns_fts MATCH 'chr9 gdv1' AND t.role='user' ORDER BY t.ts"
  sqlite3 SESSION_DB/sessions.db "SELECT account_key, account_source, COUNT(*) FROM turns
     WHERE account_source IN ('message_id','session_start') GROUP BY 1,2"
  ```

- **`scripts/install_session_cron.sh [--dry-run|--status|--run-now|--uninstall]`** — install or refresh this host's session-tracking cron: hourly `sessions_db.py ingest`, daily `snapshot`. Idempotent — the jobs live in a marked block that is rewritten in place, so re-running never duplicates them and other crontab entries are untouched. Called automatically by `setup_host.sh`; re-run by hand after pulling a newer checkout — the block is regenerated, so new jobs replace the old ones in place. `--run-now` executes every scheduled job once, in dependency order, to seed a fresh install without waiting for the schedule. Hourly cadence is what keeps account attribution tight: a `/login` is only resolvable from state written after it.

- **`scripts/summarize_sessions.py hourly|daily|weekly [--window 6h] [--stdout]`** — mechanical reports of what the sandboxes have been doing, read from the session database. `hourly` is a standing "what is active right now" table (last activity, instance, session, prompts, tool calls, latest prompt); `daily` and `weekly` group sessions by instance and list the prompts themselves, with per-window counts and token totals, the accounts used, and which instances were idle. Written to `SESSION_SUMMARIES/YYYYMMDD_HHMMSS_<kind>.md` — generation time in UTC, so a plain `ls` sorts oldest to newest — and also stored in the db's `summaries` table.

  No model is called: the "summary of the work" is your own prompts listed back with counts, which costs nothing and is the most faithful description of what was asked for. The `summaries.model` column records `mechanical`, so an LLM pass added later is distinguishable and can take these rows as its input (summarise the dailies rather than the raw transcripts). Only window-scoped figures are reported; `sessions.cost_usd` and the line counts are whole-session lifetime totals and would misattribute a month of work to one day, so they are deliberately left out. On a machine that has pulled other hosts (`SESSION_DB/all.db` present) the reports cover every host automatically.

- **`scripts/pull_sessions.sh [--only NAME] [--dry-run] [--no-merge|--merge-only]`** — aggregator side. For each host in `SESSION_DB/hosts.conf` (a commented template is written on first run): take a snapshot **on that host** (`sqlite3` backup, safe against the live WAL db), stream it back over `ssh -C cat`, verify it (`integrity_check` + schema version), then merge everything into `SESSION_DB/all.db`. Manual — run it when you want fresh data.

  Config is `<name> <ssh-target> [remote-root]`, one per line; `local` as the target skips ssh. **Checkout paths differ per host**, so `remote-root` is optional: when omitted the host is asked where it lives, by reading `~/.config/claude-sandbox/host.json`, which `install_session_cron.sh` writes on every host it sets up. Give an explicit third column for hosts that never ran the installer or hold several checkouts.

  Failure is per host, never fatal: an unreachable host, a missing pointer, a bad root, a corrupt transfer are each reported in the closing summary while every other host still pulls and merges. A failed pull keeps that host's previous copy rather than destroying it, and the merge still includes it. Exit status is non-zero if any host failed. A host removed from the config stops contributing to the merge.

  ```bash
  scripts/pull_sessions.sh --dry-run      # resolve roots, transfer nothing
  scripts/pull_sessions.sh                # pull all, merge into SESSION_DB/all.db
  ```

- **`scripts/activity_digest.py [--since 1d|7d|30d] [--mail TO] [--backup DIR]`** — one report over every instance's sessions for a time window: per session, the prompts asked (truncated), prompt/reply/tool-call counts, last reply; idle instances listed. Mechanical, no LLM. `--mail` sends through host postfix (`127.0.0.1:25`, from `setup_host.sh`); `--dry-run` prints the message instead. `--backup DIR` also writes `DIR/<instance>/<session>.md` with every prompt and text reply of each session touched in the window (tool calls as one-line markers); `--since 3650d --backup DIR --no-digest` backfills everything. Cron example (host, repo at `/path/to/checkout`):

  ```cron
  MAILTO=you@example.com
  0  7 * * *  cd /path/to/checkout && /usr/bin/python3 scripts/activity_digest.py --since 1d  --mail "$MAILTO" --backup SESSION_BACKUPS
  10 7 * * 1  cd /path/to/checkout && /usr/bin/python3 scripts/activity_digest.py --since 7d  --mail "$MAILTO"
  20 7 1 * *  cd /path/to/checkout && /usr/bin/python3 scripts/activity_digest.py --since 30d --mail "$MAILTO"
  ```

All are dry-run/read-only by default where they mutate anything (`--go` to apply); none push to any remote.

## Customization

- **Add Python packages**: extend the `pip install` line in the `Dockerfile` and rebuild. Pin versions there if you want reproducibility (`numpy==1.26.4`, etc.).
- **Add system packages**: extend the `apt-get install` line.
- **Switch Java versions**: change the `FROM eclipse-temurin:17-jdk AS temurin` line to e.g. `21-jdk`.
- **Rust channels**: change `--default-toolchain stable` to `nightly` or a specific version.

## GPU access (CUDA, and WebGPU/Vulkan)

On a Linux host with an NVIDIA GPU, the launcher auto-detects it (`nvidia-smi`), switches the container runtime from `sysbox-runc` to plain `runc`, and forwards the GPU with `--gpus all`. This trades away sysbox isolation (no user-namespace remap) for GPU passthrough — see the `GPU DETECTED` banner at launch and [nestybox/sysbox#50](https://github.com/nestybox/sysbox/issues/50). CPU-only hosts and macOS are unaffected (no GPU passthrough).

By default the container gets only the **`compute,utility`** driver capabilities — CUDA works, but the GL/Vulkan userspace is **not** mounted, so **WebGPU (Dawn), Vulkan, and OpenGL will not initialize** (no NVIDIA Vulkan ICD). That userspace (`libGLX_nvidia`, the Vulkan ICD JSON, `libnvidia-glvkspirv`) is supplied by the host driver mount, matched to the host driver version — `apt install libvulkan1` gives you the loader but not a working NVIDIA ICD.

To enable WebGPU/Vulkan/GL, request the **`graphics`** capability:

```bash
CLAUDE_SANDBOX_GPU_GRAPHICS=1 ./run_claude_docker.sh          # per launch
# or set it in envs/env.<INSTANCE>.sh for a WebGPU workspace
```

The launcher then passes `NVIDIA_DRIVER_CAPABILITIES=compute,utility,graphics` and the NVIDIA Vulkan ICD appears inside the container. Power users can set `NVIDIA_DRIVER_CAPABILITIES` directly (e.g. `=all`) to override.

It also grants `--device /dev/nvidia-modeset` (and `/dev/dri/renderD128` when present). The `graphics` cap only mounts the Vulkan/GL *libraries*; `--gpus all`'s device cgroup still allows only the compute device set (`nvidia0`, `nvidiactl`, `uvm`), so the NVIDIA Vulkan driver's required `/dev/nvidia-modeset` node stays blocked — Vulkan init then fails with `EPERM` on that node even as root, because the eBPF device cgroup can't be loosened from inside the container. Adding the device at launch grants both the node and the cgroup rule. Existence-guarded, so it's a no-op on hosts without those nodes.

**Security note:** `graphics` mounts more of the host driver and exposes the GPU driver's graphics/Vulkan code paths to the container — a wider (historically escape-prone) attack surface than compute-only. It's opt-in for that reason. It adds **no** new filesystem, network, or host-privilege access (still only `/workspace` + state mounts), and is scoped to `compute,utility,graphics` — not `display`/`video`. Reasonable for a single-user dev sandbox; leave it off on shared/multi-tenant GPU hosts or when running untrusted code. Note GPU mode already runs under `runc` rather than sysbox, so it's the less-isolated path regardless.

**GPU-loss watchdog.** The NVIDIA container stack has a long-standing bug where a running container silently loses GPU access — the device is dropped from the container's cgroup (classic trigger: a host `systemctl daemon-reload`), after which `nvidia-smi` inside the container fails with `Failed to initialize NVML: Unknown Error` and all CUDA work breaks until relaunch ([nvidia-container-toolkit#48](https://github.com/NVIDIA/nvidia-container-toolkit/issues/48)). When the launcher forwards a GPU it exports `CLAUDE_SANDBOX_GPU=1` and `CLAUDE_SANDBOX_GPU_COUNT=<n>` into the container; the `gpu-watch.sh` hook checks `nvidia-smi` and flags a vanished GPU (or a count that dropped below launch). It fires on **both** `UserPromptSubmit` and `Stop`, so a loss is caught either at the start of your next turn or the moment Claude finishes a long turn — whichever is first. On `UserPromptSubmit` the warning is injected as prompt context (the agent relays it); on `Stop` it also sends an **email** via the same path as `notify-if-long.sh` when `CLAUDE_NOTIFY_EMAIL` is set, deduped so it emails once on the healthy→lost transition rather than every turn. Strict no-op on CPU/macOS sandboxes (`CLAUDE_SANDBOX_GPU!=1`). Recovery is to exit and re-run `run_claude_docker.sh`.

## Isolation scope

This sandbox restricts **filesystem access only**. Network access from inside the container is unrestricted — the agent can reach the Claude API, npm, PyPI, crates.io, and the open internet. This is intentional: the goal is to keep the agent out of the host's home directory and system files, not to firewall its tool use. If you need network restrictions too, combine this with `--network none`, a custom Docker network, or the official Claude Code devcontainer's firewall (which is a separate, more restrictive setup).

## Adapting paths for your machine

Paths are driven by environment variables — nothing is hardcoded in `run_claude_docker.sh`. Set these in your `envs/env.<INSTANCE>.sh` (start from `envs/env.example.sh`):

- `CLAUDE_SANDBOX_PROJECTS_DIR` — host dir mounted at `/workspace` (required).
- `CLAUDE_SANDBOX_CONTEXT_DIR` — host dir mounted at `/context` (required).
- `CLAUDE_SANDBOX_INSTANCE` — unique instance name (required; suffixes container, DinD volume, state dir).
- `CLAUDE_SANDBOX_HOME` — override the per-instance state dir (default: `persistent-states/<INSTANCE>/` alongside the launcher).
- `CLAUDE_SANDBOX_SHARED` — override the shared dir in shared mode (default: `claude-sandbox-shared/`).

Per-instance overrides also cover `HEADROOM`, `HEADROOM_PORT`, `FISS_MCP`, `FISS_MCP_ALLOW_WRITES`, `FISS_MCP_PORT`, `CODEGRAPH` (set `=0` to skip CodeGraph MCP registration in that sandbox), `CLAUDE_SANDBOX_USE_SHARED`, `CLAUDE_SANDBOX_RO_MOUNTS` (space-separated host directories — no container path; each shows up at `/read-only-reference/<basename>` inside the container, with parent-dir prefixes underscored on collision; host paths must exist or the launcher refuses), and the Vertex-mode launcher signals (`CLAUDE_CODE_USE_VERTEX`, `ANTHROPIC_VERTEX_PROJECT_ID`, `CLOUD_ML_REGION`, `ANTHROPIC_MODEL`, `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS`, `VERTEX_PROXY_PORT`) — set whichever you want sticky for that sandbox.

## License

[PolyForm Shield License 1.0.0](https://polyformproject.org/licenses/shield/1.0.0) — see [LICENSE.md](LICENSE.md). Use, modify, and redistribute freely for any purpose **except** providing a product that competes with this software. Standard fair-use rights are preserved.
