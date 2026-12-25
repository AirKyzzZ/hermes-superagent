Six weeks of fixes and features since 0.1.0, from 51 merged PRs (#72 to #129). Tested in CI on Hermes 0.22.7, 0.23.0, 0.23.2, 0.23.6 and 1.0.3, plus a weekly run on the latest release, where 1.1.0 passed.

## Install

```bash
hermes plugins install AirKyzzZ/hermes-superagent --enable
```

Without Hermes, `uv tool install git+https://github.com/AirKyzzZ/hermes-superagent@v0.1.1` gives you the ledger, the panel and `superagent report`.

## The fix most people need

`hermes superagent setup` now finds a Hermes installed with its own installer, which is the documented way to install Hermes. Before, `--alerts` was refused there and nothing was set to deliver messages (#73).

## New

- `setup --team discord:CHANNEL --owner USER` writes the config for a router, a worker and a watchdog, and a script with the Hermes commands that create them. Nothing changes in Hermes until you run it (#126).
- Claude Code can be the worker, with a tested `[worker]` block, and `[worker] env` passes listed variables such as `ANTHROPIC_API_KEY` through (#115, #117).
- `[worker] max_running` caps running workers with a queue, and `[worker] quota_floor` holds new work while CodexBar says the Claude quota is low (#77, #114).
- `superagent panel`, a live side panel on localhost: what needs you, projects, workers, Claude Code sessions, the ledger and sources, with actions to answer, cancel, accept or snooze (#80, #81, #83, #93, #104, #105, #112).
- `superagent ledger kanban <item>` hands a ledger item to the Hermes Kanban board, blocked and unassigned, and the tick tells you when a card is done while its source is still open (#129).
- Connectors for Markdown task files, ICS calendars, Taskwarrior and Linear (#87, #110, #113, #121).
- Stopping a worker stops its whole process tree, and links a model or a stranger wrote reach chat unclickable (#88, #89, #99).

The full list, with every fix, is in the [changelog](https://github.com/AirKyzzZ/hermes-superagent/blob/v0.1.1/CHANGELOG.md#011---2026-12-25).
