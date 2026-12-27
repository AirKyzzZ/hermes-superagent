"""Reopen the same database after killing a router in the middle of dispatch."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from superagent.gate import parse_rules
from superagent.router import Router
from superagent.store import Store
from superagent.watchdog import WatchdogPolicy, check_once
from superagent.worker import SubprocessBackend

from .conftest import RULES
from .test_queue import request

WORKER = """
import os, sys, time
from pathlib import Path

home = Path(sys.argv[1])
(home / f"started-{os.getpid()}").touch()
deadline = time.monotonic() + 15
while not (home / "release").exists() and time.monotonic() < deadline:
    time.sleep(0.02)
"""


def open_router(home: Path) -> Router:
    backend = SubprocessBackend([sys.executable, "-c", WORKER, str(home)], home / "workers")
    return Router(Store(home / "test.db"), parse_rules(RULES), backend, max_running=1)


def crash_at(home: Path, point: str) -> None:
    router = open_router(home)
    save_pid = router.store.set_assignment_pid

    def crash(assignment_id: str, pid: int) -> None:
        if point == "after_pid":
            save_pid(assignment_id, pid)
        os.kill(os.getpid(), signal.SIGKILL)

    if point == "after_exec":
        with patch.object(
            router.store, "mark_inputs_delivered", side_effect=lambda _: os.kill(os.getpid(), signal.SIGKILL)
        ):
            router.ingest(request(1))
        return
    with patch.object(router.store, "set_assignment_pid", crash):
        router.ingest(request(1))


@pytest.mark.parametrize("point", ["before_pid", "after_pid", "after_exec"])
def test_killed_router_leaves_exactly_one_worker_after_recovery(tmp_path: Path, point: str) -> None:
    try:
        killed = subprocess.run(
            [sys.executable, "-m", "tests.test_dispatch_recovery", str(tmp_path), point],
            cwd=Path(__file__).resolve().parents[1],
            timeout=20,
            check=False,
        )
        assert killed.returncode == -signal.SIGKILL
        router = open_router(tmp_path)
        [original] = router.store.running_assignments()
        assert (original.pid is not None) == (point != "before_pid")
        if point == "after_pid":
            deadline = time.monotonic() + 5
            while router.backend.is_alive(original):
                assert not list(tmp_path.glob("started-*"))
                assert time.monotonic() < deadline
                time.sleep(0.02)

        check_once(router, policy=WatchdogPolicy(orphan_after_seconds=0))
        [worker] = router.store.running_assignments()
        assert worker.ticket_id == original.ticket_id
        assert (worker.id == original.id) == (point == "after_exec")
        marker = tmp_path / f"started-{worker.pid}"
        deadline = time.monotonic() + 5
        while not marker.exists():
            assert time.monotonic() < deadline
            time.sleep(0.02)
        check_once(open_router(tmp_path))
        assert list(tmp_path.glob("started-*")) == [marker]
    finally:
        (tmp_path / "release").touch()


def test_exec_failure_is_still_reported(tmp_path: Path) -> None:
    router = open_router(tmp_path)
    router.backend = SubprocessBackend(["./missing-worker"], tmp_path / "workers")
    with pytest.raises(FileNotFoundError, match="missing-worker"):
        router.ingest(request(1))


if __name__ == "__main__":
    crash_at(Path(sys.argv[1]), sys.argv[2])
