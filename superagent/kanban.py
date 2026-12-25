from __future__ import annotations

import json
import subprocess
import time
from collections.abc import Sequence
from pathlib import Path

from .agents import redact
from .framing import frame_untrusted, sanitize
from .ledger import Item, Ledger
from .polling import Notify

TIMEOUT_SECONDS = 60.0
AUTHOR = "superagent"
NOTE_ACTOR = "kanban"
TITLE_LIMIT = 200
FINISHED = frozenset({"done", "archived"})


class KanbanError(RuntimeError):
    pass


def shown_title(item: Item) -> str:
    return _flat(redact(sanitize(item.title, limit=len(item.title))))[:TITLE_LIMIT]


def card_title(item: Item) -> str:
    return f"{item.connector} {item.handle}: {shown_title(item) or 'untitled'}"


def card_body(item: Item) -> str:
    text = "\n\n".join(part for part in (item.title, item.url, item.excerpt.strip()) if part)
    lines = [f"From {item.connector}, ledger item {item.handle}"]
    lines += ["", frame_untrusted(f"{item.connector} item {item.handle}", redact(sanitize(text, limit=len(text))))]
    lines += ["", "Added from the superagent ledger, which closes this item only when its source confirms it closed."]
    return "\n".join(lines) + "\n"


def create_card(argv: Sequence[str], item: Item, timeout: float = TIMEOUT_SECONDS) -> str:
    command = [
        *argv,
        "create",
        "--body-file",
        "-",
        # blocked, not --triage: Hermes auto-decomposes triage cards and promotes their children
        "--initial-status",
        "blocked",
        "--idempotency-key",
        f"superagent:{item.id}",
        "--created-by",
        AUTHOR,
        "--json",
        "--",
        card_title(item),
    ]
    card = _json(_run(command, timeout, card_body(item)))
    task = card.get("id") if isinstance(card, dict) else None
    if not isinstance(task, str) or not task:
        raise KanbanError("hermes kanban create printed no task id")
    return task


def card_statuses(argv: Sequence[str], timeout: float = TIMEOUT_SECONDS) -> dict[str, str]:
    cards = _json(_run([*argv, "list", "--archived", "--json"], timeout))
    if not isinstance(cards, list):
        raise KanbanError("hermes kanban list printed no list of tasks")
    return {str(card["id"]): str(card.get("status", "")) for card in cards if isinstance(card, dict) and "id" in card}


def comment(argv: Sequence[str], task: str, text: str, timeout: float = TIMEOUT_SECONDS) -> None:
    _run([*argv, "comment", task, text, "--author", AUTHOR], timeout)


def sync_kanban(ledger: Ledger, argv: Sequence[str], channel: str, notify: Notify, budget: float) -> None:
    if not argv:
        return
    linked = ledger.kanban_items()
    if not linked:
        return
    deadline = time.monotonic() + budget
    statuses = card_statuses(argv, _time_left(deadline))
    failures: list[str] = []
    for item in linked:
        try:
            _sync_one(ledger, argv, channel, notify, item, statuses, deadline)
        except KanbanError as error:
            failures.append(f"{item.handle}: {error}")
    if failures:
        raise KanbanError("; ".join(failures))


def _sync_one(
    ledger: Ledger,
    argv: Sequence[str],
    channel: str,
    notify: Notify,
    item: Item,
    statuses: dict[str, str],
    deadline: float,
) -> None:
    task = item.kanban_task or ""
    status = statuses.get(task)
    if status is None:
        key = f"kanban-gone:{task}"
        if not ledger.announced(item.id, key):
            ledger.note(item.id, NOTE_ACTOR, f"kanban card {task} is no longer on the board")
            ledger.announce_once(item.id, key)
    elif status in FINISHED and item.is_open:
        key = f"kanban-done:{task}"
        if not ledger.announced(item.id, key):
            if channel:
                where = f"{shown_title(item)} [{item.connector}] ({item.handle})"
                notify(channel, f"Kanban card {task} is {status}, but {where} is still open at its source.")
            ledger.note(
                item.id, NOTE_ACTOR, f"kanban card {task} is {status}, the item stays open until its source closes it"
            )
            ledger.announce_once(item.id, key)
    elif not item.is_open and status not in FINISHED:
        key = f"kanban-closed:{task}"
        if not ledger.announced(item.id, key):
            reason = _flat(redact(sanitize(item.reason, limit=len(item.reason)))) or "closed upstream"
            text = f"The superagent ledger saw this item close: {reason}. Nothing else changed on this card."
            comment(argv, task, text, _time_left(deadline))
            ledger.announce_once(item.id, key)


def _time_left(deadline: float) -> float:
    left = min(TIMEOUT_SECONDS, deadline - time.monotonic())
    if left <= 0:
        raise KanbanError("no time left in this tick for hermes kanban")
    return left


def _run(command: Sequence[str], timeout: float, stdin: str = "") -> str:
    name = Path(command[0]).name
    try:
        done = subprocess.run(
            list(command),
            input=stdin,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise KanbanError(f"{name} took longer than {timeout:g}s") from None
    except OSError as error:
        raise KanbanError(f"{name} could not run: {error}") from error
    if done.returncode:
        said = _flat(done.stderr or done.stdout)
        raise KanbanError(f"{name} exited {done.returncode}: {said[-300:] or 'no output'}")
    return done.stdout


def _json(text: str) -> object:
    try:
        return json.loads(text)
    except ValueError:
        raise KanbanError(f"hermes kanban did not print JSON: {_flat(text)[:200] or 'nothing'}") from None


def _flat(text: str) -> str:
    return " ".join(text.split())
