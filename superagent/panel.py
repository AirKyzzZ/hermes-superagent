from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import sqlite3
import stat
import time
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
from zoneinfo import ZoneInfo

from .agents import ATTENTION_STATES, cwd_name, redact
from .config import DB_FILENAME, WORKDIRS_DIRNAME, Config, load_config
from .connectors import CONNECTOR_NAME, ConnectorSpec
from .connectors.agents import HOOK_SEEN, NOT_HOOKED
from .doctor import TICK_QUIET_SECONDS, tick_check
from .ledger import Item, ItemState, LedgerError, item_from_row, source_state_from_row
from .panel_page import PAGE, SCRIPT
from .polling import FAILURES_BEFORE_WARNING, source_health
from .router import PROJECT_NAME_LIMIT, project_name
from .runtime import last_tick, open_runtime

TEXT_LIMIT = 280
BRIEF_SHOWN_BYTES = 6000
LOG_SHOWN_BYTES = 6000
_TICKET_ID = re.compile(r"tk-[0-9a-f]{8}")
_ASSIGNMENT_ID = re.compile(r"as-[0-9a-f]{8}")
_ITEM_HANDLE = re.compile(r"it-[a-z2-7]{4,52}")
_TERMINAL_ESCAPES = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
FEED_LIMIT = 20
ESCALATIONS_SHOWN_SECONDS = 86400.0
DEFAULT_PORT = 8765
TOKEN_HEADER = "X-Superagent-Token"
TOKEN_FILENAME = ".superagent.panel-token"
ACTION_BODY_LIMIT = 16 * 1024
ANSWER_LIMIT = 2000
UNTIL_LIMIT = 40
_SAVED_TOKEN = re.compile(r"[A-Za-z0-9_-]{32}")
_HOST_NAME = re.compile(
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*"
    r"\.(?=[a-z0-9-]*[a-z])[a-z0-9](?:[a-z0-9-]*[a-z0-9])?"
)
_PORT = re.compile(r"[1-9][0-9]{0,4}")
_HEX_LABEL = re.compile(r"0x[0-9a-f]*")
_ORIGIN = re.compile(r"(https?)://([^:/?#@\[\]\s]+)(?::([^/?#]+))?")
HOST_SHOWN_CHARS = 100
_CLOSED = (ItemState.DONE.value, ItemState.IGNORED.value)
_ATTENTION_STATES = {state.value for state in ATTENTION_STATES}
_ATTENTION_ORDER = ("escalation", "blocked", "session", "source", "overdue")
_ADMISSION_WORDS = {"act": "Let in", "candidate": "Held as a candidate", "ignore": "Dropped"}
_SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


def snapshot(home: Path, config: Config, now: float | None = None) -> dict[str, object]:
    moment = time.time() if now is None else now
    zone = ZoneInfo(config.brief_timezone)
    local = datetime.fromtimestamp(moment, zone)
    day_start = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    health = tick_check(home, config.tick_deadline_seconds, moment)
    tick = {**last_tick(home), "status": health.status.value, "text": health.detail}
    base: dict[str, object] = {"generated_at": moment, "tick": tick, "problem": config.problem}
    path = home / DB_FILENAME
    if not path.is_file():
        return {**base, "missing": f"no {DB_FILENAME} in {home} yet, run a tick first"}
    with _read(path) as connection:
        if not _schema_ready(connection):
            return {**base, "missing": f"{DB_FILENAME} is from an older version, run a tick to update it"}
        items = [
            item_from_row(row) for row in connection.execute("SELECT * FROM items WHERE state NOT IN (?, ?)", _CLOSED)
        ]
        sources = _sources(connection, config.connectors, items, moment)
        hosts = _hosts(connection, config.connectors, moment)
        workers = _workers(connection, config, moment)
        sessions = _sessions(config.connectors, items, hosts)
        _infer_projects(workers, sessions, items, config)
        return {
            **base,
            "flow": _flow(connection, day_start, sources),
            "attention": _attention(connection, workers, sessions, sources, items, config, local, moment),
            "now": [worker for worker in workers if worker["state"] == "running"]
            + [session for session in sessions if session["state"] in ("working", "background")],
            "workers": workers,
            "sessions": sessions,
            "hosts": hosts,
            "ledger": _ledger(items, config, local, moment),
            "sources": sources,
            "feed": _feed(connection),
            "projects": _projects(workers, sessions, _tracked(items, config)),
        }


@contextmanager
def _read(path: Path) -> Iterator[sqlite3.Connection]:
    with closing(sqlite3.connect(f"file:{quote(str(path))}?mode=ro", uri=True, isolation_level=None)) as connection:
        connection.row_factory = sqlite3.Row
        connection.execute("BEGIN")
        try:
            yield connection
        finally:
            connection.execute("ROLLBACK")


def _schema_ready(connection: sqlite3.Connection) -> bool:
    columns = {
        (table, row[1])
        for table in ("tickets", "items", "sources")
        for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
    }
    needed = {
        ("tickets", "queued_at"),
        ("tickets", "project"),
        ("items", "last_briefed"),
        ("items", "kanban_task"),
        ("sources", "confirm_error"),
    }
    return needed <= columns


def _text(value: object, limit: int = TEXT_LIMIT) -> str:
    flat = " ".join(redact(str(value or "")).split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


def _count(connection: sqlite3.Connection, query: str, *args: object) -> int:
    return int(connection.execute(query, args).fetchone()[0])


def _flow(connection: sqlite3.Connection, day_start: float, sources: Sequence[dict[str, object]]) -> dict[str, object]:
    admissions = dict(
        connection.execute(
            "SELECT admission, COUNT(*) FROM triggers WHERE received_at >= ? GROUP BY admission", (day_start,)
        ).fetchall()
    )
    actions = dict(
        connection.execute(
            "SELECT action, COUNT(*) FROM watchdog_events WHERE at >= ? GROUP BY action", (day_start,)
        ).fetchall()
    )
    return {
        "sources": {"polling": len(sources), "failing": sum(1 for source in sources if source["failing"])},
        "gate": {
            "admitted": admissions.get("act", 0),
            "candidates": admissions.get("candidate", 0),
            "dropped": admissions.get("ignore", 0),
        },
        "router": {
            "dispatched": _count(connection, "SELECT COUNT(*) FROM tickets WHERE created_at >= ?", day_start),
            "forwarded": _count(
                connection,
                "SELECT COUNT(*) FROM triggers WHERE assessed_at >= ? AND assessment LIKE 'forwarded to %'",
                day_start,
            ),
        },
        "workers": {
            "running": _count(connection, "SELECT COUNT(*) FROM assignments WHERE status = 'running'"),
            "queued": _count(
                connection, "SELECT COUNT(*) FROM tickets WHERE status = 'open' AND queued_at IS NOT NULL"
            ),
            "parked": _count(connection, "SELECT COUNT(*) FROM tickets WHERE status = 'waiting'"),
        },
        "watchdog": {
            "nudges": actions.get("nudge", 0),
            "restarts": actions.get("restart", 0),
            "escalations": actions.get("escalate", 0),
        },
        "relay": {
            "sent": _count(connection, "SELECT COUNT(*) FROM outbox WHERE sent_at >= ?", day_start),
            "waiting": _count(connection, "SELECT COUNT(*) FROM outbox WHERE sent_at IS NULL AND failed_at IS NULL"),
        },
    }


def _workers(connection: sqlite3.Connection, config: Config, moment: float) -> list[dict[str, object]]:
    workers = []
    for ticket in connection.execute(
        "SELECT * FROM tickets WHERE status IN ('open', 'waiting') ORDER BY created_at"
    ).fetchall():
        assignment = connection.execute(
            "SELECT * FROM assignments WHERE ticket_id = ? ORDER BY started_at DESC LIMIT 1", (ticket["id"],)
        ).fetchone()
        report = connection.execute(
            "SELECT state, summary, question, at FROM reports WHERE ticket_id = ? ORDER BY seq DESC LIMIT 1",
            (ticket["id"],),
        ).fetchone()
        running = assignment is not None and assignment["status"] == "running"
        if ticket["status"] == "waiting":
            state = "parked"
        elif ticket["queued_at"] is not None:
            state = "queued"
        else:
            state = "running" if running else "starting"
        quiet_since = max(
            report["at"] if report else 0.0, assignment["started_at"] if assignment else ticket["created_at"]
        )
        workers.append(
            {
                "kind": "worker",
                "ticket": ticket["id"],
                "goal": _text(ticket["goal"], 160),
                "project": _text(ticket["project"], PROJECT_NAME_LIMIT),
                "source": _text(json.loads(ticket["mandate"]).get("source", ""), 80),
                "channel": _text(ticket["channel"], 80),
                "state": state,
                "attempt": assignment["attempt"] if assignment else 0,
                "since": assignment["started_at"] if running else ticket["created_at"],
                "last": _text(report["summary"]) if report else "",
                "last_at": report["at"] if report else None,
                "question": _text(report["question"]) if report and state == "parked" else "",
                "quiet_for": moment - quiet_since if running else 0.0,
                "stall_after": config.watchdog.stall_after_seconds,
            }
        )
    return workers


def item_project(item: Item) -> str:
    named = item.meta.get("repo") or item.meta.get("project") or ""
    return _text(project_name(str(named)), PROJECT_NAME_LIMIT)


def _infer_projects(
    workers: Sequence[dict[str, object]], sessions: Sequence[dict[str, object]], items: Sequence[Item], config: Config
) -> None:
    known = {str(entry["project"]) for entry in [*workers, *sessions] if entry.get("project")}
    known |= {item_project(item) for item in items} | {project_name(repo) for repo in config.brief_repos}
    names = sorted((name for name in known if len(name) >= 3), key=len, reverse=True)
    for worker in workers:
        if worker["project"]:
            continue
        goal = str(worker["goal"]).lower()
        worker["project"] = next((name for name in names if re.search(rf"\b{re.escape(name.lower())}\b", goal)), "")


def _projects(
    workers: Sequence[dict[str, object]], sessions: Sequence[dict[str, object]], items: Sequence[Item]
) -> list[dict[str, object]]:
    groups: dict[str, dict[str, object]] = {}

    def group(name: str) -> dict[str, object]:
        key = name.lower() or "~"
        if key not in groups:
            groups[key] = {"name": name or "No project", "workers": [], "sessions": [], "items": [], "last": 0.0}
        return groups[key]

    def touch(entry: dict[str, object], at: object) -> None:
        entry["last"] = max(_sortable(entry["last"]), _sortable(at))

    for worker in workers:
        entry = group(str(worker["project"]))
        _append(entry, "workers", worker["ticket"])
        touch(entry, worker["last_at"] or worker["since"])
    for session in sessions:
        entry = group(str(session["project"]))
        _append(entry, "sessions", session["handle"])
        touch(entry, session["since"])
    for item in sorted(items, key=lambda item: item.last_changed, reverse=True):
        name = item_project(item)
        if not name:
            continue
        entry = group(name)
        _append(
            entry,
            "items",
            {
                "handle": item.handle,
                "title": _text(item.title, 160),
                "url": _text(item.url, 500),
                "state": item.state.value,
                "due": item.due[:10],
                "kind": _item_kind(item),
                "since": item.last_changed,
            },
        )
        touch(entry, item.last_changed)
    waiting = {str(w["ticket"]) for w in workers if w["state"] == "parked"}
    waiting |= {str(x["handle"]) for x in sessions if x["state"] in _ATTENTION_STATES}
    for entry in groups.values():
        entry["waiting"] = sum(1 for key in ("workers", "sessions") for ref in _listed(entry[key]) if ref in waiting)
    return sorted(
        groups.values(),
        key=lambda entry: (entry["name"] == "No project", -_sortable(entry["waiting"]), -_sortable(entry["last"])),
    )


def _listed(values: object) -> list[str]:
    return [str(value) for value in values] if isinstance(values, list) else []


def _append(entry: dict[str, object], key: str, value: object) -> None:
    values = entry[key]
    if isinstance(values, list):
        values.append(value)


def _item_kind(item: Item) -> str:
    if "/pull/" in item.url or "/merge_requests/" in item.url:
        return "pr"
    return "issue" if "/issues/" in item.url else "item"


def _sessions(
    specs: Sequence[ConnectorSpec], items: Sequence[Item], hosts: Sequence[dict[str, object]]
) -> list[dict[str, object]]:
    boards = {spec.name: spec for spec in specs if spec.type == "agents"}
    unreachable = {host["name"] for host in hosts if host["status"] == "unreachable"}
    sessions = []
    for item in items:
        if item.connector not in boards:
            continue
        cwd = item.meta.get("cwd", "")
        sessions.append(
            {
                "kind": "session",
                "host": item.connector,
                "handle": item.handle,
                "project": _text(cwd_name(cwd) if cwd else item.title, 60),
                "branch": _text(item.meta.get("branch", ""), 80),
                "state": item.meta.get("state", ""),
                "since": item.last_changed,
                "detail": _text(item.excerpt or item.meta.get("error", "")),
                "stale": item.connector in unreachable,
            }
        )
    return sessions


def _hosts(connection: sqlite3.Connection, specs: Sequence[ConnectorSpec], moment: float) -> list[dict[str, object]]:
    rows = {row["connector"]: row for row in connection.execute("SELECT * FROM sources").fetchall()}
    unhooked = NOT_HOOKED.partition("{")[0]
    hosts = []
    for spec in specs:
        if spec.type != "agents":
            continue
        state = source_state_from_row(spec.name, rows.get(spec.name))
        if state.last_attempt is None:
            status, detail = "not polled", ""
        elif moment - state.last_attempt > max(3 * spec.every_seconds, TICK_QUIET_SECONDS):
            status, detail = "not polled recently", state.last_error
        elif state.failures and state.last_error.startswith(unhooked):
            status, detail = "not hooked", state.last_error
        elif state.failures >= FAILURES_BEFORE_WARNING:
            status, detail = "unreachable", state.last_error
        elif state.failures:
            status, detail = "retrying", state.last_error
        elif state.last_ok is None:
            status, detail = "not polled", ""
        elif state.cursor != HOOK_SEEN:
            status, detail = "not hooked", NOT_HOOKED.format(where="its sessions folder", command="superagent")
        else:
            status, detail = "ok", ""
        hosts.append(
            {
                "name": spec.name,
                "status": status,
                "detail": _text(detail),
                "failures": state.failures,
                "last_ok": state.last_ok,
            }
        )
    return hosts


def _sources(
    connection: sqlite3.Connection, specs: Sequence[ConnectorSpec], items: Sequence[Item], moment: float
) -> list[dict[str, object]]:
    rows = {row["connector"]: row for row in connection.execute("SELECT * FROM sources").fetchall()}
    sources = []
    for spec in specs:
        state = source_state_from_row(spec.name, rows.get(spec.name))
        warnings = [_text(warning.text) for warning in source_health(spec, state, moment)]
        sources.append(
            {
                "name": spec.name,
                "type": spec.type,
                "open": sum(1 for item in items if item.connector == spec.name),
                "last_ok": state.last_ok,
                "failures": state.failures,
                "failing": state.failures >= FAILURES_BEFORE_WARNING,
                "held": state.held_count is not None,
                "accepted": state.accept_next,
                "warnings": warnings,
            }
        )
    return sources


def _tracked(items: Sequence[Item], config: Config) -> list[Item]:
    hidden = {spec.name for spec in config.connectors if not spec.track or spec.type == "agents"}
    return [item for item in items if item.connector not in hidden]


def _ledger(items: Sequence[Item], config: Config, local: datetime, moment: float) -> dict[str, int]:
    tracked = _tracked(items, config)
    today = local.date().isoformat()
    return {
        "new": sum(1 for item in tracked if item.state is ItemState.NEW),
        "waiting": sum(1 for item in tracked if item.state is ItemState.WAITING),
        "due_today": sum(1 for item in tracked if item.due[:10] == today),
        "gone": sum(1 for item in tracked if item.missing_since is not None),
        "stale": sum(
            1
            for item in tracked
            if moment - item.last_changed > config.stale_after_seconds
            and (item.snoozed_until is None or item.snoozed_until < moment)
        ),
    }


def _attention(
    connection: sqlite3.Connection,
    workers: Sequence[dict[str, object]],
    sessions: Sequence[dict[str, object]],
    sources: Sequence[dict[str, object]],
    items: Sequence[Item],
    config: Config,
    local: datetime,
    moment: float,
) -> list[dict[str, object]]:
    cards: list[dict[str, object]] = [
        {
            "kind": "escalation",
            "tone": "bad",
            "title": _text(row["goal"], 160),
            "detail": "the watchdog gave up on it",
            "quote": _text(row["reason"]),
            "ticket": row["ticket_id"],
            "since": row["at"],
        }
        for row in connection.execute(
            "SELECT e.ticket_id, e.reason, e.at, t.goal FROM watchdog_events e JOIN tickets t ON t.id = e.ticket_id "
            "WHERE e.action = 'escalate' AND e.at >= ? AND NOT EXISTS (SELECT 1 FROM subscriptions s "
            "JOIN subscriptions later ON later.thread = s.thread JOIN tickets newer ON newer.id = later.ticket_id "
            "WHERE s.ticket_id = e.ticket_id AND newer.created_at > e.at) ORDER BY e.at",
            (moment - ESCALATIONS_SHOWN_SECONDS,),
        ).fetchall()
    ]
    cards += [
        {
            "kind": "blocked",
            "tone": "you",
            "title": worker["goal"],
            "detail": f"asked on {worker['channel'] or worker['source']}",
            "quote": worker["question"],
            "ticket": worker["ticket"],
            "since": worker["last_at"] or worker["since"],
        }
        for worker in workers
        if worker["state"] == "parked"
    ]
    cards += [
        {
            "kind": "session",
            "tone": "you" if session["state"] == "waiting" else "bad",
            "title": " · ".join(str(part) for part in (session["project"], session["branch"]) if part),
            "detail": f"{session['host']} · {session['state']}" + (" · host unreachable" if session["stale"] else ""),
            "quote": session["detail"],
            "handle": session["handle"],
            "since": session["since"],
        }
        for session in sessions
        if session["state"] in _ATTENTION_STATES
    ]
    cards += [
        {
            "kind": "source",
            "tone": "bad" if source["failing"] else "you",
            "title": source["name"],
            "detail": f"{source['failures']} failed polls" if source["failing"] else "needs a look",
            "quote": _joined(source["warnings"]),
            "since": source["last_ok"],
            "connector": source["name"],
            "held": bool(source["held"]) and not source["accepted"],
        }
        for source in sources
        if source["warnings"]
    ]
    today = local.date().isoformat()
    cards += [
        {
            "kind": "overdue",
            "tone": "you",
            "title": _text(item.title, 160),
            "detail": f"{item.connector} · due {item.due[:10]}",
            "quote": "",
            "handle": item.handle,
            "url": _text(item.url, 500),
            "since": item.last_changed,
        }
        for item in _tracked(items, config)
        if item.due
        and item.due[:10] < today
        and item.state is not ItemState.NEW
        and (item.snoozed_until is None or item.snoozed_until < moment)
    ]
    return sorted(cards, key=lambda card: (_ATTENTION_ORDER.index(str(card["kind"])), _sortable(card["since"])))


def _joined(texts: object) -> str:
    return " ".join(str(text) for text in texts)[:TEXT_LIMIT] if isinstance(texts, list) else ""


def _sortable(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) else 0.0


def _feed(connection: sqlite3.Connection) -> list[dict[str, object]]:
    limit = FEED_LIMIT
    events = [
        {
            "at": row["received_at"],
            "who": "gate",
            "text": f"{_ADMISSION_WORDS.get(row['admission'], 'Saw')} a {_text(row['source'], 80)} event",
        }
        for row in connection.execute(
            "SELECT received_at, admission, source FROM triggers ORDER BY received_at DESC LIMIT ?", (limit,)
        )
    ]
    events += [
        {"at": row["created_at"], "who": "router", "text": f"Opened {row['id']}: {_text(row['goal'], 120)}"}
        for row in connection.execute(
            "SELECT id, goal, created_at FROM tickets ORDER BY created_at DESC LIMIT ?", (limit,)
        )
    ]
    events += [
        {"at": row["at"], "who": row["ticket_id"], "text": f"{row['state'].capitalize()}: {_text(row['summary'], 160)}"}
        for row in connection.execute(
            "SELECT ticket_id, state, summary, at FROM reports WHERE state != 'progress' ORDER BY seq DESC LIMIT ?",
            (limit,),
        )
    ]
    events += [
        {
            "at": row["at"],
            "who": "watchdog",
            "text": f"{row['action'].capitalize()} {row['ticket_id']}: {_text(row['reason'], 160)}",
        }
        for row in connection.execute(
            "SELECT ticket_id, action, reason, at FROM watchdog_events WHERE action != 'none' "
            "ORDER BY seq DESC LIMIT ?",
            (limit,),
        )
    ]
    return sorted(events, key=lambda event: _sortable(event["at"]), reverse=True)[:limit]


def ticket_detail(home: Path, ticket_id: str) -> dict[str, object] | None:
    path = home / DB_FILENAME
    if not _TICKET_ID.fullmatch(ticket_id) or not path.is_file():
        return None
    with _read(path) as connection:
        if not _schema_ready(connection):
            return None
        ticket = connection.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
        if ticket is None:
            return None
        attempts = connection.execute(
            "SELECT id, attempt, status, started_at, ended_at FROM assignments WHERE ticket_id = ? ORDER BY started_at",
            (ticket_id,),
        ).fetchall()
        timeline = [{"at": ticket["created_at"], "kind": "opened", "text": _text(ticket["goal"], 2000)}]
        timeline += [
            {"at": row["delivered_at"], "kind": "to worker", "text": f"{_text(row['label'], 80)}: {_text(row['text'])}"}
            for row in connection.execute(
                "SELECT label, text, delivered_at FROM inputs WHERE ticket_id = ? ORDER BY seq", (ticket_id,)
            )
        ]
        timeline += [
            {
                "at": row["at"],
                "kind": row["state"],
                "text": _text(row["summary"], 2000) + (f"\nAsked: {_text(row['question'])}" if row["question"] else ""),
            }
            for row in connection.execute(
                "SELECT state, summary, question, at FROM reports WHERE ticket_id = ? ORDER BY seq", (ticket_id,)
            )
        ]
        timeline += [
            {"at": row["at"], "kind": f"watchdog {row['action']}", "text": _text(row["reason"])}
            for row in connection.execute(
                "SELECT action, reason, at FROM watchdog_events WHERE ticket_id = ? AND action != 'none' ORDER BY seq",
                (ticket_id,),
            )
        ]
        timeline += [
            {"at": row["sent_at"], "kind": "to people", "text": _text(row["text"], 2000)}
            for row in connection.execute(
                "SELECT text, sent_at FROM outbox WHERE ticket_id = ? ORDER BY seq", (ticket_id,)
            )
        ]
    latest = attempts[-1]["id"] if attempts else ""
    workdir = home / WORKDIRS_DIRNAME / ticket_id / latest if _ASSIGNMENT_ID.fullmatch(latest) else None
    return {
        "ticket": ticket_id,
        "goal": _text(ticket["goal"], 2000),
        "project": _text(ticket["project"], PROJECT_NAME_LIMIT),
        "status": ticket["status"],
        "channel": _text(ticket["channel"], 80),
        "attempts": [dict(row) for row in attempts],
        "timeline": sorted(timeline, key=lambda event: (event["at"] is None, _sortable(event["at"]))),
        "brief": _tail(workdir / "brief.md", BRIEF_SHOWN_BYTES) if workdir else "",
        "log": _tail(workdir / "worker.log", LOG_SHOWN_BYTES) if workdir else "",
    }


def _tail(path: Path, limit: int) -> str:
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    with os.fdopen(descriptor, "rb") as file:
        size = os.fstat(descriptor)
        if not stat.S_ISREG(size.st_mode):
            return ""
        file.seek(max(0, size.st_size - limit))
        text = file.read().decode("utf-8", errors="replace")
    return redact(_TERMINAL_ESCAPES.sub("", text)).strip()


class ActionError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def act(home: Path, request: dict[str, object]) -> dict[str, object]:
    action = request.get("action")
    if action not in ("answer", "cancel", "accept", "snooze"):
        raise ActionError(400, "action must be answer, cancel, accept or snooze")
    if not (home / DB_FILENAME).is_file():
        raise ActionError(409, f"no {DB_FILENAME} in {home} yet, run a tick first")
    if action == "answer":
        return _ticket_action(home, action, _field(request, "ticket", _TICKET_ID, "tk-1a2b3c4d"), _answer(request))
    if action == "cancel":
        return _ticket_action(home, action, _field(request, "ticket", _TICKET_ID, "tk-1a2b3c4d"), "")
    if action == "accept":
        return _accept(home, _field(request, "connector", CONNECTOR_NAME, "github"))
    return _snooze(home, _field(request, "item", _ITEM_HANDLE, "it-7f3k"), _until(request))


def _field(request: dict[str, object], name: str, pattern: re.Pattern[str], example: str) -> str:
    value = request.get(name)
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise ActionError(400, f"{name} must look like {example}")
    return value


def _answer(request: dict[str, object]) -> str:
    text = request.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ActionError(400, "write an answer first")
    answer = text.strip()
    if len(answer) > ANSWER_LIMIT:
        raise ActionError(400, f"an answer is {ANSWER_LIMIT} characters at most, this one has {len(answer)}")
    if not all(char.isprintable() or char == "\n" for char in answer):
        raise ActionError(400, "an answer takes printable text and line breaks only")
    return answer


def _until(request: dict[str, object]) -> float:
    until = request.get("until")
    hint = "until takes an ISO date, or a date and time, such as 2026-11-18"
    if not isinstance(until, str) or len(until) > UNTIL_LIMIT:
        raise ActionError(400, hint)
    try:
        return datetime.fromisoformat(until).timestamp()
    except (ValueError, OverflowError, OSError) as error:
        raise ActionError(400, f"{hint}, not {until!r}") from error


def _ticket_action(home: Path, action: str, ticket_id: str, text: str) -> dict[str, object]:
    runtime = open_runtime(home)
    by = runtime.config.on_behalf_of or "the panel"
    try:
        runtime.store.get_ticket(ticket_id)
    except KeyError as error:
        raise ActionError(404, f"no ticket {ticket_id}") from error
    try:
        if action == "answer":
            ticket = runtime.router.answer(ticket_id, text, by)
        else:
            ticket = runtime.router.cancel(ticket_id, by)
    except ValueError as error:
        raise ActionError(409, str(error)) from error
    return {"ticket": ticket.id, "status": ticket.status.value}


def _accept(home: Path, connector: str) -> dict[str, object]:
    runtime = open_runtime(home)
    if connector not in {spec.name for spec in runtime.config.connectors}:
        raise ActionError(404, f"no connector {connector} in superagent.toml")
    if runtime.ledger.source(connector).held_count is None:
        raise ActionError(409, f"{connector} has no held-back snapshot to accept")
    runtime.ledger.accept_next_snapshot(connector)
    return {"accepted": connector, "applies": "on its next poll"}


def _snooze(home: Path, reference: str, until: float) -> dict[str, object]:
    runtime = open_runtime(home)
    try:
        runtime.ledger.get(reference)
    except LedgerError as error:
        raise ActionError(404, str(error)) from error
    try:
        item = runtime.ledger.snooze(reference, until, "owner")
    except LedgerError as error:
        raise ActionError(400, str(error)) from error
    return {"item": item.handle, "state": item.state.value, "snoozed_until": item.snoozed_until}


def make_token() -> str:
    return secrets.token_urlsafe(24)


def panel_token(home: Path, renew: bool = False) -> str:
    path = home / TOKEN_FILENAME
    if not renew:
        try:
            saved = path.read_text(encoding="utf-8").strip()
            private = not path.stat().st_mode & 0o077
        except (FileNotFoundError, UnicodeDecodeError):
            saved, private = "", False
        if private and _SAVED_TOKEN.fullmatch(saved):
            return saved
    token = make_token()
    path.unlink(missing_ok=True)
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(token)
    return token


def _is_port(text: str) -> bool:
    return bool(_PORT.fullmatch(text)) and int(text) <= 65535


def allowed_hosts(port: int, extra: Sequence[str] = ()) -> tuple[str, ...]:
    hosts = [f"127.0.0.1:{port}", f"localhost:{port}"]
    for entry in extra:
        host = entry.strip().lower()
        name, colon, given = host.partition(":")
        if (
            not _HOST_NAME.fullmatch(name)
            or _HEX_LABEL.fullmatch(name.rpartition(".")[2])
            or (colon and not _is_port(given))
        ):
            raise ValueError(
                "--allow-host takes a host name such as panel.your-tailnet.ts.net, or a name and a port "
                "from 1 to 65535 such as panel.your-tailnet.ts.net:8443, and never an IP address, "
                f"not {entry!r}"
            )
        hosts.append(host)
    return tuple(dict.fromkeys(hosts))


def host_allowed(host: str, allowed: Sequence[str]) -> bool:
    host = host.lower()
    name, colon, port = host.partition(":")
    if not colon:
        return name in allowed or f"{name}:80" in allowed or f"{name}:443" in allowed
    return _is_port(port) and (host in allowed or name in allowed)


def _wrong_host(host: str) -> str:
    shown = json.dumps(host[:HOST_SHOWN_CHARS])
    return (
        f"this panel doesn't answer to {shown}. Open a URL superagent panel printed, or pass that name to --allow-host."
    )


def origin_allowed(origin: str, allowed: Sequence[str]) -> bool:
    match = _ORIGIN.fullmatch(origin.lower())
    if not match:
        return False
    scheme, name, port = match.groups()
    return host_allowed(f"{name}:{port or (443 if scheme == 'https' else 80)}", allowed)


def panel_handler(
    home: Path, token: str, extra_hosts: Sequence[str] = (), read_only: bool = False
) -> type[BaseHTTPRequestHandler]:
    class PanelHandler(BaseHTTPRequestHandler):
        server_version = "superagent-panel"

        def do_GET(self) -> None:
            url = urlsplit(self.path)
            if refused := self._host_refused():
                self._send(421, "text/plain", refused.encode())
            elif url.path == "/":
                self._send(200, "text/html", PAGE.encode())
            elif url.path == "/panel.js":
                self._send(200, "text/javascript", SCRIPT.encode())
            elif url.path not in ("/api/snapshot", "/api/ticket"):
                self._send(404, "text/plain", b"not found")
            elif not self._token_matches():
                self._send(403, "text/plain", b"missing or wrong token, use the URL superagent panel printed")
            elif url.path == "/api/ticket":
                self._ticket(parse_qs(url.query).get("id", [""])[0])
            else:
                self._snapshot()

        def do_POST(self) -> None:
            origin = self.headers.get("Origin")
            if refused := self._host_refused():
                self._json(421, {"error": refused})
            elif urlsplit(self.path).path != "/api/action":
                self._json(404, {"error": "not found"})
            elif not self._token_matches():
                self._json(403, {"error": "missing or wrong token, use the URL superagent panel printed"})
            elif read_only:
                self._json(403, {"error": "this panel was started with --read-only, so it changes nothing"})
            elif self.headers.get_content_type() != "application/json":
                self._json(415, {"error": "send the action as Content-Type: application/json"})
            elif origin is not None and not origin_allowed(origin, self._hosts()):
                self._json(403, {"error": f"actions from {origin!r} are refused, open the panel from its own URL"})
            else:
                self._action()

        def _hosts(self) -> tuple[str, ...]:
            return allowed_hosts(getattr(self.server, "server_port", 0), extra_hosts)

        def _host_refused(self) -> str:
            hosts = self._hosts()
            host = self.headers.get("Host", "")
            return "" if host_allowed(host, hosts) else _wrong_host(host)

        def _token_matches(self) -> bool:
            return hmac.compare_digest(self.headers.get(TOKEN_HEADER, "").encode(), token.encode())

        def _action(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                length = -1
            if length < 0:
                self._json(411, {"error": "send the action with a Content-Length"})
                return
            if length > ACTION_BODY_LIMIT:
                self._json(413, {"error": f"an action is {ACTION_BODY_LIMIT // 1024} KB at most"})
                return
            try:
                request = json.loads(self.rfile.read(length))
            except ValueError:
                request = None
            if not isinstance(request, dict):
                self._json(400, {"error": "send one JSON object with an action in it"})
                return
            try:
                self._json(200, act(home, request))
            except ActionError as error:
                self._json(error.status, {"error": str(error)})
            except Exception as error:
                self._json(500, {"error": f"{type(error).__name__}: {error}"})

        def _ticket(self, ticket_id: str) -> None:
            try:
                detail = ticket_detail(home, ticket_id)
            except Exception as error:
                self._json(500, {"error": f"{type(error).__name__}: {error}"})
                return
            if detail is None:
                self._json(404, {"error": f"no ticket {ticket_id!r}"})
                return
            self._json(200, detail)

        def _snapshot(self) -> None:
            try:
                body = {**snapshot(home, load_config(home)), "actions": not read_only}
            except Exception as error:
                self._json(500, {"error": f"{type(error).__name__}: {error}"})
                return
            self._json(200, body)

        def _json(self, status: int, body: dict[str, object]) -> None:
            self._send(status, "application/json", json.dumps(body).encode())

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", f"{content_type}; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for name, value in _SECURITY_HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return

    return PanelHandler


def serve(
    home: Path, port: int = DEFAULT_PORT, token: str = "", extra_hosts: Sequence[str] = (), read_only: bool = False
) -> None:
    secret = token or panel_token(home)
    allowed_hosts(port, extra_hosts)
    server = ThreadingHTTPServer(("127.0.0.1", port), panel_handler(home, secret, extra_hosts, read_only))
    print(f"superagent panel on http://127.0.0.1:{server.server_port}/#{secret}", flush=True)
    for name in extra_hosts:
        print(f"and through your proxy on https://{name}/#{secret}", flush=True)
    if read_only:
        print("Read-only: the page has no buttons and every action is refused.", flush=True)
    print("Open it next to your chat. Ctrl-C stops it.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
