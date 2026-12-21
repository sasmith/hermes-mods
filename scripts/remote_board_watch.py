#!/usr/bin/env python3
"""Mirror another host's Kanban board into this host's chats (no LLM; a no-agent cron every 5 min).

Each tick:
  1. Runs `kanban_attention.py scan` on the remote host over ssh (one call: every live card, its
     attention state, its ORIGIN-CHAT, and crashed/gave_up events since the last tick).
  2. For each card whose state changed to blocked / gave_up / review / triage / scheduled with no live
     wake / scheduled with a human ask / done, creates an unassigned mirror card on the local board
     (never dispatched), subscribes the right chat, then blocks it (needs a human) or completes it
     (information), so the local Kanban notifier posts a `[kanban]` message into that chat.
     Crashed runs (the dispatcher retries them) get an information mirror.
  3. Archives a card's previous mirror once the remote card has moved on, so mirrors don't pile up
     as blocked cards on the local board.
  4. Pushes a scan of the LOCAL board to the remote host (`snapshot_remote_path`), so the remote
     host's morning "waiting on you" list includes this board even while this host is off.

Routing (route_chats): the card's `ORIGIN-CHAT: <platform>:<chat id>` line (body or comment) wins;
cards with no origin go to the first `title_chats` prefix that matches, else to `fallback_chats`
(default none: the mirror still lands on the board and in the daily list). `local` chats are
subscribed with uid + dm + notify+wake, the only shape a Desktop chat actually receives.

Config: JSON at $KANBAN_WATCH_CONFIG or ~/.hermes/kanban-attention/watch.json:
  {"ssh_host": "user@host", "label": "EC2", "title_chats": {"lvd": ["local", "<session id>"]},
   "fallback_chats": [], "state": "~/.hermes/cache/ec2-kanban-watch.json",
   "remote_script": "~/code/hermes-mods/scripts/kanban_attention.py",
   "snapshot_remote_path": "~/.hermes/cache/mac-board-attention.json", "snapshot_label": "mac",
   "self_ssh": null, "macos_notify": true}
Prints one line per mirror (cron output stays local).
"""
from __future__ import annotations

import importlib.util
import json
import os
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
MIRROR_KINDS = {"blocked", "gave_up", "review", "triage", "scheduled_stale", "scheduled_ask", "done", "crashed"}
BLOCKING = {"blocked", "gave_up", "review", "triage", "scheduled_ask"}  # mirror stays blocked (needs a human)
ICON = {"blocked": "⏸", "gave_up": "💥", "review": "👀", "triage": "🔁", "scheduled_stale": "⏰",
        "scheduled_ask": "⏸", "done": "✔", "crashed": "💥"}
LABEL = {"gave_up": "gave up", "scheduled_stale": "scheduled with no live wake",
         "scheduled_ask": "scheduled, waiting on you", "crashed": "run crashed (retrying)"}


def _ka():
    spec = importlib.util.spec_from_file_location("kanban_attention", HERE / "kanban_attention.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_config(path=None) -> dict:
    path = Path(os.path.expanduser(path or os.environ.get("KANBAN_WATCH_CONFIG")
                                   or "~/.hermes/kanban-attention/watch.json"))
    cfg = {"label": "remote", "title_chats": {}, "fallback_chats": [], "macos_notify": True,
           "remote_script": "~/code/hermes-mods/scripts/kanban_attention.py",
           "state": "~/.hermes/cache/remote-board-watch.json", "snapshot_remote_path": None,
           "snapshot_label": os.uname().nodename.split(".")[0], "self_ssh": None}
    cfg.update(json.load(open(path)))
    return cfg


# ---------------------------------------------------------------- pure logic (tested)

def akey(card: dict) -> str:
    """The state a mirror is about: attention kind if any, else the plain status."""
    return card.get("attention") or card.get("status") or ""


def route_chats(card: dict, cfg: dict) -> list[tuple[str, str]]:
    origin = card.get("origin")
    if origin:
        return [(origin[0], origin[1])]
    title = (card.get("title") or "").lower()
    for prefix, chat in (cfg.get("title_chats") or {}).items():
        if title.startswith(prefix.lower()):
            return [(chat[0], chat[1])]
    return [tuple(c) for c in (cfg.get("fallback_chats") or [])]


def sub_args(platform: str, chat_id: str, uid: int) -> list[str]:
    args = ["--platform", platform, "--chat-id", chat_id, "--chat-type", "dm"]
    if platform == "local":
        # Same shape as a subscription a Desktop chat makes itself: without the user id and notify+wake the
        # event is recorded as pinged but never appears in the chat.
        args += ["--user-id", f"uid:{uid}", "--delivery-mode", "notify+wake"]
    else:
        args += ["--delivery-mode", "notify"]
    return args


def plan_changes(scan: dict, state: dict) -> tuple[list[dict], dict]:
    """-> (mirrors to create, new statuses). First run (no baseline) mirrors nothing."""
    first = "statuses" not in state
    old = state.get("statuses", {})
    new, todo = {}, []
    att = {i["id"]: i for i in scan.get("attention", [])}
    for c in scan.get("cards", []):
        k = akey(c)
        new[c["id"]] = k
        if first or old.get(c["id"]) == k or k not in MIRROR_KINDS:
            continue
        # a status-only baseline from the old watcher ("blocked") matches a gave_up card too
        if old.get(c["id"]) == "blocked" and k == "gave_up" and "attention_baseline" not in state:
            continue
        it = att.get(c["id"], {})
        text = it.get("reason") or it.get("ask") or c.get("summary") or ""
        todo.append({"id": c["id"], "kind": k, "title": c.get("title", ""), "origin": c.get("origin"),
                     "text": text, "ask": it.get("ask", ""), "card": c, "item": it})
    if not first and "last_event_id" in state:  # no event baseline yet (old watcher state): skip history
        seen = {(m["id"], m["kind"]) for m in todo}
        for e in scan.get("events", []):
            if e["kind"] == "crashed" and e["event_id"] > state.get("last_event_id", 0) and (e["task_id"], "crashed") not in seen:
                c = next((x for x in scan.get("cards", []) if x["id"] == e["task_id"]), {"id": e["task_id"]})
                if akey(c) == "gave_up":
                    continue  # the gave_up mirror covers it
                seen.add((e["task_id"], "crashed"))
                todo.append({"id": e["task_id"], "kind": "crashed", "title": c.get("title", ""),
                             "origin": c.get("origin"), "text": e["text"], "ask": "", "card": c, "item": {}})
    return todo, new


def mirror_text(m: dict, cfg: dict, ka) -> tuple[str, str, str]:
    """-> (title, body, one-line notice)."""
    label = cfg.get("label", "remote")
    kind = m["kind"]
    what = LABEL.get(kind, kind)
    if kind == "blocked" and m["item"].get("block_kind"):
        what = f"blocked ({m['item']['block_kind']})"
    answer = ""
    if m["item"]:
        answer = ka.hermes_cmd(m["item"], cfg.get("ssh_host"))
    title = f"[{label} {m['id']}] {what}: {m['title'][:70]}"
    body = (f"MIRROR-OF: {cfg.get('ssh_host')}:{m['id']}\n\n"
            f"Mirror of {label} board card {m['id']} ({cfg.get('ssh_host')}), now **{what}**.\n\n{m['title']}\n\n"
            f"{m['text']}\n\n" + (f"Answer: `{answer}`\n\n" if answer else "") +
            "Answer or unblock the remote card itself; this mirror only carries the notification. "
            "The watcher archives it once the remote card moves on.")
    lead = m["ask"] or m["text"] or m["title"]
    notice = f"{ICON.get(kind, '•')} {label} {m['id']} {what}: {lead}"[:1500]
    return title, body, notice


# ---------------------------------------------------------------- side effects

class Local:
    def __init__(self):
        h = os.path.expanduser("~/.local/bin/hermes")
        self.hermes = h if os.path.exists(h) else "hermes"

    def kanban(self, *args):
        return subprocess.run([self.hermes, "kanban", *args], capture_output=True, text=True, timeout=90)


def ssh(cfg, cmd, timeout=60, stdin=None):
    r = subprocess.run(["ssh", "-o", "ConnectTimeout=15", "-o", "BatchMode=yes", cfg["ssh_host"], cmd],
                       capture_output=True, text=True, timeout=timeout, input=stdin)
    return r.stdout if r.returncode == 0 else None


def main(argv=None):
    cfg = load_config((argv or sys.argv[1:] or [None])[0])
    ka = _ka()
    state_path = Path(os.path.expanduser(cfg["state"]))
    try:
        state = json.load(open(state_path))
    except (OSError, ValueError):
        state = {}
    since = state.get("last_event_id", 0)
    try:
        raw = ssh(cfg, f"python3 {cfg['remote_script']} scan --host-label {shlex.quote(cfg['label'])} "
                       f"--since-event {int(since)}", timeout=90)
    except subprocess.TimeoutExpired:
        raw = None
    if not raw:
        if not state.get("_down"):
            state["_down"] = True
            json.dump(state, open(state_path, "w"))
            print(f"{cfg['label']} board watcher: can't reach {cfg['ssh_host']} over SSH")
        return 0
    state.pop("_down", None)
    scan = json.loads(raw)
    todo, statuses = plan_changes(scan, state)
    loc = Local()
    mirrors = state.get("mirrors", {})
    uid = os.getuid()
    for m in todo:
        title, body, notice = mirror_text(m, cfg, ka)
        r = loc.kanban("create", title, "--body", body, "--json",
                       "--idempotency-key", f"remote-mirror:{cfg['ssh_host']}:{m['id']}:{m['kind']}:{int(time.time())}")
        try:
            mid = json.loads(r.stdout).get("id")
        except ValueError:
            mid = None
        chats = route_chats(m, cfg)
        if mid:
            for platform, chat in chats:
                loc.kanban("notify-subscribe", mid, *sub_args(platform, chat, uid))
            if m["kind"] in BLOCKING:
                loc.kanban("block", mid, "--kind", "needs_input", notice)
            else:
                loc.kanban("complete", mid, "--summary", notice)
            prev = mirrors.get(m["id"])
            if prev and prev != mid:
                loc.kanban("archive", prev)
            if m["kind"] in BLOCKING:
                mirrors[m["id"]] = mid
            else:
                mirrors.pop(m["id"], None)
        if cfg.get("macos_notify") and sys.platform == "darwin":
            subprocess.run(["osascript", "-e", f"display notification {json.dumps(m['title'][:120])} "
                            f"with title {json.dumps(cfg['label'] + ' Kanban: ' + m['kind'])}"], capture_output=True)
        print(f"{ICON.get(m['kind'], '•')} {cfg['label']} {m['id']} {m['kind']}: {m['title']} "
              f"(mirror {mid} → {', '.join(p + ':' + c[:18] for p, c in chats) or 'no chat'})")
    # archive mirrors whose remote card has left the waiting state
    for tid, mid in list(mirrors.items()):
        if statuses.get(tid) not in BLOCKING:
            loc.kanban("archive", mid)
            mirrors.pop(tid)
    state.update({"statuses": statuses, "mirrors": mirrors, "attention_baseline": True,
                  "last_event_id": max(scan.get("max_event_id", 0), since)})
    state_path.parent.mkdir(parents=True, exist_ok=True)
    json.dump(state, open(state_path, "w"))
    if cfg.get("snapshot_remote_path"):
        push_snapshot(cfg, ka)
    return 0


def push_snapshot(cfg, ka):
    """Scan the local board (minus mirror cards) and store it on the remote host for its daily list."""
    home = Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")
    try:
        s = ka.scan_board(home / "kanban.db", host=cfg.get("snapshot_label"), ctx=ka.wake_context(home),
                          with_cards=False)
    except Exception as e:  # never let the snapshot break the watcher
        print(f"snapshot failed: {e}", file=sys.stderr)
        return
    s["attention"] = [i for i in s["attention"] if not i.get("mirror_of")]
    s["events"] = []
    s["ssh"] = cfg.get("self_ssh")
    path = cfg["snapshot_remote_path"]
    tmp = path + ".tmp"
    try:
        ssh(cfg, f"mkdir -p $(dirname {path}) && cat > {tmp} && mv {tmp} {path}", stdin=json.dumps(s))
    except subprocess.TimeoutExpired:
        pass


if __name__ == "__main__":
    sys.exit(main())
