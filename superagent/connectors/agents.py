from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import PurePath

from ..agents import PROBE_SCRIPT, RELAUNCH_SCRIPT, SessionState, classify, cwd_name
from ..ledger import SourceItem, Upstream
from . import ConnectorConfigError, ConnectorError, ConnectorSpec, Poll, duration

KEYS = frozenset({"host", "python", "stall_after", "timeout", "relaunch", "nudge", "retry_after", "cmux", "tmux"})
GONE_CLOSES_AFTER_SECONDS = 3600.0
NUDGE_TEXT = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .,!?-]{0,199}")
ACT_MARGIN_SECONDS = 10.0
NOT_HOOKED = "no Claude Code hook has written to {where} on this host, install it with {command} agents --hook-script"
HOOK_SEEN = "hook seen"
SSH_FAILED = 255
NOT_FOUND = 127
_BASE_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "USER", "SSH_AUTH_SOCK")


class ConnectorTimeout(ConnectorError):
    pass


@dataclass(frozen=True)
class AgentsConnector:
    host: tuple[str, ...]
    python: str
    stall_after: float
    timeout: float
    relaunch: bool = False
    nudge: str = "continue"
    retry_after: float = 600.0
    cmux: str = "cmux"
    tmux: str = "tmux"
    command: str = "superagent"

    def poll(self, cursor: str) -> Poll:
        report = self._probe()
        now = report.get("now")
        sessions = report.get("sessions")
        if not isinstance(now, (int, float)) or not isinstance(sessions, list):
            raise ConnectorError("the probe returned an unexpected shape")
        items = []
        for session in sessions:
            if not isinstance(session, Mapping) or not isinstance(session.get("events"), list):
                raise ConnectorError("the probe returned a session without events")
            alive = session.get("alive")
            view = classify(
                session["events"],
                alive if isinstance(alive, bool) else None,
                float(now),
                self.stall_after,
                busy=session.get("busy") is True,
            )
            over = view.state is SessionState.ENDED or (
                view.state is SessionState.GONE and view.quiet_for > GONE_CLOSES_AFTER_SECONDS
            )
            project = cwd_name(view.cwd) or "session"
            branch = str(session.get("branch") or "")
            meta = {"state": view.state.value, "cwd": view.cwd, "branch": branch}
            if view.error:
                meta["error"] = view.error
            if view.state in (SessionState.LIMITED, SessionState.GONE):
                meta["since"] = repr(max(float(str(event.get("t") or 0)) for event in session["events"]))
            if view.state is SessionState.LIMITED:
                meta["auto_resume"] = auto_resume(session["events"])
            meta.update({f"pane.{key}": value for key, value in view.pane.items()})
            items.append(
                SourceItem(
                    external_id=str(session.get("session")),
                    title=f"{project} · {branch}" if branch else project,
                    upstream=Upstream.CLOSED if over else Upstream.OPEN,
                    excerpt=view.question,
                    meta=meta,
                )
            )
        if report.get("hooked") is True:
            return Poll(tuple(items), complete=True, cursor=HOOK_SEEN)
        where = str(report.get("sessions_dir") or "the sessions folder")
        missing = (NOT_HOOKED.format(where=where, command=self.command),)
        if cursor == HOOK_SEEN:
            return Poll(tuple(items), complete=False, cursor=HOOK_SEEN, problems=missing)
        return Poll(tuple(items), complete=False, notes=missing)

    def confirm(self, external_id: str) -> Upstream:
        return Upstream.CLOSED

    def act(self, session: str, action: str, since: str) -> tuple[str, str, str]:
        args = {
            "session": session,
            "action": action,
            "since": float(since),
            "text": self.nudge,
            "cmux": self.cmux,
            "tmux": self.tmux,
            "budget": max(1.0, self.timeout - ACT_MARGIN_SECONDS),
        }
        script = RELAUNCH_SCRIPT.read_text(encoding="utf-8") + f"\nmain({json.dumps(args)!r})\n"
        result = self._run(script)
        done, detail, log = result.get("done"), result.get("detail"), result.get("log", "")
        if not isinstance(done, bool) or not isinstance(detail, str):
            raise ConnectorError("the relaunch script returned an unexpected shape")
        outcome = "done" if done else "unknown" if result.get("unknown") is True else "held"
        return outcome, detail[:300], str(log)[:300]

    def _probe(self) -> Mapping[str, object]:
        return self._run(PROBE_SCRIPT.read_text(encoding="utf-8"))

    def _run(self, script: str) -> Mapping[str, object]:
        # Keep data off this command line: ssh hands it to a shell, cmd.exe on Windows OpenSSH, so it goes on stdin.
        argv = [*self.host, self.python if self.host else sys.executable, "-"]
        env = {name: os.environ[name] for name in _BASE_ENV if name in os.environ}
        env.update({name: os.environ[name] for name in ("SUPERAGENT_SESSIONS_DIR",) if name in os.environ})
        try:
            done = subprocess.run(
                argv,
                input=script,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=self.timeout,
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as error:
            where = " ".join(self.host) or "this host"
            raise ConnectorTimeout(f"the script on {where} took longer than {self.timeout:g}s") from error
        except OSError as error:
            raise ConnectorError(f"the probe could not run: {error}") from error
        if done.returncode != 0:
            raise ConnectorError(self._failure(done.returncode, done.stderr.strip()[-300:]))
        try:
            report = json.loads(done.stdout)
        except ValueError as error:
            start = done.stdout.strip()[:80]
            raise ConnectorError(f"the probe did not print JSON: {error}, its output starts with {start!r}") from error
        if not isinstance(report, dict):
            raise ConnectorError("the probe returned an unexpected shape")
        return report

    def _failure(self, code: int, said: str) -> str:
        if self.host and code == SSH_FAILED:
            name, retry = PurePath(self.host[0]).name, shlex.join(self.host)
            return f"{name} exited 255, its code for a failed connection or login, try `{retry} true`: {said}"
        if self.host and code == NOT_FOUND:
            return f"the host couldn't find {self.python} (exit 127), set python to its full path there: {said}"
        return f"the probe exited {code}: {said}"


def auto_resume(events: list[object]) -> str:
    found = ""
    for event in events:
        if not isinstance(event, Mapping):
            continue
        if event.get("event") == "StopFailure":
            found = ""
        notice = str(event.get("notification") or "")
        if event.get("event") == "Notification" and notice.startswith("quota_auto_resume_"):
            found = notice.removeprefix("quota_auto_resume_")
    return found


def build(spec: ConnectorSpec) -> AgentsConnector:
    where = f"[connectors.{spec.name}]"
    host = spec.settings.get("host", [])
    if not isinstance(host, list) or not all(isinstance(part, str) for part in host):
        raise ConnectorConfigError(f'{where} host must be a list such as ["ssh", "mac"], or empty for this machine')
    python = spec.settings.get("python", "python3")
    if not isinstance(python, str) or not python:
        raise ConnectorConfigError(f"{where} python must be a command name")
    timeout = spec.settings.get("timeout", 30)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 300:
        raise ConnectorConfigError(f"{where} timeout must be between 0 and 300 seconds")
    relaunch, nudge = spec.settings.get("relaunch", False), spec.settings.get("nudge", "continue")
    if not isinstance(relaunch, bool):
        raise ConnectorConfigError(f"{where} relaunch must be true or false")
    if not isinstance(nudge, str) or not nudge.strip() or not NUDGE_TEXT.fullmatch(nudge):
        raise ConnectorConfigError(
            f"{where} nudge must be a short line of letters, digits and . , ! ? -, starting with a letter or digit"
        )
    commands = {key: spec.settings.get(key, key) for key in ("cmux", "tmux")}
    if not all(isinstance(value, str) and value for value in commands.values()):
        raise ConnectorConfigError(f"{where} cmux and tmux must be commands or paths")
    return AgentsConnector(
        host=tuple(host),
        python=python,
        stall_after=duration(spec.settings.get("stall_after", "20m"), f"{where} stall_after"),
        timeout=float(timeout),
        relaunch=relaunch,
        nudge=nudge,
        retry_after=duration(spec.settings.get("retry_after", "10m"), f"{where} retry_after"),
        cmux=str(commands["cmux"]),
        tmux=str(commands["tmux"]),
    )
