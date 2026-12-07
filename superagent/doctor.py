from __future__ import annotations

import fcntl
import os
import shutil
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from .config import CONFIG_FILENAME, NotSetUpError
from .connectors import ConnectorSpec
from .polling import source_health
from .quota import QuotaGate
from .runtime import TICK_LOCK_FILENAME, Runtime, last_tick, open_runtime

TICK_QUIET_SECONDS = 15 * 60.0
PROBLEMS_SHOWN = 3


class Status(StrEnum):
    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class Check:
    name: str
    status: Status
    detail: str


def diagnose(home: Path, *, poll: bool = True, cli: str = "superagent") -> list[Check]:
    try:
        runtime = open_runtime(home, cli)
    except NotSetUpError as error:
        return [Check("config", Status.FAIL, error.hint(cli))]
    except Exception as error:
        return [Check("config", Status.FAIL, str(error) or type(error).__name__)]
    now = time.time()
    checks = [
        _config(runtime),
        _outbound(runtime),
        _command("heartbeat", runtime.config.heartbeat_argv, "not set, so nothing outside notices a stopped timer"),
        tick_check(runtime.home, runtime.config.tick_deadline_seconds, now, runtime.command),
        _alerts(runtime),
        _outbox(runtime),
    ]
    if runtime.router.quota is not None:
        checks.append(_quota_floor(runtime.router.quota, now))
    if poll and runtime.config.connectors:
        with _tick_lock(home) as held:
            if held:
                checks += [_poll(runtime, spec) for spec in runtime.config.connectors]
            else:
                checks.append(Check("connectors", Status.WARN, "a tick is running, so they weren't polled now"))
    for spec in runtime.config.connectors:
        checks += [
            Check(spec.name, Status.WARN, warning.text)
            for warning in source_health(spec, runtime.ledger.source(spec.name), now, runtime.command)
        ]
    return checks


@contextmanager
def _tick_lock(home: Path) -> Iterator[bool]:
    descriptor = os.open(home / TICK_LOCK_FILENAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(descriptor)


def _config(runtime: Runtime) -> Check:
    if runtime.config.problem:
        return Check("config", Status.FAIL, runtime.config.problem)
    if not runtime.config.alerts_channel:
        return Check("config", Status.WARN, "no alerts channel under [channels], so alerts wait for one")
    count = len(runtime.config.connectors)
    plural = "" if count == 1 else "s"
    return Check("config", Status.OK, f"{count} connector{plural}, alerts to {runtime.config.alerts_channel}")


def _outbound(runtime: Runtime) -> Check:
    config = runtime.config
    channels = [config.alerts_channel, config.brief_channel, config.digest_channel]
    channels += [spec.channel for spec in config.connectors]
    if not config.send_argv and any(channels):
        return Check("outbound", Status.FAIL, "channels are set but [outbound] argv isn't, so their messages are lost")
    return _command("outbound", config.send_argv, "not set, so messages are marked sent and go nowhere")


def _command(name: str, argv: tuple[str, ...], unset: str) -> Check:
    if not argv:
        return Check(name, Status.WARN, unset)
    found = shutil.which(argv[0])
    if found is None:
        return Check(name, Status.FAIL, f"{argv[0]} isn't an executable on this PATH")
    return Check(name, Status.OK, found)


def _minutes(seconds: float) -> str:
    count = round(seconds / 60)
    return "1 minute" if count == 1 else f"{count} minutes"


def tick_check(home: Path, deadline: float, now: float, command: str = "superagent") -> Check:
    record = last_tick(home)
    finished, started = record.get("finished"), record.get("started")
    if isinstance(finished, (int, float)):
        ago = _minutes(now - finished)
        if now - finished > TICK_QUIET_SECONDS:
            return Check("tick", Status.FAIL, f"the last tick finished {ago} ago, is the timer running?")
        return Check("tick", Status.OK, f"the last tick finished {ago} ago")
    if isinstance(started, (int, float)):
        ago = _minutes(now - started)
        if now - started > deadline:
            return Check("tick", Status.FAIL, f"the tick started {ago} ago never finished")
        return Check("tick", Status.OK, f"a tick has been running for {ago}")
    try:
        configured = (home / CONFIG_FILENAME).stat().st_mtime
    except OSError:
        configured = now
    status = Status.FAIL if now - configured > TICK_QUIET_SECONDS else Status.WARN
    return Check("tick", status, f"no tick has run yet, schedule {command} tick every few minutes")


def _alerts(runtime: Runtime) -> Check:
    alerts = runtime.store.active_alerts()
    if not alerts:
        return Check("alerts", Status.OK, "none active")
    shown = "; ".join(str(alert["text"])[:200] for alert in alerts[:PROBLEMS_SHOWN])
    return Check("alerts", Status.FAIL, f"{len(alerts)} active: {shown}")


def _outbox(runtime: Runtime) -> Check:
    failing = runtime.store.failed_send_count()
    waiting = runtime.store.undelivered_count()
    if failing:
        last = runtime.store.last_send_error()
        detail = f"{failing} of {waiting} waiting messages failed to send{', last: ' + last if last else ''}"
        detail += f", see {runtime.command} outbox"
        return Check("outbox", Status.FAIL, detail)
    return Check("outbox", Status.OK, f"{waiting} waiting")


def _quota_floor(gate: QuotaGate, now: float) -> Check:
    reading = gate.reading()
    if reading is None:
        return Check("quota floor", Status.WARN, f"no claude reading from {gate.spec.name} yet, so nothing is held")
    if gate.is_stale(reading, now):
        old = _minutes(now - reading.seen)
        return Check(
            "quota floor", Status.WARN, f"the claude reading from {gate.spec.name} is {old} old, so nothing is held"
        )
    left = f"claude at {reading.remaining:.0f}% left"
    if reading.remaining < gate.floor:
        return Check("quota floor", Status.OK, f"{left}, under the {gate.floor:g}% floor, so new work waits")
    return Check("quota floor", Status.OK, f"{left}, new work waits under {gate.floor:g}%")


def _poll(runtime: Runtime, spec: ConnectorSpec) -> Check:
    started = time.monotonic()
    try:
        result = runtime.connectors[spec.name].poll(runtime.ledger.source(spec.name).cursor)
    except Exception as error:
        return Check(spec.name, Status.FAIL, str(error) or type(error).__name__)
    if result.problems:
        return Check(spec.name, Status.FAIL, "; ".join(result.problems[:PROBLEMS_SHOWN]))
    if result.notes:
        return Check(spec.name, Status.WARN, "; ".join(result.notes[:PROBLEMS_SHOWN]))
    took = time.monotonic() - started
    count = len(result.items)
    return Check(spec.name, Status.OK, f"{count} item{'' if count == 1 else 's'} in {took:.1f}s")
