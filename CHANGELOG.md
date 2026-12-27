# Changelog

Notable changes to hermes-superagent. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.1] - 2026-12-25

### Added

- `setup --team discord:CHANNEL --owner USER` writes the config for a router, a worker and a watchdog, and a script with the Hermes commands that create them. It changes nothing in Hermes until you run that script. CI runs it on every Hermes version it tests.
- `[worker] env` lists variables passed through to workers, such as `ANTHROPIC_API_KEY` for a Claude Code worker. Before, a worker only ever got a fixed set, so an API key had to be replaced by a login.
- Claude Code can be the worker: [a tested `[worker]` block](docs/claude-code-worker.md) runs `claude -p` on the brief without your user settings, with only edits in its directory and `superagent report` allowed, and its reports reach the ticket and relay like a Hermes worker's. `[worker] argv` also takes `{ticket}` and `{workdir}`, and an unknown placeholder is refused when the config loads.
- The connector guide has a Linear block, a `command` connector over Linear's GraphQL API with `curl`, for open issues assigned to you. `curl` reads the key from a file only you can read, so it never shows in a command line. A vanished issue only closes once Linear says it's completed or canceled, through the new `confirm_item`, the dotted path to the item when a `confirm_argv` answer wraps it.
- The connector guide has a Taskwarrior block, a `command` connector over `task export` that keeps waiting tasks on the list and closes a task once Taskwarrior says it's completed or deleted.
- The panel can act: answer a parked worker, cancel a task, accept a held-back snapshot or snooze an overdue item until tomorrow, with the same token as the page. An answer reaches the worker like a message in its thread and resumes it. `superagent panel --read-only` hides the buttons and refuses every action.
- An `ics` connector reads any calendar shared as a link, such as a Google secret address or an Outlook share link, through `curl`, and lists the next few days' events as info. The address is kept secret, and repeating events aren't expanded yet: they're left out and `doctor` counts them.
- A `markdown` connector reads open `- [ ]` tasks from your notes, such as an Obsidian vault or a `TODO.md`, with no account or CLI. A task closes once it's ticked in its file, and moving lines around changes nothing.
- The panel's token is saved across restarts (`--new-token` replaces it), and `--allow-host` lets it answer behind `tailscale serve` on your tailnet.
- The panel groups work by project, with a card per project, a drawer with its blockers, workers, sessions and pull requests, and each worker's full conversation one click further. `superagent_dispatch` takes an optional `project`.
- `superagent panel` serves a live side panel on localhost: what needs you, ranked, then today's flow from sources to relay, what runs now, workers, Claude Code sessions, the ledger, sources and a feed. It reads the database read-only and needs the token from the URL it prints. `--json` prints the same snapshot.
- `[worker] max_running` caps how many workers run at once. Tasks past the cap wait in a queue, say so once, and start oldest first as workers finish, so a burst of requests doesn't start a model session each at the same moment.
- The panel shows a line per agents host above its Claude Code sessions: ok, not hooked, retrying or unreachable with the last error, not polled recently when the tick skipped it, and when it last answered. Sessions from a host that failed 3 polls in a row are dimmed and marked stale, and their card says the host is unreachable. Before, only `doctor` warned about a missing hook and a sleeping host looked healthy.
- `[worker] quota_floor` holds new work while CodexBar reports the Claude quota under a floor, in percent left. Held tasks wait in the `max_running` queue, say so once, and start oldest first once a fresh reading is back above. A missing or stale reading holds nothing and `doctor` says so, and the brief lists what's held.
- `superagent ledger kanban <item>` puts a ledger item on the Hermes Kanban board, blocked and with no assignee, so nothing starts until you assign and unblock it. Each tick reads the board once: a card that's done while its item is still open is said once on `[kanban] channel`, the alerts channel by default, and the item stays open until its source closes it, and an item that closes leaves one comment on its card. Set `[kanban] argv` to turn it on.

### Changed

- The panel's card for a Claude Code session that needs you quotes what it's asking or its last message, redacted and cut to 280 characters, as `superagent agents` already shows it. Before, a waiting card only said `waiting`, and the quote showed a rate limit's error only with `notify_detail`, which still only governs what goes to chat.
- The router's prompt is delegation-first: its context is kept for talking and deciding, anything with more than one step goes to a worker, and each goal is written as a complete brief in English. The worker brief now says who relays for whom, then lists goal, context, what done means, constraints and how to report. `[worker] on_behalf_of` sets the name both use.
- Links in text a model or a stranger wrote, such as a worker's report, an escalation, a session's question, a worker brief or an item's title, reach chat unclickable. Every `](` becomes `] (`, so a masked link shows its address, tags such as `<a href>` are broken so Telegram can't render them, and an address after a scheme such as `https:` or `mailto:` gets a zero-width space after the colon and before each dot of its host, so the app neither links nor previews it. A copied address needs those characters removed. A bare domain such as `example.com` is left as it is, and some apps still link it.
- The panel's header judges the tick the way `doctor` does: amber before the first tick, red once the last one finished more than 15 minutes ago or one ran past its deadline without finishing, and "a tick has been running for ..." while one runs. Before, it read "no tick yet" during every tick and after one was killed, and never flagged a timer that had stopped.

### Fixed

- The hooks block `agents --hook-settings` prints ends its command with `|| true`. Before, a missing `~/.superagent/hook.py`, deleted or never copied, made Python exit 2, which Claude Code reads as blocking, so every prompt, tool call and stop on that machine was refused. Merge the new block over the old one on each machine.
- `cancel` with an unknown or ended ticket, a read-only, locked or unopenable `superagent.db` or home file, and `panel --port` out of range print one line naming the cause instead of a Python traceback.
- The panel answers behind a proxy on another port, such as `tailscale serve --https=8443` when 443 is taken: a bare `--allow-host` name is answered on any port, `name:port` only on that port, a refused request's `421` names the `Host` it saw, and actions come from any `Origin` the panel answers to.
- A config value of the wrong type, such as `argv = 1` or `pass_strangers = "false"`, is refused like any other bad edit, so the plugin keeps running on the last good config instead of crashing or reading `"false"` as true.
- A send or heartbeat command that fails is reported as `hermes exited 1: <the end of what it printed>`. Before, its output was dropped and the error, logged on every retry, quoted the whole command line, with the message text and the heartbeat's ping URL, and the URL could reach the alerts channel. `superagent outbox` shows each message's last error and `doctor` the latest one.
- Unknown keys in `[briefs]` are refused, like everywhere else.
- `briefs --compare` finds a GitLab task's checkout under its `gitlab:group/project` key, as a real brief does.
- A connector whose `timeout` doesn't fit in the tick's poll budget, half of `[tick] deadline_seconds`, now fails its poll with that reason, so it's alerted after three ticks like any failing source. Before, it was skipped on every tick without a word, and `doctor`, which ignores the budget, said it was fine.
- `hermes superagent setup` sends through Hermes when Hermes was installed with its own installer, whose launcher hides its name. Before, `--alerts` was refused there and nothing was set to deliver messages.
- `doctor` says "1 minute ago", and setup's hint for the Claude Code hook speaks to you rather than to an agent.
- Stopping a worker also stops its descendants that left its process group, such as a `setsid` dev server, while their parent chain leads back to the worker, and it never reads other processes' environments. Before, they survived a stop or a restart. A process that left the group and lost its parent first, such as a double-forked daemon, still isn't found.
- A stop that can't list processes after SIGTERM, because `ps` timed out or failed, still sends SIGKILL, and still reports the worker as possibly running unless a later listing shows it gone.
- A command such as `tick`, `status`, `brief`, `panel` or `ledger` run before `setup` says in one line to run setup first and exits 2, instead of a traceback, and `doctor` says the same in its failed config check. A broken config with no last good copy to fall back on is a one-line error too.
- An `agents` host that ssh can't reach or log in to now says so in `doctor` and in poll errors, with the command to try by hand, instead of "the probe exited 255". A missing `python3` and output that isn't JSON, such as a shell banner, are named too.
- The hook reads Claude Code's event as UTF-8 on Windows too. Windows Python decoded it in the console's code page, so accents came out garbled and an event with characters such as 📁 was dropped, which left a session that had finished its turn showing as working, then stuck. The probe reads `git`'s branch name as UTF-8 too, so a branch it can't decode no longer drops every session on that host.
- A session on a Windows host is named after its folder on the board and in the panel, not its whole `C:\` path.
- An `agents` host whose errors aren't UTF-8, such as Windows in its own code page, now shows them instead of a decoding error.
- `superagent agents --hook-script` and `--hook-settings` work without `--home`, as setup's next steps and `doctor`'s hint print them. Before, outside Hermes they exited 2 with `--home is required`, and the printed `> ~/.superagent/hook.py` left an empty hook that never recorded anything.
- Hints that name a command, such as `see superagent outbox` in `doctor` or `ledger accept` in a held-snapshot alert, now print it with the command and `--home` they ran with, such as `hermes superagent --home ~/superagent outbox`, so they work when copied.

## [0.1.0] - 2026-11-10

The first version, built for the Hermes Plugin Hackathon. It needs Hermes 0.22.7 or newer on macOS or Linux and has no Python dependencies of its own.

### Added

#### Router, workers and watchdog

- A resident router that dispatches and can't execute, enforced by a `pre_tool_call` allowlist that fails closed.
- One isolated worker per task, with its own session, directory and environment allowlist, reporting only through `superagent_report`.
- A sender gate that never reads message text, and team-written trigger rules that stay in `record` mode until you set `act`.
- Work started from GitHub and other webhook events, with a redelivered webhook treated as the same trigger.
- An external watchdog that checks real progress and goal drift, then nudges, restarts or escalates within a budget.
- Fenced repairs: each worker has its own token and is fenced before it's stopped, so a late report from an old worker is refused.
- Parked tasks that wait for an answer and resume with a new worker, follow-ups passed through to a running worker, and cancelling a task on request.
- An outbox that retries undelivered messages in order, alerts on lasting tick errors and stuck ticks, a heartbeat, and a digest of recent work and of what `record` rules would have done.

#### Ledger and connectors

- An item ledger that never deletes an item. Closing or ignoring one takes a reason, and every change is kept with the content it saw.
- Connectors for GitHub (`gh`), GitLab (`glab`), Todoist (`td`), Gmail and Google Calendar (`gog`), WhatsApp (`wacli`), coding-agent quota (`codexbar`), Anki (AnkiConnect) and any tool that prints JSON.
- Polls that can't prove they're complete mark nothing gone, and vanished items are checked one by one.
- An agents board of every Claude Code session on your machines, from a small hook and a read-only probe over ssh.
- Triage rules that file new items into areas.
- A daily brief that lists every open item again once `stale_after` has passed, three days by default, unless it's snoozed or its worker is running.
- Worker briefs on demand with `hermes superagent briefs`, written from the ledger's context: drafted, challenged and revised by the model, then linted in code and marked NEEDS APPROVAL when they draw on untrusted text, with a blind comparison against the briefs that ran. Workers don't get them automatically yet.
- An optional nudge for Claude Code sessions stopped by an API error or a rate limit, off unless you set `relaunch = true`.

#### Install and tooling

- `hermes superagent` commands, including `setup`, `doctor`, `tick`, `status`, `ledger`, `agents`, `brief` and `briefs`.
- A standalone `superagent` command, installable from git with `uv tool install` or `pip install`, for running the ledger without Hermes.
- A demo that runs with one command, `superagent-demo`, or `demo/run_demo.py` in a clone, and runnable examples under `examples/`. The demo and three of the examples need no Hermes, model, network or credentials.
- CI running tests, lint and types on Linux and macOS, plugin validation, a real install and an end-to-end run with a fake model on real Hermes 0.22.7 and 0.23.0, and clean-venv install checks.

### Security

- Dispatch and forward accept only a trigger the gate admitted, offered within the hour, still allowed and unused.
- Send directives in untrusted text are neutralised, including behind extra brackets.
- Report tokens are per assignment, hashed in the database and handed to each worker in a private file.
- Workers start from an environment allowlist, so they inherit no YOLO or approval-bypass setting.
- Stopping a worker checks its start time first and handles macOS zombies, other users and leaderless process groups.

### Known limits

- CI runs the router and worker path on real Hermes with a fake model, from a webhook through the gateway to a stubbed relay. [One recorded run](docs/live-run.md) on a real model covers the brief writer, a worker, the watchdog and a relay to Discord. The router's own model turn, an incoming chat message and the drift judge haven't run live, and the watchdog's nudge, restart and escalate haven't run on real Hermes at all, only in unit tests and the demo.
- Gmail, Google Calendar and WhatsApp were built on synthetic data until real samples arrive.
- Workers that are Claude Code sessions in tmux or cmux over ssh aren't implemented.

[Unreleased]: https://github.com/AirKyzzZ/hermes-superagent/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/AirKyzzZ/hermes-superagent/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/AirKyzzZ/hermes-superagent/releases/tag/v0.1.0
