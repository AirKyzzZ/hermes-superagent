# Claude Code as the worker

Each task can run as its own `claude -p` session instead of a Hermes one. The router, the gate, the watchdog and relay stay the same: the worker is whatever `[worker] argv` starts, in its own directory, and it reports with the `superagent report` command instead of the `superagent_report` tool.

```toml
[worker]
argv = [
  "claude", "-p",
  "You are the superagent worker for ticket {ticket}. Read {brief} and do that one task. Report by running superagent report from {workdir}, never with a superagent_report tool: superagent report --state progress --summary '...' at each milestone, then one final report, ready, failed or dropped with --summary, or blocked with --summary and --question, and stop.",
  "--permission-mode", "dontAsk",
  "--setting-sources", "project",
  "--allowedTools", "Edit(./**)", "Bash(superagent report *)",
]
```

`[worker] argv` takes three placeholders, replaced anywhere in an argument: `{brief}` is the brief file, `{ticket}` the ticket id and `{workdir}` the worker's absolute directory. Any other `{name}` is refused when the config loads, and a shell's `${NAME}` is left alone.

- `-p` runs Claude Code once without a terminal and exits when it's done. The prompt right after it points Claude at the brief, since a worker gets no stdin.
- `--permission-mode dontAsk` denies every tool call that would ask for permission, so the session never waits on a prompt nobody will answer.
- `--setting-sources project` skips your user settings, so the allow rules in your own `~/.claude/settings.json` don't reach workers. Without it, commands you allowed for yourself run in a worker despite `dontAsk`. Your login still works.
- `--allowedTools` pre-approves the rest. `Edit(./**)` covers creating and changing files inside the worker's directory only, and `Bash(superagent report *)` the report command. Reads in the directory and Claude Code's built-in read-only commands, such as `pwd`, need no approval either.

The flags are the ones in Claude Code's [CLI reference](https://code.claude.com/docs/en/cli-reference) and [permission modes](https://code.claude.com/docs/en/permission-modes), and the recipe was checked against Claude Code 2.1.337: a write outside the directory and a command such as `touch` were refused. Older versions read `Edit(*)` as every path, so the recipe doesn't use it.

## How reports flow

The worker's directory holds the brief and a private identity file with its ticket and token. `superagent report` reads that file from the directory it runs in, so it needs no `--home`, and it writes to the same store as a Hermes worker. Its output carries anything people sent on the task's thread since the last report, so Claude reads a follow-up as the command's result. A late report from a worker the watchdog replaced is refused like any other.

`superagent` has to be on the `PATH` of whatever starts the worker, the router or the tick. With only the Hermes plugin installed, write `hermes superagent report` in the prompt and in the `Bash(...)` rule instead.

Without Hermes at all, an event from an allowed sender opens a ticket and starts Claude Code, and the tick relays what it reports:

```bash
superagent --home ~/superagent ingest --source chat --thread chat:you:1 --actor you --addressed --text "fix the flaky cart test"
superagent --home ~/superagent tick
```

`[sources.chat]` needs `policy = "explicit_only"` and `allow = ["you"]` for that to start work.

## Widening it

The recipe can edit only its own directory and run no command but the report and Claude Code's read-only ones. To work on a repository, add `"--add-dir", "/path/to/repo"` before `--allowedTools` and a rule for it, such as `"Edit(//path/to/repo/**)"`, since `./` means the worker's directory. To let it run your tests, add a rule per command, such as `"Bash(pytest *)"`. Each rule is something a hostile issue or web page in the task could get Claude to run, so add the commands the task needs, not `Bash`.

`--dangerously-skip-permissions` approves everything. Claude Code's own docs keep it for containers and VMs, and there it's the simplest worker. On your own user account, a worker in that mode can do whatever you can.

## Limits

- Workers get a fixed environment: `PATH`, `HOME`, `LANG`, `LC_ALL`, `TMPDIR`, `HERMES_HOME` and `VIRTUAL_ENV`. Log in once with `claude` as the user that runs the tick, or add `env = ["ANTHROPIC_API_KEY"]` under `[worker]` to pass the key through.
- The watchdog sees reports only. A Claude Code worker sends no tool activity, so the repeated tool call check doesn't apply, and silence past `[watchdog] stall_after_seconds`, 15 minutes by default, counts as stuck. A nudge reaches it in the output of its next report.
- The plugin's guard against `terminal` and file tools on a worker with no sandbox is Hermes only. A Claude Code worker runs as your user with whatever its flags allow.
- There's no turn or spend cap by default. Add `"--max-turns", "50"` or `"--max-budget-usd", "5"` before `--allowedTools` if you want one.
- The loop is tested with a fake `claude` that checks its arguments and runs the report command the way the recipe allows. No CI run uses the real Claude Code.
