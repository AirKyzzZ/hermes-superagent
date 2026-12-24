# Maintainer agent roadmap

The working plan of the agent that maintains this repo between the owner's reviews. It's ranked by what gets a stranger from "found it" to "running it", then by what keeps it running once they do. [ROADMAP.md](ROADMAP.md) stays the public, contributor-facing list. Last reviewed 2026-12-14.

## What the signals say

- **11 stars, 2 forks, no issues yet.** People look, few talk. Nobody has reported an install failure, which more likely means few have tried the Hermes path than that it works for everyone.
- **One fork runs it for real.** It's 54 commits ahead and they're all generic fixes or features a production user needed: a cap on running workers with a queue, `{ticket}` in the worker command, stopping a worker's whole process tree, plain-text relays with links stripped, role checks on the tools, a database reopened after a version reset. That's the clearest list of what the next serious user hits. Each item below is written fresh here, none of it is copied.
- **The catalog entry merged on 2026-11-11, pinned at `83544d7` (v0.1.0).** Anyone who installs by name gets v0.1.0, without the fixes in #72 and #73. #73 matters most: `setup` couldn't find a Hermes installed with its own installer, which is the documented way to install Hermes.
- **Hermes shipped v0.23.1 (2026-11-10), v0.23.2 (2026-11-16), v0.23.6 (2026-12-02) and v1.0.0 (2026-12-08), now at v1.0.3.** CI tests 0.22.7, 0.23.0, 0.23.2, 0.23.6 and 1.0.3, with the same 74 e2e checks on each, and a weekly job tests whatever release is the latest. 1.0 drops `hermes_state` and `SessionDB` for plugins, which this repo never used, and publishes the list of modules a plugin may import, which `hermes plugins validate` checks. 0.23.2 rolls up about 2,000 PRs, including module moves with shims, profile rename fixes and new plugin API (`ctx.register_idle_task`, `ctx.redact_text()`, an `on_session_open` hook). Hermes 1.0.2 documents `register_idle_task` as experimental: it runs at most hourly, and only once the host has been idle for two hours by default.
- **The README installs from GitHub**, not by catalog name, because the catalog entry still pins v0.1.0.

## Progress

- **2026-11-17:** the owner asked for a visual side panel and a delegation-first router on the same day, so they jumped to the top. In PRs: CI on 0.23.2 (#76), the worker cap (#77), the side panel (#83), delegation-first prompts (#84), projects and worker conversations in the panel (#80), and a saved token with `tailscale serve` support (#81).
- **2026-11-17 to 11-22:** merged the markdown connector (#87), stopping a worker's whole process tree (#88, #89), panel actions (#93), unclickable links in relayed text (#99), and the Mac and Windows agents hosts with ssh errors explained (#97). Ranked items 1, 3, 4, 5, 8 and 9 are done.
- **2026-11-26:** a setup audit asked by the owner. In PRs: a missing hook no longer blocks Claude Code (#101), the hook prints without `--home` (#102), the Windows hook and probe read UTF-8 (#103), the panel quotes what a waiting session asks (#104) and flags a stopped tick (#105), and failed sends say why (#106).
- **2026-12-02 to 12-07:** merged the setup audit (#101 to #108). Then hints that name `--home` (#109), a Taskwarrior block (#110), one-line CLI errors instead of tracebacks (#111), agents host health in the panel (#112), the ICS connector (#113), the quota gate (#114), Claude Code as the worker (#115), CI on Hermes 0.23.6 (#116) and `[worker] env` (#117). Ranked items 6, 7 and 10 are done.
- **2026-12-08 to 12-11:** merged running CI by hand (#118), the e2e fix that keeps Hermes from installing its default plugins mid-run, which had failed main twice on 0.23.6 and once a PR on 0.23.2 (#120), and a Linear block with `confirm_item` (#121). Main's CI went green on both merges. Then CI on Hermes 1.0.2 (#122) and the Node 24 actions (#124).

## Ranked

| # | Item | Why it ranks here | Size |
| --- | --- | --- | --- |
| 1 | CI on the latest Hermes release, done with a weekly job | Everyone who installs gets the latest release. If it broke something, that's the first bug every new user hits, and nothing would tell us | S |
| 2 | v0.1.1 and a catalog bump | Installing by name ships the #73 bug to installer-installed Hermes. Needs the owner: the tag, the release and the catalog PR are his | S, his go |
| 3 | README and docs say what's true after the hackathon | "Not in the catalog" is wrong, and installing by name is the shortest path there is. The hackathon framing is over | S |
| 4 | `[worker] max_running` and a queue, in #77 | Ten tasks at once means ten model sessions at once, and the cost or the rate limit lands all at once. Without a cap, the router is risky to leave alone, which is the whole point. The fork needed it first | M |
| 5 | Stop a worker's whole process tree | A worker that runs `setsid`, a daemon or a dev server leaves its group, and today survives a stop or a restart. Reliability is what the watchdog promises | M |
| 6 | Claude Code as the worker, done in #115 and #117 | Most people who'd run "more agents than they can watch" run Claude Code. `superagent report` already exists for agents outside Hermes; a tested `[worker] argv` recipe, `{ticket}` and `{workdir}` in the command, and a doc turn that into a headline feature | M |
| 7 | An ICS calendar connector, done in #113 | Listed as wanted. Any calendar shared as a link, no login, no CLI to install | S |
| 8 | A Markdown task file connector | `- [ ]` lines in a file: Obsidian, a TODO.md, a notes repo. The cheapest way to try the ledger on your own data with no account at all | S |
| 9 | Plain-text relays with links stripped | A worker's report is model output built from untrusted text, and it reaches a chat as a message from your bot. A link in it is a phishing vector the gate can't see | M |
| 10 | A quota gate on CodexBar, done in #114 | Listed under Next. New work waits when the Claude quota is under a floor, and the brief says what's held | M |
| 11 | Adopt the new Hermes plugin API | `register_idle_task` was the hope for replacing the cron line, a setup step people get wrong. 1.0.2's docs rule it out: hourly at best, after the host goes idle, while the tick runs every two minutes. The cron line stays | dropped |
| 12 | `setup --team` for the three-profile Hermes install, done in #126 | The Hermes setup was about ten commands, and the router they made never got a bot token. Setup now writes the config and a script, and the e2e job runs that script on every Hermes version | L |

## Side panel, the owner's top ask

| Step | State |
| --- | --- |
| Read-only panel on localhost: what needs you, flow, workers, sessions, ledger, sources, feed | #83 |
| Projects as cards, a drawer per project, each worker's conversation | #80 |
| Saved token, `--allow-host` for `tailscale serve` | #81 |
| Actions from the panel: answer a blocked worker, cancel, accept a held snapshot, snooze | #93 |
| A systemd user unit and a screenshot in the README | #82 |
| The model-side transcript of a Hermes worker, once Hermes exposes sessions in a stable way | later |

## Not now

- **PyPI.** `uvx hermes-superagent` would read better than a git URL, but it needs the owner's PyPI account and trusted publishing set up. A workflow can be prepared when he wants it.
- **A web dashboard.** The brief and the agents board already go to chat, where people read them.
- **Durable subagents in Hermes 0.23.2** overlap with workers and the watchdog. 1.0 lets a stopped subagent be continued, but a subagent still belongs to the chat that started it. Not a reason to rewrite now.

## How the agent works

One branch and one PR per item, CI green, a short description. Merges wait for the owner. Replies to issues or PRs from other people are drafted for him, never posted. Releases, the catalog, X and repo settings are his.
