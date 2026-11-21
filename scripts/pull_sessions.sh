#!/usr/bin/env bash
# pull_sessions.sh — AGGREGATOR side. Pull each host's session database over
# ssh and merge them into one. Manual: run it when you want fresh data.
#
#   scripts/pull_sessions.sh                 # pull every host in the config, then merge
#   scripts/pull_sessions.sh --only laptop   # one host (repeatable)
#   scripts/pull_sessions.sh --dry-run       # resolve + report, transfer nothing
#   scripts/pull_sessions.sh --no-merge      # pull only, leave all.db alone
#   scripts/pull_sessions.sh --merge-only    # re-merge what is already pulled
#
# Config: SESSION_DB/hosts.conf, created as a commented template on first run.
#   <name>  <ssh-target>  [remote-root]
# `remote-root` is optional. When it is absent the script asks the host where
# its checkout is by reading ~/.config/claude-sandbox/host.json, which
# install_session_cron.sh writes. Give an explicit root for hosts that never
# ran the installer, or that keep several checkouts.
#
# Per host: snapshot remotely (sqlite backup, safe on a live WAL db), stream it
# back over `ssh -C cat`, verify it, then merge. One host failing never stops
# the others — every failure is collected and printed in the summary, and the
# exit status is non-zero if any host failed.
#
# Needs only ssh on this side and python3 + the checkout on the far side. No
# rsync (not installed everywhere), no agent, no daemon.
#
# ponytail: one transfer mechanism (`ssh cat`) rather than an rsync/scp
# fallback ladder — a sqlite snapshot is a fresh file each time, so a delta
# transfer would save nothing on a 40 MB file.
set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
DB_DIR="$ROOT/SESSION_DB"
CONF="$DB_DIR/hosts.conf"
PULL_DIR="$DB_DIR/pulled"
ALL="$DB_DIR/all.db"
SSH_OPTS=(-o BatchMode=yes -o ConnectTimeout=10 -o StrictHostKeyChecking=accept-new)

DRY=0 MERGE=1 PULL=1
ONLY=()
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run)   DRY=1 ;;
    --no-merge)  MERGE=0 ;;
    --merge-only) PULL=0 ;;
    --only)      shift; [ $# -gt 0 ] || { echo "--only needs a name" >&2; exit 2; }; ONLY+=("$1") ;;
    -h|--help)   sed -n '2,30p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *)           echo "unknown flag: $1" >&2; exit 2 ;;
  esac
  shift
done

mkdir -p "$PULL_DIR"
if [ ! -f "$CONF" ]; then
  cat > "$CONF" <<'TEMPLATE'
# One line per host:  <name>  <ssh-target>  [remote-root]
#
#   name         label for output and the pulled file (SESSION_DB/pulled/<name>.db).
#                The authoritative host id lives inside the db itself.
#   ssh-target   anything ssh accepts (user@host, or an ssh_config alias).
#                Use `local` for this machine — no ssh is used.
#   remote-root  optional absolute path to the checkout on that host. Omit it to
#                ask the host, via ~/.config/claude-sandbox/host.json (written by
#                scripts/install_session_cron.sh).
#
# Examples:
# bigbox     user@bigbox.example.org
# gpubox     gpubox-alias                 /opt/claude-sandbox
# laptop     local                        /Users/jonn/src/claude-sandbox
TEMPLATE
  echo "created $CONF — add your hosts, then re-run." >&2
  exit 1
fi

# name|target|root, comments and blanks dropped
mapfile -t HOSTS < <(sed -e 's/#.*//' -e 's/[[:space:]]\+$//' "$CONF" | awk 'NF {print $1 "|" $2 "|" ($3 == "" ? "" : $3)}')
[ "${#HOSTS[@]}" -gt 0 ] || { echo "no hosts configured in $CONF" >&2; exit 1; }

# Run a command on a host. `local` targets skip ssh entirely.
run_on() {
  local target="$1"; shift
  if [ "$target" = local ]; then bash -c "$*"; else ssh "${SSH_OPTS[@]}" "$target" "$*"; fi
}

declare -a OK_NAMES=() REPORT=()
declare -A SEEN_IDS=()
fail() { REPORT+=("FAIL  $1  $2"); echo "  !! $2" >&2; }

for entry in "${HOSTS[@]}"; do
  IFS='|' read -r name target root <<< "$entry"
  if [ "${#ONLY[@]}" -gt 0 ]; then
    hit=0; for o in "${ONLY[@]}"; do [ "$o" = "$name" ] && hit=1; done
    [ "$hit" = 1 ] || continue
  fi
  [ "$PULL" = 1 ] || continue
  echo "== $name ($target)"

  # 0. Reachability first, so a dead host never masquerades as a misconfigured one.
  if ! run_on "$target" true >/dev/null 2>"$PULL_DIR/.probe.err"; then
    fail "$name" "unreachable: $(tr '\n' ' ' < "$PULL_DIR/.probe.err" | cut -c1-160)"
    rm -f "$PULL_DIR/.probe.err"; continue
  fi
  rm -f "$PULL_DIR/.probe.err"

  # 1. Where does the checkout live? Config wins; otherwise ask the host.
  if [ -z "$root" ]; then
    pointer="$(run_on "$target" 'cat "${XDG_CONFIG_HOME:-$HOME/.config}/claude-sandbox/host.json" 2>/dev/null' || true)"
    if [ -z "$pointer" ]; then
      fail "$name" "no remote root: not in $CONF and no pointer file on the host. Run scripts/install_session_cron.sh there, or add the path as a third column."
      continue
    fi
    root="$(printf '%s' "$pointer" | sed -n 's/.*"root"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
    [ -n "$root" ] || { fail "$name" "pointer file on the host is unreadable or has no \"root\""; continue; }
    echo "   root (from host pointer): $root"
  else
    echo "   root (from config): $root"
    pointer="$(run_on "$target" 'cat "${XDG_CONFIG_HOME:-$HOME/.config}/claude-sandbox/host.json" 2>/dev/null' || true)"
  fi

  # The interpreter: prefer the absolute path the installer recorded. `ssh host cmd`
  # runs a non-login shell whose PATH often lacks a homebrew/pyenv python3 that the
  # host itself uses, so bare `python3` is not portable across machines.
  snap_cmd="$(printf '%s' "$pointer" | sed -n 's/.*"snapshot_cmd"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')"
  if [ -z "$snap_cmd" ]; then
    snap_cmd="cd '$root' && python3 scripts/sessions_db.py snapshot --out"
    echo "   python: bare 'python3' (no pointer; run install_session_cron.sh there for an absolute path)"
  fi

  # 2. Snapshot remotely, stream it back, clean up. Keep the previous pull until
  #    the new one has been verified, so a failed transfer cannot destroy data.
  out="$PULL_DIR/$name.db"; tmp="$out.incoming"
  if [ "$DRY" = 1 ]; then REPORT+=("DRY   $name  would snapshot $root and fetch to $out"); continue; fi

  remote_tmp="$(run_on "$target" 'mktemp "${TMPDIR:-/tmp}/sessions.XXXXXX"' 2>/dev/null || true)"
  [ -n "$remote_tmp" ] || { fail "$name" "could not create a temp file on the host (ssh failed? check: ssh $target true)"; continue; }

  if ! run_on "$target" "$snap_cmd '$remote_tmp'" >/dev/null 2>"$tmp.err"; then
    fail "$name" "remote snapshot failed: $(tr '\n' ' ' < "$tmp.err" | cut -c1-200)"
    run_on "$target" "rm -f '$remote_tmp'" >/dev/null 2>&1 || true
    rm -f "$tmp.err"; continue
  fi
  rm -f "$tmp.err"

  if [ "$target" = local ]; then cp "$remote_tmp" "$tmp"; else ssh "${SSH_OPTS[@]}" -C "$target" "cat '$remote_tmp'" > "$tmp"; fi
  rc=$?
  run_on "$target" "rm -f '$remote_tmp'" >/dev/null 2>&1 || true
  if [ "$rc" -ne 0 ] || [ ! -s "$tmp" ]; then fail "$name" "transfer failed or produced an empty file"; rm -f "$tmp"; continue; fi

  # 3. Verify before it replaces the last good copy.
  if ! python3 - "$tmp" <<'PY'
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
    sys.exit("integrity_check failed")
v = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
if not v:
    sys.exit("not a sessions db (no schema_version)")
print(f"   schema v{v[0]}, "
      f"{db.execute('SELECT COUNT(*) FROM sessions').fetchone()[0]} sessions, "
      f"{db.execute('SELECT COUNT(*) FROM turns').fetchone()[0]} turns, "
      f"hosts={[r[0] for r in db.execute('SELECT host FROM hosts')]}")
PY
  then fail "$name" "pulled file failed verification, keeping the previous copy"; rm -f "$tmp"; continue; fi

  pulled_id="$(python3 -c "import sqlite3,sys; r=sqlite3.connect(sys.argv[1]).execute(\"select value from meta where key='host_id'\").fetchone(); print(r[0] if r else '')" "$tmp" 2>/dev/null)"
  if [ -n "$pulled_id" ] && [ -n "${SEEN_IDS[$pulled_id]:-}" ]; then
    fail "$name" "host id '$pulled_id' was already claimed by '${SEEN_IDS[$pulled_id]}' — two machines report the same hostname, so merging would fuse their sessions. Re-ingest one with --host <unique> --force-host."
    rm -f "$tmp"; continue
  fi
  [ -n "$pulled_id" ] && SEEN_IDS["$pulled_id"]="$name"

  mv -f "$tmp" "$out"
  OK_NAMES+=("$name")
  REPORT+=("OK    $name  $(du -h "$out" | cut -f1)  $out")
done

# 4. Merge every pulled db we have on disk, not just this run's — a host that
#    failed today still contributes the copy it delivered last time.
if [ "$MERGE" = 1 ] && [ "$DRY" = 0 ]; then
  # Only dbs for hosts still in the config: a name removed from hosts.conf should
  # stop contributing, while a host that merely failed today keeps its last copy.
  pulled=()
  for entry in "${HOSTS[@]}"; do
    IFS='|' read -r n _ _ <<< "$entry"
    [ -f "$PULL_DIR/$n.db" ] && pulled+=("$PULL_DIR/$n.db")
  done
  if [ "${#pulled[@]}" -gt 0 ]; then
    echo "== merge -> $ALL"
    if python3 "$SCRIPT_DIR/sessions_db.py" merge --into "$ALL" "${pulled[@]}"; then
      REPORT+=("OK    merge  $(du -h "$ALL" | cut -f1)  $ALL")
    else
      REPORT+=("FAIL  merge  see the error above (a host on an older schema? re-run its ingest)")
    fi
  fi
fi

echo
echo "== summary"
printf '  %s\n' "${REPORT[@]}"
printf '%s\n' "${REPORT[@]}" | grep -q '^FAIL' && exit 1
exit 0
