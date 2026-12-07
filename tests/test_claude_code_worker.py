from __future__ import annotations

import json
import os
import re
import shlex
import sys
import time
import tomllib
from pathlib import Path

import pytest

from superagent.cli import main
from superagent.config import ConfigError, parse_config
from superagent.domain import Assignment, AssignmentStatus, Mandate, ReportState, Strength, Ticket, TicketStatus
from superagent.store import Store
from superagent.worker import SubprocessBackend

REPO = Path(__file__).parents[1]
FAKE_CLAUDE = Path(__file__).with_name("fake_claude.py")
GUIDE = (REPO / "docs" / "claude-code-worker.md").read_text(encoding="utf-8")
RECIPE = re.search(r"```toml\n(\[worker\]\n.*?)```", GUIDE, re.S)
GOAL = "fix the flaky cart test"
WRITE_ARGV = (
    "import json, os, sys; open('argv.tmp', 'w').write(json.dumps(sys.argv[1:])); os.replace('argv.tmp', 'argv.json')"
)


def recipe() -> str:
    assert RECIPE
    return RECIPE.group(1)


def wait_for(path: Path) -> None:
    deadline = time.time() + 10
    while not path.exists():
        assert time.time() < deadline, f"{path} never appeared"
        time.sleep(0.05)


@pytest.fixture
def claude_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    python = shlex.quote(sys.executable)
    for name, body in (
        ("claude", f'exec {python} {shlex.quote(str(FAKE_CLAUDE))} "$@"'),
        ("superagent", f'PYTHONPATH={shlex.quote(str(REPO))} exec {python} -m superagent "$@"'),
    ):
        wrapper = bin_dir / name
        wrapper.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
        wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_argv_gets_the_ticket_and_the_absolute_workdir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    argv = [sys.executable, "-c", WRITE_ARGV, "{ticket}", "{workdir}", "read {brief} now", "${ticket} ${workdir}"]
    backend = SubprocessBackend(argv, Path("w"))
    mandate = Mandate("v1", GOAL, Strength.EXPLICIT, "alice", "chat", "t1")
    backend.start(
        Ticket("tk-1", GOAL, mandate, "chat:1", TicketStatus.OPEN),
        Assignment("as-1", "tk-1", 1, AssignmentStatus.RUNNING, None, time.time()),
        "token",
    )
    workdir = tmp_path / "w" / "tk-1" / "as-1"
    wait_for(workdir / "argv.json")
    assert json.loads((workdir / "argv.json").read_text()) == [
        "tk-1",
        str(workdir),
        f"read {workdir}/brief.md now",
        "${ticket} ${workdir}",
    ]


def test_the_recipe_parses() -> None:
    argv = parse_config(recipe()).worker_argv
    assert argv[:2] == ("claude", "-p")
    assert argv[3:] == (
        "--permission-mode",
        "dontAsk",
        "--setting-sources",
        "project",
        "--allowedTools",
        "Edit(./**)",
        "Bash(superagent report *)",
    )
    assert tomllib.loads(recipe())["worker"]["argv"] == list(argv)


def test_an_unknown_placeholder_is_refused() -> None:
    with pytest.raises(ConfigError, match=r"unknown placeholders \['channel'\]"):
        parse_config('[worker]\nargv = ["claude", "-p", "Read {brief}", "{channel}"]\n')


def test_a_shell_variable_is_not_a_placeholder() -> None:
    argv = ["sh", "-c", "cd ${HOME} && worker {brief}"]
    assert parse_config(f"[worker]\nargv = {json.dumps(argv)}\n").worker_argv == tuple(argv)


def test_claude_code_reads_the_brief_and_its_report_lands_on_the_ticket(
    tmp_path: Path, claude_on_path: None, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    (home / "superagent.toml").write_text(
        f'[sources.chat]\npolicy = "explicit_only"\nallow = ["alice"]\n\n{recipe()}', encoding="utf-8"
    )
    common = ["--home", str(home)]
    ingest = ["ingest", "--source", "chat", "--thread", "chat:alice:1", "--actor", "alice", "--addressed"]
    assert main([*common, *ingest, "--text", GOAL]) == 0
    [ticket_id] = json.loads(capsys.readouterr().out)["tickets"]
    store = Store(home / "superagent.db")
    deadline = time.time() + 20
    while not any(report.state is ReportState.READY for report in store.ticket_reports(ticket_id)):
        logs = "\n".join(log.read_text() for log in (home / "workers" / ticket_id).glob("*/worker.log"))
        assert time.time() < deadline, f"no ready report, worker said:\n{logs}"
        time.sleep(0.1)
    reports = store.ticket_reports(ticket_id)
    assert [(report.state, report.summary) for report in reports] == [
        (ReportState.PROGRESS, "read the brief"),
        (ReportState.READY, f"done: {GOAL}"),
    ]
    assert main([*common, "tick"]) == 0
    [relayed] = json.loads(capsys.readouterr().out)["delivered"]
    assert relayed["channel"] == "chat:alice:1"
    assert relayed["text"].startswith(f"Done [{GOAL} · {ticket_id}]: done: {GOAL}")
    assert store.get_ticket(ticket_id).status is TicketStatus.ENDED
