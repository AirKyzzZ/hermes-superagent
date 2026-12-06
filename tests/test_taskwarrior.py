from __future__ import annotations

import json
import os
import re
import sys
import tomllib
from pathlib import Path

import pytest

from superagent.connectors import ConnectorSpec, build_connector, parse_specs
from superagent.ledger import ItemState, Ledger
from superagent.polling import poll_sources

FAKE_TASK = Path(__file__).with_name("fake_task.py")
EXPORT = json.loads((Path(__file__).with_name("fixtures") / "task_export.json").read_text())
GUIDE = (Path(__file__).parents[1] / "docs" / "connectors.md").read_text(encoding="utf-8")
BLOCK = re.search(r"## Taskwarrior\n.*?```toml\n(.*?)```", GUIDE, re.S)


@pytest.fixture
def tasks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "tasks.json"
    state.write_text(json.dumps(EXPORT), encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "task"
    wrapper.write_text(f'#!/bin/sh\nexec {sys.executable} {FAKE_TASK} {state} "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return state


def guide_spec() -> ConnectorSpec:
    assert BLOCK
    connectors = tomllib.loads(BLOCK.group(1))["connectors"]
    [body] = connectors.values()
    return parse_specs({"taskwarrior": {**body, "every": "0s"}})[0]


def test_every_pending_or_waiting_task_is_an_item_but_not_a_recurring_template(tasks: Path) -> None:
    poll = build_connector(guide_spec()).poll("")
    assert poll.complete and poll.problems == ()
    titles = sorted(item.title for item in poll.items)
    assert len(titles) == 9 and titles.count("Take out the bins") == 1
    assert {"Sort the receipts", "Renew the insurance"} <= set(titles)
    rent = next(item for item in poll.items if item.title == "Pay the rent")
    assert rent.external_id == "5306aabe-280e-4c8e-a744-e6a119e63f50"


def test_a_task_closes_only_once_taskwarrior_says_completed_or_deleted(tmp_path: Path, tasks: Path) -> None:
    spec = guide_spec()
    ledger, connector = Ledger(tmp_path / "s.db"), build_connector(spec)
    poll_sources(ledger, [spec], {spec.name: connector}, 300)
    status = {"Pay the rent": "completed", "Order keys": "deleted"}
    left = [{**task, "status": status.get(task["description"], task["status"])} for task in EXPORT]
    tasks.write_text(json.dumps([task for task in left if task["description"] != "Call the bank"]), encoding="utf-8")
    poll_sources(ledger, [spec], {spec.name: connector}, 300)
    states = {item.title: (item.state, item.missing_since is not None) for item in ledger.items()}
    assert states["Pay the rent"] == (ItemState.DONE, True)
    assert states["Order keys"] == (ItemState.DONE, True)
    assert states["Call the bank"] == (ItemState.NEW, True)
    assert states["Book the dentist"] == (ItemState.NEW, False)
    assert states["Renew the insurance"] == (ItemState.NEW, False)
