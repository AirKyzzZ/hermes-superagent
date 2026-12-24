from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import CONFIG_FILENAME, command_for, parse_config
from .starter import INSTALL_GUIDE, SetupError, outbound_block

PLUGIN = "AirKyzzZ/hermes-superagent"
PLUGIN_NAME = "hermes-superagent"
PROFILES = ("router", "worker", "watchdog")
SENDER = "default"
WORKER_SETTINGS = (
    ("terminal.backend", "docker"),
    ("terminal.cwd", "."),
    ("terminal.docker_volumes", "[]"),
    ("terminal.docker_mount_cwd_to_workspace", "false"),
    ("terminal.docker_extra_args", "[]"),
    ("terminal.docker_forward_env", "[]"),
    ("terminal.docker_env", "{}"),
    ("terminal.docker_shared_container_key", ""),
    ("terminal.env_passthrough", "[]"),
    ("memory.memory_enabled", "false"),
    ("memory.user_profile_enabled", "false"),
)
SCRIPT_FILENAME = "team-setup.sh"
ROUTES_KEY = "gateway.profile_routes"
READ_TIMEOUT_SECONDS = 60


@dataclass(frozen=True)
class Team:
    hermes: str
    platform: str
    chat_id: str
    owner: str


def parse_team(hermes: str, channel: str, owner: str) -> Team:
    platform, _, chat_id = channel.strip().partition(":")
    platform = platform.lower()
    if not platform or not chat_id or chat_id != chat_id.strip():
        raise SetupError("--team needs the channel the router answers in, such as discord:123")
    if re.fullmatch(r"-?\d+:\d+", chat_id):
        raise SetupError(f"{channel} names a thread. Give --team the channel it is in, such as discord:123")
    if not owner.strip():
        raise SetupError("--team needs --owner, your user id on that platform: only that person can start work")
    if not hermes:
        raise SetupError("no hermes to set up. Run it as hermes superagent setup, or pass --hermes with its path")
    return Team(hermes, platform, chat_id, owner.strip())


def team_blocks(team: Team) -> str:
    worker = [team.hermes, "-p", "worker", "chat", "-Q", "--query-file", "{brief}", "-t", "terminal,file,superagent"]
    return (
        f"[sources.{json.dumps(team.platform)}]\n"
        f'policy = "explicit_only"\nallow = {json.dumps([team.owner], ensure_ascii=False)}\n\n'
        f"[worker]\nargv = {json.dumps(worker, ensure_ascii=False)}\n"
    )


def team_config(starter: str, team: Team) -> str:
    text = f"{starter}\n{team_blocks(team)}"
    parse_config(text)
    return text


def blocks_to_add(home: Path, team: Team) -> str:
    return (
        f"{home / CONFIG_FILENAME} already exists and was left as it is. Give it these blocks, "
        f"in place of any with the same name:\n\n{outbound_block(team.hermes, SENDER)}\n\n{team_blocks(team)}\nNext:"
    )


def ask_hermes(hermes: str, *args: str) -> subprocess.CompletedProcess[str]:
    argv = [hermes, "-p", "default", *args]
    try:
        return subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=READ_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SetupError(f"couldn't ask Hermes: {error}") from error


def read_routes(hermes: str, key: str) -> tuple[list[Any], str]:
    result = ask_hermes(hermes, "config", "get", key, "--json")
    raw = result.stdout.rstrip("\n")
    if result.returncode != 0 and "not set" in result.stdout + result.stderr:
        return [], raw
    try:
        routes = json.loads(raw) if result.returncode == 0 else None
    except ValueError:
        routes = None
    if not isinstance(routes, list):
        raise SetupError(f"couldn't read {key} from Hermes: {(result.stderr or result.stdout).strip()[-200:]}")
    return routes, raw


def current_routes(team: Team) -> tuple[list[Any], str]:
    known = ask_hermes(team.hermes, "tools", "list", "--platform", team.platform)
    if "Unknown platform" in known.stdout + known.stderr:
        raise SetupError((known.stderr + known.stdout).strip()[-400:])
    if read_routes(team.hermes, "profile_routes")[0]:
        raise SetupError(
            f"your Hermes config has profile_routes at its top level, which hides {ROUTES_KEY}. "
            "Move them under gateway: first"
        )
    return read_routes(team.hermes, ROUTES_KEY)


def with_router_route(routes: list[Any], team: Team) -> list[Any]:
    covered = False
    for route in routes:
        if not isinstance(route, dict) or route.get("platform") != team.platform or not route.get("enabled", True):
            continue
        if route.get("bot_profile") not in (None, "", "default") or route.get("thread_id"):
            continue
        user, chat = route.get("user_id"), route.get("chat_id")
        here = chat is not None and str(chat) == team.chat_id
        if user is None and not here or user is not None and (str(user) != team.owner or not (chat is None or here)):
            continue
        if route.get("profile") != "router":
            raise SetupError(
                f"your messages in {team.platform}:{team.chat_id} already go to the {route.get('profile')} profile, "
                f"by a route in {ROUTES_KEY}. Pick another channel, or remove that route first"
            )
        covered = covered or user is None and not route.get("guild_id")
    if covered:
        return routes
    return [
        *routes,
        {"name": "superagent", "platform": team.platform, "chat_id": team.chat_id, "profile": "router"},
    ]


def team_commands(team: Team, home: Path, routes: list[Any]) -> list[str]:
    def hermes(profile: str, *args: str) -> str:
        return shlex.join([team.hermes, "-p", profile, *args])

    settings = f"plugins.entries.{PLUGIN_NAME}.settings"
    commands = [
        shlex.join([team.hermes, "profile", "create", name, "--clone-from", "default", "--no-alias"])
        for name in PROFILES
    ]
    commands += [hermes("worker", "config", "set", key, value) for key, value in WORKER_SETTINGS]
    for name in PROFILES:
        enable = hermes(name, "plugins", "enable", PLUGIN_NAME)
        commands += [
            f"{enable} || {hermes(name, 'plugins', 'install', PLUGIN, '--enable')}",
            hermes(name, "config", "set", f"{settings}.role", name),
            hermes(name, "config", "set", f"{settings}.home", str(home.absolute())),
            hermes(name, "config", "set", "plugins.load_timeout_seconds", "60"),
        ]
    return [
        *commands,
        hermes("router", "tools", "disable", "--platform", team.platform, "terminal", "file"),
        hermes("default", "config", "set", ROUTES_KEY, json.dumps(with_router_route(routes, team))),
    ]


def team_script(team: Team, commands: list[str], routes: str) -> str:
    hermes = shlex.quote(team.hermes)
    taken = (
        "profile already exists, so nothing was changed. If a run of this script that failed left it, "
        "delete it with: hermes profile delete"
    )
    changed = f"{ROUTES_KEY} changed since setup, so nothing was changed. Run setup --team again"
    late = (
        f"{ROUTES_KEY} changed while this script ran, so the router route was not added. "
        "The profiles are ready: add the route from the last line of this script to the new list by hand"
    )
    return "\n".join(
        [
            "#!/bin/sh",
            "set -eu",
            "routes_unchanged() {",
            f'  now="$({hermes} -p default config get {ROUTES_KEY} --json 2>/dev/null || true)"',
            f'  [ "$now" = {shlex.quote(routes)} ]',
            "}",
            f"for name in {' '.join(PROFILES)}; do",
            f'  if {hermes} profile show "$name" >/dev/null 2>&1; then',
            f'    echo "The $name {taken} $name" >&2',
            "    exit 1",
            "  fi",
            "done",
            f"routes_unchanged || {{ echo {shlex.quote(changed)} >&2; exit 1; }}",
            "set -x",
            *commands[:-1],
            f"routes_unchanged || {{ echo {shlex.quote(late)} >&2; exit 1; }}",
            commands[-1],
            "",
        ]
    )


def write_script(home: Path, text: str) -> Path:
    path = home / SCRIPT_FILENAME
    descriptor = os.open(path, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
        file.write(text)
    return path


def team_steps(home: Path, team: Team, cli: str, *, docker: bool) -> list[str]:
    script = home.absolute() / SCRIPT_FILENAME
    tick = shlex.join([team.hermes, "-p", "watchdog", "superagent", "tick"])
    restart = shlex.join([team.hermes, "-p", "default", "gateway", "restart"])
    lines = [] if docker else ["- Install Docker. The worker runs its commands in it, and refuses them without it."]
    return [
        *lines,
        f"- Read {script}, then run it: sh {shlex.quote(str(script))}",
        "  It creates the router, worker and watchdog profiles from your default one, and stops at the first error.",
        f"- Restart the gateway: {restart}",
        "  If another profile runs a gateway of its own, Hermes may refuse to serve the router. Its status says so.",
        f"- Run `{tick}` every 2 minutes, for example with the systemd timer in {INSTALL_GUIDE}",
        f"- Check everything with `{command_for(cli, home)} doctor`, then write to {team.platform}:{team.chat_id}.",
    ]
