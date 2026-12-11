from __future__ import annotations

import json
import os
import re
import shlex
import sys
import tomllib
from pathlib import Path

import pytest

from superagent.connectors import ConnectorConfigError, ConnectorError, ConnectorSpec, build_connector, parse_specs
from superagent.ledger import ItemState, Ledger, Upstream
from superagent.polling import poll_sources

FAKE_CURL = Path(__file__).with_name("fake_linear_curl.py")
GUIDE = (Path(__file__).parents[1] / "docs" / "connectors.md").read_text(encoding="utf-8")
BLOCK = re.search(r"## Linear\n.*?```toml\n(.*?)```", GUIDE, re.S)


def issue(number: int, title: str, state: str) -> dict[str, object]:
    return {
        "id": f"9f1c2d3e-0000-4000-8000-{number:012d}",
        "identifier": f"ENG-{number}",
        "title": title,
        "url": f"https://linear.app/acme/issue/ENG-{number}",
        "state": {"type": state},
    }


ISSUES = [
    issue(1, "Fix the login redirect", "started"),
    issue(2, "Write the release notes", "unstarted"),
    issue(3, "Triage the crash report", "triage"),
    issue(4, "Old spike", "completed"),
    issue(5, "Rename the bucket", "backlog"),
]


@pytest.fixture
def linear(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "issues.json"
    state.write_text(json.dumps(ISSUES), encoding="utf-8")
    (tmp_path / "auth").write_text("Authorization: test-key\n", encoding="utf-8")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    wrapper = bin_dir / "curl"
    command = shlex.join([sys.executable, str(FAKE_CURL), str(state)])
    wrapper.write_text(f'#!/bin/sh\nexec {command} "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    return state


def guide_spec(tmp_path: Path, **changes: object) -> ConnectorSpec:
    assert BLOCK
    [body] = tomllib.loads(BLOCK.group(1))["connectors"].values()
    auth = f"@{tmp_path / 'auth'}"
    for key in ("argv", "confirm_argv"):
        body[key] = [auth if part == "@/home/you/.config/linear/auth" else part for part in body[key]]
    return parse_specs({"linear": {**body, "every": "0s", **changes}})[0]


def test_every_open_assigned_issue_is_an_item_titled_with_its_identifier(tmp_path: Path, linear: Path) -> None:
    poll = build_connector(guide_spec(tmp_path)).poll("")
    assert poll.complete and poll.problems == ()
    assert sorted(item.title for item in poll.items) == [
        "ENG-1 Fix the login redirect",
        "ENG-2 Write the release notes",
        "ENG-3 Triage the crash report",
        "ENG-5 Rename the bucket",
    ]
    first = next(item for item in poll.items if item.title.startswith("ENG-1 "))
    assert first.external_id == ISSUES[0]["id"]
    assert first.url == "https://linear.app/acme/issue/ENG-1"


def test_an_issue_closes_only_once_linear_says_completed_or_canceled(tmp_path: Path, linear: Path) -> None:
    spec = guide_spec(tmp_path)
    ledger, connector = Ledger(tmp_path / "s.db"), build_connector(spec)
    poll_sources(ledger, [spec], {spec.name: connector}, 300)
    closed = [issue(1, "Fix the login redirect", "completed"), issue(2, "Write the release notes", "canceled")]
    linear.write_text(json.dumps([*closed, *ISSUES[3:]]), encoding="utf-8")
    poll_sources(ledger, [spec], {spec.name: connector}, 300)
    states = {item.title.split()[0]: (item.state, item.missing_since is not None) for item in ledger.items()}
    assert states["ENG-1"] == (ItemState.DONE, True)
    assert states["ENG-2"] == (ItemState.DONE, True)
    assert states["ENG-3"] == (ItemState.NEW, True)
    assert states["ENG-5"] == (ItemState.NEW, False)
    assert connector.confirm(str(ISSUES[2]["id"])) == Upstream.UNKNOWN


def test_a_wrong_key_fails_the_poll(tmp_path: Path, linear: Path) -> None:
    (tmp_path / "auth").write_text("Authorization: stale-key\n", encoding="utf-8")
    with pytest.raises(ConnectorError):
        build_connector(guide_spec(tmp_path)).poll("")


def test_the_key_never_appears_in_either_command() -> None:
    assert BLOCK and "lin_api" not in BLOCK.group(1) and "$" not in BLOCK.group(1)


def test_confirm_item_that_is_missing_or_null_leaves_the_item_open(tmp_path: Path) -> None:
    script = tmp_path / "answer.py"
    script.write_text("import sys; print(sys.argv[1])", encoding="utf-8")
    for answer in ('{"data": null}', '{"data": {"issue": null}}', '{"other": {}}'):
        spec = parse_specs(
            {
                "probe": {
                    "type": "command",
                    "every": "0s",
                    "argv": [sys.executable, "-c", "print('[]')"],
                    "fields": {"id": "id", "title": "title", "status": "state.type"},
                    "confirm_argv": [sys.executable, str(script), answer, "{id}"],
                    "confirm_item": "data.issue",
                }
            }
        )[0]
        assert build_connector(spec).confirm("abc") == Upstream.UNKNOWN


def test_confirm_item_needs_confirm_argv(tmp_path: Path) -> None:
    with pytest.raises(ConnectorConfigError, match="confirm_item"):
        build_connector(guide_spec(tmp_path, confirm_argv=[], confirm_item="data.issue"))
