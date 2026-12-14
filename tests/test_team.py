from __future__ import annotations

import json
import shlex
import subprocess
from pathlib import Path

import pytest

from superagent.cli import main
from superagent.config import CONFIG_FILENAME, parse_config
from superagent.team import SCRIPT_FILENAME

FAKE_HERMES = """#!/bin/sh
printf '%s\\n' "$*" >> {log}
if [ "$*" = "-p default config get gateway.profile_routes --json" ]; then
  {answer}
fi
"""


class Machine:
    def __init__(self, root: Path) -> None:
        self.home = root / "my team"
        self.log = root / "calls"
        self.hermes = root / "hermes"
        self.answers("echo '[]'")

    def answers(self, shell: str) -> None:
        self.hermes.write_text(FAKE_HERMES.format(log=shlex.quote(str(self.log)), answer=shell), encoding="utf-8")
        self.hermes.chmod(0o755)

    def has_routes(self, routes: object) -> None:
        self.answers(f"echo {shlex.quote(json.dumps(routes))}")

    def setup(self, *extra: str) -> int:
        team = ("--hermes", str(self.hermes), "--team", "discord:42", "--owner", "7")
        return main(["--home", str(self.home), "setup", *team, *extra])

    def run_script(self) -> list[str]:
        self.log.unlink()
        subprocess.run(["sh", str(self.home / SCRIPT_FILENAME)], check=True, capture_output=True)
        return self.log.read_text(encoding="utf-8").splitlines()

    def routes_set(self) -> object:
        prefix = "-p default config set gateway.profile_routes "
        return json.loads(next(call for call in self.run_script() if call.startswith(prefix)).removeprefix(prefix))


@pytest.fixture
def machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Machine:
    monkeypatch.setattr("superagent.starter.which", lambda name: None)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    return Machine(tmp_path)


def test_the_config_lets_only_the_owner_start_work_and_sends_through_the_profile_with_the_bot(machine: Machine) -> None:
    assert machine.setup("--alerts", "discord:1") == 0
    text = (machine.home / CONFIG_FILENAME).read_text(encoding="utf-8")
    config = parse_config(text)
    assert '[sources."discord"]\npolicy = "explicit_only"\nallow = ["7"]' in text
    assert config.worker_argv[:4] == (str(machine.hermes), "-p", "worker", "chat")
    assert config.send_argv[:4] == (str(machine.hermes), "-p", "default", "send")


def test_setup_changes_nothing_in_hermes_until_the_script_is_run(machine: Machine) -> None:
    assert machine.setup() == 0
    assert machine.log.read_text(encoding="utf-8") == "-p default config get gateway.profile_routes --json\n"


def test_the_script_gives_each_profile_its_role_and_the_shared_home(machine: Machine) -> None:
    assert machine.setup() == 0
    calls = machine.run_script()
    settings = "config set plugins.entries.hermes-superagent.settings"
    assert [call.split()[2] for call in calls[:3]] == ["router", "worker", "watchdog"]
    for name in ("router", "worker", "watchdog"):
        assert f"-p {name} plugins enable hermes-superagent" in calls
        assert f"-p {name} {settings}.role {name}" in calls
        assert f"-p {name} {settings}.home {machine.home}" in calls
    assert "-p worker config set terminal.backend docker" in calls
    assert "-p router tools disable --platform discord terminal file" in calls


def test_a_profile_cloned_without_the_plugin_gets_it_installed(machine: Machine) -> None:
    assert machine.setup() == 0
    assert "plugins install" not in "\n".join(machine.run_script())
    failing = 'case "$*" in *"plugins enable"*) exit 1;; esac\n'
    machine.hermes.write_text(machine.hermes.read_text(encoding="utf-8") + failing, encoding="utf-8")
    assert "-p worker plugins install AirKyzzZ/hermes-superagent --enable" in machine.run_script()


def test_the_channel_is_routed_to_the_router_next_to_the_routes_already_there(machine: Machine) -> None:
    other = {"name": "ops", "platform": "discord", "chat_id": "9", "profile": "ops"}
    machine.has_routes([other])
    assert machine.setup() == 0
    mine = {"name": "superagent", "platform": "discord", "chat_id": "42", "profile": "router"}
    assert machine.routes_set() == [other, mine]


def test_a_channel_already_routed_to_the_router_is_not_routed_twice(machine: Machine) -> None:
    routes = [{"name": "mine", "platform": "discord", "chat_id": 42, "profile": "router"}]
    machine.has_routes(routes)
    assert machine.setup() == 0
    assert machine.routes_set() == routes


def test_no_routes_set_yet_is_not_an_error(machine: Machine) -> None:
    machine.answers("echo 'Config key not set: gateway.profile_routes' >&2; exit 1")
    assert machine.setup() == 0


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        ("echo 'config.yaml is broken' >&2; exit 1", "config.yaml is broken"),
        ("echo oops", "couldn't read gateway.profile_routes"),
        (
            """echo '[{"platform": "discord", "chat_id": "42", "profile": "ops"}]'""",
            "discord:42 already goes to the ops profile",
        ),
    ],
)
def test_routes_it_cant_extend_safely_stop_setup_before_it_writes(
    machine: Machine, capsys: pytest.CaptureFixture[str], answer: str, message: str
) -> None:
    machine.answers(answer)
    assert machine.setup() == 2
    assert message in capsys.readouterr().err
    assert not machine.home.exists()


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (("--team", "discord"), "such as discord:123"),
        (("--team", ":42"), "such as discord:123"),
        (("--owner", ""), "--team needs --owner"),
        (("--team", ""), "such as discord:123"),
        (("--hermes", ""), "no hermes to set up"),
    ],
)
def test_incomplete_team_options_are_refused(
    machine: Machine, capsys: pytest.CaptureFixture[str], args: tuple[str, ...], message: str
) -> None:
    assert machine.setup(*args) == 2
    assert message in capsys.readouterr().err
    assert not machine.home.exists()


def test_the_steps_name_the_script_the_restart_and_the_watchdog_tick_once(
    machine: Machine, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("superagent.cli.shutil.which", lambda name: None)
    assert machine.setup() == 0
    out = capsys.readouterr().out
    assert f"sh '{machine.home / SCRIPT_FILENAME}'" in out
    assert f"{machine.hermes} -p default gateway restart" in out
    assert f"{machine.hermes} -p watchdog superagent tick" in out and out.count(" tick`") == 1
    assert "Install Docker" in out


def test_a_config_that_exists_is_kept_and_the_blocks_to_add_are_shown(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["--home", str(machine.home), "setup"]) == 0
    config = machine.home / CONFIG_FILENAME
    before = config.read_text(encoding="utf-8")
    capsys.readouterr()
    assert machine.setup() == 0
    out = capsys.readouterr().out
    shown = out.partition("\n\n")[2].partition("\nNext:")[0]
    added = parse_config(f"{before}\n{shown}")
    assert config.read_text(encoding="utf-8") == before
    assert added.worker_argv[2] == "worker" and added.send_argv[1:3] == ("-p", "default")
    assert (machine.home / SCRIPT_FILENAME).exists() and "team-setup.sh" in out


def test_the_script_stops_at_the_first_command_that_fails(machine: Machine) -> None:
    assert machine.setup() == 0
    machine.log.unlink()
    machine.hermes.write_text(f"#!/bin/sh\necho x >> {shlex.quote(str(machine.log))}\nexit 1\n", encoding="utf-8")
    ran = subprocess.run(["sh", str(machine.home / SCRIPT_FILENAME)], check=False, capture_output=True)
    assert ran.returncode != 0 and machine.log.read_text(encoding="utf-8") == "x\n"
