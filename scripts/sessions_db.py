#!/usr/bin/env python3
# sessions_db.py — SQLite store of every Claude Code session on this host,
# mergeable across hosts. Stdlib only. Runs on the HOST next to the state dirs.
#
#   scripts/sessions_db.py ingest                 # build/refresh SESSION_DB/sessions.db for this host
#   scripts/sessions_db.py ingest --host juffo    # override the host id (default: short hostname)
#   scripts/sessions_db.py stats                  # what's in the db
#   scripts/sessions_db.py snapshot --out /tmp/juffo.db   # consistent copy of a live db, safe to rsync
#   scripts/sessions_db.py merge --into all.db hostA.db hostB.db ...   # aggregator
#   sqlite3 SESSION_DB/sessions.db "select ... from turns_fts where turns_fts match 'chr9 gdv1'"
#
# Schema (every table keyed by natural keys that include host, so merge is a
# plain INSERT across attached dbs — no id remapping):
#   hosts            host
#   accounts         account_key = 'claude_ai:<email>' | 'vertex:<project>'  — stored ONCE,
#                    email / display name / org / plan tier only. Never tokens.
#   instances        (host, instance) → workspace dir, env file
#   instance_logins  (host, instance, account_key) first/last seen  — "which account where"
#   sessions         (host, session_id) → instance, title, cwd, branch, model, span, counts, cost
#   login_events     (host, instance, session_id, ts, kind, email) — the login timeline
#   turns            (host, session_id, uuid) → ts, role, text, tools, model, backend,
#                    account_key, account_source, token usage. One row per human prompt /
#                    assistant text reply.
#   turns_fts        FTS5 over turns.text
#   summaries        (host, kind, period_start) → text   — filled by the summary jobs, not here
#   ingest_state     (host, session_id) → path, size, mtime, offset, head_sha — makes
#                    re-runs incremental AND recognizes a session file that MOVED
#
# Ingest reads the same sources as activity_digest.py and reuses its parsers.
# A session jsonl is append-only while live, so a grown file is parsed from
# the previous offset; a file that shrank or was rewritten is reloaded whole.
#
# Per-turn account attribution. Backend is exact, from the message id
# (msg_vrtx_ = Vertex, msg_bdrk_ = Bedrock, else Anthropic/claude.ai).
# The ACCOUNT comes from a timeline of login_events, because the login can
# change at any prompt:
#   session_start  a `session_context` attachment carrying userEmail. Exact.
#                  Written at session start AND on resume (CLI >= 2.1.272).
#   login_ok       a `/login` whose stdout said "Login successful". Gives the
#                  TIME of a switch but never the new email — that only shows
#                  up at the next session_start.
#   profile        <state>/.claude.json oauthAccount + profileFetchedAt: the
#                  instance's current account, as of that fetch.
# A turn takes the latest event at or before its timestamp, preferring events
# from its OWN session; `account_source` records which rung was used, so a
# query can keep only exact attribution. All session-scoped evidence lives
# inside the transcript, so it travels with the file when a shared session is
# split out into its own instance, and ingest re-resolves every run.
#
# ponytail: one file, no ORM, no migrations table beyond a version check.
import argparse
import datetime as dt
import glob
import json
import os
import re
import socket
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from activity_digest import is_noise_prompt, text_blocks, tool_uses, ts  # noqa: E402

ROOT_DEFAULT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA_VERSION = 2
UTC = dt.timezone.utc

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS hosts (
  host TEXT PRIMARY KEY, first_seen TEXT, last_seen TEXT);
CREATE TABLE IF NOT EXISTS accounts (
  account_key TEXT PRIMARY KEY, kind TEXT NOT NULL, email TEXT, display_name TEXT,
  org_name TEXT, org_type TEXT, rate_limit_tier TEXT, billing_type TEXT,
  first_seen TEXT, last_seen TEXT);
CREATE TABLE IF NOT EXISTS instances (
  host TEXT NOT NULL, instance TEXT NOT NULL, workspace_dir TEXT, env_file TEXT,
  first_seen TEXT, last_seen TEXT, PRIMARY KEY (host, instance));
CREATE TABLE IF NOT EXISTS instance_logins (
  host TEXT NOT NULL, instance TEXT NOT NULL, account_key TEXT NOT NULL,
  first_seen TEXT, last_seen TEXT, PRIMARY KEY (host, instance, account_key));
CREATE TABLE IF NOT EXISTS sessions (
  host TEXT NOT NULL, session_id TEXT NOT NULL, instance TEXT NOT NULL,
  kind TEXT NOT NULL DEFAULT 'session', parent_session_id TEXT,
  title TEXT, ai_title TEXT, cwd TEXT, git_branch TEXT, model TEXT,
  first_ts TEXT, last_ts TEXT, n_prompts INTEGER DEFAULT 0, n_replies INTEGER DEFAULT 0,
  n_tools INTEGER DEFAULT 0, cost_usd REAL, lines_added INTEGER, lines_removed INTEGER,
  path TEXT, size INTEGER, mtime REAL, ingested_at TEXT,
  PRIMARY KEY (host, session_id));
CREATE TABLE IF NOT EXISTS turns (
  host TEXT NOT NULL, session_id TEXT NOT NULL, uuid TEXT NOT NULL, parent_uuid TEXT,
  ts TEXT NOT NULL, role TEXT NOT NULL, text TEXT, tools TEXT, model TEXT, msg_id TEXT,
  backend TEXT, account_key TEXT, account_source TEXT,
  input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_create_tokens INTEGER,
  PRIMARY KEY (host, session_id, uuid));
CREATE INDEX IF NOT EXISTS turns_ts ON turns (ts);
CREATE INDEX IF NOT EXISTS turns_session ON turns (host, session_id, ts);
CREATE INDEX IF NOT EXISTS sessions_last ON sessions (last_ts);
CREATE TABLE IF NOT EXISTS summaries (
  host TEXT NOT NULL, kind TEXT NOT NULL, period_start TEXT NOT NULL, period_end TEXT,
  generated_at TEXT, model TEXT, text TEXT, PRIMARY KEY (host, kind, period_start));
CREATE TABLE IF NOT EXISTS login_events (
  host TEXT NOT NULL, instance TEXT NOT NULL, session_id TEXT NOT NULL DEFAULT '', ts TEXT NOT NULL,
  kind TEXT NOT NULL, email TEXT, uuid TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (host, session_id, ts, kind, uuid));
CREATE INDEX IF NOT EXISTS login_ts ON login_events (host, instance, ts);
-- Keyed by session_id, not path: a session file that MOVES between state dirs
-- (shared -> per-instance during a split) is the same row, so it is neither
-- re-parsed from scratch nor duplicated. head_sha detects a rewrite in place.
CREATE TABLE IF NOT EXISTS ingest_state (
  host TEXT NOT NULL, session_id TEXT NOT NULL, path TEXT, size INTEGER, mtime REAL, offset INTEGER,
  last_msg_id TEXT, head_sha TEXT, PRIMARY KEY (host, session_id));
"""
FTS = """
CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts USING fts5(
  text, content='turns', content_rowid='rowid', tokenize='unicode61');
CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
  INSERT INTO turns_fts(rowid, text) VALUES (new.rowid, new.text); END;
CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
  INSERT INTO turns_fts(turns_fts, rowid, text) VALUES ('delete', old.rowid, old.text); END;
CREATE TRIGGER IF NOT EXISTS turns_au AFTER UPDATE ON turns BEGIN
  INSERT INTO turns_fts(turns_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
  INSERT INTO turns_fts(rowid, text) VALUES (new.rowid, new.text); END;
"""
TABLES_MERGE_REPLACE = ["hosts", "accounts", "instances", "instance_logins", "sessions", "summaries", "ingest_state"]
TABLES_MERGE_INSERT = ["login_events"]
TABLES_MERGE_IGNORE = ["turns"]


def now_iso():
    return dt.datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def open_db(path):
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA)
    try:
        conn.executescript(FTS)
    except sqlite3.OperationalError as e:  # no FTS5 in this sqlite build
        print(f"warning: FTS5 unavailable ({e}); full-text search disabled", file=sys.stderr)
    v = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if v is None:
        conn.execute("INSERT INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    elif int(v[0]) != SCHEMA_VERSION:
        sys.exit(f"{path}: schema version {v[0]} != {SCHEMA_VERSION}. "
                 f"The db is a derived artifact — delete it and re-run ingest.")
    return conn


# ---------------------------------------------------------------- sources
def state_dirs(root):
    """(instance, state_dir): the shared layout FIRST, then every per-instance dir.
    A session copied from the pre-overlay shared layout into an instance dir exists in
    both; whichever is ingested last owns the sessions row, and that must be the instance."""
    shared = os.path.join(root, "claude-sandbox-shared")
    if os.path.isdir(os.path.join(shared, ".claude", "projects")):
        yield "shared", shared
    for d in sorted(glob.glob(os.path.join(root, "persistent-states", "*"))):
        if os.path.isdir(os.path.join(d, ".claude")):
            yield os.path.basename(d), d


def _rank(c):
    """Winner order for two copies of one session id: a real instance beats `shared`,
    then more bytes, then newer."""
    return (c["instance"] != "shared", c["size"], c["mtime"])


def session_files(root):
    """One record per session id across the whole checkout, deduped.

    The same session_id can exist in two places at once — the pre-overlay shared
    layout keeps a stale copy of sessions that now live in a per-instance dir, and a
    split leaves a copy behind until it is removed. Pick ONE winner per id (a
    per-instance dir beats `shared`, then the larger file, then the newer mtime) so a
    stale copy can never overwrite the live one's instance or truncate its turns."""
    best = {}
    for instance, state_dir in state_dirs(root):
        proj = os.path.join(state_dir, ".claude", "projects")
        found = [(f, "session", None) for f in glob.glob(os.path.join(proj, "*", "*.jsonl"))]
        found += [(f, "subagent", os.path.basename(os.path.dirname(os.path.dirname(f))))
                  for f in glob.glob(os.path.join(proj, "*", "*", "subagents", "*.jsonl"))]
        for path, kind, parent in found:
            sid = os.path.splitext(os.path.basename(path))[0]
            try:
                st = os.stat(path)
            except OSError:
                continue
            cand = dict(session_id=sid, path=path, kind=kind, parent=parent, instance=instance,
                        size=st.st_size, mtime=st.st_mtime)
            cur = best.get(sid)
            if cur is None or _rank(cand) > _rank(cur):
                best[sid] = cand
    return sorted(best.values(), key=lambda c: c["path"])


def head_sha(path, n=65536):
    """Fingerprint of the file head: survives appends, changes on a rewrite."""
    import hashlib
    with open(path, "rb") as fh:
        return hashlib.sha256(fh.read(n)).hexdigest()


def env_files(root):
    """instance -> (env_file, workspace_dir) from envs/env.*.sh, last active lines win."""
    out = {}
    for e in sorted(glob.glob(os.path.join(root, "envs", "env.*.sh"))):
        if e.endswith("example.sh"):
            continue
        inst = pd = None
        for line in open(e, encoding="utf-8", errors="replace"):
            m = re.match(r"\s*export\s+CLAUDE_SANDBOX_INSTANCE=(.+)$", line)
            if m:
                inst = m.group(1).strip().strip("\"'")
            m = re.match(r"\s*export\s+CLAUDE_SANDBOX_PROJECTS_DIR=(.+)$", line)
            if m:
                pd = m.group(1).strip().strip("\"'")
        if inst:
            if pd:
                pd = pd.replace("${__ENV_SCRIPT_DIR}", root).replace("$__ENV_SCRIPT_DIR", root)
                pd = pd.replace("${CLAUDE_SANDBOX_INSTANCE}", inst)
            out[inst] = (os.path.relpath(e, root), pd)
    return out


def oauth_account(state_dir):
    """accounts row from <state>/.claude.json oauthAccount, or None. Identity fields only."""
    try:
        d = json.load(open(os.path.join(state_dir, ".claude.json"), encoding="utf-8"))
    except (OSError, ValueError):
        return None
    oa = d.get("oauthAccount") or {}
    email = oa.get("emailAddress")
    if not email:
        return None
    fetched = oa.get("profileFetchedAt")
    fetched_at = (dt.datetime.fromtimestamp(fetched / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
                  if isinstance(fetched, (int, float)) else None)
    return {
        "account_key": f"claude_ai:{email}", "kind": "claude_ai", "email": email, "fetched_at": fetched_at,
        "display_name": oa.get("fullName") or oa.get("displayName"),
        "org_name": oa.get("organizationName"), "org_type": oa.get("organizationType"),
        "rate_limit_tier": oa.get("organizationRateLimitTier"), "billing_type": oa.get("billingType"),
    }


def vertex_project(root):
    """ANTHROPIC_VERTEX_PROJECT_ID from SET_VERTEX_MODE.sh if present (host-local, gitignored)."""
    p = os.path.join(root, "SET_VERTEX_MODE.sh")
    try:
        for line in open(p, encoding="utf-8", errors="replace"):
            m = re.match(r"\s*export\s+ANTHROPIC_VERTEX_PROJECT_ID=(.+)$", line)
            if m:
                return m.group(1).strip().strip("\"'")
    except OSError:
        pass
    return None


def backend_of(msg_id):
    if not msg_id:
        return None
    if msg_id.startswith("msg_vrtx_"):
        return "vertex"
    if msg_id.startswith("msg_bdrk_"):
        return "bedrock"
    return "anthropic"


# ---------------------------------------------------------------- ingest
def upsert_account(conn, acct, now):
    acct = {k: v for k, v in acct.items() if k != "fetched_at"}
    conn.execute(
        """INSERT INTO accounts (account_key, kind, email, display_name, org_name, org_type,
             rate_limit_tier, billing_type, first_seen, last_seen)
           VALUES (:account_key, :kind, :email, :display_name, :org_name, :org_type,
             :rate_limit_tier, :billing_type, :now, :now)
           ON CONFLICT(account_key) DO UPDATE SET
             email=excluded.email, display_name=excluded.display_name, org_name=excluded.org_name,
             org_type=excluded.org_type, rate_limit_tier=excluded.rate_limit_tier,
             billing_type=excluded.billing_type, last_seen=excluded.last_seen""",
        {**acct, "now": now})


EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,})")


def parse_session(path, offset, meta, allow_sidechain=False, last_mid=None):
    """Parse records from byte offset. Returns (turns, meta, new_offset, last_mid). meta
    accumulates title/cost/etc across incremental runs. One API reply is written as several
    records (thinking / tool_use / text), each repeating the same `usage`; tokens are kept on
    the first record of each message id only, and last_mid carries that across runs."""
    turns, logins = [], []
    with open(path, "rb") as fh:
        fh.seek(offset)
        while True:
            pos = fh.tell()
            raw = fh.readline()
            if not raw:
                break
            if not raw.endswith(b"\n"):  # partial trailing line of a live file: retry next run
                fh.seek(pos)
                break
            try:
                rec = json.loads(raw.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            typ = rec.get("type")
            if typ == "attachment":
                # session_context carries the signed-in email at session start AND on resume.
                ue = ((rec.get("attachment") or {}).get("context") or {}).get("userEmail")
                m = EMAIL_RE.search(ue) if ue else None
                if m and rec.get("timestamp"):
                    logins.append(("session_start", rec["timestamp"][:19] + "Z", m.group(1), rec.get("uuid")))
                continue
            if typ == "custom-title":
                meta["title"] = rec.get("customTitle") or meta.get("title")
            elif typ == "ai-title":
                meta["ai_title"] = rec.get("aiTitle") or meta.get("ai_title")
            elif typ == "cost-state":
                meta["cost_usd"] = rec.get("totalCostUSD")
                meta["lines_added"] = rec.get("totalLinesAdded")
                meta["lines_removed"] = rec.get("totalLinesRemoved")
            if typ not in ("user", "assistant"):
                continue
            # A `/login` reports only that a switch happened, never to whom. Require a bare
            # command-stdout record: tool output that merely QUOTES this string (a grep of the
            # transcripts, say) arrives as a toolUseResult record and must not count.
            if typ == "user" and rec.get("toolUseResult") is None and rec.get("timestamp"):
                raw = (rec.get("message") or {}).get("content")
                head = raw.lstrip()[:400] if isinstance(raw, str) else ""
                if head.startswith("<local-command-stdout>") and "Login successful" in head:
                    logins.append(("login_ok", rec["timestamp"][:19] + "Z", None, rec.get("uuid")))
            if (rec.get("isSidechain") and not allow_sidechain) or rec.get("isMeta") or rec.get("isCompactSummary"):
                continue
            when = ts(rec)
            uuid = rec.get("uuid")
            if when is None or not uuid:
                continue
            msg = rec.get("message") or {}
            meta.setdefault("cwd", rec.get("cwd"))
            meta.setdefault("git_branch", rec.get("gitBranch"))
            texts = [t for t in text_blocks(msg.get("content")) if t.strip()]
            tools = tool_uses(msg.get("content")) if typ == "assistant" else []
            if typ == "user":
                texts = [t for t in texts if not is_noise_prompt(t)]
                if not texts:
                    continue
                turns.append(dict(uuid=uuid, parent_uuid=rec.get("parentUuid"), ts=when.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                  role="user", text="\n\n".join(texts), tools=None, model=None, msg_id=None, backend=None,
                                  input_tokens=None, output_tokens=None, cache_read_tokens=None, cache_create_tokens=None))
            else:
                mid = msg.get("id")
                if not texts and not tools:
                    continue  # thinking-only block; usage lands on this message's first emitted block
                u = (msg.get("usage") or {}) if mid != last_mid else {}
                last_mid = mid
                meta["model"] = msg.get("model") or meta.get("model")
                turns.append(dict(uuid=uuid, parent_uuid=rec.get("parentUuid"), ts=when.strftime("%Y-%m-%dT%H:%M:%SZ"),
                                  role="assistant", text="\n\n".join(texts) or None,
                                  tools=json.dumps(tools) if tools else None, model=msg.get("model"), msg_id=mid,
                                  backend=backend_of(mid),
                                  input_tokens=u.get("input_tokens"), output_tokens=u.get("output_tokens"),
                                  cache_read_tokens=u.get("cache_read_input_tokens"),
                                  cache_create_tokens=u.get("cache_creation_input_tokens")))
        new_offset = fh.tell()
    return turns, meta, new_offset, last_mid, logins


def iso_sec(t):
    """Seconds since epoch for an ISO-8601 Z timestamp (sortable suffixes tolerated)."""
    return dt.datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC).timestamp()


def resolve_accounts(conn, host, vertex_key):
    """Stamp every turn with the account that was signed in when it happened.

    The login lives in the instance's state dir (one `.claude.json` / one credential
    file per instance), so the timeline is per instance and every session of that
    instance contributes evidence to it. `account_source` records which rung answered:

      message_id            assistant turn served by Vertex/Bedrock — exact, from the message id
      session_start         a session_context email at or before the turn, from this session — exact
      instance_timeline     same, but the email was observed in a sibling session of the instance
      login_switch          a /login before the turn, and the next observed email is reachable
                            with no further switch in between — inferred
      instance_backfill     no evidence before the turn, but the first evidence after it is
                            reachable with no switch in between — inferred
      unknown_before_switch evidence exists, but a /login sits between it and the turn, so the
                            identity is genuinely ambiguous — account_key left NULL
      NULL                  no evidence at all for this instance

    Nothing is propagated across a `/login`: a switch is a hard wall, because the CLI
    records that an account changed but never says to what.
    """
    ev = conn.execute("SELECT instance, session_id, ts, kind, email FROM login_events "
                      "WHERE host=? ORDER BY ts", (host,)).fetchall()
    timeline = {}
    for inst, sid, t, kind, email in ev:
        timeline.setdefault(inst, []).append([t, kind, email, sid])
    # The CLI fetches the profile 1-2 s BEFORE it prints "Login successful", so a `profile`
    # sitting just before a `login_ok` describes the account that login produced. Move it
    # after, or the switch would wall off its own result and strand everything as unknown.
    for seq in timeline.values():
        logins = [e[0] for e in seq if e[1] == "login_ok"]
        for e in seq:
            if e[1] != "profile":
                continue
            near = [t for t in logins if 0 <= (iso_sec(t) - iso_sec(e[0])) <= 300]
            if near:
                e[0] = max(near) + ".1"
        seq.sort(key=lambda e: e[0])

    def forward(seq, after):
        """First observed email strictly after `after`, provided no /login intervenes."""
        for t, kind, email, _sid in seq:  # noqa: B007
            if t <= after:
                continue
            if kind == "login_ok":
                return None
            if email:
                return email, t
        return None

    updates = []
    for sid, inst in conn.execute("SELECT session_id, instance FROM sessions WHERE host=?", (host,)).fetchall():
        seq = timeline.get(inst, [])
        for uuid, t, role, backend in conn.execute(
                "SELECT uuid, ts, role, backend FROM turns WHERE host=? AND session_id=? ORDER BY ts", (host, sid)):
            if role == "assistant" and backend in ("vertex", "bedrock"):
                updates.append((vertex_key if backend == "vertex" else "bedrock:unknown", "message_id", host, sid, uuid))
                continue
            email = src = None
            prev = next((e for e in reversed(seq) if e[0] <= t), None)
            if prev and prev[2]:                                   # an observed email, before the turn
                email = prev[2]
                src = "session_start" if (prev[1] == "session_start" and prev[3] == sid) else "instance_timeline"
            else:
                anchor = prev[0] if prev else t                    # a /login, or nothing yet
                hit = forward(seq, anchor)
                if hit:
                    email, src = hit[0], ("login_switch" if prev else "instance_backfill")
                elif seq:
                    src = "unknown_before_switch"
            updates.append((f"claude_ai:{email}" if email else None, src, host, sid, uuid))
    conn.executemany("UPDATE turns SET account_key=?, account_source=? WHERE host=? AND session_id=? AND uuid=?",
                     updates)
    conn.commit()
    return len(updates)


def ingest(args):
    root = os.path.abspath(args.root)
    host, now = args.host, now_iso()
    conn = open_db(args.db)
    # A db belongs to exactly one host. Ingesting into it under a different id
    # silently duplicates every session (it is keyed by host), which is easy to do
    # by accident: running inside a container stamps the CONTAINER's hostname, not
    # the machine's. Pin the id on first ingest and refuse to budge after.
    owner = conn.execute("SELECT value FROM meta WHERE key='host_id'").fetchone()
    if owner is None:
        conn.execute("INSERT INTO meta VALUES ('host_id', ?)", (host,))
        conn.commit()
    elif owner[0] != host and not args.force_host:
        conn.close()
        sys.exit(f"{args.db} already holds host '{owner[0]}', refusing to ingest as '{host}' "
                 f"(that would duplicate every session).\n"
                 f"  Run this on the host itself, or pass --host {owner[0]}, "
                 f"or --force-host to change the id on purpose.")
    elif owner[0] != host:
        print(f"--force-host: re-stamping {args.db} from '{owner[0]}' to '{host}'", file=sys.stderr)
        for t in ("turns", "sessions", "instances", "instance_logins", "login_events",
                  "ingest_state", "summaries", "hosts"):
            conn.execute(f"UPDATE OR REPLACE {t} SET host=? WHERE host=?", (host, owner[0]))
        conn.execute("UPDATE meta SET value=? WHERE key='host_id'", (host,))
        conn.commit()
    conn.execute("INSERT INTO hosts VALUES (?,?,?) ON CONFLICT(host) DO UPDATE SET last_seen=excluded.last_seen",
                 (host, now, now))
    envs = env_files(root)
    vkey = f"vertex:{vertex_project(root) or 'unknown'}"
    conn.execute("INSERT OR IGNORE INTO accounts (account_key, kind, first_seen, last_seen) VALUES (?,?,?,?)",
                 (vkey, "vertex", now, now))

    # Instances + their CURRENT login (a `profile` event dated by profileFetchedAt).
    for instance, sdir in state_dirs(root):
        env_file, wdir = envs.get(instance, (None, None))
        conn.execute("""INSERT INTO instances VALUES (?,?,?,?,?,?)
                        ON CONFLICT(host, instance) DO UPDATE SET workspace_dir=excluded.workspace_dir,
                          env_file=excluded.env_file, last_seen=excluded.last_seen""",
                     (host, instance, wdir, env_file, now, now))
        acct = oauth_account(sdir)
        if not acct:
            continue
        upsert_account(conn, acct, now)
        conn.execute("""INSERT INTO instance_logins VALUES (?,?,?,?,?)
                        ON CONFLICT(host, instance, account_key) DO UPDATE SET last_seen=excluded.last_seen""",
                     (host, instance, acct["account_key"], now, now))
        conn.execute("INSERT OR IGNORE INTO login_events (host, instance, session_id, ts, kind, email, uuid) "
                     "VALUES (?,?,'',?, 'profile', ?, '')",
                     (host, instance, acct.get("fetched_at") or now, acct["email"]))

    n_files = n_new = n_touched = n_moved = 0
    for c in session_files(root):
        n_files += 1
        sid, path, rel = c["session_id"], c["path"], os.path.relpath(c["path"], root)
        prev = conn.execute("SELECT path, size, mtime, offset, last_msg_id, head_sha FROM ingest_state "
                            "WHERE host=? AND session_id=?", (host, sid)).fetchone()
        sha = head_sha(path)
        if prev and prev[1] == c["size"] and prev[5] == sha:
            if prev[0] != rel:  # same bytes at a new path: a split moved it, just re-point
                n_moved += 1
                conn.execute("UPDATE ingest_state SET path=?, mtime=? WHERE host=? AND session_id=?",
                             (rel, c["mtime"], host, sid))
                conn.execute("UPDATE sessions SET instance=?, path=?, ingested_at=? WHERE host=? AND session_id=?",
                             (c["instance"], rel, now, host, sid))
                conn.execute("UPDATE login_events SET instance=? WHERE host=? AND session_id=?",
                             (c["instance"], host, sid))
                conn.commit()
            continue
        if prev and prev[5] == sha and c["size"] >= prev[1]:
            offset, last_mid = prev[3], prev[4]          # appended in place: parse the tail
            row = conn.execute("SELECT title, ai_title, cwd, git_branch, model, cost_usd, lines_added, lines_removed "
                               "FROM sessions WHERE host=? AND session_id=?", (host, sid)).fetchone()
            meta = {k: v for k, v in zip(["title", "ai_title", "cwd", "git_branch", "model", "cost_usd",
                                          "lines_added", "lines_removed"], row or []) if v is not None}
        else:
            offset, last_mid, meta = 0, None, {}          # new, rewritten, or truncated: reload whole
            conn.execute("DELETE FROM turns WHERE host=? AND session_id=?", (host, sid))
            conn.execute("DELETE FROM login_events WHERE host=? AND session_id=?", (host, sid))
        turns, meta, new_offset, last_mid, logins = parse_session(
            path, offset, meta, c["kind"] == "subagent", last_mid)
        for t in turns:
            t.update(host=host, session_id=sid, account_key=None, account_source=None)
        cur = conn.executemany(
            """INSERT OR IGNORE INTO turns (host, session_id, uuid, parent_uuid, ts, role, text, tools, model, msg_id,
                 backend, account_key, account_source, input_tokens, output_tokens, cache_read_tokens, cache_create_tokens)
               VALUES (:host, :session_id, :uuid, :parent_uuid, :ts, :role, :text, :tools, :model, :msg_id,
                 :backend, :account_key, :account_source, :input_tokens, :output_tokens, :cache_read_tokens, :cache_create_tokens)""",
            turns)
        n_new += max(cur.rowcount, 0)
        n_touched += 1
        conn.executemany("INSERT OR IGNORE INTO login_events (host, instance, session_id, ts, kind, email, uuid) "
                         "VALUES (?,?,?,?,?,?,?)",
                         [(host, c["instance"], sid, t, k, e, u or "") for k, t, e, u in logins])
        conn.execute(
            """INSERT INTO sessions (host, session_id, instance, kind, parent_session_id, title, ai_title, cwd,
                 git_branch, model, cost_usd, lines_added, lines_removed, path, size, mtime, ingested_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
               ON CONFLICT(host, session_id) DO UPDATE SET instance=excluded.instance, title=excluded.title,
                 ai_title=excluded.ai_title, cwd=excluded.cwd, git_branch=excluded.git_branch, model=excluded.model,
                 cost_usd=excluded.cost_usd, lines_added=excluded.lines_added, lines_removed=excluded.lines_removed,
                 path=excluded.path, size=excluded.size, mtime=excluded.mtime, ingested_at=excluded.ingested_at""",
            (host, sid, c["instance"], c["kind"], c["parent"], meta.get("title"), meta.get("ai_title"), meta.get("cwd"),
             meta.get("git_branch"), meta.get("model"), meta.get("cost_usd"), meta.get("lines_added"),
             meta.get("lines_removed"), rel, c["size"], c["mtime"], now))
        conn.execute(
            """UPDATE sessions SET
                 first_ts=(SELECT MIN(ts) FROM turns WHERE host=? AND session_id=?),
                 last_ts=(SELECT MAX(ts) FROM turns WHERE host=? AND session_id=?),
                 n_prompts=(SELECT COUNT(*) FROM turns WHERE host=? AND session_id=? AND role='user'),
                 n_replies=(SELECT COUNT(*) FROM turns WHERE host=? AND session_id=? AND role='assistant' AND text IS NOT NULL),
                 n_tools=(SELECT COALESCE(SUM(json_array_length(tools)),0) FROM turns WHERE host=? AND session_id=? AND tools IS NOT NULL)
               WHERE host=? AND session_id=?""", (host, sid) * 6)
        conn.execute("INSERT OR REPLACE INTO ingest_state VALUES (?,?,?,?,?,?,?,?)",
                     (host, sid, rel, c["size"], c["mtime"], new_offset, last_mid, sha))
        conn.commit()
    n_res = resolve_accounts(conn, host, vkey)
    conn.close()
    print(f"{host}: {n_files} sessions seen, {n_touched} (re)loaded, {n_moved} re-pointed after a move, "
          f"{n_new} turns added, {n_res} turns attributed -> {args.db}")


# ---------------------------------------------------------------- merge / snapshot / stats
def merge(args):
    conn = open_db(args.into)
    for i, src in enumerate(args.sources):
        alias = f"src{i}"
        conn.execute(f"ATTACH DATABASE ? AS {alias}", (src,))
        v = conn.execute(f"SELECT value FROM {alias}.meta WHERE key='schema_version'").fetchone()
        if not v or int(v[0]) != SCHEMA_VERSION:
            sys.exit(f"{src}: schema version {v and v[0]} != {SCHEMA_VERSION}")
        before = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        for t in TABLES_MERGE_REPLACE:
            conn.execute(f"INSERT OR REPLACE INTO main.{t} SELECT * FROM {alias}.{t}")
        for t in TABLES_MERGE_IGNORE + TABLES_MERGE_INSERT:
            conn.execute(f"INSERT OR IGNORE INTO main.{t} SELECT * FROM {alias}.{t}")
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        hosts = [r[0] for r in conn.execute(f"SELECT host FROM {alias}.hosts")]
        conn.execute(f"DETACH DATABASE {alias}")
        print(f"merged {src} (hosts {hosts}): +{after - before} turns")
    conn.close()


def snapshot(args):
    src = sqlite3.connect(args.db)
    dst = sqlite3.connect(args.out)
    src.backup(dst)
    dst.close()
    src.close()
    print(f"snapshot -> {args.out} ({os.path.getsize(args.out) // 1024} KB)")


def stats(args):
    conn = sqlite3.connect(args.db)
    q = conn.execute
    print(f"db: {args.db}  ({os.path.getsize(args.db) // 1024} KB)")
    for h, in q("SELECT host FROM hosts ORDER BY host"):
        n_i, n_s, n_t, n_p = q(
            """SELECT (SELECT COUNT(*) FROM instances WHERE host=?),
                      (SELECT COUNT(*) FROM sessions WHERE host=? AND kind='session'),
                      (SELECT COUNT(*) FROM turns WHERE host=?),
                      (SELECT COUNT(*) FROM turns WHERE host=? AND role='user')""", (h,) * 4).fetchone()
        last = q("SELECT MAX(last_ts) FROM sessions WHERE host=?", (h,)).fetchone()[0]
        print(f"\n## {h}: {n_i} instances, {n_s} sessions, {n_t} turns ({n_p} prompts), last activity {last}")
        print(f"{'instance':24s} {'sessions':>8s} {'prompts':>8s} {'last':20s} login")
        for inst, ns, np_, lt, login in q(
                """SELECT i.instance,
                          (SELECT COUNT(*) FROM sessions s WHERE s.host=i.host AND s.instance=i.instance AND s.kind='session'),
                          (SELECT COUNT(*) FROM turns t WHERE t.host=i.host AND t.role='user'
                             AND t.session_id IN (SELECT session_id FROM sessions s WHERE s.host=i.host AND s.instance=i.instance)),
                          (SELECT MAX(last_ts) FROM sessions s WHERE s.host=i.host AND s.instance=i.instance),
                          (SELECT GROUP_CONCAT(account_key, ' | ') FROM instance_logins l WHERE l.host=i.host AND l.instance=i.instance)
                   FROM instances i WHERE i.host=? ORDER BY 4 DESC""", (h,)):
            print(f"{inst:24s} {ns:8d} {np_:8d} {str(lt or '-')[:20]:20s} {login or '-'}")
    print("\n## accounts")
    for row in q("SELECT account_key, org_type, rate_limit_tier, billing_type FROM accounts ORDER BY kind, email"):
        print("  ", *[x or "-" for x in row])
    print("\n## backend per turn")
    for b, n in q("SELECT COALESCE(backend,'(user)'), COUNT(*) FROM turns GROUP BY 1 ORDER BY 2 DESC"):
        print(f"   {b:12s} {n}")
    conn.close()


def main():
    ap = argparse.ArgumentParser(description="SQLite store of Claude Code sessions, mergeable across hosts")
    ap.add_argument("--root", default=ROOT_DEFAULT, help="repo root (default: parent of scripts/)")
    ap.add_argument("--db", default=None, help="db path (default: <root>/SESSION_DB/sessions.db)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("ingest", help="load/refresh this host's sessions into the db")
    p.add_argument("--host", default=socket.gethostname().split(".")[0])
    p.add_argument("--force-host", action="store_true",
                   help="re-stamp a db that was built under a different host id")
    p.set_defaults(fn=ingest)
    p = sub.add_parser("stats", help="summarize db contents")
    p.set_defaults(fn=stats)
    p = sub.add_parser("snapshot", help="consistent copy of a live db for transport")
    p.add_argument("--out", required=True)
    p.set_defaults(fn=snapshot)
    p = sub.add_parser("merge", help="merge host dbs into an aggregate db")
    p.add_argument("--into", required=True)
    p.add_argument("sources", nargs="+")
    p.set_defaults(fn=merge)
    a = ap.parse_args()
    if a.db is None:
        a.db = os.path.join(os.path.abspath(a.root), "SESSION_DB", "sessions.db")
    a.fn(a)


if __name__ == "__main__":
    main()
