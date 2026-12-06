from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import stat
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

import pytest

from superagent.config import LAST_GOOD_FILENAME, ConfigError, parse_config
from superagent.domain import RepairAction, ReportState, Trigger
from superagent.gate import SemanticRule
from superagent.router import ASSESS_ATTEMPTS, MAX_ASSESS_BATCH, Assessment, Router
from superagent.runtime import Runtime, _alert_key, open_runtime, tick
from superagent.store import Store
from superagent.worker import IDENTITY_FILENAME

from .conftest import FakeBackend
from .test_watchdog import FailingJudge

CONFIG = f"""
[sources.github]
policy = "candidate"
allow = ["alice"]

[[semantic]]
name = "r"
text = "t"

[worker]
argv = ["{sys.executable}", "-c", "pass", "{{brief}}"]

[outbound]
argv = ["{sys.executable}", "-c", "raise SystemExit(1)", "{{channel}}", "{{text}}"]
"""


class BrokenAssessor:
    def assess(self, batch: Sequence[Trigger], rules: Sequence[SemanticRule]) -> Sequence[Assessment]:
        raise ValueError("assessor returned nothing usable")


def home_with_config(tmp_path: Path, config: str = CONFIG) -> Path:
    (tmp_path / "superagent.toml").write_text(config, encoding="utf-8")
    return tmp_path


def test_a_broken_assessor_does_not_stop_the_watchdog(tmp_path: Path) -> None:
    runtime = open_runtime(home_with_config(tmp_path))
    runtime.router.ingest(Trigger("c1", "github", "pr/1", "alice", "looks broken"))
    runtime.router.ingest(Trigger("c2", "github", "pr/2", "alice", "fix it", "pr/2", True))
    result = tick(runtime, assessor=BrokenAssessor())
    assert result.errors == ("assess: assessor returned nothing usable",)
    assert len(result.checks) == 1


def test_a_failed_outbound_command_does_not_crash_the_tick(tmp_path: Path) -> None:
    runtime = open_runtime(home_with_config(tmp_path))
    runtime.router.ingest(Trigger("t1", "github", "pr/1", "alice", "fix it", "pr/1", True))
    assignment = runtime.store.running_assignments()[0]
    runtime.store.end_assignment(assignment.id)
    assert tick(runtime).errors == ()


def test_overlapping_ticks_skip(tmp_path: Path) -> None:
    runtime = open_runtime(home_with_config(tmp_path))
    fd = os.open(tmp_path / "tick.lock", os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        assert tick(runtime).skipped is True
    finally:
        os.close(fd)
    assert tick(runtime).skipped is False


def test_config_rejects_a_typo_in_watchdog_keys() -> None:
    with pytest.raises(ConfigError, match="unknown"):
        parse_config('[worker]\nargv = ["w", "{brief}"]\n[watchdog]\nstall_after_second = 5')


def test_config_requires_a_brief_placeholder() -> None:
    with pytest.raises(ConfigError, match="brief"):
        parse_config('[worker]\nargv = ["w"]')


def test_cli_ingest_defaults_the_channel_to_the_thread(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from superagent.cli import main

    home_with_config(tmp_path)
    code = main(
        ["--home", str(tmp_path), "ingest", "--source", "github", "--thread", "pr/9", "--actor", "alice"]
        + ["--text", "fix", "--addressed"]
    )
    assert code == 0
    assert json.loads(capsys.readouterr().out)["outcome"] == "dispatched"
    assert open_runtime(tmp_path).store.list_tickets()[0].channel == "pr/9"


class RecordingAssessor:
    def __init__(self) -> None:
        self.batches: list[int] = []

    def assess(self, batch: Sequence[Trigger], rules: Sequence[SemanticRule]) -> Sequence[Assessment]:
        self.batches.append(len(batch))
        return []


def test_a_broken_config_keeps_the_last_good_one_and_says_so(tmp_path: Path) -> None:
    home = home_with_config(tmp_path)
    open_runtime(home)
    assert stat.S_IMODE((home / LAST_GOOD_FILENAME).stat().st_mode) == 0o600
    (home / "superagent.toml").write_text(CONFIG.replace('policy = "candidate"', 'policy = "candidate'))
    runtime = open_runtime(home)
    assert runtime.config.rules.sources["github"].allow == frozenset({"alice"})
    errors = tick(runtime).errors
    assert any(error.startswith("config: ") and "last good config" in error for error in errors)


def test_a_broken_config_with_no_good_one_fails_loudly(tmp_path: Path) -> None:
    (tmp_path / "superagent.toml").write_text("[sources.github\n")
    with pytest.raises(ConfigError):
        open_runtime(tmp_path)


@pytest.mark.parametrize(
    "typo",
    [
        '[sources.github]\npolicy = "candidate"\nallowed = ["alice"]\n',
        "[workers]\nargv = []\n",
        '[[semantic]]\nname = "r"\ntxt = "t"\n',
    ],
)
def test_config_rejects_unknown_keys(typo: str) -> None:
    with pytest.raises(ConfigError, match="unknown"):
        parse_config(typo + '\n[worker]\nargv = ["w", "{brief}"]\n')


@pytest.mark.parametrize(
    "section",
    [
        "sources = 1\n",
        'sources = ["github"]\n',
        "[sources]\ngithub = 1\n",
        "semantic = 1\n",
        "semantic = [1]\n",
        "watchdog = 1\n",
        "[worker]\nargv = 1\n",
        "[worker]\nargv = [1]\n",
        '[worker]\nargv = "w {brief}"\n',
        '[worker]\nargv = ["w", "{brief}"]\nallow_same_user = "false"\n',
        '[outbound]\nargv = "echo"\n',
        '[watchdog]\nnudge_budget = "2"\n',
        "[watchdog]\nrepeat_limit = 1.5\n",
        "[watchdog]\nstall_after_seconds = true\n",
        "[digest]\nchannel = 1\n",
        '[sources.github]\npolicy = "candidate"\nallow = "alice"\n',
        '[sources.github]\npolicy = "candidate"\nbots = "ci"\n',
        '[sources.github]\npolicy = "candidate"\npass_strangers = "false"\n',
        '[sources.github]\npolicy = "candidate"\nvia_router = "no"\n',
        '[sources.github]\npolicy = "candidate"\nnotify = 1\n',
        '[[semantic]]\nname = 1\ntext = "t"\n',
    ],
)
def test_config_refuses_a_value_of_the_wrong_type(section: str) -> None:
    with pytest.raises(ConfigError):
        parse_config(section)


def test_a_wrong_typed_edit_keeps_the_last_good_config(tmp_path: Path) -> None:
    home = home_with_config(tmp_path)
    open_runtime(home)
    (home / "superagent.toml").write_text(CONFIG.replace('allow = ["alice"]', 'allow = ["alice"]\npass_strangers = 1'))
    runtime = open_runtime(home)
    assert runtime.config.rules.sources["github"].pass_strangers is False
    assert any("pass_strangers" in error and "last good config" in error for error in tick(runtime).errors)


def test_candidate_assessment_takes_a_bounded_batch(tmp_path: Path) -> None:
    runtime = open_runtime(home_with_config(tmp_path))
    for number in range(MAX_ASSESS_BATCH + 5):
        runtime.router.ingest(Trigger(f"c{number}", "github", f"pr/{number}", "alice", "looks broken"))
    assessor = RecordingAssessor()
    tick(runtime, assessor=assessor)
    tick(runtime, assessor=assessor)
    assert assessor.batches == [MAX_ASSESS_BATCH, 5]


def test_a_batch_that_keeps_failing_is_given_up(tmp_path: Path) -> None:
    runtime = open_runtime(home_with_config(tmp_path))
    runtime.router.ingest(Trigger("c1", "github", "pr/1", "alice", "looks broken"))
    for _ in range(ASSESS_ATTEMPTS):
        tick(runtime, assessor=BrokenAssessor())
    assert runtime.store.pending_candidates() == []
    assert runtime.store.assessment_of("c1") == "assessment failed"


def test_an_undelivered_message_fails_every_tick_until_it_is_sent_or_dropped(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from superagent.cli import main

    home = home_with_config(tmp_path)
    runtime = open_runtime(home)
    runtime.router.ingest(Trigger("c2", "github", "pr/2", "alice", "fix it", "pr/2", True))
    [assignment] = runtime.store.running_assignments()
    identity = home / "workers" / assignment.ticket_id / assignment.id / IDENTITY_FILENAME
    token = json.loads(identity.read_text())["token"]
    runtime.store.add_report(assignment.id, token, ReportState.READY, "done")
    for _ in range(8):
        assert any("not delivered yet" in error for error in tick(runtime).errors)
    assert runtime.store.undelivered_count() == 1
    assert main(["--home", str(home), "outbox"]) == 0
    [listed] = json.loads(capsys.readouterr().out)
    assert listed["attempts"] == 1
    assert main(["--home", str(home), "outbox", "--drop", str(listed["seq"]), "--reason", "bad channel"]) == 0
    assert main(["--home", str(home), "outbox", "--drop", str(listed["seq"])]) == 1
    assert tick(runtime).errors == ()


def test_old_ignored_events_are_pruned(tmp_path: Path) -> None:
    runtime = open_runtime(home_with_config(tmp_path))
    runtime.router.ingest(Trigger("x1", "unknown", "", "mallory", "secret stuff"))
    assert runtime.store.prune_ignored_triggers(0.0) == 1
    assert runtime.store.get_trigger("x1") is None


def test_a_config_without_workers_is_fine_until_a_worker_is_needed(tmp_path: Path) -> None:
    (tmp_path / "superagent.toml").write_text('[sources.chat]\npolicy = "explicit_only"\nallow = ["alice"]\n')
    runtime = open_runtime(tmp_path)
    assert runtime.config.worker_argv == ()
    assert tick(runtime).errors == ()
    with pytest.raises(OSError, match="no \\[worker\\] argv"):
        runtime.router.ingest(Trigger("w1", "chat", "th", "alice", "do it", "th", True))


def failing_judge_runtime(tmp_path: Path, alert_after: int) -> tuple[Runtime, FakeBackend]:
    alerting = CONFIG + f'\n[channels]\nalerts = "discord:alerts"\n\n[tick]\nalert_after_seconds = {alert_after}\n'
    runtime = open_runtime(home_with_config(tmp_path, alerting))
    backend = FakeBackend()
    runtime = replace(runtime, router=Router(runtime.store, runtime.config.rules, backend))
    runtime.router.ingest(Trigger("c2", "github", "pr/2", "alice", "fix it", "pr/2", True))
    [assignment] = runtime.store.running_assignments()
    runtime.store.add_report(assignment.id, backend.started[0][2], ReportState.PROGRESS, "reading the code")
    return runtime, backend


def judge_alerts(runtime: Runtime) -> list[str]:
    return [message.text for message in runtime.store.pending_outbox() if "drift judge" in message.text]


def test_a_failed_drift_judge_alerts_and_stays_reported_between_reports(tmp_path: Path) -> None:
    runtime, _ = failing_judge_runtime(tmp_path, 0)
    failure = "watchdog: drift judge unavailable: provider down"
    result = tick(runtime, judge=FailingJudge())
    assert [check.action for check in result.checks] == [RepairAction.NONE]
    assert failure in result.warnings and failure not in result.errors
    assert judge_alerts(runtime) == [f"Alert: {failure}"]
    quiet = tick(runtime, judge=FailingJudge())
    assert failure in quiet.warnings
    assert judge_alerts(runtime) == [f"Alert: {failure}"]


def test_one_failed_judgement_waits_out_the_alert_delay(tmp_path: Path) -> None:
    runtime, _ = failing_judge_runtime(tmp_path, 300)
    assert "watchdog: drift judge unavailable: provider down" in tick(runtime, judge=FailingJudge()).warnings
    assert judge_alerts(runtime) == []


def test_a_crashing_watchdog_check_keeps_the_judge_warning_up(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runtime, _ = failing_judge_runtime(tmp_path, 0)
    failure = "watchdog: drift judge unavailable: provider down"
    tick(runtime, judge=FailingJudge())

    def crash(*args: object, **kwargs: object) -> None:
        raise OSError("could not start a worker")

    monkeypatch.setattr("superagent.runtime.check_once", crash)
    result = tick(runtime, judge=FailingJudge())
    assert failure in result.warnings
    assert judge_alerts(runtime) == [f"Alert: {failure}"]


def stamped_version(path: Path, version: int | None = None) -> int:
    connection = sqlite3.connect(path)
    try:
        if version is not None:
            connection.execute(f"PRAGMA user_version = {version}")
        return int(connection.execute("PRAGMA user_version").fetchone()[0])
    finally:
        connection.close()


def test_a_database_an_older_process_stamped_back_still_opens(tmp_path: Path) -> None:
    path = tmp_path / "s.db"
    Store(path)
    newest = stamped_version(path)
    stamped_version(path, newest - 1)
    Store(path)
    assert stamped_version(path) == newest
    stamped_version(path, newest + 5)
    Store(path)
    assert stamped_version(path) == newest + 5


def test_an_error_keeps_its_alert_key_when_only_its_ids_change() -> None:
    first = "watchdog: drift judge unavailable: Error code: 529 - {'request_id': 'req_011CVa8Nq2'}"
    second = "watchdog: drift judge unavailable: Error code: 529 - {'request_id': 'req_011CVzR4kd'}"
    assert _alert_key(first) == _alert_key(second)
    assert _alert_key(first) != _alert_key("watchdog: drift judge returned nothing usable")


def test_a_failed_send_and_heartbeat_say_what_the_command_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from superagent.cli import main
    from superagent.doctor import diagnose

    refuse = "import sys; sys.stderr.write('x' * 500 + ' unknown channel ' + sys.argv[1]); raise SystemExit(3)"
    ping = "import sys; sys.stderr.write('ping refused'); raise SystemExit(22)"
    config = CONFIG.replace('"raise SystemExit(1)"', json.dumps(refuse)) + (
        f"[heartbeat]\nargv = {json.dumps([sys.executable, '-c', ping, 'https://hc-ping.example/secret-check'])}\n"
    )
    home = home_with_config(tmp_path, config)
    runtime = open_runtime(home)
    runtime.store.queue_message("tk-1", "discord:9", "the private body")
    errors = tick(runtime).errors
    assert any("not delivered yet" in error for error in errors)
    assert main(["--home", str(home), "outbox"]) == 0
    [listed] = json.loads(capsys.readouterr().out)
    assert listed["last_error"].startswith("python") and "exited 3: xxx" in listed["last_error"]
    assert listed["last_error"].endswith("xxx unknown channel discord:9")
    assert "the private body" not in listed["last_error"]
    [outbox] = [check for check in diagnose(home, poll=False) if check.name == "outbox"]
    assert "unknown channel discord:9" in outbox.detail
    runtime.store.drop_message(listed["seq"], "test")
    [heartbeat] = [error for error in tick(open_runtime(home)).errors if error.startswith("heartbeat")]
    assert heartbeat.endswith("exited 22: ping refused") and "secret-check" not in heartbeat


def test_cancelling_an_unknown_or_ended_ticket_says_so_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from superagent.cli import main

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
    from superagent.cli import main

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
    from superagent.cli import main

    home = home_with_config(tmp_path)
    monkeypatch.setattr("superagent.cli.open_runtime", lambda home: readonly_error())
    assert main(["--home", str(home), "status"]) == 1
    assert "superagent.db can't be opened or written (attempt to write a readonly database)" in capsys.readouterr().err

    def missing_table(home: Path) -> None:
        sqlite3.connect(":memory:").execute("SELECT * FROM missing")

    monkeypatch.setattr("superagent.cli.open_runtime", missing_table)
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        main(["--home", str(home), "status"])


def test_a_database_that_cannot_be_opened_is_named_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from superagent.cli import main

    home = home_with_config(tmp_path)
    (home / "superagent.db").mkdir()
    assert main(["--home", str(home), "status"]) == 1
    assert "superagent.db can't be opened or written (unable to open database file)" in capsys.readouterr().err


def test_a_file_the_home_cannot_open_is_named_and_other_permission_errors_still_raise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from superagent.cli import main
    from superagent.router import NotAdmittedError

    home = home_with_config(tmp_path)

    def denied(home: Path) -> None:
        raise PermissionError(13, "Permission denied", str(home / "superagent.toml"))

    monkeypatch.setattr("superagent.cli.open_runtime", denied)
    assert main(["--home", str(home), "status"]) == 1
    assert f"can't open {home / 'superagent.toml'} (Permission denied)" in capsys.readouterr().err

    def not_admitted(home: Path) -> None:
        raise NotAdmittedError("not admitted")

    monkeypatch.setattr("superagent.cli.open_runtime", not_admitted)
    with pytest.raises(NotAdmittedError):
        main(["--home", str(home), "status"])
