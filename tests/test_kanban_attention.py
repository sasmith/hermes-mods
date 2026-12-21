"""kanban_attention.py (waiting detection, daily list merge, notify, attendant) and
remote_board_watch.py (origin routing, mirror planning) against a synthetic board DB."""
import importlib.util
import json
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1] / "scripts"


def _load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ka = _load("kanban_attention")
rbw = _load("remote_board_watch")

NOW = 1_800_000_000


class Board:
    def __init__(self, path, scheduled_until_col=True):
        self.path = path
        c = sqlite3.connect(path)
        extra = ", scheduled_until INTEGER" if scheduled_until_col else ""
        c.executescript(f"""
        CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT, body TEXT, assignee TEXT, status TEXT,
            priority INTEGER DEFAULT 0, block_kind TEXT, created_at INTEGER{extra});
        CREATE TABLE task_events (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, run_id INTEGER,
            kind TEXT, payload TEXT, created_at INTEGER);
        CREATE TABLE task_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, summary TEXT);
        CREATE TABLE task_comments (id INTEGER PRIMARY KEY AUTOINCREMENT, task_id TEXT, author TEXT,
            body TEXT, created_at INTEGER);
        """)
        c.commit()
        self.c = c

    def card(self, tid, status, title="t", body="", block_kind=None, created=NOW - 86400, **kw):
        cols = ["id", "title", "body", "assignee", "status", "block_kind", "created_at"]
        vals = [tid, title, body, "default", status, block_kind, created]
        for k, v in kw.items():
            cols.append(k)
            vals.append(v)
        self.c.execute(f"insert into tasks ({','.join(cols)}) values ({','.join('?' * len(vals))})", vals)
        self.c.commit()

    def ev(self, tid, kind, payload=None, at=NOW - 3600):
        self.c.execute("insert into task_events (task_id, kind, payload, created_at) values (?,?,?,?)",
                       (tid, kind, json.dumps(payload) if payload is not None else None, at))
        self.c.commit()

    def comment(self, tid, body):
        self.c.execute("insert into task_comments (task_id, author, body, created_at) values (?,?,?,?)",
                       (tid, "x", body, NOW))
        self.c.commit()

    def scan(self, ctx=None, host="box", **kw):
        return ka.scan_board(Path(self.path), host=host, now=NOW, ctx=ctx or {"cron_ids": set(), "scripts": set()}, **kw)


@pytest.fixture
def board(tmp_path):
    return Board(str(tmp_path / "kanban.db"))


def kinds(scan):
    return {i["id"]: i["kind"] for i in scan["attention"]}


# ---------------------------------------------------------------- origin

def test_origin_from_body_and_comment_last_wins():
    assert ka.parse_origin("x\nORIGIN-CHAT: local:local-abc\n") == ("local", "local-abc")
    assert ka.parse_origin("ORIGIN-CHAT: local:a", "later\n`ORIGIN-CHAT: slack:D123`") == ("slack", "D123")
    assert ka.parse_origin("mentions ORIGIN-CHAT: inline only") is None


def test_scan_carries_origin(board):
    board.card("t_a", "blocked", body="## Goal\nORIGIN-CHAT: local:local-xyz\n")
    board.ev("t_a", "blocked", {"reason": "ACTION: pick A or B", "kind": "needs_input"})
    s = board.scan()
    assert s["cards"][0]["origin"] == ["local", "local-xyz"]
    assert s["attention"][0]["origin"] == ["local", "local-xyz"]


# ---------------------------------------------------------------- what waits

def test_blocked_human_and_non_human(board):
    board.card("t_h", "blocked")
    board.ev("t_h", "blocked", {"reason": "ACTION: say go. UNBLOCKS-WHEN: you reply", "kind": "needs_input"})
    board.card("t_tr", "blocked")
    board.ev("t_tr", "blocked", {"reason": "flaky", "kind": "transient"})
    board.card("t_init", "blocked", body="Blocked until: Alex installs the app")
    s = board.scan()
    by = {i["id"]: i for i in s["attention"]}
    assert by["t_h"]["human"] and by["t_h"]["ask"] == "say go."
    assert not by["t_tr"]["human"]
    assert by["t_init"]["human"] and "installs the app" in by["t_init"]["ask"]


def test_gave_up_after_block_wins_and_provider_flag(board):
    board.card("t_g", "blocked")
    board.ev("t_g", "blocked", {"reason": "old", "kind": "needs_input"}, at=NOW - 7200)
    board.ev("t_g", "gave_up", {"failures": 1, "error": "exited on a terminal provider error (exit 78)"}, at=NOW - 60)
    it = board.scan()["attention"][0]
    assert it["kind"] == "gave_up" and it["provider"] and it["since"] == NOW - 60


def test_triage_human_only_from_block_loop_kind(board):
    board.card("t_loop", "triage")
    board.ev("t_loop", "block_loop_detected", {"reason": "Please restart the gateway", "kind": "needs_input"})
    board.card("t_inbox", "triage")
    by = {i["id"]: i for i in board.scan()["attention"]}
    assert by["t_loop"]["human"] and not by["t_inbox"]["human"]


def test_scheduled_wake_states(board):
    ctx = {"cron_ids": {"aaaaaaaaaaaa"}, "scripts": {"live-wake.sh"}}
    board.card("t_live", "scheduled")
    board.ev("t_live", "scheduled", {"reason": "cron aaaaaaaaaaaa wakes it"}, at=NOW - 7200)
    board.card("t_live2", "scheduled")
    board.ev("t_live2", "scheduled", {"reason": "live-wake.sh unblocks"}, at=NOW - 7200)
    board.card("t_gone", "scheduled")
    board.ev("t_gone", "scheduled", {"reason": "cron bbbbbbbbbbbb (x-wake.sh) wakes it"}, at=NOW - 7200)
    board.card("t_none", "scheduled")
    board.ev("t_none", "scheduled", {"reason": "waiting"}, at=NOW - 7200)
    board.card("t_new", "scheduled")
    board.ev("t_new", "scheduled", {"reason": "waiting"}, at=NOW - 60)
    board.card("t_passed", "scheduled", scheduled_until=NOW - 3600)
    board.ev("t_passed", "scheduled", {"reason": "until later"}, at=NOW - 7200)
    board.card("t_future", "scheduled")
    board.ev("t_future", "scheduled", {"reason": "SCHEDULED_UNTIL=2099-01-01T00:00Z — later"}, at=NOW - 7200)
    board.card("t_ask", "scheduled", block_kind="needs_input")
    board.ev("t_ask", "scheduled", {"reason": "ACTION: decide X"}, at=NOW - 7200)
    by = {i["id"]: i for i in board.scan(ctx)["attention"]}
    assert set(by) == {"t_gone", "t_none", "t_passed", "t_ask"}
    assert by["t_gone"]["wake"] == "gone" and by["t_none"]["wake"] == "none" and by["t_passed"]["wake"] == "passed"
    assert by["t_ask"]["kind"] == "scheduled_ask" and by["t_ask"]["human"]


def test_scan_without_scheduled_until_column(tmp_path):
    b = Board(str(tmp_path / "old.db"), scheduled_until_col=False)
    b.card("t_s", "scheduled")
    b.ev("t_s", "scheduled", {"reason": "SCHEDULED_UNTIL=2000-01-01T00:00Z"}, at=NOW - 7200)
    assert kinds(b.scan()) == {"t_s": "scheduled_stale"}


def test_events_since(board):
    board.card("t_c", "running")
    board.ev("t_c", "crashed", {"exit_kind": "nonzero_exit", "exit_code": 130, "worker_output": "boom"})
    s = board.scan()
    assert [e["kind"] for e in s["events"]] == ["crashed"]
    assert board.scan(since_event=s["max_event_id"])["events"] == []


# ---------------------------------------------------------------- daily waiting list (merge)

def test_waiting_merges_boards_oldest_first_and_skips_mirrors(tmp_path):
    box, mac = Board(str(tmp_path / "box.db")), Board(str(tmp_path / "mac.db"))
    box.card("t_box", "review", title="box card")
    box.ev("t_box", "review_requested", {"summary": "PR ready\nmore"}, at=NOW - 3600)
    mac.card("t_mac", "blocked", title="mac card")
    mac.ev("t_mac", "blocked", {"reason": "ACTION: answer Q", "kind": "needs_input"}, at=NOW - 5 * 86400)
    mac.card("t_mir", "blocked", title="[EC2 t_box] review", body="MIRROR-OF: u@h:t_box\n")
    mac.ev("t_mir", "blocked", {"reason": "x", "kind": "needs_input"})
    s_box = box.scan(host="EC2")
    s_box["ssh"] = "ubuntu@box"
    s_mac = mac.scan(host="mac")
    text = ka.render_waiting([s_box, s_mac], now=NOW)
    lines = text.splitlines()
    assert lines[0].startswith("Waiting on you: 2 cards, oldest 5d 0h")
    assert "[mac] t_mac" in lines[1] and "[EC2] t_box" in lines[4]
    assert "t_mir" not in text
    assert "ssh ubuntu@box" in lines[6] and "complete t_box" in lines[6]


def test_waiting_silent_when_empty(board):
    board.card("t_d", "done")
    assert ka.render_waiting([board.scan()], now=NOW) == ""


def test_waiting_flags_stale_snapshot(board):
    board.card("t_b", "blocked")
    board.ev("t_b", "blocked", {"reason": "ACTION: x", "kind": "capability"})
    s = board.scan(host="mac")
    s["stale_snapshot"] = True
    s["generated_at"] = NOW - 5 * 3600
    assert "list is from 5h 0m ago" in ka.render_waiting([s], now=NOW)


# ---------------------------------------------------------------- notify

def test_notify_once_per_state_and_again_after_reblock(board):
    board.card("t_n", "blocked", title="Need a call")
    board.ev("t_n", "blocked", {"reason": "ACTION: choose A or B", "kind": "needs_input"}, at=NOW - 100)
    board.card("t_q", "blocked")
    board.ev("t_q", "blocked", {"reason": "retry", "kind": "transient"})
    msgs, st = ka.notify_messages(board.scan(), {}, "ubuntu@box", now=NOW)
    assert len(msgs) == 1 and "t_n needs you" in msgs[0] and "choose A or B" in msgs[0]
    assert "ssh ubuntu@box" in msgs[0]
    msgs2, st = ka.notify_messages(board.scan(), st, "ubuntu@box", now=NOW + 300)
    assert msgs2 == []
    board.ev("t_n", "blocked", {"reason": "ACTION: and now C?", "kind": "needs_input"}, at=NOW + 400)
    msgs3, _ = ka.notify_messages(board.scan(), st, "ubuntu@box", now=NOW + 600)
    assert len(msgs3) == 1 and "and now C?" in msgs3[0]


# ---------------------------------------------------------------- attendant

def test_attend_plan_rules(board):
    board.card("t_prov", "blocked")
    board.ev("t_prov", "gave_up", {"error": "terminal provider error (exit 78)"})
    board.card("t_crash", "blocked")
    board.ev("t_crash", "gave_up", {"error": "exited with code 1"})
    board.card("t_stale", "scheduled")
    board.ev("t_stale", "scheduled", {"reason": "cron cccccccccccc wakes"}, at=NOW - 7200)
    board.card("t_human", "blocked", block_kind="needs_input")
    board.ev("t_human", "blocked", {"reason": "ACTION: decide", "kind": "needs_input"})
    board.card("t_hsched", "scheduled", block_kind="capability")
    board.ev("t_hsched", "scheduled", {"reason": "cron dddddddddddd"}, at=NOW - 7200)
    plan = ka.attend_plan(board.scan(), {}, now=NOW)
    assert {p["id"]: p["needs_probe"] for p in plan} == {"t_prov": True, "t_stale": False}
    capped = ka.attend_plan(board.scan(), {"actions": {"t_stale": [NOW - 10, NOW - 20]}}, now=NOW)
    assert [p["id"] for p in capped] == ["t_prov"]
    old = ka.attend_plan(board.scan(), {"actions": {"t_stale": [NOW - 90000, NOW - 95000]}}, now=NOW)
    assert "t_stale" in [p["id"] for p in old]


def test_attend_skips_provider_cards_when_probe_fails(board, monkeypatch):
    board.card("t_prov", "blocked")
    board.ev("t_prov", "gave_up", {"error": "terminal provider error (exit 78)"})
    calls = []
    monkeypatch.setattr(ka, "run_probe", lambda cmd: False)
    monkeypatch.setattr(ka.subprocess, "run", lambda *a, **k: calls.append(a))
    logs = []
    st = ka.run_attend(board.scan(), {}, "hermes", "probe", now=NOW, log=logs.append)
    assert calls == [] and "credential probe failed" in logs[0] and st.get("actions", {}) == {}


def test_attend_dry_run_prints_unblock_with_comment(board):
    board.card("t_stale", "scheduled")
    board.ev("t_stale", "scheduled", {"reason": "cron cccccccccccc wakes"}, at=NOW - 7200)
    logs = []
    ka.run_attend(board.scan(), {}, "hermes", None, dry=True, now=NOW, log=logs.append)
    assert logs and logs[0].startswith("DRY-RUN hermes kanban unblock --reason") and "t_stale" in logs[0]


# ---------------------------------------------------------------- watcher routing

CFG = {"label": "EC2", "ssh_host": "ubuntu@box", "title_chats": {"lvd": ["local", "local-lvd"]},
       "fallback_chats": []}


def test_route_origin_beats_title_and_fallback():
    assert rbw.route_chats({"title": "lvd x", "origin": ["local", "local-o"]}, CFG) == [("local", "local-o")]
    assert rbw.route_chats({"title": "LvD siege", "origin": None}, CFG) == [("local", "local-lvd")]
    assert rbw.route_chats({"title": "corvo", "origin": None}, CFG) == []
    assert rbw.route_chats({"title": "corvo"}, {**CFG, "fallback_chats": [["local", "f"]]}) == [("local", "f")]


def test_sub_args_local_shape():
    a = rbw.sub_args("local", "local-o", 501)
    assert a[a.index("--user-id") + 1] == "uid:501" and a[a.index("--delivery-mode") + 1] == "notify+wake"
    assert "tui" not in a
    s = rbw.sub_args("slack", "D1", 501)
    assert "--user-id" not in s and s[s.index("--delivery-mode") + 1] == "notify"


def test_plan_changes_transitions_and_events(board):
    board.card("t_a", "running")
    s0 = board.scan()
    todo, st = rbw.plan_changes(s0, {})
    assert todo == []  # first run is a baseline
    state = {"statuses": st, "last_event_id": s0["max_event_id"], "attention_baseline": True}
    board.c.execute("update tasks set status='blocked' where id='t_a'")
    board.c.commit()
    board.ev("t_a", "blocked", {"reason": "ACTION: pick", "kind": "needs_input"})
    board.card("t_b", "running")
    board.ev("t_b", "crashed", {"exit_kind": "nonzero_exit", "exit_code": 1, "worker_output": "x"})
    todo, st2 = rbw.plan_changes(board.scan(), state)
    assert sorted((m["id"], m["kind"]) for m in todo) == [("t_a", "blocked"), ("t_b", "crashed")]
    title, body, notice = rbw.mirror_text(todo[0] if todo[0]["id"] == "t_a" else todo[1], CFG, ka)
    assert title.startswith("[EC2 t_a] blocked (needs_input)") and body.startswith("MIRROR-OF: ubuntu@box:t_a")
    assert "unblock --reason" in body and notice.startswith("⏸ EC2 t_a")


def test_plan_changes_old_state_without_event_baseline_skips_history(board):
    board.card("t_b", "running")
    board.ev("t_b", "crashed", {"exit_kind": "x", "exit_code": 1})
    todo, _ = rbw.plan_changes(board.scan(), {"statuses": {"t_b": "running"}})
    assert todo == []
