from __future__ import annotations

import json
import os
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
    platform, _, chat_id = channel.partition(":")
    if not platform or not chat_id or any(part != part.strip() for part in (platform, chat_id)):
        raise SetupError("--team needs the channel the router answers in, such as discord:123")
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


def current_routes(hermes: str) -> list[Any]:
    argv = [hermes, "-p", "default", "config", "get", ROUTES_KEY, "--json"]
    try:
        result = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False, timeout=READ_TIMEOUT_SECONDS
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise SetupError(f"couldn't read {ROUTES_KEY} from Hermes: {error}") from error
    if result.returncode != 0 and "not set" in result.stdout + result.stderr:
        return []
    try:
        routes = json.loads(result.stdout) if result.returncode == 0 else None
    except ValueError:
        routes = None
    if not isinstance(routes, list):
        detail = (result.stderr or result.stdout).strip()[-200:]
        raise SetupError(f"couldn't read {ROUTES_KEY} from Hermes: {detail}")
    return routes


def with_router_route(routes: list[Any], team: Team) -> list[Any]:
    for route in routes:
        if not isinstance(route, dict) or route.get("platform") != team.platform:
            continue
        if str(route.get("chat_id")) == team.chat_id and route.get("profile") != "router":
            raise SetupError(
                f"{team.platform}:{team.chat_id} already goes to the {route.get('profile')} profile in "
                f"{ROUTES_KEY}. Pick another channel, or remove that route first"
            )
        if str(route.get("chat_id")) == team.chat_id:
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
        hermes("worker", "config", "set", "terminal.backend", "docker"),
        hermes("router", "tools", "disable", "--platform", team.platform, "terminal", "file"),
        hermes("default", "config", "set", "gateway.multiplex_profiles", "true"),
        hermes("default", "config", "set", ROUTES_KEY, json.dumps(with_router_route(routes, team))),
    ]


def team_script(commands: list[str]) -> str:
    return "\n".join(["#!/bin/sh", "set -eux", *commands]) + "\n"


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
        f"- Run `{tick}` every 2 minutes, for example with the systemd timer in {INSTALL_GUIDE}",
        f"- Check everything with `{command_for(cli, home)} doctor`, then write to {team.platform}:{team.chat_id}.",
    ]
