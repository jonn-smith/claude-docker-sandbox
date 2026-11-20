#!/usr/bin/env bash
# install_session_cron.sh — install (or refresh) this host's session-tracking
# cron jobs. Idempotent: the block is delimited by markers and rewritten in
# place, so running it twice leaves one copy, never two.
#
#   scripts/install_session_cron.sh            # install / refresh, then show the block
#   scripts/install_session_cron.sh --dry-run  # print the crontab that WOULD be installed
#   scripts/install_session_cron.sh --uninstall
#   scripts/install_session_cron.sh --status   # is it installed, and did the last run work
#   scripts/install_session_cron.sh --run-now  # run every scheduled job once, in order
#
# It also publishes a POINTER FILE at a fixed path:
#     ~/.config/claude-sandbox/host.json
# holding this checkout's absolute root, host id and db path. Every host keeps
# its checkout somewhere different, so the aggregator cannot hard-code paths and
# a hand-maintained path map on the aggregator would drift silently. Instead each
# host states where it lives, at one predictable location, and the puller reads
# that over ssh. Re-running after moving the checkout re-points it.
#
# Runs on the HOST (cron and the session state dirs live there), on Linux and
# macOS alike. Called by setup_host.sh on first setup; safe to re-run by hand
# after pulling a newer checkout.
#
# What it schedules (all times are the host's local timezone, which is what
# cron uses):
#   every hour at :07   sessions_db.py ingest        — refresh SESSION_DB/sessions.db
#   every hour at :12   summarize_sessions hourly    — what is active right now
#   daily at 06:05      summarize_sessions daily     — per-session work over 24h
#   Mondays at 06:20    summarize_sessions weekly    — per-instance roll-up over 7d
#   daily at 03:17      sessions_db.py snapshot      — consistent copy for transport
#
# Reports land in SESSION_SUMMARIES/YYYYMMDD_HHMMSS_<kind>.md (UTC, so they sort
# oldest to newest) and are also written into the db's `summaries` table. They
# are mechanical; no model is called. On a machine that has pulled other hosts
# (SESSION_DB/all.db present) the reports cover every host automatically.
#
# Hourly matters for account attribution, not just freshness: a `/login`
# records the time of a switch but never the new account, and the new identity
# is only readable from the instance's .claude.json afterwards. Ingesting every
# hour pins each switch to within the hour; a once-a-week run would leave every
# mid-week switch unattributable.
#
# ponytail: crontab(1), not systemd timers or launchd — one mechanism that
# works on both OSes, and the job is a 15-second script, not a service.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BEGIN="# >>> claude-sandbox session tracking (managed by scripts/install_session_cron.sh) >>>"
END="# <<< claude-sandbox session tracking <<<"
LOG_DIR="$ROOT/SESSION_DB"
LOG="$LOG_DIR/cron.log"

MODE=install
case "${1:-}" in
  --dry-run)   MODE=dry ;;
  --uninstall) MODE=uninstall ;;
  --status)    MODE=status ;;
  --run-now)   MODE=run-now ;;
  -h|--help)   sed -n '2,28p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  "")          ;;
  *)           echo "unknown flag: $1" >&2; exit 2 ;;
esac

PY="$(command -v python3 || true)"
[ -n "$PY" ] || { echo "install_session_cron.sh: python3 not found" >&2; exit 1; }

# --- pointer file -----------------------------------------------------------
# Written on install and uninstall-independent: the aggregator needs to find
# this checkout even if cron was never set up.
POINTER_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/claude-sandbox"
POINTER="$POINTER_DIR/host.json"
write_pointer() {
    local host_id; host_id="$(hostname -f 2>/dev/null || hostname)"
    mkdir -p "$POINTER_DIR"
    cat > "$POINTER" <<JSON
{
  "host": "${host_id%%.*}",
  "fqdn": "$host_id",
  "root": "$ROOT",
  "db": "$ROOT/SESSION_DB/sessions.db",
  "snapshot_cmd": "cd $ROOT && $PY scripts/sessions_db.py snapshot --out",
  "written_at": "$(date -u '+%Y-%m-%dT%H:%M:%SZ')"
}
JSON
    echo "pointer: $POINTER -> $ROOT"
}

# --run-now only executes the jobs, so it does not need cron at all.
if ! command -v crontab >/dev/null; then
    [ "$MODE" = run-now ] || {
        write_pointer
        echo "install_session_cron.sh: no crontab on this host — pointer written, jobs NOT scheduled" >&2
        exit 1
    }
fi

# The job list, in dependency order: the ingest must land before anything reads
# the db. One definition feeds both the crontab block and --run-now, so a manual
# seed can never drift from what cron actually does.
JOBS=(
  "7 * * * *|Hourly: refresh this host's session database (incremental, ~1s warm).|cd $ROOT && $PY scripts/sessions_db.py ingest"
  "12 * * * *|Hourly, just after the ingest: what is active right now.|cd $ROOT && $PY scripts/summarize_sessions.py hourly"
  "5 6 * * *|Daily report of the work done.|cd $ROOT && $PY scripts/summarize_sessions.py daily"
  "20 6 * * 1|Weekly report of the work done.|cd $ROOT && $PY scripts/summarize_sessions.py weekly"
  "17 3 * * *|Daily: consistent snapshot of the live db, for syncing to the aggregator.|cd $ROOT && $PY scripts/sessions_db.py snapshot --out $ROOT/SESSION_DB/sessions.snapshot.db"
)

build_block() {
  printf '%s\n' "$BEGIN"
  local j sched note cmd
  for j in "${JOBS[@]}"; do
    IFS='|' read -r sched note cmd <<< "$j"
    printf '# %s\n%s %s >> %s 2>&1\n' "$note" "$sched" "$cmd" "$LOG"
  done
  printf '%s\n' "$END"
}

if [ "$MODE" = run-now ]; then
  mkdir -p "$LOG_DIR"
  echo "running every scheduled job once, in order (output also appended to $LOG)"
  rc=0
  for j in "${JOBS[@]}"; do
    IFS='|' read -r _sched _note cmd <<< "$j"
    echo
    echo "--- ${cmd#cd $ROOT && }"
    if bash -c "$cmd" 2>&1 | tee -a "$LOG"; then :; else rc=1; echo "   (failed)"; fi
  done
  echo
  echo "done. reports in $ROOT/SESSION_SUMMARIES/, db at $ROOT/SESSION_DB/sessions.db"
  exit $rc
fi

# Current crontab minus any block we previously installed. `crontab -l` exits
# non-zero when the user has no crontab yet, which is not an error here.
current="$(crontab -l 2>/dev/null || true)"
stripped="$(printf '%s\n' "$current" | awk -v b="$BEGIN" -v e="$END" '
  $0 == b {skip = 1; next} $0 == e {skip = 0; next} !skip')"
# Drop leading/trailing blank lines left behind by the strip.
stripped="$(printf '%s\n' "$stripped" | sed -e '/./,$!d' | awk 'BEGIN{n=0} {l[n++]=$0} END{while (n>0 && l[n-1]=="") n--; for(i=0;i<n;i++) print l[i]}')"

if [ "$MODE" = status ]; then
  [ -f "$POINTER" ] && { echo "pointer: $POINTER"; sed 's/^/  /' "$POINTER"; } || echo "pointer: MISSING ($POINTER)"
  if printf '%s\n' "$current" | grep -qF "$BEGIN"; then
    echo "installed:"
    printf '%s\n' "$current" | awk -v b="$BEGIN" -v e="$END" '$0==b{p=1} p{print "  " $0} $0==e{p=0}'
  else
    echo "not installed"
  fi
  if [ -f "$LOG" ]; then
    echo "last log lines ($LOG):"
    tail -5 "$LOG" | sed 's/^/  /'
  else
    echo "no log yet at $LOG"
  fi
  if [ -f "$ROOT/SESSION_DB/sessions.db" ]; then
    echo "db: $(du -h "$ROOT/SESSION_DB/sessions.db" | cut -f1), modified $(date -r "$ROOT/SESSION_DB/sessions.db" '+%Y-%m-%d %H:%M')"
  fi
  exit 0
fi

if [ "$MODE" = uninstall ]; then
  printf '%s\n' "$stripped" | crontab -
  echo "removed the session-tracking block from crontab"
  exit 0
fi

block="$(build_block)"
new="$(printf '%s\n%s\n' "$stripped" "$block" | sed -e '/./,$!d')"

if [ "$MODE" = dry ]; then
  echo "--- crontab that would be installed ---"
  printf '%s\n' "$new"
  exit 0
fi

mkdir -p "$LOG_DIR"
write_pointer
printf '%s\n' "$new" | crontab -
echo "installed session-tracking cron for $ROOT:"
printf '%s\n' "$block" | sed 's/^/  /'
echo
echo "log: $LOG   db: $ROOT/SESSION_DB/sessions.db"
echo "check later with: scripts/install_session_cron.sh --status"
