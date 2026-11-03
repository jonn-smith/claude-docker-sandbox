#!/usr/bin/env python3
# activity_digest.py — one report over every sandbox's Claude Code sessions:
# what was asked, how much got done, per instance, for a time window. Runs
# on the HOST (sessions live under this repo), stdlib only, meant for cron.
#
#   scripts/activity_digest.py                       # last 24h, to stdout
#   scripts/activity_digest.py --since 7d            # 1d / 7d / 30d / 12h / 2026-10-01
#   scripts/activity_digest.py --since 1d --mail you@example.com
#   scripts/activity_digest.py --since 1d --backup SESSION_BACKUPS
#   scripts/activity_digest.py --since 3650d --backup SESSION_BACKUPS --no-digest   # backfill
#
# Sources (relative to the repo root, override with --root):
#   persistent-states/<INSTANCE>/.claude/projects/*/<uuid>.jsonl
#   claude-sandbox-shared/.claude/projects/*/<uuid>.jsonl      -> instance "shared"
# Only top-level session files; subagent shards (deeper dirs) are counted,
# not read. A file whose mtime predates the window is skipped unread.
#
# Digest = per instance, per session touched in the window: title, prompt /
# response / tool-call counts, the prompts themselves (truncated), the last
# reply. Mechanical, no LLM: the prompts are the summary.
#
# Backup = --backup DIR writes DIR/<instance>/<session-id>.md holding every
# human prompt and every assistant text block of that session (whole session,
# not just the window), tool calls as one-line markers. Re-runs overwrite, so
# a growing session stays current and a frozen one is written once.
#
# Mail goes through SMTP on --smtp-host (default 127.0.0.1:25 = host postfix
# set up by setup_host.sh). --dry-run prints the message instead of sending.
#
# ponytail: single file, no deps, linear scan. If the session corpus grows
# past ~GBs, add an mtime index; today a 30d run is seconds.
import argparse
import datetime as dt
import glob
import json
import os
import re
import smtplib
import socket
import sys
from collections import Counter, defaultdict
from email.message import EmailMessage

ROOT_DEFAULT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
UTC = dt.timezone.utc


def parse_since(s: str, now: dt.datetime) -> dt.datetime:
    m = re.fullmatch(r"(\d+)([hdw])", s)
    if m:
        n, unit = int(m.group(1)), m.group(2)
        delta = {"h": dt.timedelta(hours=n), "d": dt.timedelta(days=n), "w": dt.timedelta(weeks=n)}[unit]
        return now - delta
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def ts(rec):
    t = rec.get("timestamp")
    if not t:
        return None
    try:
        return dt.datetime.fromisoformat(t.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None


def text_blocks(content):
    """Human/assistant prose only. Strings pass through; lists keep type=text."""
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"]
    return []


def tool_uses(content):
    if not isinstance(content, list):
        return []
    return [b.get("name", "?") for b in content if isinstance(b, dict) and b.get("type") == "tool_use"]


def is_noise_prompt(t: str) -> bool:
    t = t.lstrip()
    # <command-name>, <local-command-stdout>, <system-reminder>, hook wrappers,
    # and the CLI's own "[Request interrupted by user]" placeholder.
    return not t or t.startswith("<") or t.startswith("[Request interrupted")


def one_line(t: str, n: int) -> str:
    t = " ".join(t.split())
    return t if len(t) <= n else t[: n - 1] + "…"


def session_files(root):
    pats = [
        (os.path.join(root, "persistent-states", "*", ".claude", "projects", "*", "*.jsonl"), None),
        (os.path.join(root, "claude-sandbox-shared", ".claude", "projects", "*", "*.jsonl"), "shared"),
    ]
    for pat, fixed in pats:
        for f in glob.glob(pat):
            inst = fixed or f.split(os.sep + "persistent-states" + os.sep, 1)[1].split(os.sep, 1)[0]
            yield inst, f


def shard_count(root, since_epoch):
    n = 0
    for pat in (
        os.path.join(root, "persistent-states", "*", ".claude", "projects", "*", "*", "**", "*.jsonl"),
        os.path.join(root, "claude-sandbox-shared", ".claude", "projects", "*", "*", "**", "*.jsonl"),
    ):
        n += sum(1 for f in glob.glob(pat, recursive=True) if os.path.getmtime(f) >= since_epoch)
    return n


def read_session(path, since):
    """Returns dict or None if nothing in-window. Always collects the full
    transcript (for --backup); window stats are computed alongside."""
    s = {
        "id": os.path.splitext(os.path.basename(path))[0],
        "title": None, "ai_title": None, "cwd": None, "branch": None, "model": None,
        "first": None, "last": None,
        "prompts": [], "responses": 0, "tools": Counter(), "last_reply": "",
        "cost": None, "lines": None,
        "transcript": [],  # (when, role, text, tools)
        "in_window": False,
    }
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            typ = rec.get("type")
            if typ == "custom-title":
                s["title"] = rec.get("customTitle") or s["title"]
                continue
            if typ == "ai-title":
                s["ai_title"] = rec.get("aiTitle") or s["ai_title"]
                continue
            if typ == "cost-state":
                s["cost"] = rec.get("totalCostUSD")
                s["lines"] = (rec.get("totalLinesAdded"), rec.get("totalLinesRemoved"))
                continue
            if typ not in ("user", "assistant"):
                continue
            if rec.get("isSidechain") or rec.get("isMeta") or rec.get("isCompactSummary"):
                continue
            when = ts(rec)
            if when is None:
                continue
            msg = rec.get("message") or {}
            s["cwd"] = s["cwd"] or rec.get("cwd")
            s["branch"] = s["branch"] or rec.get("gitBranch")
            texts = [t for t in text_blocks(msg.get("content")) if t.strip()]
            tools = tool_uses(msg.get("content")) if typ == "assistant" else []
            if typ == "user":
                texts = [t for t in texts if not is_noise_prompt(t)]
                if not texts:
                    continue  # tool_result carrier or command wrapper
            else:
                s["model"] = msg.get("model") or s["model"]
                if not texts and not tools:
                    continue  # thinking-only block
            s["transcript"].append((when, typ, "\n\n".join(texts), tools))
            if when < since:
                continue
            s["in_window"] = True
            s["first"] = min(s["first"], when) if s["first"] else when
            s["last"] = max(s["last"], when) if s["last"] else when
            if typ == "user":
                s["prompts"].extend(texts)
            else:
                if texts:
                    s["responses"] += 1
                    s["last_reply"] = texts[-1]
                s["tools"].update(tools)
    return s if s["in_window"] else None


def fmt_tools(c: Counter, top=4):
    if not c:
        return "no tool calls"
    parts = [f"{k}×{v}" for k, v in c.most_common(top)]
    more = len(c) - top
    return f"{sum(c.values())} tool calls ({', '.join(parts)}{', …' if more > 0 else ''})"


def render_digest(by_inst, idle, shards, since, now, label, max_prompts, host):
    sessions = [s for ss in by_inst.values() for s in ss]
    n_prompts = sum(len(s["prompts"]) for s in sessions)
    n_resp = sum(s["responses"] for s in sessions)
    n_tools = sum(sum(s["tools"].values()) for s in sessions)
    out = []
    out.append(f"# claude-sandbox activity digest — {label}")
    out.append(f"host {host} · window {since:%Y-%m-%d %H:%M}Z → {now:%Y-%m-%d %H:%M}Z")
    out.append(
        f"{len(by_inst)} instance(s) active · {len(sessions)} session(s) · "
        f"{n_prompts} prompts · {n_resp} replies · {n_tools} tool calls · {shards} subagent shard(s) touched"
    )
    if idle:
        out.append(f"idle: {', '.join(sorted(idle))}")
    for inst, ss in sorted(by_inst.items(), key=lambda kv: max(s["last"] for s in kv[1]), reverse=True):
        out.append("")
        out.append(f"## {inst}  ({len(ss)} session(s))")
        for s in sorted(ss, key=lambda s: s["last"], reverse=True):
            title = s["title"] or s["ai_title"] or "(untitled)"
            span = f"{s['first']:%m-%d %H:%M}→{s['last']:%m-%d %H:%M}Z"
            extra = []
            if s["branch"] and s["branch"] not in ("HEAD", "main", "master"):
                extra.append(f"branch {s['branch']}")
            if s["lines"] and any(s["lines"]):
                extra.append(f"+{s['lines'][0]}/-{s['lines'][1]} lines")
            if s["cost"]:
                extra.append(f"${s['cost']:.2f}")
            out.append(
                f"### {title}  [{s['id'][:8]}]  {span}  · {len(s['prompts'])} prompts · "
                f"{s['responses']} replies · {fmt_tools(s['tools'])}"
                + (f" · {' · '.join(extra)}" if extra else "")
            )
            for p in s["prompts"][:max_prompts]:
                out.append(f"  > {one_line(p, 180)}")
            if len(s["prompts"]) > max_prompts:
                out.append(f"  > … {len(s['prompts']) - max_prompts} more prompt(s)")
            if s["last_reply"]:
                out.append(f"  ← {one_line(s['last_reply'], 240)}")
    out.append("")
    out.append("— generated by scripts/activity_digest.py")
    return "\n".join(out)


def write_backup(backup_dir, inst, s):
    d = os.path.join(backup_dir, inst)
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{s['id']}.md")
    title = s["title"] or s["ai_title"] or "(untitled)"
    lines = [
        f"# {title}",
        f"instance: {inst} · session: {s['id']} · cwd: {s['cwd']} · branch: {s['branch']} · model: {s['model']}",
        f"messages: {len(s['transcript'])} · exported: {dt.datetime.now(UTC):%Y-%m-%dT%H:%MZ}",
        "",
    ]
    # Tool-only assistant turns are folded into the next spoken reply (or
    # flushed before the next prompt), so a transcript reads prompt / reply
    # rather than prompt / [Bash] / [Bash] / [Read] / reply.
    pending = Counter()

    def tools_line(c):
        return "_[tools: " + ", ".join(f"{k}×{v}" for k, v in c.most_common()) + "]_"

    for when, role, text, tools in s["transcript"]:
        if role == "assistant" and not text:
            pending.update(tools)
            continue
        if role == "user" and pending:
            lines.append(tools_line(pending))
            lines.append("")
            pending = Counter()
        who = "USER" if role == "user" else "CLAUDE"
        lines.append(f"### {who} {when:%Y-%m-%dT%H:%M:%SZ}")
        lines.append(text)
        pending.update(tools)
        if role == "assistant" and pending:
            lines.append(tools_line(pending))
            pending = Counter()
        lines.append("")
    if pending:
        lines.append(tools_line(pending))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write("\n".join(lines))
    os.replace(tmp, path)
    return path


def send_mail(body, subject, to, sender, host, port, dry_run):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to
    msg.set_content(body)
    if dry_run:
        sys.stdout.write(msg.as_string())
        return
    with smtplib.SMTP(host, port, timeout=30) as smtp:
        smtp.send_message(msg)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--since", default="1d", help="1d, 7d, 30d, 12h, 2w, or ISO date/datetime (UTC)")
    ap.add_argument("--root", default=ROOT_DEFAULT, help="repo root (default: parent of scripts/)")
    ap.add_argument("--max-prompts", type=int, default=8, help="prompts listed per session")
    ap.add_argument("--mail", metavar="TO", help="email the digest instead of printing it")
    ap.add_argument("--from", dest="sender", default=None, help="From address (default claude-sandbox-digest@<fqdn>)")
    ap.add_argument("--smtp-host", default="127.0.0.1")
    ap.add_argument("--smtp-port", type=int, default=25)
    ap.add_argument("--dry-run", action="store_true", help="with --mail: print the RFC822 message, send nothing")
    ap.add_argument("--backup", metavar="DIR", help="also write per-session markdown transcripts under DIR")
    ap.add_argument("--no-digest", action="store_true", help="skip the digest (backup only)")
    a = ap.parse_args()

    now = dt.datetime.now(UTC)
    try:
        since = parse_since(a.since, now)
    except ValueError:
        ap.error(f"--since: expected 1d / 7d / 12h / 2w or an ISO date, got {a.since!r}")
    label = a.since if re.fullmatch(r"\d+[hdw]", a.since) else f"since {a.since}"
    host = socket.getfqdn()

    by_inst = defaultdict(list)
    seen_inst = set()
    for inst, f in session_files(a.root):
        seen_inst.add(inst)
        if os.path.getmtime(f) < since.timestamp():
            continue
        s = read_session(f, since)
        if s:
            by_inst[inst].append(s)
    idle = seen_inst - set(by_inst)
    shards = shard_count(a.root, since.timestamp())

    written = 0
    if a.backup:
        for inst, ss in by_inst.items():
            for s in ss:
                write_backup(a.backup, inst, s)
                written += 1

    if a.no_digest:
        print(f"backup: {written} session(s) written under {a.backup}", file=sys.stderr)
        return

    body = render_digest(by_inst, idle, shards, since, now, label, a.max_prompts, host)
    if a.backup:
        body += f"\nbackup: {written} session transcript(s) refreshed under {os.path.abspath(a.backup)}\n"

    if a.mail:
        n_sess = sum(len(v) for v in by_inst.values())
        n_prompts = sum(len(s["prompts"]) for ss in by_inst.values() for s in ss)
        subject = f"[claude-sandbox] {label} digest - {host.split('.')[0]}: {n_sess} sessions, {n_prompts} prompts"
        sender = a.sender or f"claude-sandbox-digest@{host}"
        send_mail(body, subject, a.mail, sender, a.smtp_host, a.smtp_port, a.dry_run)
    else:
        print(body)


if __name__ == "__main__":
    main()
