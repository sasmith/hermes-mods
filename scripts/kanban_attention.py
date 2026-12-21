#!/usr/bin/env python3
"""Which Kanban cards wait on a human, on this host's board (and a remote one), from the board DB.

One engine for four jobs (stdlib only; read-only on the board except `attend`):

  scan     JSON of every live card + the attention items + recent crashed/gave_up events.
           Remote-board watchers run this over ssh (`ssh host python3 .../kanban_attention.py scan`).
  waiting  The "waiting on you" list, oldest first, with how long each card has waited, the
           one-line ask and the command that answers it. Merges other boards with
           `--remote ssh-host` (runs `scan` there) and/or `--snapshot file.json` (a scan saved
           earlier, e.g. pushed by the other host). Prints nothing when nothing waits.
  notify   For a no-agent cron that delivers stdout (e.g. to a Slack DM): one message per card that
           newly needs a human (blocked needs_input/capability, review, gave_up, human triage,
           scheduled with a human ask). State in --state; silent when nothing is new.
  attend   Mechanical recoveries only (no LLM, for a 15-min cron): re-queue cards that gave up on a
           provider/credential error once `--probe-cmd` succeeds, and `scheduled` cards whose wake
           time passed or whose wake cron is gone. Never touches needs_input/capability cards or
           running ones; at most --cap actions per card per 24 h; every action leaves a comment.

What counts as waiting (beyond hands_digest.py's status='blocked' filter):
  * blocked with kind needs_input/capability, or created blocked with no kind (initial_status)
  * blocked after `gave_up` (the dispatcher's give-up; block_kind stays NULL)
  * review
  * triage whose block_loop_detected kind (or block_kind) is needs_input/capability
  * scheduled with a human block_kind (an ask parked as scheduled)
  * scheduled with no live wake: wake time passed, or its cron ids/scripts no longer exist, or no wake
    at all after --no-wake-grace minutes

Origin chat: a line `ORIGIN-CHAT: <platform>:<chat id>` in the card body or any comment (last one wins).
Sessions write it when they file a card on another host's board, so that host's watcher can route
the card's notices back to the chat that filed it.
"""
from __future__ import annotations

import argparse
import datetime as dt
import importlib.util
import json
import os
import re
import shlex
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

HUMAN_KINDS = {"needs_input", "capability"}
MIRROR_RE = re.compile(r"(?m)^MIRROR-OF:\s*(\S+)|^Mirror of \w+ board card (t_\w+)")  # watcher mirror cards
ORIGIN_RE = re.compile(r"(?im)^[ \t>*_`-]*ORIGIN-CHAT:\s*([A-Za-z_][\w-]*):(\S+?)[`*_]*\s*$")
CRON_ID_RE = re.compile(r"(?<![0-9a-f])([0-9a-f]{12})(?![0-9a-f])")
SCRIPT_RE = re.compile(r"([\w.-]+\.(?:sh|py))\b")
ISO_RE = re.compile(r"(?:SCHEDULED_UNTIL=|wake[_ ]at[=: ]+|until )(\d{4}-\d{2}-\d{2}[T ]\d{1,2}:\d{2}(?::\d{2})?(?:Z|[+-]\d{2}:?\d{2})?)", re.I)
PROVIDER_RE = re.compile(r"terminal provider|exit 78|exit code 78|rejected (this profile's|your) (credential|api key)|"
                         r"credential pool|oauth access token has expired|no available entries", re.I)
NOTIFY_KINDS = {"blocked", "review", "gave_up", "triage", "scheduled_ask"}
HD_PATH = Path(__file__).resolve().parents[1] / "skills/devops/kanban-hands-digest/scripts/hands_digest.py"


# ---------------------------------------------------------------- helpers

def _hd():
    """hands_digest.py from the same repo (ask extraction, read-only open); None if missing."""
    if not HD_PATH.exists():
        return None
    spec = importlib.util.spec_from_file_location("hands_digest", HD_PATH)
    if spec is None or spec.loader is None:
        return None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


HD = _hd()


def clip(s: str, n: int) -> str:
    s = re.sub(r"\s+", " ", s or "").strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def one_line_ask(reason: str, n: int = 220) -> str:
    reason = reason or ""
    if HD:
        st = HD.parse_structured(reason)
        if st.get("actions"):
            return clip("; ".join(st["actions"]), n)
        action, _ = HD.summarize_action(reason, 10_000)
        return clip(action, n)
    return clip(reason, n)


def parse_origin(*texts: str):
    """Last `ORIGIN-CHAT: platform:chat_id` line across texts (body first, then comments)."""
    found = None
    for t in texts:
        for m in ORIGIN_RE.finditer(t or ""):
            found = (m.group(1).lower(), m.group(2))
    return found


def fmt_age(seconds: float) -> str:
    s = max(0, int(seconds))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def _ro(path: Path) -> sqlite3.Connection:
    if HD:
        return HD._ro(path)
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15)
    con.row_factory = sqlite3.Row
    return con


def _payload(raw):
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


# ---------------------------------------------------------------- wake liveness

def wake_context(home: Path) -> dict:
    """Live cron ids / scripts on this host: Hermes cron jobs (enabled) + the user's crontab."""
    ids, scripts = set(), set()
    try:
        d = json.load(open(home / "cron" / "jobs.json"))
        for j in d.get("jobs", d) if isinstance(d, dict) else d:
            if not j.get("enabled", True) or j.get("state") in ("completed", "removed"):
                continue
            if j.get("id"):
                ids.add(j["id"])
            if j.get("script"):
                scripts.add(Path(j["script"]).name)
    except (OSError, ValueError):
        pass
    try:
        tab = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        tab = ""
    for ln in tab.splitlines():
        if ln.strip() and not ln.lstrip().startswith("#"):
            scripts.update(SCRIPT_RE.findall(ln))
    return {"cron_ids": ids, "scripts": scripts}


def parse_iso(s: str):
    s = s.strip().replace(" ", "T")
    try:
        d = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.timestamp()


def wake_state(reason: str, scheduled_until, scheduled_at: float, now: float, ctx: dict,
               grace_s: int = 600, no_wake_grace_s: int = 1800) -> tuple[str, str]:
    """-> (state, detail); state in live | passed | gone | none | pending (too new to judge)."""
    reason = reason or ""
    wake_at = float(scheduled_until) if scheduled_until else None
    if wake_at is None:
        m = ISO_RE.search(reason)
        wake_at = parse_iso(m.group(1)) if m else None
    if wake_at is not None:
        if now < wake_at + grace_s:
            return "live", f"wake at {dt.datetime.fromtimestamp(wake_at, dt.timezone.utc):%Y-%m-%d %H:%MZ}"
        return "passed", f"wake time {dt.datetime.fromtimestamp(wake_at, dt.timezone.utc):%Y-%m-%d %H:%MZ} passed {fmt_age(now - wake_at)} ago"
    ids = set(CRON_ID_RE.findall(reason))
    scripts = set(SCRIPT_RE.findall(reason))
    if ids or scripts:
        live = (ids & ctx.get("cron_ids", set())) | (scripts & ctx.get("scripts", set()))
        if live:
            return "live", "wake cron " + ", ".join(sorted(live))
        if now - scheduled_at < grace_s:
            return "pending", "wake cron not found yet"
        return "gone", "wake cron " + ", ".join(sorted(ids | scripts)) + " no longer exists"
    if now - scheduled_at < no_wake_grace_s:
        return "pending", "no wake recorded yet"
    return "none", "no wake time or wake cron recorded"


# ---------------------------------------------------------------- scanning one board

def scan_board(path: Path, *, board="default", host="", now=None, ctx=None, since_event=0,
               with_cards=True, no_wake_grace_s=1800) -> dict:
    now = now or time.time()
    ctx = ctx or {"cron_ids": set(), "scripts": set()}
    con = _ro(path)
    try:
        cols = {r[1] for r in con.execute("pragma table_info(tasks)")}
        su = "scheduled_until" if "scheduled_until" in cols else "NULL as scheduled_until"
        rows = con.execute(f"select id, title, body, status, block_kind, created_at, assignee, {su} "
                           "from tasks where status != 'archived'").fetchall()
        has_comments = bool(con.execute("select 1 from sqlite_master where name='task_comments'").fetchone())

        def latest(tid, *kinds):
            q = ",".join("?" * len(kinds))
            return con.execute(f"select id, kind, payload, created_at from task_events where task_id=? and kind in ({q}) "
                               "order by id desc limit 1", (tid, *kinds)).fetchone()

        def comments(tid):
            if not has_comments:
                return []
            return [r[0] for r in con.execute("select body from task_comments where task_id=? order by id", (tid,))]

        cards, items = [], []
        for r in rows:
            tid, st = r["id"], r["status"]
            body = r["body"] or ""
            cmts = comments(tid) if (st != "done" or with_cards) else []
            origin = parse_origin(body, *cmts)
            card = {"id": tid, "title": r["title"], "status": st, "assignee": r["assignee"],
                    "origin": list(origin) if origin else None, "created_at": r["created_at"]}
            if st in ("done", "review"):
                run = con.execute("select summary from task_runs where task_id=? and summary is not null and summary != '' "
                                  "order by id desc limit 1", (tid,)).fetchone()
                card["summary"] = (run[0] if run else "") or ""
            item = _attention(con, latest, r, body, cmts, now, ctx, no_wake_grace_s)
            mm = MIRROR_RE.search(body)
            if mm:
                card["mirror_of"] = mm.group(1) or mm.group(2)
            if item:
                item.update({"id": tid, "board": board, "host": host, "title": r["title"], "status": st,
                             "origin": card["origin"], "mirror_of": card.get("mirror_of")})
                items.append(item)
                card["attention"] = item["kind"]
            if with_cards:
                cards.append(card)
        events = []
        for e in con.execute("select id, task_id, kind, payload, created_at from task_events "
                             "where id > ? and kind in ('crashed','gave_up') order by id", (since_event,)):
            p = _payload(e["payload"])
            if e["kind"] == "gave_up":
                text = f"gave up after {p.get('failures', '?')} failure(s): {clip(p.get('error', ''), 300)}"
            else:
                text = (f"worker crashed ({p.get('exit_kind', '?')}, exit {p.get('exit_code', '?')}): "
                        f"{clip(p.get('worker_output', ''), 300)}")
            events.append({"event_id": e["id"], "task_id": e["task_id"], "kind": e["kind"],
                           "created_at": e["created_at"], "text": text,
                           "provider": bool(PROVIDER_RE.search(e["payload"] or ""))})
        max_ev = con.execute("select coalesce(max(id), 0) from task_events").fetchone()[0]
    finally:
        con.close()
    return {"host": host, "board": board, "generated_at": now, "cards": cards, "attention": items,
            "events": events, "max_event_id": max_ev}


def _attention(con, latest, r, body, cmts, now, ctx, no_wake_grace_s):
    st, tid = r["status"], r["id"]
    bk = r["block_kind"]
    if st == "blocked":
        b = latest(tid, "blocked")
        g = latest(tid, "gave_up")
        if g and (not b or g["id"] > b["id"]):
            p = _payload(g["payload"])
            err = p.get("error", "")
            return {"kind": "gave_up", "since": g["created_at"], "human": True, "block_kind": bk,
                    "provider": bool(PROVIDER_RE.search(g["payload"] or "")),
                    "ask": "Gave up: " + clip(err, 200)}
        p = _payload(b["payload"]) if b else {}
        kind = p.get("kind") or bk
        reason = p.get("reason") or ""
        initial = (not b) or reason == "initial_status"
        if initial:
            reason = HD.initial_reason(body) if HD else body
        human = kind in HUMAN_KINDS or (initial and not kind)
        return {"kind": "blocked", "since": b["created_at"] if b else r["created_at"], "human": human,
                "block_kind": kind or ("initial" if initial else None), "ask": one_line_ask(reason),
                "reason": clip(reason, 1500)}
    if st == "review":
        e = latest(tid, "review_requested")
        summ = _payload(e["payload"]).get("summary", "") if e else ""
        return {"kind": "review", "since": e["created_at"] if e else r["created_at"], "human": True,
                "block_kind": None, "ask": "Review: " + clip((summ or "").strip().split("\n")[0], 200)}
    if st == "triage":
        e = latest(tid, "block_loop_detected")
        p = _payload(e["payload"]) if e else {}
        kind = p.get("kind") or bk
        human = kind in HUMAN_KINDS
        return {"kind": "triage", "since": e["created_at"] if e else r["created_at"], "human": human,
                "block_kind": kind, "ask": one_line_ask(p.get("reason", "")) if e else "In triage (no block loop)",
                "reason": clip(p.get("reason", ""), 1500)}
    if st == "scheduled":
        e = latest(tid, "scheduled", "continued")
        p = _payload(e["payload"]) if e else {}
        reason = p.get("reason") or ""
        since = e["created_at"] if e else r["created_at"]
        if bk in HUMAN_KINDS:
            return {"kind": "scheduled_ask", "since": since, "human": True, "block_kind": bk,
                    "ask": one_line_ask(reason)}
        scheduled_until = r["scheduled_until"] or p.get("wake_at") or p.get("until")
        if isinstance(scheduled_until, str):
            scheduled_until = parse_iso(scheduled_until)
        state, detail = wake_state(reason, scheduled_until, since, now, ctx, no_wake_grace_s=no_wake_grace_s)
        if state in ("passed", "gone", "none"):
            return {"kind": "scheduled_stale", "since": since, "human": False, "block_kind": bk,
                    "wake": state, "ask": f"Scheduled, {detail}: " + clip(reason, 150)}
    return None


# ---------------------------------------------------------------- answering

def hermes_cmd(item: dict, ssh_host: str | None) -> str:
    """The exact command that answers / re-queues this card."""
    tid = item["id"]
    board = f"--board {item['board']} " if item.get("board") not in (None, "", "default") else ""
    k = item["kind"]
    if k in ("blocked", "scheduled_ask"):
        cmd = f'hermes kanban {board}unblock --reason "<your answer>" {tid}'
    elif k == "review":
        cmd = f'hermes kanban {board}complete {tid} --summary "approved: <note>"'
    elif k in ("gave_up", "scheduled_stale"):
        cmd = f"hermes kanban {board}unblock {tid}"
    elif k == "triage":
        return f'tell Hermes on the Mac: "move {tid} out of triage: <your answer>" (unblock refuses triage)'
    else:
        cmd = f"hermes kanban {board}show {tid}"
    if ssh_host:
        return f"ssh {ssh_host} {shlex.quote('~/.local/bin/' + cmd)}"
    return cmd


ICON = {"blocked": "⏸", "review": "👀", "gave_up": "💥", "triage": "🔁", "scheduled_ask": "⏸",
        "scheduled_stale": "⏰"}


def item_label(item: dict) -> str:
    k = item["kind"]
    if k == "blocked":
        return f"blocked ({item.get('block_kind') or 'untyped'})"
    return {"gave_up": "gave up", "scheduled_ask": "scheduled, waiting on you",
            "scheduled_stale": "scheduled with no live wake"}.get(k) or str(k)


# ---------------------------------------------------------------- waiting list (daily)

def waiting_items(scans: list[dict]) -> list[dict]:
    out = []
    for s in scans:
        for it in s.get("attention", []):
            if it.get("mirror_of"):
                continue  # a watcher's mirror of another board's card; that board reports the card itself
            if it.get("human") or it["kind"] == "scheduled_stale":
                out.append({**it, "host": it.get("host") or s.get("host", ""),
                            "ssh": s.get("ssh"), "stale_snapshot": s.get("stale_snapshot")})
    seen, uniq = set(), []
    for it in sorted(out, key=lambda x: x["since"]):
        key = (it["host"], it["board"], it["id"])
        if key not in seen:
            seen.add(key)
            uniq.append(it)
    return uniq


def render_waiting(scans: list[dict], now=None, tzname="America/Los_Angeles", max_chars=3500) -> str:
    now = now or time.time()
    items = waiting_items(scans)
    if not items:
        return ""
    try:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(tzname)
    except Exception:  # pragma: no cover
        zone = dt.timezone.utc
    stamp = dt.datetime.fromtimestamp(now, zone).strftime("%a %b %-d %H:%M %Z")
    lines = [f"Waiting on you: {len(items)} card{'s' * (len(items) != 1)}, oldest {fmt_age(now - items[0]['since'])} "
             f"— {stamp}"]
    for s in scans:
        if s.get("stale_snapshot"):
            lines.append(f"(the {s.get('host') or 'other'} board list is from {fmt_age(now - s['generated_at'])} ago; "
                         f"that host is not reachable now)")
        if s.get("error"):
            lines.append(f"(could not read the {s.get('host')} board: {s['error']})")
    for n, it in enumerate(items, 1):
        where = it["host"] or "local"
        lines.append(f"{n}. {ICON.get(it['kind'], '•')} [{where}] {it['id']} · waiting {fmt_age(now - it['since'])} · "
                     f"{item_label(it)}: {clip(it['title'], 80)}")
        lines.append(f"   ask: {clip(it['ask'], 220)}")
        lines.append(f"   answer: {hermes_cmd(it, it.get('ssh'))}")
    text = "\n".join(lines) + "\n"
    if len(text) > max_chars:
        text = text[: max_chars - 40].rsplit("\n", 1)[0] + "\n… (list cut; run `waiting` for all)\n"
    return text


# ---------------------------------------------------------------- notify (new human attention)

def notify_messages(scan: dict, state: dict, ssh_host: str | None, now=None) -> tuple[list[str], dict]:
    """Messages for attention items not announced before. state: {"sent": {key: ts}}."""
    now = now or time.time()
    sent = dict(state.get("sent", {}))
    live_keys, msgs = set(), []
    for it in scan.get("attention", []):
        if it["kind"] not in NOTIFY_KINDS or not it.get("human") or it.get("mirror_of"):
            continue
        key = f"{it['board']}:{it['id']}:{it['kind']}:{it['since']}"
        live_keys.add(key)
        if key in sent:
            continue
        sent[key] = now
        host = it.get("host") or scan.get("host") or "board"
        msgs.append("\n".join([
            f"{ICON.get(it['kind'], '•')} {host} card {it['id']} needs you: {item_label(it)}",
            clip(it["title"], 150),
            f"Ask: {clip(it['ask'], 400)}",
            f"Answer: {hermes_cmd(it, ssh_host)}",
        ]))
    # forget keys of items that are no longer waiting (keeps the file small; a re-block is a new key anyway)
    sent = {k: v for k, v in sent.items() if k in live_keys or now - v < 7 * 86400}
    return msgs, {**state, "sent": sent}


# ---------------------------------------------------------------- attend (mechanical recoveries)

def attend_plan(scan: dict, state: dict, now=None, cap=2) -> list[dict]:
    """Which cards to re-queue and why. Pure: no side effects."""
    now = now or time.time()
    hist = state.get("actions", {})
    plan = []
    for it in scan.get("attention", []):
        if it.get("block_kind") in HUMAN_KINDS or it["status"] == "running":
            continue
        recent = [t for t in hist.get(it["id"], []) if now - t < 86400]
        if len(recent) >= cap:
            continue
        if it["kind"] == "gave_up" and it.get("provider") and it["status"] == "blocked":
            plan.append({"id": it["id"], "board": it["board"], "needs_probe": True,
                         "why": "gave up on a provider/credential error; the credential works again (probe passed)"})
        elif it["kind"] == "scheduled_stale" and it["status"] == "scheduled":
            plan.append({"id": it["id"], "board": it["board"], "needs_probe": False,
                         "why": f"is scheduled with no live wake ({it.get('wake')}): {clip(it['ask'], 200)}"})
    return plan


def run_attend(scan, state, hermes, probe_cmd, dry=False, cap=2, now=None, log=print):
    now = now or time.time()
    plan = attend_plan(scan, state, now, cap)
    if not plan:
        return state
    probe_ok = None
    hist = {k: [t for t in v if now - t < 86400] for k, v in state.get("actions", {}).items()}
    for p in plan:
        if p["needs_probe"]:
            if probe_ok is None:
                probe_ok = run_probe(probe_cmd) if probe_cmd else False
            if not probe_ok:
                log(f"skip {p['id']}: credential probe failed, leaving it blocked")
                continue
        note = (f"attendant (no-LLM box cron): re-queued this card because it {p['why']}. "
                f"Resume from your last comment and committed work; don't redo finished steps. "
                f"(action {len(hist.get(p['id'], [])) + 1} of max {cap} per 24 h)")
        cmd = [hermes, "kanban"] + (["--board", p["board"]] if p["board"] != "default" else []) + \
              ["unblock", "--reason", note, p["id"]]
        if dry:
            log("DRY-RUN " + " ".join(shlex.quote(c) for c in cmd))
            continue
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        ok = r.returncode == 0
        log(f"{'re-queued' if ok else 'FAILED to re-queue'} {p['id']}: {p['why']}"
            + ("" if ok else f" — {(r.stdout + r.stderr).strip()[-300:]}"))
        hist.setdefault(p["id"], []).append(now)
    return {**state, "actions": hist}


def run_probe(probe_cmd: str) -> bool:
    try:
        r = subprocess.run(probe_cmd, shell=True, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        return False
    return r.returncode == 0 and "BOX-OK" in r.stdout


# ---------------------------------------------------------------- CLI

def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def hermes_bin() -> str:
    for c in (Path.home() / ".local/bin/hermes",):
        if c.exists():
            return str(c)
    return "hermes"


def local_scan(a, with_cards=True, since_event=0) -> dict:
    home = Path(a.home).expanduser() if a.home else hermes_home()
    s = scan_board(home / "kanban.db", board="default", host=a.host_label, ctx=wake_context(home),
                   since_event=since_event, with_cards=with_cards)
    s["ssh"] = a.self_ssh
    return s


def remote_scan(ssh_host: str, label: str, script="~/code/hermes-mods/scripts/kanban_attention.py",
                timeout=60) -> dict:
    cmd = f"python3 {script} scan --no-cards --host-label {shlex.quote(label)}"
    try:
        r = subprocess.run(["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", ssh_host, cmd],
                           capture_output=True, text=True, timeout=timeout)
        if r.returncode != 0:
            return {"host": label, "attention": [], "error": (r.stderr.strip() or "ssh failed")[-200:], "ssh": ssh_host}
        s = json.loads(r.stdout)
    except (subprocess.TimeoutExpired, ValueError) as e:
        return {"host": label, "attention": [], "error": str(e)[:200], "ssh": ssh_host}
    s["ssh"] = ssh_host
    return s


def _load(path, default):
    try:
        return json.load(open(path))
    except (OSError, ValueError):
        return default


def _save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    json.dump(data, open(tmp, "w"))
    os.replace(tmp, path)


def main(argv=None):
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n")[0])
    ap.add_argument("cmd", choices=["scan", "waiting", "notify", "attend"])
    ap.add_argument("--home", help="Hermes home (default $HERMES_HOME or ~/.hermes)")
    ap.add_argument("--host-label", default=os.uname().nodename.split(".")[0], help="name shown for this board")
    ap.add_argument("--self-ssh", default=None, help="ssh target that reaches this host (used in answer commands)")
    ap.add_argument("--no-cards", action="store_true", help="scan: omit the full card list")
    ap.add_argument("--since-event", type=int, default=0, help="scan: crashed/gave_up events after this id")
    ap.add_argument("--remote", action="append", default=[], metavar="SSH[=LABEL]",
                    help="waiting: also scan this host over ssh")
    ap.add_argument("--snapshot", action="append", default=[], metavar="FILE",
                    help="waiting: also include a saved scan (JSON)")
    ap.add_argument("--stale-after", type=int, default=3 * 3600, help="snapshot age (s) shown as stale")
    ap.add_argument("--state", help="notify/attend state file")
    ap.add_argument("--probe-cmd", default=None, help="attend: shell command that prints BOX-OK when the model login works")
    ap.add_argument("--cap", type=int, default=2, help="attend: max actions per card per 24 h")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)

    if a.cmd == "scan":
        print(json.dumps(local_scan(a, with_cards=not a.no_cards, since_event=a.since_event)))
        return 0
    if a.cmd == "waiting":
        scans = [local_scan(a, with_cards=False)]
        for spec in a.remote:
            host, _, label = spec.partition("=")
            scans.append(remote_scan(host, label or host.split("@")[-1]))
        for f in a.snapshot:
            s = _load(f, None)
            if s:
                s["stale_snapshot"] = time.time() - s.get("generated_at", 0) > a.stale_after
                scans.append(s)
        print(render_waiting(scans), end="")
        return 0
    state_path = a.state or str(hermes_home() / "cache" / f"kanban-attention-{a.cmd}.json")
    state = _load(state_path, {})
    scan = local_scan(a, with_cards=False)
    if a.cmd == "notify":
        msgs, new_state = notify_messages(scan, state, a.self_ssh)
        if msgs:
            print("\n\n".join(msgs))
        if not a.dry_run:
            _save(state_path, new_state)
        return 0
    if a.cmd == "attend":
        new_state = run_attend(scan, state, hermes_bin(), a.probe_cmd, dry=a.dry_run, cap=a.cap)
        if not a.dry_run:
            _save(state_path, new_state)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
