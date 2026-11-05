#!/usr/bin/env bash
# split_env.sh — break a "pool" env (one env script listing many workspaces
# via stacked CLAUDE_SANDBOX_PROJECTS_DIR lines) into one env per workspace,
# each with its own instance name = the workspace basename.
#
#   scripts/split_env.sh <pool>                    # dry-run: show the envs it would create
#   scripts/split_env.sh <pool> --go               # write them
#   scripts/split_env.sh <pool> --only chr9_deletions [--only ...] [--go]
#
# For every CLAUDE_SANDBOX_PROJECTS_DIR value in envs/env.<pool>.sh (active
# OR commented — every workspace the pool ever pointed at), it generates
# envs/env.<basename>.sh FROM THE CURRENT TEMPLATE (envs/env.example.sh):
#   CLAUDE_SANDBOX_INSTANCE = <basename>
#   exactly one active CLAUDE_SANDBOX_PROJECTS_DIR = that path — written in
#     the template form "${__ENV_SCRIPT_DIR}/workspace/${CLAUDE_SANDBOX_INSTANCE}"
#     when the path IS <repo>/workspace/<basename>, else the literal path
#   CLAUDE_NOTIFY_FROM = the template form (CSB_${HOSTNAME}_${CLAUDE_SANDBOX_INSTANCE})
#     when the pool has notifications on
#   every other ACTIVE export in the pool (USE_SHARED, HEADROOM, FISS_*,
#     NOTIFY_EMAIL, RO_MOUNTS, JOURNAL_AUDIT, HF_TOKEN, …) carried over by
#     replacing the template's line for that var, or appended if the
#     template has no such var
# so a child comes out in today's layout, not the pool's.
#
# Skipped, with a reason: a basename equal to the pool name; an env file that
# already exists; a workspace some OTHER env already points at (e.g. HVP owns
# human_virome_project); a path whose basename is a shell variable
# (`${__ENV_SCRIPT_DIR}` = the repo root itself — make that one by hand).
#
# Does NOT touch sessions or the pool env itself. Moving a workspace's
# existing sessions from persistent-states/<pool>/ into
# persistent-states/<basename>/ is separate (titles are task names, not
# workspace names, so that can't be auto-attributed) — use find_session.sh
# + a manual mv for the ones you care about.
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
TEMPLATE="$ROOT/envs/env.example.sh"

POOL=""; GO=0; ONLY=()
while [ $# -gt 0 ]; do
  case "$1" in
    --go) GO=1 ;;
    --only) shift; [ $# -gt 0 ] || { echo "--only needs a name" >&2; exit 2; }; ONLY+=("$1") ;;
    -h|--help) sed -n '2,36p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    -*) echo "unknown flag: $1" >&2; exit 2 ;;
    *) [ -z "$POOL" ] && POOL="$1" || { echo "unexpected arg: $1" >&2; exit 2; } ;;
  esac
  shift
done
[ -n "$POOL" ] || { echo "usage: $(basename "$0") <pool-instance> [--only NAME]... [--go]" >&2; exit 2; }
POOL_ENV="$ROOT/envs/env.${POOL}.sh"
[ -f "$POOL_ENV" ] || { echo "no such env: envs/env.${POOL}.sh" >&2; exit 1; }
[ -f "$TEMPLATE" ] || { echo "template missing: envs/env.example.sh" >&2; exit 1; }

# Strip quotes; expand ${__ENV_SCRIPT_DIR} to the repo root; normalize.
norm_path() {
  local v="$1"
  v="${v#\"}"; v="${v%\"}"; v="${v#\'}"; v="${v%\'}"
  v="${v//\$\{__ENV_SCRIPT_DIR\}/$ROOT}"; v="${v//\$__ENV_SCRIPT_DIR/$ROOT}"
  realpath -m "$v" 2>/dev/null || printf '%s' "$v"
}

# Every PROJECTS_DIR value in the pool (active or commented), deduped, raw.
mapfile -t paths < <(
  sed -nE 's/^[[:space:]]*#?[[:space:]]*export[[:space:]]+CLAUDE_SANDBOX_PROJECTS_DIR=(.*)$/\1/p' "$POOL_ENV" \
  | sed -E 's/^"(.*)"$/\1/; s/^'\''(.*)'\''$/\1/' \
  | awk 'NF' | awk '!seen[$0]++'
)
[ "${#paths[@]}" -gt 0 ] || { echo "no CLAUDE_SANDBOX_PROJECTS_DIR entries in $POOL_ENV" >&2; exit 1; }

# Workspaces other envs already own: normalized path -> env filename.
declare -A owner=()
for e in "$ROOT"/envs/env.*.sh; do
  [ "$e" = "$POOL_ENV" ] || [ "$e" = "$TEMPLATE" ] && continue
  inst_e=$(sed -nE 's/^[[:space:]]*export[[:space:]]+CLAUDE_SANDBOX_INSTANCE=(.*)$/\1/p' "$e" | tail -1 | tr -d '"'"'")
  pd_e=$(sed -nE 's/^[[:space:]]*export[[:space:]]+CLAUDE_SANDBOX_PROJECTS_DIR=(.*)$/\1/p' "$e" | tail -1)
  [ -n "$pd_e" ] || continue
  pd_e="${pd_e//\$\{CLAUDE_SANDBOX_INSTANCE\}/$inst_e}"
  owner["$(norm_path "$pd_e")"]="$(basename "$e")"
done

# The pool's active exports, in file order, minus the ones the child defines
# itself. These get carried into every child.
mapfile -t carry < <(
  grep -E '^[[:space:]]*export[[:space:]]+[A-Za-z_][A-Za-z0-9_]*=' "$POOL_ENV" \
  | grep -vE '^[[:space:]]*export[[:space:]]+(CLAUDE_SANDBOX_INSTANCE|CLAUDE_SANDBOX_PROJECTS_DIR|CLAUDE_NOTIFY_FROM)='
)
notify_on=0
grep -qE '^[[:space:]]*export[[:space:]]+CLAUDE_NOTIFY_EMAIL=.+' "$POOL_ENV" && notify_on=1

# Build one child from the template. $1=instance $2=raw path $3=out file
render_child() {
  local inst="$1" raw="$2" out="$3" pd_line nfrom
  if [ "$(norm_path "$raw")" = "$(norm_path "$ROOT/workspace/$inst")" ]; then
    pd_line='export CLAUDE_SANDBOX_PROJECTS_DIR="${__ENV_SCRIPT_DIR}/workspace/${CLAUDE_SANDBOX_INSTANCE}"'
  else
    pd_line="export CLAUDE_SANDBOX_PROJECTS_DIR=\"$raw\""
  fi
  nfrom='#export CLAUDE_NOTIFY_FROM=CSB_${HOSTNAME}_${CLAUDE_SANDBOX_INSTANCE}'
  [ "$notify_on" = 1 ] && nfrom="${nfrom#\#}"
  # awk: rewrite INSTANCE / PROJECTS_DIR / NOTIFY_FROM; for each carried var
  # replace the template's (possibly commented) line, else append before unset.
  awk -v inst="$inst" -v pd="$pd_line" -v nfrom="$nfrom" -v carry_n="${#carry[@]}" '
    function varname(line,   m) { if (match(line, /^[ \t]*#?[ \t]*export[ \t]+[A-Za-z_][A-Za-z0-9_]*=/)) { m=substr(line, RSTART, RLENGTH); sub(/^[ \t]*#?[ \t]*export[ \t]+/, "", m); sub(/=$/, "", m); return m } return "" }
    BEGIN { for (i = 0; i < carry_n; i++) { l = ENVIRON["CARRY_" i]; v = varname(l); if (v != "") { want[v] = l; order[i] = v } } }
    {
      v = varname($0)
      if (v == "CLAUDE_SANDBOX_INSTANCE")     { print "export CLAUDE_SANDBOX_INSTANCE=" inst; next }
      if (v == "CLAUDE_SANDBOX_PROJECTS_DIR") { print pd; next }
      if (v == "CLAUDE_NOTIFY_FROM")          { print nfrom; next }
      if (v != "" && (v in want))             { print want[v]; done[v] = 1; next }
      if ($0 ~ /^unset __ENV_SCRIPT_DIR/) {
        appended = 0
        for (i = 0; i < carry_n; i++) { v = order[i]; if (v != "" && !(v in done)) { print want[v]; done[v] = 1; appended = 1 } }
        if (appended) print ""
      }
      print
    }' "$TEMPLATE" > "$out"
}
# Pass the carried lines to awk through the environment (quoting-proof).
for i in "${!carry[@]}"; do export "CARRY_$i=${carry[$i]}"; done

echo "Splitting envs/env.${POOL}.sh -> one env per workspace, from envs/env.example.sh ($([ "$GO" = 1 ] && echo WRITING || echo dry-run)):"
made=0 skipped=0
for p in "${paths[@]}"; do
  inst="$(basename "$p")"
  case "$inst" in *'$'*) echo "  skip $p (basename is a variable — make this env by hand)"; skipped=$((skipped+1)); continue ;; esac
  inst_safe="$(printf '%s' "$inst" | tr -c 'A-Za-z0-9_-' '_')"
  if [ "${#ONLY[@]}" -gt 0 ]; then
    hit=0; for o in "${ONLY[@]}"; do [ "$o" = "$inst_safe" ] && hit=1; done
    [ "$hit" = 1 ] || continue
  fi
  out="$ROOT/envs/env.${inst_safe}.sh"
  if [ "$inst_safe" = "$POOL" ]; then
    echo "  skip $inst_safe (same name as the pool)"; skipped=$((skipped+1)); continue
  fi
  if [ -e "$out" ]; then
    echo "  skip $inst_safe (envs/env.${inst_safe}.sh exists)"; skipped=$((skipped+1)); continue
  fi
  np="$(norm_path "$p")"
  if [ -n "${owner[$np]:-}" ]; then
    echo "  skip $inst_safe (workspace already owned by ${owner[$np]})"; skipped=$((skipped+1)); continue
  fi
  echo "  env.${inst_safe}.sh   PROJECTS_DIR=$p"
  if [ "$GO" = 1 ]; then
    render_child "$inst_safe" "$p" "$out"
    chmod +x "$out"
  fi
  made=$((made+1))
done

echo
echo "$([ "$GO" = 1 ] && echo Created || echo Would create) ${made} env(s); ${skipped} skipped."
if [ "$GO" != 1 ]; then
  echo "Re-run with --go to write them. The pool env and all sessions are left untouched."
else
  echo "Next: move each workspace's sessions from persistent-states/${POOL}/.claude/projects/ into"
  echo "persistent-states/<name>/.claude/projects/ as needed (scripts/find_session.sh to locate)."
fi
