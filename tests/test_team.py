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
case "$*" in
  "profile show "*) exit 1;;
  "-p default config get profile_routes --json") {top};;
  "-p default tools list --platform discrod") echo "Unknown platform 'discrod'. Valid: discord" >&2;;
  "-p default config get gateway.profile_routes --json") {answer};;
esac
"""
NOT_SET = "echo 'Config key not set' >&2; exit 1"
READS = [
    "-p default tools list --platform discord",
    "-p default config get profile_routes --json",
    "-p default config get gateway.profile_routes --json",
]


class Machine:
    def __init__(self, root: Path) -> None:
        self.home = root / "my team"
        self.log = root / "calls"
        self.hermes = root / "hermes"
        self.answers("echo '[]'")

    def answers(self, shell: str, top: str = NOT_SET) -> None:
        text = FAKE_HERMES.format(log=shlex.quote(str(self.log)), answer=shell, top=top)
        self.hermes.write_text(text, encoding="utf-8")
        self.hermes.chmod(0o755)

    def refuses(self, command: str) -> None:
        failing = f'case "$*" in *"{command}"*) exit 1;; esac\n'
        self.hermes.write_text(self.hermes.read_text(encoding="utf-8") + failing, encoding="utf-8")

    def has_routes(self, routes: object) -> None:
        self.answers(f"echo {shlex.quote(json.dumps(routes))}")

    def setup(self, *extra: str) -> int:
        team = ("--hermes", str(self.hermes), "--team", "discord:42", "--owner", "7")
        return main(["--home", str(self.home), "setup", *team, *extra])

    def script(self) -> subprocess.CompletedProcess[str]:
        argv = ["sh", str(self.home / SCRIPT_FILENAME)]
        return subprocess.run(argv, check=False, capture_output=True, text=True)

    def run_script(self) -> list[str]:
        self.log.unlink()
        self.script().check_returncode()
        return self.changes()

    def changes(self) -> list[str]:
        calls = self.log.read_text(encoding="utf-8").splitlines()
        return [call for call in calls if call not in READS and not call.startswith("profile show")]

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
    assert machine.log.read_text(encoding="utf-8").splitlines() == READS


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
    machine.refuses("plugins enable")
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
            "discord:42 already go to the ops profile",
        ),
        (
            """echo '[{"platform": "discord", "user_id": "7", "profile": "ops"}]'""",
            "discord:42 already go to the ops profile",
        ),
        (
            """echo '[{"platform": "discord", "chat_id": "42", "profile": "router"},'"""
            """' {"platform": "discord", "chat_id": "42", "user_id": "7", "profile": "ops"}]'""",
            "discord:42 already go to the ops profile",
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
        (("--team", "discord:42:17"), "names a thread"),
        (("--team", "discrod:42"), "Unknown platform"),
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


def test_the_worker_starts_without_the_owners_folders_secrets_or_memory(machine: Machine) -> None:
    assert machine.setup() == 0
    calls = machine.run_script()
    for setting in (
        "terminal.cwd .",
        "terminal.docker_volumes []",
        "terminal.docker_forward_env []",
        "terminal.docker_env {}",
        "terminal.docker_extra_args []",
        "terminal.docker_mount_cwd_to_workspace false",
        "terminal.env_passthrough []",
        "memory.memory_enabled false",
        "memory.user_profile_enabled false",
    ):
        assert f"-p worker config set {setting}" in calls
        assert f"-p router config set {setting}" not in calls


@pytest.mark.parametrize(
    "condition", [{"enabled": False}, {"thread_id": "5"}, {"user_id": "8"}, {"bot_profile": "ops"}, {"guild_id": "1"}]
)
def test_a_route_that_misses_some_of_the_owners_messages_doesnt_count_as_done(
    machine: Machine, condition: dict[str, object]
) -> None:
    partial = {"platform": "discord", "chat_id": "42", "profile": "router", **condition}
    machine.has_routes([partial])
    assert machine.setup() == 0
    routes = machine.routes_set()
    assert isinstance(routes, list) and routes[0] == partial and len(routes) == 2


def test_top_level_routes_that_would_hide_the_new_one_stop_setup(
    machine: Machine, capsys: pytest.CaptureFixture[str]
) -> None:
    machine.answers("echo '[]'", top="""echo '[{"platform": "discord", "profile": "ops"}]'""")
    assert machine.setup() == 2
    assert "at its top level" in capsys.readouterr().err


def test_the_script_changes_nothing_when_a_profile_name_is_taken(machine: Machine) -> None:
    assert machine.setup() == 0
    taken = machine.hermes.read_text(encoding="utf-8").replace('"profile show "*)', '"profile show router")')
    machine.hermes.write_text(taken, encoding="utf-8")
    machine.log.unlink()
    ran = machine.script()
    assert ran.returncode == 1 and "The worker profile already exists" in ran.stderr
    assert machine.changes() == []


def test_the_script_changes_nothing_when_the_routes_changed_since_setup(machine: Machine) -> None:
    assert machine.setup() == 0
    machine.has_routes([{"name": "new", "platform": "discord", "chat_id": "9", "profile": "ops"}])
    machine.log.unlink()
    ran = machine.script()
    assert ran.returncode == 1 and "changed since setup" in ran.stderr
    assert machine.changes() == []


def test_routes_changed_while_the_script_ran_are_kept(machine: Machine) -> None:
    assert machine.setup() == 0
    late = """echo '[{"platform": "discord", "chat_id": "9", "profile": "ops"}]'"""
    machine.answers(f"if grep -q 'profile create' {shlex.quote(str(machine.log))}; then {late}; else echo '[]'; fi")
    machine.log.write_text("", encoding="utf-8")
    ran = machine.script()
    assert ran.returncode == 1 and "changed while this script ran" in ran.stderr
    assert not any("set gateway.profile_routes" in call for call in machine.changes())


def test_the_script_stops_at_the_first_command_that_fails(machine: Machine) -> None:
    assert machine.setup() == 0
    machine.refuses("profile create worker")
    machine.log.unlink()
    assert machine.script().returncode != 0
    assert [call.split()[2] for call in machine.changes()] == ["router", "worker"]
