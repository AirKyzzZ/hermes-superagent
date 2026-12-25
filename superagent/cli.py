from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import sqlite3
import sys
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, replace
from datetime import datetime
from pathlib import Path

from .agents import ATTENTION_STATES, HOOK_SCRIPT, SessionState, settings_block
from .briefwriter import BriefWriter, Pack, build_pack
from .config import CONFIG_FILENAME, DB_FILENAME, ConfigError, NotSetUpError, ensure_set_up, load_config
from .connectors import ConnectorError
from .digest import build_digest, send_digest
from .doctor import Status, diagnose
from .domain import ReportState, Trigger
from .kanban import KanbanError, create_card
from .ledger import Item, ItemState, Ledger, LedgerError
from .panel import DEFAULT_PORT, allowed_hosts, panel_token, serve, snapshot
from .parity import PastTask, PastTaskError, compare, load_past_tasks
from .reporting import identity_from_workdir, submit_report
from .router import Assessor, TicketEndedError, chat_safe
from .runtime import Runtime, current_brief, open_runtime, save_brief, tick
from .starter import Choices, check_choices, detect, next_steps, starter_config, write_starter
from .store import TicketNotFoundError
from .team import (
    SENDER,
    Team,
    blocks_to_add,
    current_routes,
    parse_team,
    team_commands,
    team_config,
    team_script,
    team_steps,
    write_script,
)
from .watchdog import DriftJudge

_WORKER_STATES = [state.value for state in ReportState]
BRIEFS_TICKET = "briefs"


def setup_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--home", type=Path, default=None, help="directory holding superagent.toml and the database")
    commands = parser.add_subparsers(dest="superagent_command", required=True)
    commands.add_parser("tick", help="assess candidates, check every worker, relay messages to people")
    commands.add_parser("status", help="list open tickets")
    setup = commands.add_parser("setup", help="write a starter superagent.toml from what this machine has")
    setup.add_argument("--alerts", default="", help="channel for alerts, such as discord:123")
    setup.add_argument("--brief", default="", help="channel for the daily brief")
    setup.add_argument("--agents-channel", default="", help="channel for sessions that need someone")
    setup.add_argument("--timezone", default="", help="IANA zone for the brief, this machine's by default")
    setup.add_argument("--hermes", default="", help="the hermes to send through, the one running setup by default")
    setup.add_argument("--team", default="", metavar="CHANNEL", help="also set up a router there, such as discord:123")
    setup.add_argument("--owner", default="", help="with --team, your user id on that platform")
    doctor = commands.add_parser("doctor", help="check the config, the tick, delivery and every connector")
    doctor.add_argument("--json", action="store_true")
    doctor.add_argument("--no-poll", action="store_true", help="skip the live poll of each connector")
    ingest = commands.add_parser("ingest", help="feed one environment event through the gate")
    ingest.add_argument("--source", required=True)
    ingest.add_argument("--thread", required=True)
    ingest.add_argument("--actor", required=True)
    ingest.add_argument("--text", required=True)
    ingest.add_argument("--id", default=None)
    ingest.add_argument("--channel", default="")
    ingest.add_argument("--addressed", action="store_true")
    ingest.add_argument("--bot", action="store_true")
    digest = commands.add_parser(
        "digest", help="summarise recent work, waiting questions and what record-mode rules would do"
    )
    digest.add_argument("--hours", type=float, default=24.0)
    digest.add_argument("--send", action="store_true", help="queue it for the [digest] channel, sent on the next tick")
    cancel = commands.add_parser("cancel", help="stop a ticket and its worker, and tell the people on it")
    cancel.add_argument("ticket")
    cancel.add_argument("--by", default="an operator")
    outbox = commands.add_parser("outbox", help="list messages not delivered yet, or drop one")
    outbox.add_argument("--drop", type=int, default=None, metavar="SEQ", help="stop retrying this message")
    outbox.add_argument("--reason", default="dropped by an operator")
    brief = commands.add_parser("brief", help="what is open, waiting, gone or untouched, since the last brief")
    brief.add_argument("--send", action="store_true", help="also queue it for [channels] brief")
    briefs = commands.add_parser("briefs", help="write the brief a worker would start from for one ledger item")
    briefs.add_argument("item", nargs="?", help="a handle such as it-7f3k")
    briefs.add_argument("--compare", type=Path, help="past tasks to rewrite and set beside the briefs that ran")
    briefs.add_argument("--out", type=Path, help="where --compare writes the blind sheet")
    briefs.add_argument("--key", type=Path, help="where --compare writes which brief is new")
    briefs.add_argument("--force", action="store_true", help="let --compare replace --out and --key")
    briefs.add_argument("--yes", action="store_true", help="let --compare go past the daily brief limit")
    briefs.add_argument("--send", action="store_true", help="also queue it for [channels] briefs")
    briefs.add_argument("--fresh", action="store_true", help="write it again even if nothing changed")
    agents = commands.add_parser("agents", help="every Claude Code session the agents connectors see")
    agents.add_argument("--json", action="store_true")
    agents.add_argument("--hook-script", action="store_true", help="print the hook script to put on a host")
    agents.add_argument("--hook-settings", action="store_true", help="print the hooks block for a host's settings")
    ledger = commands.add_parser("ledger", help="list, show, close, ignore or snooze tracked items")
    ledger_commands = ledger.add_subparsers(dest="ledger_command", required=True)
    listing = ledger_commands.add_parser("list", help="open items, or every item with --all")
    listing.add_argument("--all", action="store_true")
    listing.add_argument("--connector", default="")
    listing.add_argument("--json", action="store_true")
    show = ledger_commands.add_parser("show", help="one item and its full history")
    show.add_argument("item", help="a handle such as it-7f3k, or a full id")
    close = ledger_commands.add_parser("close", help="mark an item done")
    close.add_argument("item")
    close.add_argument("--reason", default="closed by the owner")
    ignore = ledger_commands.add_parser("ignore", help="stop tracking an item, with a reason")
    ignore.add_argument("item")
    ignore.add_argument("--reason", required=True)
    accept = ledger_commands.add_parser("accept", help="apply a held-back snapshot that shrank a lot")
    accept.add_argument("connector")
    snooze = ledger_commands.add_parser("snooze", help="hide an item from reconciliation until a date")
    snooze.add_argument("item")
    snooze.add_argument("--until", required=True, help="ISO date or date and time, local time")
    kanban = ledger_commands.add_parser("kanban", help="put an item on the Hermes Kanban board, blocked and unassigned")
    kanban.add_argument("item")
    panel = commands.add_parser("panel", help="serve a live page of what needs you, workers, sessions and sources")
    panel.add_argument("--port", type=int, default=DEFAULT_PORT, help="port on 127.0.0.1")
    panel.add_argument("--json", action="store_true", help="print one snapshot instead of serving the page")
    panel.add_argument(
        "--allow-host",
        action="append",
        default=[],
        metavar="NAME[:PORT]",
        help="also answer to this Host on any port, or only on PORT, such as your tailscale serve name",
    )
    panel.add_argument("--new-token", action="store_true", help="replace the saved token, so old links stop working")
    panel.add_argument("--read-only", action="store_true", help="hide the buttons and refuse every action")
    report = commands.add_parser("report", help="report status from a worker directory, for agents outside Hermes")
    report.add_argument("--state", required=True, choices=_WORKER_STATES)
    report.add_argument("--summary", required=True)
    report.add_argument("--question", default="")


def run_panel(args: argparse.Namespace, home: Path) -> int:
    config = load_config(home)
    if args.json:
        print(json.dumps(snapshot(home, config), indent=1))
        return 0
    if not 0 <= args.port <= 65535:
        print(f"--port takes a port from 1 to 65535, or 0 for any free one, not {args.port}", file=sys.stderr)
        return 2
    try:
        allowed_hosts(args.port, args.allow_host)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 2
    try:
        token = panel_token(home, renew=args.new_token)
    except OSError as error:
        print(f"could not read or write the panel token in {home}: {error}", file=sys.stderr)
        return 1
    try:
        serve(home, args.port, token, args.allow_host, args.read_only)
    except OSError as error:
        print(f"could not listen on 127.0.0.1:{args.port}: {error}. Pass --port with a free one", file=sys.stderr)
        return 1
    return 0


def run(
    args: argparse.Namespace,
    *,
    default_home: Callable[[], Path] | None = None,
    judge: DriftJudge | None = None,
    assessor: Assessor | None = None,
    writer: BriefWriter | None = None,
    inside_hermes: bool = False,
) -> int:
    try:
        return run_command(
            args,
            default_home=default_home,
            judge=judge,
            assessor=assessor,
            writer=writer,
            inside_hermes=inside_hermes,
        )
    except NotSetUpError as error:
        print(error.hint(cli_name(inside_hermes)), file=sys.stderr)
        return 2
    except ConfigError as error:
        print(error, file=sys.stderr)
        return 1
    except sqlite3.OperationalError as error:
        code = error.sqlite_errorcode & 0xFF
        if code in (sqlite3.SQLITE_READONLY, sqlite3.SQLITE_CANTOPEN):
            print(
                f"{DB_FILENAME} can't be opened or written ({error}): check that it, its -wal and -shm files "
                "and their folder are writable by this user and not on a read-only mount",
                file=sys.stderr,
            )
        elif code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            print(f"{DB_FILENAME} is busy or locked ({error}): try again in a moment", file=sys.stderr)
        else:
            raise
        return 1
    except PermissionError as error:
        if error.filename is None:
            raise
        print(
            f"can't open {error.filename} ({error.strerror}): check the permissions on it and its folder",
            file=sys.stderr,
        )
        return 1


def cli_name(inside_hermes: bool) -> str:
    return "hermes superagent" if inside_hermes else "superagent"


def run_command(
    args: argparse.Namespace,
    *,
    default_home: Callable[[], Path] | None,
    judge: DriftJudge | None,
    assessor: Assessor | None,
    writer: BriefWriter | None,
    inside_hermes: bool,
) -> int:
    if args.superagent_command == "report":
        print(
            json.dumps(
                submit_report(identity_from_workdir(Path.cwd()), ReportState(args.state), args.summary, args.question)
            )
        )
        return 0
    if args.superagent_command == "agents" and (args.hook_script or args.hook_settings):
        if args.hook_script:
            print(HOOK_SCRIPT.read_text(encoding="utf-8"), end="")
        else:
            print(json.dumps(settings_block(), indent=2))
        return 0
    home = args.home.expanduser() if args.home else (default_home() if default_home else None)
    if home is None:
        print("--home is required outside Hermes", file=sys.stderr)
        return 2
    if args.superagent_command == "setup":
        return run_setup(args, home, inside_hermes=inside_hermes)
    if args.superagent_command == "panel":
        return run_panel(args, home)
    if args.superagent_command == "doctor":
        checks = diagnose(home, poll=not args.no_poll, cli=cli_name(inside_hermes))
        if args.json:
            print(json.dumps([asdict(check) for check in checks], indent=1))
        else:
            for check in checks:
                print(f"{check.status.value:<5} {check.name:<14} {check.detail}")
        return 1 if any(check.status is Status.FAIL for check in checks) else 0
    if args.superagent_command == "ledger":
        ensure_set_up(home)
        if args.ledger_command == "kanban":
            return run_kanban(args, Ledger(home / DB_FILENAME), load_config(home).kanban_argv)
        return run_ledger(args, Ledger(home / DB_FILENAME))
    runtime = open_runtime(home, cli_name(inside_hermes))
    if args.superagent_command == "digest":
        text = build_digest(runtime.store, time.time() - args.hours * 3600, args.hours)
        if args.send:
            send_digest(runtime.store, runtime.config.digest_channel, text)
        print(text)
        return 0
    if args.superagent_command == "cancel":
        try:
            ticket = runtime.router.cancel(args.ticket, args.by)
        except (TicketNotFoundError, TicketEndedError) as error:
            print(f"{error}; {cli_name(inside_hermes)} status lists the open tickets", file=sys.stderr)
            return 1
        print(json.dumps({"ticket": ticket.id, "status": ticket.status.value}))
        return 0
    if args.superagent_command == "brief":
        now = time.time()
        if args.send:
            if not runtime.config.brief_channel:
                print("set brief under [channels] to send the brief", file=sys.stderr)
                return 1
            save_brief(runtime, f"manual-{int(now)}", now)
            print("queued for", runtime.config.brief_channel)
            return 0
        since = runtime.ledger.last_brief(now) or now - 86400
        print(current_brief(runtime, since, now).text)
        return 0
    if args.superagent_command == "briefs":
        return run_briefs(args, runtime, writer)
    if args.superagent_command == "agents":
        names = {spec.name for spec in runtime.config.connectors if spec.type == "agents"}
        sessions = board(runtime.ledger, names)
        if args.json:
            print(json.dumps([asdict(item) for item in sessions], indent=1))
        else:
            now = time.time()
            for item in sessions:
                minutes = (now - item.last_changed) / 60
                state = item.meta.get("state", "?")
                line = f"{item.handle}  {state:<10} {minutes:>5.0f}m  {item.connector:<14} {item.title}"
                print(line + (f"\n        {item.excerpt[:160]}" if item.excerpt else ""))
        return 0
    if args.superagent_command == "outbox":
        if args.drop is not None:
            if not runtime.store.drop_message(args.drop, args.reason):
                print(f"no undelivered message {args.drop}", file=sys.stderr)
                return 1
            print(json.dumps({"dropped": args.drop, "reason": args.reason}))
            return 0
        messages = [
            {
                "seq": m.seq,
                "ticket": m.ticket_id,
                "channel": m.channel,
                "attempts": m.attempts,
                "last_error": m.last_error,
                "text": m.text[:200],
            }
            for m in runtime.store.pending_outbox()
        ]
        print(json.dumps(messages, indent=1))
        return 0
    if args.superagent_command == "status":
        print(
            json.dumps(
                {
                    "tickets": runtime.router.status(),
                    "undelivered": runtime.store.undelivered_count(),
                    "alerts": runtime.store.active_alerts(),
                    "sources": [asdict(source) for source in runtime.ledger.sources()],
                },
                indent=1,
            )
        )
        return 0
    if args.superagent_command == "ingest":
        trigger = Trigger(
            id=args.id or f"cli-{uuid.uuid4().hex[:12]}",
            source=args.source,
            thread=args.thread,
            actor=args.actor,
            text=args.text,
            channel=args.channel or args.thread,
            addressed=args.addressed,
            is_bot=args.bot,
        )
        disposition = runtime.router.ingest(trigger)
        print(
            json.dumps(
                {
                    "trigger": trigger.id,
                    "outcome": disposition.outcome.value,
                    "reason": disposition.reason,
                    "tickets": list(disposition.ticket_ids),
                }
            )
        )
        return 0
    deadline = arm_deadline(runtime.config.tick_deadline_seconds)
    try:
        result = tick(runtime, judge, assessor)
    finally:
        deadline.cancel()
    print(
        json.dumps(
            {
                "new_tickets": [ticket.id for ticket in result.new_tickets],
                "checks": [
                    {
                        "ticket": check.ticket_id,
                        "assignment": check.assignment_id,
                        "verdict": check.verdict.value,
                        "action": check.action.value,
                        "reason": check.reason,
                    }
                    for check in result.checks
                ],
                "delivered": [{"channel": channel, "text": text} for _, channel, text in result.delivered],
                "errors": list(result.errors),
                "warnings": list(result.warnings),
                "skipped": result.skipped,
            }
        )
    )
    return 1 if result.errors else 0


def arm_deadline(seconds: float) -> threading.Timer:
    def expire() -> None:
        print(json.dumps({"errors": [f"tick: ran past its {seconds:g}s deadline and was stopped"]}), flush=True)
        os._exit(3)

    timer = threading.Timer(seconds, expire)
    timer.daemon = True
    timer.start()
    return timer


def board(ledger: Ledger, connectors: set[str]) -> list[Item]:
    sessions = [item for name in sorted(connectors) for item in ledger.items(open_only=True, connector=name)]
    order = {state.value: rank for rank, state in enumerate(SessionState)}
    attention = {state.value for state in ATTENTION_STATES}
    return sorted(
        sessions,
        key=lambda item: (item.meta.get("state") not in attention, order.get(item.meta.get("state", ""), 99)),
    )


def run_briefs(args: argparse.Namespace, runtime: Runtime, writer: BriefWriter | None) -> int:
    config = runtime.config
    if args.compare is not None:
        return run_compare(args, runtime, writer)
    if not args.item:
        print("name an item, such as it-7f3k, or pass --compare with a file of past tasks", file=sys.stderr)
        return 2
    try:
        item = runtime.ledger.get(args.item)
    except LedgerError as error:
        print(str(error), file=sys.stderr)
        return 1
    if args.send and not config.briefs_channel:
        print("set briefs under [channels] to send briefs", file=sys.stderr)
        return 1
    spec = next((spec for spec in config.connectors if spec.name == item.connector), None)
    fetch = getattr(runtime.connectors.get(item.connector), "context", None)
    try:
        context = fetch(item.external_id) if callable(fetch) else ()
    except ConnectorError as error:
        print(f"couldn't read the context from {item.connector}: {error}", file=sys.stderr)
        return 1
    repo = str(item.meta.get("repo", ""))
    pack = build_pack(
        runtime.ledger,
        item,
        trusted_source=spec.trusted if spec else False,
        context=context,
        notes=config.brief_notes,
        repo_path=config.brief_repos.get(repo_key(spec.type if spec else "", repo), ""),
    )
    text = None if args.fresh else runtime.ledger.cached_worker_brief(item.id, pack.digest)
    if text is None:
        if writer is None:
            print("writing a brief needs a model, so run it as hermes superagent briefs", file=sys.stderr)
            return 2
        if runtime.ledger.worker_briefs_since(time.time() - 86400) >= config.briefs_daily_limit:
            print(
                f"{config.briefs_daily_limit} briefs were written in the last 24 hours, the daily limit",
                file=sys.stderr,
            )
            return 1
        attempt = runtime.ledger.begin_worker_brief(item.id, pack.digest)
        try:
            written = writer.write(pack)
        except Exception as error:
            print(f"the brief couldn't be written: {error}", file=sys.stderr)
            return 1
        runtime.ledger.finish_worker_brief(attempt, written.text, written.failures, written.needs_approval)
        text = written.text
    print(text)
    if args.send:
        runtime.store.queue_message(BRIEFS_TICKET, config.briefs_channel, chat_safe(text))
    return 0


def repo_key(kind: str, repo: str) -> str:
    return f"gitlab:{repo}" if kind == "gitlab" else repo


def run_compare(args: argparse.Namespace, runtime: Runtime, writer: BriefWriter | None) -> int:
    if args.item or args.send or args.fresh:
        print("--compare works on a file of past tasks, without an item, --send or --fresh", file=sys.stderr)
        return 2
    if writer is None:
        print("comparing briefs needs a model, so run it as hermes superagent briefs --compare", file=sys.stderr)
        return 2
    if args.out is None or args.key is None:
        print("--compare needs --out for the sheet and --key for the answers", file=sys.stderr)
        return 2
    paths = [args.compare.resolve(), args.out.resolve(), args.key.resolve()]
    if len(set(paths)) != 3:
        print("--compare, --out and --key must be three different files", file=sys.stderr)
        return 2
    for path in (args.out, args.key):
        if not path.parent.is_dir():
            print(f"{path.parent} doesn't exist", file=sys.stderr)
            return 2
        if path.exists() and not args.force:
            print(f"{path} exists, so it was left as it is; pass --force to replace it", file=sys.stderr)
            return 2
    try:
        tasks = load_past_tasks(args.compare)
    except PastTaskError as error:
        print(str(error), file=sys.stderr)
        return 2
    limit = runtime.config.briefs_daily_limit
    if len(tasks) > limit and not args.yes:
        print(
            f"{len(tasks)} tasks is more than the daily limit of {limit} briefs; pass --yes to go ahead",
            file=sys.stderr,
        )
        return 2
    print(f"writing {len(tasks)} briefs, three model calls each", file=sys.stderr)
    sheet, key = compare(
        tasks, writer, lambda task: compare_pack(runtime, task), progress=lambda line: print(line, file=sys.stderr)
    )
    args.key.write_text(key, encoding="utf-8")
    args.out.write_text(sheet, encoding="utf-8")
    print(json.dumps({"tasks": len(tasks), "sheet": str(args.out), "key": str(args.key)}))
    return 0


def compare_pack(runtime: Runtime, task: PastTask) -> Pack:
    config = runtime.config
    spec = next((spec for spec in config.connectors if spec.name == task.item.connector), None)
    repo = repo_key(spec.type if spec else task.item.connector, str(task.item.meta.get("repo", "")))
    return build_pack(
        None,
        task.item,
        trusted_source=spec.trusted if spec else False,
        context=task.context,
        notes=config.brief_notes,
        repo_path=config.brief_repos.get(repo, ""),
    )


def run_setup(args: argparse.Namespace, home: Path, *, inside_hermes: bool = False) -> int:
    launcher = Path(sys.argv[0])
    hermes = args.hermes or (str(launcher.absolute()) if launcher.name == "hermes" else "")
    if not hermes and inside_hermes and shutil.which("hermes"):
        hermes = "hermes"
    cli = f"{hermes} superagent" if hermes else f"{sys.executable} -m superagent"
    choices = detect(
        hermes, alerts=args.alerts, brief=args.brief, agents_channel=args.agents_channel, timezone=args.timezone
    )
    try:
        if args.team or args.owner:
            return run_team_setup(home, choices, parse_team(hermes, args.team, args.owner), cli)
        check_choices(home, choices)
        write_starter(home, starter_config(choices))
    except FileExistsError:
        print(f"{home / CONFIG_FILENAME} already exists and was left as it is. Check it with doctor", file=sys.stderr)
        return 1
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 2
    print(next_steps(home, choices, cli))
    return 0


def run_team_setup(home: Path, choices: Choices, team: Team, cli: str) -> int:
    steps = team_steps(home, team, cli, docker=shutil.which("docker") is not None)
    routes, raw = current_routes(team)
    script = team_script(team, team_commands(team, home, routes), raw)
    try:
        check_choices(home, choices)
        write_starter(home, team_config(starter_config(replace(choices, send_as=SENDER)), team))
        intro = next_steps(home, choices, cli, steps)
    except FileExistsError:
        intro = "\n".join([blocks_to_add(home, team), *steps])
    write_script(home, script)
    print(intro)
    return 0


def run_ledger(args: argparse.Namespace, ledger: Ledger) -> int:
    try:
        if args.ledger_command == "list":
            items = ledger.items(open_only=not args.all, connector=args.connector)
            if args.json:
                print(json.dumps([asdict(item) for item in items], indent=1))
            else:
                for item in items:
                    print(
                        f"{item.handle}  {item.state.value:<8} {item.connector:<12} {item.area or '-':<10} {item.title}"
                    )
            return 0
        if args.ledger_command == "show":
            item = ledger.get(args.item)
            history = [asdict(event) for event in ledger.history(item.id)]
            print(json.dumps({"item": asdict(item), "history": history}, indent=1))
            return 0
        if args.ledger_command == "accept":
            ledger.accept_next_snapshot(args.connector)
            print(json.dumps({"accepted": args.connector, "applies": "on its next poll"}))
            return 0
        if args.ledger_command == "close":
            item = ledger.move(args.item, ItemState.DONE, "owner", args.reason)
        elif args.ledger_command == "ignore":
            item = ledger.move(args.item, ItemState.IGNORED, "owner", args.reason)
        else:
            item = ledger.snooze(args.item, datetime.fromisoformat(args.until).timestamp(), "owner")
    except (LedgerError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps({"item": item.handle, "state": item.state.value, "snoozed_until": item.snoozed_until}))
    return 0


def run_kanban(args: argparse.Namespace, ledger: Ledger, argv: tuple[str, ...]) -> int:
    if not argv:
        print(
            'set argv under [kanban], such as ["hermes", "kanban", "--board", "default"], to use the Kanban board',
            file=sys.stderr,
        )
        return 1
    try:
        item = ledger.get(args.item)
        if item.kanban_task:
            print(f"{item.handle} is already Kanban card {item.kanban_task}")
            return 0
        if not item.is_open:
            print(f"{item.handle} is {item.state.value}, so it stays off the Kanban board", file=sys.stderr)
            return 1
        task = create_card(argv, item)
        ledger.link_kanban(item.id, task)
    except (LedgerError, KanbanError) as error:
        print(str(error), file=sys.stderr)
        return 1
    hermes = shlex.join(argv)
    print(
        f"{item.handle} is Kanban card {task}, blocked and unassigned. Its text comes from {item.connector}, "
        f"so read the card before you start it: {hermes} assign {task} <profile> && {hermes} unblock {task}"
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="superagent")
    setup_parser(parser)
    return run(parser.parse_args(argv))
