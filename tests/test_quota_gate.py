from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from superagent.cli import main
from superagent.config import CONFIG_FILENAME, DB_FILENAME, ConfigError, parse_config
from superagent.connectors import ConnectorSpec
from superagent.connectors.codexbar import WINDOWS
from superagent.doctor import Check, Status, diagnose
from superagent.domain import RepairAction, ReportState, TicketStatus, Trigger
from superagent.gate import Rules
from superagent.ledger import Ledger, SourceItem
from superagent.quota import QuotaGate
from superagent.router import Outcome, Router
from superagent.store import Store
from superagent.watchdog import check_once

from .conftest import FakeBackend, unlabelled

HOUR = 3600.0
SPEC = ConnectorSpec("quota", "codexbar", every_seconds=HOUR, track=False)
WORKER = '[worker]\nargv = ["w", "{brief}"]\n'
CODEXBAR = '[connectors.quota]\ntype = "codexbar"\n'


def request(number: int, thread: str = "") -> Trigger:
    return Trigger(f"t{number}", "chat", thread or f"th{number}", "alice", f"task {number}", "chat:c1", True, False)


def read(ledger: Ledger, *used: float, age: float = 0.0) -> None:
    windows = {f"{slot}_used": f"{value:g}" for slot, value in zip(WINDOWS, used, strict=False)}
    ledger.record("quota", SourceItem("claude", f"claude: {used}", meta={"provider": "claude", **windows}))
    with sqlite3.connect(ledger.path) as connection:
        connection.execute("UPDATE items SET last_seen = last_seen - ?", (age,))


def ticket_of(router: Router, trigger_id: str) -> str:
    ticket = router.store.ticket_for_trigger(trigger_id)
    assert ticket is not None
    return ticket.id


@pytest.fixture
def ledger(tmp_path: Path) -> Ledger:
    return Ledger(tmp_path / "superagent.db")


@pytest.fixture
def gated(store: Store, rules: Rules, backend: FakeBackend, ledger: Ledger) -> Router:
    return Router(store, rules, backend, quota=QuotaGate(ledger, SPEC, 20.0))


def test_new_work_waits_while_the_quota_is_under_the_floor_and_says_so_once(
    gated: Router, backend: FakeBackend, ledger: Ledger
) -> None:
    read(ledger, 10, 85)
    assert gated.ingest(request(1)).outcome is Outcome.DISPATCHED
    check_once(gated)
    assert backend.started == []
    assert gated.store.queued_tickets()[0].id == ticket_of(gated, "t1")
    assert [line["state"] for line in gated.status()] == ["queued"]
    assert [unlabelled(text) for _, _, text in gated.relay()] == [
        "Queued: the Claude quota is at 15%, under the 20% floor, it starts when it's back above"
    ]


def test_the_tightest_window_counts(gated: Router, backend: FakeBackend, ledger: Ledger) -> None:
    read(ledger, 81, 5)
    gated.ingest(request(1))
    assert backend.started == []


def test_held_work_starts_oldest_first_once_a_fresh_reading_is_back_above(
    gated: Router, backend: FakeBackend, ledger: Ledger
) -> None:
    read(ledger, 90)
    for number in (1, 2, 3):
        gated.ingest(request(number))
    check_once(gated)
    assert backend.started == []
    read(ledger, 50)
    check_once(gated)
    assert [started[0] for started in backend.started] == [ticket_of(gated, f"t{number}") for number in (1, 2, 3)]
    assert gated.store.queued_tickets() == []


def test_the_cap_still_applies_once_the_quota_is_back(
    store: Store, rules: Rules, backend: FakeBackend, ledger: Ledger
) -> None:
    capped = Router(store, rules, backend, max_running=1, quota=QuotaGate(ledger, SPEC, 20.0))
    read(ledger, 90)
    capped.ingest(request(1))
    capped.ingest(request(2))
    read(ledger, 50)
    check_once(capped)
    assert [started[0] for started in backend.started] == [ticket_of(capped, "t1")]
    assert capped.store.queued_tickets()[0].id == ticket_of(capped, "t2")


@pytest.mark.parametrize("age", [None, 2 * HOUR + 60])
def test_no_reading_or_a_stale_one_holds_nothing(
    gated: Router, backend: FakeBackend, ledger: Ledger, age: float | None
) -> None:
    if age is not None:
        read(ledger, 95, age=age)
    gated.ingest(request(1))
    assert len(backend.started) == 1


def test_a_frequent_poll_still_gets_a_quarter_hour_before_its_reading_is_stale(
    store: Store, rules: Rules, backend: FakeBackend, ledger: Ledger
) -> None:
    every_tick = ConnectorSpec("quota", "codexbar", every_seconds=0.0, track=False)
    router = Router(store, rules, backend, quota=QuotaGate(ledger, every_tick, 20.0))
    read(ledger, 95, age=600)
    router.ingest(request(1))
    assert backend.started == []


def test_held_work_starts_when_its_reading_goes_stale(gated: Router, backend: FakeBackend, ledger: Ledger) -> None:
    read(ledger, 95)
    gated.ingest(request(1))
    read(ledger, 95, age=3 * HOUR)
    check_once(gated)
    assert len(backend.started) == 1


def test_a_restart_is_not_held(gated: Router, backend: FakeBackend, ledger: Ledger) -> None:
    gated.ingest(request(1))
    running = ticket_of(gated, "t1")
    read(ledger, 95)
    for times in (3, 1):
        assignment = gated.store.running_assignments()[0]
        for _ in range(times):
            gated.store.add_report(assignment.id, backend.started[-1][2], ReportState.PROGRESS, "same")
        actions = [result.action for result in check_once(gated)]
    assert actions == [RepairAction.RESTART]
    assert [entry[0] for entry in backend.started] == [running, running]


def test_an_answer_resumes_its_task_while_the_quota_is_low(gated: Router, backend: FakeBackend, ledger: Ledger) -> None:
    gated.ingest(request(1))
    parked = ticket_of(gated, "t1")
    assignment = gated.store.running_assignments()[0]
    gated.store.add_report(assignment.id, backend.started[0][2], ReportState.BLOCKED, "two ways", "A or B?")
    read(ledger, 95)
    assert gated.answer(parked, "use A", "alice").status is TicketStatus.OPEN
    assert [entry[0] for entry in backend.started] == [parked, parked]


def test_the_floor_reads_the_only_codexbar_connector() -> None:
    config = parse_config(WORKER + "quota_floor = 20\n" + CODEXBAR)
    assert (config.quota_floor, config.quota_source) == (20, "quota")
    assert parse_config(WORKER + CODEXBAR).quota_floor == 0


def test_quota_source_picks_one_of_several_codexbar_connectors() -> None:
    other = '[connectors.mini]\ntype = "codexbar"\n'
    config = parse_config(WORKER + 'quota_floor = 12.5\nquota_source = "mini"\n' + CODEXBAR + other)
    assert (config.quota_floor, config.quota_source) == (12.5, "mini")
    with pytest.raises(ConfigError, match="quota_source must say which"):
        parse_config(WORKER + "quota_floor = 20\n" + CODEXBAR + other)


@pytest.mark.parametrize(
    ("worker", "connectors", "message"),
    [
        ("quota_floor = -1", CODEXBAR, "quota_floor must be a percent"),
        ("quota_floor = 101", CODEXBAR, "quota_floor must be a percent"),
        ("quota_floor = true", CODEXBAR, "quota_floor must be a percent"),
        ('quota_floor = "20"', CODEXBAR, "quota_floor must be a percent"),
        ("quota_floor = 20", "", "reads the claude quota from a codexbar connector"),
        ('quota_floor = 20\nquota_source = "notes"', CODEXBAR, "quota_source must name a codexbar connector"),
        ("quota_source = 3", CODEXBAR, "quota_source must name a codexbar connector"),
    ],
)
def test_bad_quota_settings_are_refused(worker: str, connectors: str, message: str) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_config(WORKER + worker + "\n" + connectors)


def home_with_floor(tmp_path: Path) -> Path:
    home = tmp_path / "sa"
    home.mkdir()
    sources = '[sources.chat]\npolicy = "explicit_only"\nallow = ["alice"]\n'
    config = sources + '[worker]\nargv = ["true", "{brief}"]\nquota_floor = 20\n' + CODEXBAR
    (home / CONFIG_FILENAME).write_text(config, encoding="utf-8")
    return home


def test_the_brief_says_how_many_tasks_the_quota_holds(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    home = home_with_floor(tmp_path)
    read(Ledger(home / DB_FILENAME), 88)
    main(["--home", str(home), "brief"])
    assert "Held while" not in capsys.readouterr().out
    store, rules = Store(home / DB_FILENAME), parse_config((home / CONFIG_FILENAME).read_text()).rules
    router = Router(store, rules, FakeBackend(), quota=QuotaGate(Ledger(home / DB_FILENAME), SPEC, 20.0))
    router.ingest(request(1))
    router.ingest(request(2))
    main(["--home", str(home), "brief"])
    printed = capsys.readouterr().out
    assert "Held while the Claude quota is at 12%, under the 20% floor (2)" in printed
    assert "task 1" in printed and "task 2" in printed


def test_doctor_says_when_the_gate_has_no_fresh_reading(tmp_path: Path) -> None:
    home = home_with_floor(tmp_path)
    assert Check("quota floor", Status.WARN, "no claude reading from quota yet, so nothing is held") in diagnose(
        home, poll=False
    )
    ledger = Ledger(home / DB_FILENAME)
    read(ledger, 88, age=3 * HOUR)
    stale = next(check for check in diagnose(home, poll=False) if check.name == "quota floor")
    assert stale.status is Status.WARN and "180 minutes old, so nothing is held" in stale.detail
    read(ledger, 88)
    assert Check("quota floor", Status.OK, "claude at 12% left, under the 20% floor, so new work waits") in diagnose(
        home, poll=False
    )


def test_doctor_is_quiet_about_the_quota_without_a_floor(tmp_path: Path) -> None:
    home = tmp_path / "sa"
    home.mkdir()
    (home / CONFIG_FILENAME).write_text(CODEXBAR, encoding="utf-8")
    assert "quota floor" not in [check.name for check in diagnose(home, poll=False)]


@pytest.fixture
def capped(store: Store, rules: Rules, backend: FakeBackend, ledger: Ledger) -> Router:
    return Router(store, rules, backend, max_running=1, quota=QuotaGate(ledger, SPEC, 20.0))


def park(router: Router, backend: FakeBackend, trigger_id: str) -> str:
    assignment = router.store.running_assignments()[0]
    router.store.add_report(assignment.id, backend.started[-1][2], ReportState.BLOCKED, "two ways", "A or B?")
    return ticket_of(router, trigger_id)


def test_an_answer_does_not_wait_behind_held_tasks(capped: Router, backend: FakeBackend, ledger: Ledger) -> None:
    capped.ingest(request(1))
    parked = park(capped, backend, "t1")
    read(ledger, 95)
    capped.ingest(request(2))
    capped.answer(parked, "use A", "alice")
    assert [entry[0] for entry in backend.started] == [parked, parked]


def test_a_queued_answer_starts_past_held_tasks_once_a_slot_frees(
    capped: Router, backend: FakeBackend, ledger: Ledger
) -> None:
    capped.ingest(request(1))
    parked = park(capped, backend, "t1")
    capped.ingest(request(2))
    running = ticket_of(capped, "t2")
    read(ledger, 95)
    capped.ingest(request(3))
    capped.answer(parked, "use A", "alice")
    assert [entry[0] for entry in backend.started] == [parked, running]
    assignment = capped.store.running_assignments()[0]
    capped.store.add_report(assignment.id, backend.started[-1][2], ReportState.READY, "done")
    check_once(capped)
    assert [entry[0] for entry in backend.started] == [parked, running, parked]
    assert [ticket.id for ticket in capped.store.queued_tickets()] == [ticket_of(capped, "t3")]
