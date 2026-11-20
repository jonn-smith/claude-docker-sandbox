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
#   turns            (host, session_id, uuid) → ts, role, text, tools, model, backend,
#                    account_key, token usage. One row per human prompt / assistant text reply.
#   turns_fts        FTS5 over turns.text
#   summaries        (host, kind, period_start) → text   — filled by the summary jobs, not here
#   ingest_state     (host, path) → size, mtime, offset — makes re-runs incremental
#
# Ingest reads the same sources as activity_digest.py and reuses its parsers.
# A session jsonl is append-only while live, so a grown file is parsed from
# the previous offset; a file that shrank or was rewritten is reloaded whole.
#
# Per-turn account attribution: backend comes from the message id
# (msg_vrtx_ = Vertex, msg_bdrk_ = Bedrock, else Anthropic/claude.ai); the
# account is the instance's login at INGEST time. Hourly ingest keeps that
# honest going forward; a backfill stamps old turns with today's login.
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
SCHEMA_VERSION = 1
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
  backend TEXT, account_key TEXT,
  input_tokens INTEGER, output_tokens INTEGER, cache_read_tokens INTEGER, cache_create_tokens INTEGER,
  PRIMARY KEY (host, session_id, uuid));
CREATE INDEX IF NOT EXISTS turns_ts ON turns (ts);
CREATE INDEX IF NOT EXISTS turns_session ON turns (host, session_id, ts);
CREATE INDEX IF NOT EXISTS sessions_last ON sessions (last_ts);
CREATE TABLE IF NOT EXISTS summaries (
  host TEXT NOT NULL, kind TEXT NOT NULL, period_start TEXT NOT NULL, period_end TEXT,
  generated_at TEXT, model TEXT, text TEXT, PRIMARY KEY (host, kind, period_start));
CREATE TABLE IF NOT EXISTS ingest_state (
  host TEXT NOT NULL, path TEXT NOT NULL, session_id TEXT, size INTEGER, mtime REAL, offset INTEGER,
  last_msg_id TEXT, PRIMARY KEY (host, path));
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
        sys.exit(f"{path}: schema version {v[0]} != {SCHEMA_VERSION}")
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


def session_files(state_dir):
    """(path, kind, parent_session_id). Top-level <uuid>.jsonl plus <uuid>/subagents/*.jsonl."""
    proj = os.path.join(state_dir, ".claude", "projects")
    for f in sorted(glob.glob(os.path.join(proj, "*", "*.jsonl"))):
        yield f, "session", None
    for f in sorted(glob.glob(os.path.join(proj, "*", "*", "subagents", "*.jsonl"))):
        parent = os.path.basename(os.path.dirname(os.path.dirname(f)))
        yield f, "subagent", parent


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
    return {
        "account_key": f"claude_ai:{email}", "kind": "claude_ai", "email": email,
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


def parse_session(path, offset, meta, allow_sidechain=False, last_mid=None):
    """Parse records from byte offset. Returns (turns, meta, new_offset, last_mid). meta
    accumulates title/cost/etc across incremental runs. One API reply is written as several
    records (thinking / tool_use / text), each repeating the same `usage`; tokens are kept on
    the first record of each message id only, and last_mid carries that across runs."""
    turns = []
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
    return turns, meta, new_offset, last_mid


def ingest(args):
    root = os.path.abspath(args.root)
    host = args.host
    now = now_iso()
    conn = open_db(args.db)
    conn.execute("INSERT INTO hosts VALUES (?,?,?) ON CONFLICT(host) DO UPDATE SET last_seen=excluded.last_seen",
                 (host, now, now))
    envs = env_files(root)
    vproj = vertex_project(root)
    vkey = f"vertex:{vproj or 'unknown'}"
    conn.execute("INSERT OR IGNORE INTO accounts (account_key, kind, first_seen, last_seen) VALUES (?,?,?,?)",
                 (vkey, "vertex", now, now))
    n_files = n_new_turns = n_touched = 0
    for instance, sdir in state_dirs(root):
        env_file, wdir = envs.get(instance, (None, None))
        conn.execute(
            """INSERT INTO instances VALUES (?,?,?,?,?,?)
               ON CONFLICT(host, instance) DO UPDATE SET workspace_dir=excluded.workspace_dir,
                 env_file=excluded.env_file, last_seen=excluded.last_seen""",
            (host, instance, wdir, env_file, now, now))
        acct = oauth_account(sdir)
        akey = None
        if acct:
            upsert_account(conn, acct, now)
            akey = acct["account_key"]
            conn.execute(
                """INSERT INTO instance_logins VALUES (?,?,?,?,?)
                   ON CONFLICT(host, instance, account_key) DO UPDATE SET last_seen=excluded.last_seen""",
                (host, instance, akey, now, now))
        for path, kind, parent in session_files(sdir):
            n_files += 1
            st = os.stat(path)
            rel = os.path.relpath(path, root)
            sid = os.path.splitext(os.path.basename(path))[0]
            prev = conn.execute("SELECT size, mtime, offset, last_msg_id FROM ingest_state WHERE host=? AND path=?",
                                (host, rel)).fetchone()
            if prev and prev[0] == st.st_size and prev[1] == st.st_mtime:
                continue
            last_mid = None
            if prev and st.st_size >= prev[0]:
                offset, last_mid = prev[2], prev[3]  # grown in place: parse the tail
                row = conn.execute("SELECT title, ai_title, cwd, git_branch, model, cost_usd, lines_added, lines_removed "
                                   "FROM sessions WHERE host=? AND session_id=?", (host, sid)).fetchone()
                meta = dict(zip(["title", "ai_title", "cwd", "git_branch", "model", "cost_usd", "lines_added", "lines_removed"],
                                row)) if row else {}
                meta = {k: v for k, v in meta.items() if v is not None}
            else:
                offset = 0  # new, shrunk, or rewritten: reload whole
                conn.execute("DELETE FROM turns WHERE host=? AND session_id=?", (host, sid))
                meta = {}
            turns, meta, new_offset, last_mid = parse_session(path, offset, meta, kind == "subagent", last_mid)
            for t in turns:
                t.update(host=host, session_id=sid,
                         account_key=(vkey if t["backend"] == "vertex" else akey) if t["role"] == "assistant" else akey)
            cur = conn.executemany(
                """INSERT OR IGNORE INTO turns (host, session_id, uuid, parent_uuid, ts, role, text, tools, model, msg_id,
                     backend, account_key, input_tokens, output_tokens, cache_read_tokens, cache_create_tokens)
                   VALUES (:host, :session_id, :uuid, :parent_uuid, :ts, :role, :text, :tools, :model, :msg_id,
                     :backend, :account_key, :input_tokens, :output_tokens, :cache_read_tokens, :cache_create_tokens)""",
                turns)
            n_new_turns += max(cur.rowcount, 0)  # rows actually inserted; ignores and FTS trigger writes excluded
            n_touched += 1
            conn.execute(
                """INSERT INTO sessions (host, session_id, instance, kind, parent_session_id, title, ai_title, cwd,
                     git_branch, model, cost_usd, lines_added, lines_removed, path, size, mtime, ingested_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(host, session_id) DO UPDATE SET instance=excluded.instance, title=excluded.title,
                     ai_title=excluded.ai_title, cwd=excluded.cwd, git_branch=excluded.git_branch, model=excluded.model,
                     cost_usd=excluded.cost_usd, lines_added=excluded.lines_added, lines_removed=excluded.lines_removed,
                     path=excluded.path, size=excluded.size, mtime=excluded.mtime, ingested_at=excluded.ingested_at""",
                (host, sid, instance, kind, parent, meta.get("title"), meta.get("ai_title"), meta.get("cwd"),
                 meta.get("git_branch"), meta.get("model"), meta.get("cost_usd"), meta.get("lines_added"),
                 meta.get("lines_removed"), rel, st.st_size, st.st_mtime, now))
            conn.execute(
                """UPDATE sessions SET
                     first_ts=(SELECT MIN(ts) FROM turns WHERE host=? AND session_id=?),
                     last_ts=(SELECT MAX(ts) FROM turns WHERE host=? AND session_id=?),
                     n_prompts=(SELECT COUNT(*) FROM turns WHERE host=? AND session_id=? AND role='user'),
                     n_replies=(SELECT COUNT(*) FROM turns WHERE host=? AND session_id=? AND role='assistant' AND text IS NOT NULL),
                     n_tools=(SELECT COALESCE(SUM(json_array_length(tools)),0) FROM turns WHERE host=? AND session_id=? AND tools IS NOT NULL)
                   WHERE host=? AND session_id=?""",
                (host, sid) * 6)
            conn.execute("INSERT OR REPLACE INTO ingest_state VALUES (?,?,?,?,?,?,?)",
                         (host, rel, sid, st.st_size, st.st_mtime, new_offset, last_mid))
            conn.commit()
    conn.commit()
    conn.close()
    print(f"{host}: {n_files} session files seen, {n_touched} (re)loaded, {n_new_turns} turns added -> {args.db}")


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
        for t in TABLES_MERGE_IGNORE:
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
