from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from superagent.cli import main
from superagent.router import NotAdmittedError
from superagent.runtime import open_runtime

from .test_panel import panel_cli
from .test_runtime import home_with_config


def test_cancelling_an_unknown_or_ended_ticket_says_so_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = home_with_config(tmp_path)
    assert main(["--home", str(home), "cancel", "tk-typo"]) == 1
    assert "no such ticket: tk-typo; superagent status lists the open tickets" in capsys.readouterr().err
    ingest = ["ingest", "--source", "github", "--thread", "pr/9", "--actor", "alice", "--text", "fix", "--addressed"]
    main(["--home", str(home), *ingest])
    ticket = open_runtime(home).store.list_tickets()[0].id
    assert main(["--home", str(home), "cancel", ticket]) == 0
    capsys.readouterr()
    assert main(["--home", str(home), "cancel", ticket]) == 1
    assert f"ticket {ticket} has already ended" in capsys.readouterr().err


def test_a_locked_database_is_named_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = home_with_config(tmp_path)
    open_runtime(home)
    monkeypatch.setattr("superagent.store.BUSY_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr("superagent.ledger.BUSY_TIMEOUT_SECONDS", 0.05)
    holder = sqlite3.connect(home / "superagent.db", isolation_level=None)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        assert main(["--home", str(home), "status"]) == 1
    finally:
        holder.close()
    assert "superagent.db is busy or locked (database is locked)" in capsys.readouterr().err


def readonly_error() -> None:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("CREATE TABLE t (x)")
    finally:
        connection.close()


def test_a_read_only_database_is_named_and_other_sqlite_errors_still_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = home_with_config(tmp_path)
    monkeypatch.setattr("superagent.cli.open_runtime", lambda *args, **kwargs: readonly_error())
    assert main(["--home", str(home), "status"]) == 1
    assert "superagent.db can't be opened or written (attempt to write a readonly database)" in capsys.readouterr().err

    def missing_table(*args: object, **kwargs: object) -> None:
        sqlite3.connect(":memory:").execute("SELECT * FROM missing")

    monkeypatch.setattr("superagent.cli.open_runtime", missing_table)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        main(["--home", str(home), "status"])


def test_a_database_that_cannot_be_opened_is_named_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = home_with_config(tmp_path)
    (home / "superagent.db").mkdir()
    assert main(["--home", str(home), "status"]) == 1
    assert "superagent.db can't be opened or written (unable to open database file)" in capsys.readouterr().err


def test_a_file_the_home_cannot_open_is_named_and_other_permission_errors_still_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    home = home_with_config(tmp_path)

    def denied(home: Path, *args: object, **kwargs: object) -> None:
        raise PermissionError(13, "Permission denied", str(home / "superagent.toml"))

    monkeypatch.setattr("superagent.cli.open_runtime", denied)
    assert main(["--home", str(home), "status"]) == 1
    assert f"can't open {home / 'superagent.toml'} (Permission denied)" in capsys.readouterr().err

    def not_admitted(*args: object, **kwargs: object) -> None:
        raise NotAdmittedError("not admitted")

    monkeypatch.setattr("superagent.cli.open_runtime", not_admitted)
    with pytest.raises(NotAdmittedError):
        main(["--home", str(home), "status"])


@pytest.mark.parametrize("port", ["-1", "70000"])
def test_a_port_out_of_range_is_refused_without_a_traceback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], port: str
) -> None:
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr("superagent.cli.serve", lambda *args: calls.append(args))
    assert panel_cli(tmp_path, "--port", port) == 2
    assert f"--port takes a port from 1 to 65535, or 0 for any free one, not {port}" in capsys.readouterr().err
    assert calls == []
