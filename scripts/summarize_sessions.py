#!/usr/bin/env python3
# summarize_sessions.py — write a point-in-time report of what the sandboxes
# have been doing, from the session database. Stdlib only.
#
#   scripts/summarize_sessions.py hourly    # what is active right now
#   scripts/summarize_sessions.py daily     # per-session work over 24h
#   scripts/summarize_sessions.py weekly    # per-instance roll-up over 7d
#   scripts/summarize_sessions.py daily --db SESSION_DB/all.db   # across all hosts
#   scripts/summarize_sessions.py daily --stdout                 # don't write a file
#
# Output goes to SESSION_SUMMARIES/YYYYMMDD_HHMMSS_<kind>.md — generation time,
# UTC, so plain lexical sort is oldest-to-newest. The same text is stored in the
# db's `summaries` table keyed by (host, kind, period_start), so a later pass can
# read them back without re-walking the files.
#
# MECHANICAL: no model is called. The "summary of the work" is the operator's own
# prompts, listed back with counts — which is both free and the most faithful
# description of what was asked for. The `summaries.model` column records
# 'mechanical' so an LLM pass added later can be told apart and can consume these
# rows as its input (summarise the dailies, not the raw transcripts).
#
# Timezone: the db stores UTC, hosts sit in different zones, so windows and
# filenames are UTC. Each report states its window in UTC and in the local time
# of the machine that generated it.
import argparse
import datetime as dt
import os
import sqlite3
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UTC = dt.timezone.utc
WINDOWS = {"hourly": dt.timedelta(hours=1), "daily": dt.timedelta(days=1), "weekly": dt.timedelta(days=7)}
EXACT = ("message_id", "session_start")


def fmt_age(then, now):
    s = int((now - then).total_seconds())
    if s < 90:
        return f"{s}s ago"
    if s < 5400:
        return f"{s // 60}m ago"
    if s < 172800:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"


def parse_ts(t):
    return dt.datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC) if t else None


def one_line(t, n):
    t = " ".join((t or "").split())
    return t if len(t) <= n else t[: n - 1] + "…"


def sessions_in(conn, since, until):
    """Sessions with at least one turn in the window, newest activity first."""
    return conn.execute(
        """SELECT s.host, s.instance, s.session_id, COALESCE(s.title, s.ai_title, '(untitled)'),
                  s.last_ts, s.cost_usd, s.lines_added, s.lines_removed, s.git_branch, s.model,
                  (SELECT COUNT(*) FROM turns t WHERE t.host=s.host AND t.session_id=s.session_id
                     AND t.role='user' AND t.ts >= ? AND t.ts < ?),
                  (SELECT COUNT(*) FROM turns t WHERE t.host=s.host AND t.session_id=s.session_id
                     AND t.role='assistant' AND t.text IS NOT NULL AND t.ts >= ? AND t.ts < ?),
                  (SELECT COALESCE(SUM(json_array_length(t.tools)),0) FROM turns t WHERE t.host=s.host
                     AND t.session_id=s.session_id AND t.tools IS NOT NULL AND t.ts >= ? AND t.ts < ?),
                  (SELECT COALESCE(SUM(t.output_tokens),0) FROM turns t WHERE t.host=s.host
                     AND t.session_id=s.session_id AND t.ts >= ? AND t.ts < ?)
             FROM sessions s
            WHERE s.kind='session'
              AND EXISTS (SELECT 1 FROM turns t WHERE t.host=s.host AND t.session_id=s.session_id
                            AND t.ts >= ? AND t.ts < ?)
            ORDER BY s.last_ts DESC""",
        (since, until) * 5).fetchall()


def prompts_in(conn, host, sid, since, until, limit):
    return [r[0] for r in conn.execute(
        """SELECT text FROM turns WHERE host=? AND session_id=? AND role='user' AND ts >= ? AND ts < ?
           ORDER BY ts LIMIT ?""", (host, sid, since, until, limit))]


def last_reply(conn, host, sid, since, until):
    r = conn.execute(
        """SELECT text FROM turns WHERE host=? AND session_id=? AND role='assistant' AND text IS NOT NULL
             AND ts >= ? AND ts < ? ORDER BY ts DESC LIMIT 1""", (host, sid, since, until)).fetchone()
    return r[0] if r else None


def accounts_in(conn, since, until):
    return conn.execute(
        """SELECT COALESCE(account_key, '(unattributed)'),
                  SUM(account_source IN ('message_id','session_start')), COUNT(*)
             FROM turns WHERE ts >= ? AND ts < ? GROUP BY 1 ORDER BY 3 DESC""", (since, until)).fetchall()


def render(conn, kind, since_dt, now, multi_host):
    since, until = since_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), now.strftime("%Y-%m-%dT%H:%M:%SZ")
    rows = sessions_in(conn, since, until)
    local = now.astimezone()
    out = [f"# {kind} session report",
           f"window {since} → {until} (UTC)",
           f"generated {local:%Y-%m-%d %H:%M %Z} on {os.uname().nodename}",
           ""]
    if not rows:
        out += ["No session activity in this window.", ""]
        return "\n".join(out)

    tot_p = sum(r[10] for r in rows)
    tot_r = sum(r[11] for r in rows)
    tot_t = sum(r[12] for r in rows)
    hosts = sorted({r[0] for r in rows})
    insts = sorted({r[1] for r in rows})
    out.append(f"{len(rows)} session(s) · {len(insts)} instance(s)"
               + (f" · {len(hosts)} host(s)" if multi_host else "")
               + f" · {tot_p} prompts · {tot_r} replies · {tot_t} tool calls")
    out.append("")

    if kind == "hourly":
        # A standing "what is running" table: one row per session, newest first.
        out.append("| last activity | " + ("host | " if multi_host else "") + "instance | session | prompts | tools | latest prompt |")
        out.append("|---|" + ("---|" if multi_host else "") + "---|---|--:|--:|---|")
        for host, inst, sid, title, last_ts, _c, _la, _lr, _br, _m, np_, nr, nt, _tok in rows:
            latest = prompts_in(conn, host, sid, since, until, 99)
            cell = one_line(latest[-1], 70) if latest else "(no new prompt)"
            out.append(f"| {fmt_age(parse_ts(last_ts), now)} | " + (f"{host} | " if multi_host else "")
                       + f"{inst} | {one_line(title, 28)} | {np_} | {nt} | {cell} |")
        out.append("")
        return "\n".join(out)

    # daily / weekly: the prompts themselves are the description of the work.
    per_prompt = 12 if kind == "daily" else 6
    by_instance = {}
    for r in rows:
        by_instance.setdefault((r[0], r[1]), []).append(r)
    for (host, inst), group in sorted(by_instance.items(), key=lambda kv: max(x[4] for x in kv[1]), reverse=True):
        head = f"## {inst}" + (f"  ({host})" if multi_host else "")
        gp = sum(x[10] for x in group)
        gt = sum(x[12] for x in group)
        gtok = sum(x[13] for x in group)
        out.append(f"{head} — {len(group)} session(s), {gp} prompts, {gt} tool calls, {gtok:,} output tokens")
        # Only window-scoped figures here. `sessions.cost_usd` and the line counts are
        # whole-session lifetime totals, so showing them inside a 24h window would
        # attribute a month of work to one day. Tokens are per turn, so they window.
        for host_, inst_, sid, title, last_ts, _c, _la, _lr, branch, model, np_, nr, nt, tok in group:
            bits = [f"{np_} prompts", f"{nr} replies", f"{nt} tools", f"{tok:,} out-tok"]
            if branch and branch not in ("HEAD", "main", "master"):
                bits.append(f"branch {branch}")
            out.append(f"\n### {title}  [{sid[:8]}]  last {fmt_age(parse_ts(last_ts), now)}  · " + " · ".join(bits))
            ps = prompts_in(conn, host_, sid, since, until, per_prompt + 1)
            for p in ps[:per_prompt]:
                out.append(f"  - {one_line(p, 170)}")
            if len(ps) > per_prompt:
                extra = conn.execute("SELECT COUNT(*) FROM turns WHERE host=? AND session_id=? AND role='user'"
                                     " AND ts >= ? AND ts < ?", (host_, sid, since, until)).fetchone()[0]
                out.append(f"  - … {extra - per_prompt} more prompt(s)")
            lr_txt = last_reply(conn, host_, sid, since, until)
            if lr_txt:
                out.append(f"  → {one_line(lr_txt, 200)}")
        out.append("")

    accts = accounts_in(conn, since, until)
    if accts:
        out.append("## accounts in this window")
        out.append("| account | turns | exactly attributed |")
        out.append("|---|--:|--:|")
        for key, exact, total in accts:
            out.append(f"| {key} | {total} | {exact or 0} |")
        out.append("")
    idle = conn.execute("SELECT DISTINCT instance FROM sessions WHERE instance NOT IN "
                        "(SELECT DISTINCT instance FROM sessions s WHERE EXISTS "
                        "(SELECT 1 FROM turns t WHERE t.host=s.host AND t.session_id=s.session_id "
                        "AND t.ts >= ? AND t.ts < ?)) ORDER BY 1", (since, until)).fetchall()
    if idle:
        out.append("idle this window: " + ", ".join(i[0] for i in idle))
        out.append("")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description="Mechanical session reports from the session database")
    ap.add_argument("kind", choices=sorted(WINDOWS))
    ap.add_argument("--db", default=None, help="default: SESSION_DB/all.db if it exists, else sessions.db")
    ap.add_argument("--out-dir", default=os.path.join(ROOT, "SESSION_SUMMARIES"))
    ap.add_argument("--window", help="override the window, e.g. 6h, 3d")
    ap.add_argument("--stdout", action="store_true", help="print instead of writing a file")
    a = ap.parse_args()

    if a.db is None:
        allp, one = os.path.join(ROOT, "SESSION_DB", "all.db"), os.path.join(ROOT, "SESSION_DB", "sessions.db")
        a.db = allp if os.path.exists(allp) else one
    if not os.path.exists(a.db):
        sys.exit(f"no database at {a.db} — run scripts/sessions_db.py ingest first")

    delta = WINDOWS[a.kind]
    if a.window:
        n, unit = int(a.window[:-1]), a.window[-1]
        delta = {"h": dt.timedelta(hours=n), "d": dt.timedelta(days=n), "w": dt.timedelta(weeks=n)}[unit]

    now = dt.datetime.now(UTC).replace(microsecond=0)
    since = now - delta
    conn = sqlite3.connect(f"file:{a.db}?mode=ro", uri=True)
    hosts = [r[0] for r in conn.execute("SELECT host FROM hosts ORDER BY host")]
    text = render(conn, a.kind, since, now, multi_host=len(hosts) > 1)
    conn.close()

    if a.stdout:
        print(text)
        return
    os.makedirs(a.out_dir, exist_ok=True)
    path = os.path.join(a.out_dir, f"{now:%Y%m%d_%H%M%S}_{a.kind}.md")
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    # Record it alongside the data, so a later LLM pass can read the dailies back.
    try:
        w = sqlite3.connect(a.db)
        w.execute("""INSERT INTO summaries (host, kind, period_start, period_end, generated_at, model, text)
                     VALUES (?,?,?,?,?,'mechanical',?)
                     ON CONFLICT(host, kind, period_start) DO UPDATE SET
                       period_end=excluded.period_end, generated_at=excluded.generated_at,
                       model=excluded.model, text=excluded.text""",
                  ("(all)" if len(hosts) > 1 else (hosts[0] if hosts else "(none)"), a.kind,
                   since.strftime("%Y-%m-%dT%H:%M:%SZ"), now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                   now.strftime("%Y-%m-%dT%H:%M:%SZ"), text))
        w.commit()
        w.close()
    except sqlite3.OperationalError as e:
        print(f"warning: could not record the summary in the db ({e})", file=sys.stderr)
    print(path)


if __name__ == "__main__":
    main()
