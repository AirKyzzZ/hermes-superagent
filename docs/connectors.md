# Connectors

A connector reads one tool into the ledger. Paste a block below into `superagent.toml`, then check it. `doctor` polls every connector once and records nothing:

```bash
hermes superagent --home ~/superagent doctor
```

`setup` writes the GitHub, GitLab, Todoist, CodexBar and Claude Code blocks for you when it finds those tools. Without Hermes, use `python3 -m superagent` from the clone in place of `hermes superagent`.

| Source | Type | Needs | An item is | Kind |
| --- | --- | --- | --- | --- |
| [GitHub](#github) | `github` | `gh` logged in | an open issue or PR assigned to you, asking for your review, or mentioning you | tracked |
| [GitLab](#gitlab) | `gitlab` | `glab` logged in | an assigned issue or merge request, a review request, a pending todo | tracked |
| [Todoist](#todoist) | `todoist` | `td` logged in | an active task | tracked |
| [Taskwarrior](#taskwarrior) | `command` | `task` | a pending task | tracked |
| [Linear](#linear) | `command` | `curl` and a Linear API key in a file | an open issue assigned to you | tracked |
| [Markdown](#markdown) | `markdown` | Markdown files, such as an Obsidian vault or a `TODO.md` | an open `- [ ]` task | tracked |
| [Gmail](#gmail) | `gmail` | `gog` logged in | an inbox thread, closed once it's archived or trashed | tracked |
| [WhatsApp](#whatsapp) | `whatsapp` | `wacli` linked and syncing | a chat with a listed contact whose last message isn't yours | tracked |
| [Claude Code](#claude-code) | `agents` | the hook from `superagent agents --hook-script` | a session and its state: working, waiting, stuck, rate-limited, gone | tracked |
| [Google Calendar](#google-calendar) | `gcal` | `gog` logged in with Calendar access | an event in the next few days | info |
| [Calendar link](#calendar-link) | `ics` | `curl` and a calendar's ICS address | an event in the next few days | info |
| [CodexBar](#codexbar) | `codexbar` | `codexbar` | a provider's quota | info |
| [Anki](#anki) | `anki` | Anki open with the AnkiConnect add-on | today's due cards | info |
| [Anything else](#anything-that-prints-json) | `command` | a command that prints JSON | whatever it lists | either |

A tracked item stays open until its source confirms it closed or you close it with a reason. An info item shows under Today in the brief and nobody owns it.

Connectors only read. The one exception is `relaunch = true` on `agents`, off by default, which types `continue` into a stopped session.

To hand a tracked item to Hermes's own Kanban board, blocked until you start it, see [Hand an item to the Hermes Kanban](../README.md#hand-an-item-to-the-hermes-kanban).

Gmail, WhatsApp and Google Calendar were built from each tool's source, and Linear from its API docs, with synthetic test data, and haven't run against a real account yet. Read what `doctor` says the first time you turn one on.

Every setting is in the [configuration table](../README.md#configuration).

## GitHub

```toml
[connectors.github]
type = "github"
every = "10m"
```

## GitLab

```toml
[connectors.gitlab]
type = "gitlab"
every = "10m"
```

## Todoist

```toml
[connectors.todoist]
type = "todoist"
every = "5m"
```

## Taskwarrior

A `command` block, no new code. The export is a list at the top level, so `items` stays out, and `status:waiting` keeps a task you've set to wait on the list. A task that leaves the list is looked up by its UUID, and `rc.json.array=off` makes that one-task export an object, so it only closes once Taskwarrior says it's completed or deleted. A task purged before that lookup stays open for you to close. `env` passes `TASKRC` and `TASKDATA` through when they're set, and changes nothing when they aren't.

```toml
[connectors.taskwarrior]
type = "command"
every = "10m"
argv = ["task", "status:pending", "or", "status:waiting", "export"]
fields = { id = "uuid", title = "description", status = "status" }
confirm_argv = ["task", "rc.json.array=off", "{id}", "export"]
closed = ["completed", "deleted"]
env = ["TASKRC", "TASKDATA"]
```

## Linear

A `command` block over Linear's GraphQL API with `curl`, no new code. Make a personal API key in Linear's settings, then keep it in a file only you can read:

```bash
mkdir -p ~/.config/linear && install -m 600 /dev/null ~/.config/linear/auth
```

Put one line in it, `Authorization: ` followed by the key. `curl` reads the header from that file, so the key never shows in a command line that `ps` can see. Write the file's full path in both commands, since `curl` doesn't expand `~`.

An issue counts while its state isn't completed or canceled, and the title starts with its identifier, such as `ENG-42`. An issue that leaves the list is looked up by its id, and `confirm_item` points at the issue inside GraphQL's `data` envelope, so it only closes once Linear says it's completed or canceled. An issue you can no longer see stays open for you to close, which is why that lookup has no `-f`: Linear may answer it with an error status. `limit` matches `first: 250`, so a cut list fails instead of closing what didn't fit.

```toml
[connectors.linear]
type = "command"
every = "10m"
argv = ["curl", "-fsS", "https://api.linear.app/graphql", "-H", "@/home/you/.config/linear/auth", "-H", "Content-Type: application/json", "-d", '{"query": "{ viewer { assignedIssues(first: 250, filter: { state: { type: { nin: [\"completed\", \"canceled\"] } } }) { nodes { id identifier title url state { type } } } } }"}']
items = "data.viewer.assignedIssues.nodes"
limit = 250
fields = { id = "id", title = "{identifier} {title}", url = "url", status = "state.type" }
confirm_argv = ["curl", "-sS", "https://api.linear.app/graphql", "-H", "@/home/you/.config/linear/auth", "-H", "Content-Type: application/json", "-d", '{"query": "{ issue(id: \"{id}\") { state { type } } }"}']
confirm_item = "data.issue"
closed = ["completed", "canceled"]
```

## Markdown

Reads open tasks, such as `- [ ] Call the bank 📅 2026-11-20`, from your notes with no account or CLI. Each path is a file, a folder searched for `*.md` with hidden folders such as `.obsidian` skipped, or a glob. Moving lines around changes nothing, and a task closes once it's ticked `[x]` in its file. One you delete stays open under "gone without a close", for you to close. Two files with the same path inside their folders, such as two vaults' `Inbox.md`, need a block each. Links and symlinked folders that point outside a path are skipped, and a note over 8 MB fails the poll until it shrinks or moves out. Add `trusted = true` when the notes are your own words.

```toml
[connectors.notes]
type = "markdown"
paths = ["~/Notes", "~/code/*/TODO.md"]
every = "5m"
```

## Gmail

One block per mailbox.

```toml
[connectors.gmail-personal]
type = "gmail"
account = "you@example.com"
every = "10m"
```

## WhatsApp

List each chat by its JID. Reading a message on your phone changes nothing, and a chat closes once you reply.

```toml
[connectors.whatsapp]
type = "whatsapp"
chats = ["33600000000@s.whatsapp.net"]
every = "5m"
```

## Claude Code

One block per machine. Leave `host` out for this one. `doctor` warns until the hook has written something, see [the shadow install guide](dogfood-install.md). For a Mac or a Windows PC, [Sessions on other machines](dogfood-install.md#sessions-on-other-machines) has the ssh setup.

```toml
[connectors.agents]
type = "agents"
every = "90s"

[connectors.agents-mac]
type = "agents"
host = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "mac"]
every = "90s"
```

## Google Calendar

One block per account. Lists today and the next two days from the calendars ticked in Google Calendar. Set `days` for a longer window, or `calendars = ["primary"]` to narrow it.

```toml
[connectors.calendar]
type = "gcal"
account = "you@example.com"
every = "30m"
```

## Calendar link

Any calendar with an ICS address, such as Google's secret address, an Outlook or Fastmail share link, or a team's on-call calendar. No login, just `curl`. Lists today and the next two days, in `timezone` or this machine's. A `webcal://` link works once you write it as `https://`. Repeating events aren't expanded yet: they're left out and `doctor` says how many, though a single moved occurrence still shows. The address is treated as a secret: it reaches `curl` on stdin and errors only name its host.

```toml
[connectors.team-calendar]
type = "ics"
url = "https://calendar.example.com/private-0123abcd/basic.ics"
timezone = "Europe/Paris"
every = "30m"
```

## CodexBar

Reads the providers enabled in CodexBar. One that reports an error, such as an expired login, fails the poll while the others still record. `providers = ["claude"]` narrows it.

```toml
[connectors.codexbar]
type = "codexbar"
every = "1h"
```

To hold new work while the Claude quota is low, add `quota_floor = 20` under `[worker]`, in percent left. New tasks wait in the worker queue until a reading is back above it, and the brief lists them. A missing or stale reading holds nothing, so check `doctor` once it's set. With several `codexbar` blocks, `quota_source` names the one to read.

When it runs on another machine:

```toml
[connectors.codexbar-mac]
type = "codexbar"
every = "1h"
codexbar = ["ssh", "mac", "/opt/homebrew/bin/codexbar"]
```

## Anki

A closed or busy Anki records nothing and isn't a failure, so `quiet_after` is how you hear that it has stayed closed. New cards and daily limits aren't counted, so the number can differ from Anki's home screen.

```toml
[connectors.anki]
type = "anki"
every = "1h"
quiet_after = "3d"
```

AnkiConnect only listens locally, so from another machine send the request through ssh:

```toml
[connectors.anki-mac]
type = "anki"
every = "1h"
quiet_after = "3d"
curl = ["ssh", "mac", "curl"]
```

## Anything that prints JSON

A `command` block needs no code. `items` is the dotted path to the list, and `fields` maps `id` and `title` to paths or `{path}` templates. Set `total` or `limit`, or a cut list reads as complete. With `confirm_argv`, an item that leaves the list is looked up, and only a closed one is closed. When the answer wraps the item, such as GraphQL's `data`, `confirm_item` is the dotted path to it.

```toml
[connectors.notes]
type = "command"
every = "10m"
argv = ["my-tool", "list", "--open", "--json"]
items = "results"
fields = { id = "id", title = "name", url = "link", status = "state" }
confirm_argv = ["my-tool", "show", "{id}", "--json"]
```

Add `track = false` for a reading, such as last night's sleep from a script of your own. Each new `id` is a new line under Today:

```toml
[connectors.sleep]
type = "command"
every = "6h"
track = false
argv = ["ssh", "mac", "some-health-cli", "last-night", "--json"]
items = "nights"
fields = { id = "date", title = "Sleep {duration}, HRV {hrv}" }
```

Got a block that works for a tool others use? Share it in a [connector issue](https://github.com/AirKyzzZ/hermes-superagent/issues/new?template=connector.yml). To write a built-in type, see [CONTRIBUTING.md](../CONTRIBUTING.md#add-a-connector).
