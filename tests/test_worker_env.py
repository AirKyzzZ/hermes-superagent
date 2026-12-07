from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

from superagent.config import ConfigError, parse_config
from superagent.domain import Assignment, AssignmentStatus, Mandate, Strength, Ticket, TicketStatus
from superagent.worker import SubprocessBackend

WORKER = '[worker]\nargv = ["w", "{brief}"]\n'
DUMP_ENV = (
    "import json, os; open('env.tmp', 'w').write(json.dumps(dict(os.environ))); os.replace('env.tmp', 'env.json')"
)


def started_env(tmp_path: Path, env_names: tuple[str, ...]) -> dict[str, str]:
    backend = SubprocessBackend([sys.executable, "-c", DUMP_ENV, "{brief}"], tmp_path / "w", env_names=env_names)
    mandate = Mandate("v1", "a task", Strength.EXPLICIT, "alice", "chat", "t1")
    backend.start(
        Ticket("tk-1", "a task", mandate, "chat:1", TicketStatus.OPEN),
        Assignment("as-1", "tk-1", 1, AssignmentStatus.RUNNING, None, time.time()),
        "token",
    )
    dumped = tmp_path / "w" / "tk-1" / "as-1" / "env.json"
    deadline = time.time() + 10
    while not dumped.exists():
        assert time.time() < deadline, "the worker never wrote its environment"
        time.sleep(0.05)
    return dict(json.loads(dumped.read_text()))


def test_listed_variables_reach_the_worker_and_others_do_not(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    monkeypatch.setenv("UNLISTED_SECRET", "nope")
    env = started_env(tmp_path, ("ANTHROPIC_API_KEY", "NOT_SET_ANYWHERE"))
    assert env["ANTHROPIC_API_KEY"] == "sk-test"
    assert "UNLISTED_SECRET" not in env
    assert "NOT_SET_ANYWHERE" not in env


def test_without_env_the_worker_gets_the_fixed_set(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert "ANTHROPIC_API_KEY" not in started_env(tmp_path, ())


def test_env_names_are_read_from_the_config() -> None:
    assert parse_config(WORKER + 'env = ["ANTHROPIC_API_KEY", "GH_TOKEN"]\n').worker_env == (
        "ANTHROPIC_API_KEY",
        "GH_TOKEN",
    )
    assert parse_config(WORKER).worker_env == ()


@pytest.mark.parametrize("value", ['"ANTHROPIC_API_KEY"', '["A B"]', '["1ABC"]', '["X=1"]', "[1]"])
def test_bad_env_names_are_refused(value: str) -> None:
    with pytest.raises(ConfigError, match=r"\[worker\] env must be a list of variable names"):
        parse_config(WORKER + f"env = {value}\n")
