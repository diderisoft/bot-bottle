# Bottle architect

The bottle architect is an agent that drafts the bottle a task needs. You
describe the task, it proposes a bottle, and you review the proposal before
anything runs.

Its answer is always a typed proposal, never free YAML. bot-bottle checks it
against the same loader as any bottle, and drops what doesn't pass.

## Using it

| Command | Does |
|---|---|
| `bot-bottle start` | on a terminal, asks for an agent and a task, proposes a bottle, shows it for review, and launches in it |
| `bot-bottle start --auto "<task>"` | runs the proposal without a review, printing one line saying what it chose |
| `bot-bottle bottles suggest "<task>"` | prints the proposal and runs nothing |
| `bot-bottle bottles suggest --write NAME "<task>"` | saves the proposal as a host bottle named `NAME` |

The console's launch page proposes a bottle the same way.

An empty task skips the architect and runs the agent in `basic`.
`bot-bottle start --bottle <name>` never asks it.

### Reviewing

| Key | Does |
|---|---|
| `Enter` | runs it |
| `s` | saves it as a named bottle, then runs it |
| `e` | edits it as YAML in `$VISUAL` or `$EDITOR` |
| `d` | shows the details: each bottle it builds on, and why it adds each thing. The first pending edit's diff comes first. |
| `r` | replies: asks the architect again, with your reply and what you did |
| `c` | connects a forge its repos are on that this host hasn't connected |
| `a` / `x` | accepts or skips the first pending edit: to an agent, a credential, or another bottle |
| `q` | cancels |

A proposal that can't run on this host offers only edit, reply and cancel.

### Nothing is saved unless you ask

A proposal that adds anything runs as the run's own bottle, `suggested`
([ADR 0017](../decisions/0017-suggested-bottles-unsaved-unless-asked.md)).

- It's kept with the run. A resume finds it, the console shows it read-only,
  and the audit has its full text.
- It's never added to your bottles.
- `s` or `--write NAME` saves it like any host bottle, as a new version.

Edits are written only once you accept each one. An accepted edit to a
project bottle is written in the repo, for you to commit, and trusted on this
host. An accepted edit to a host bottle or agent is recorded as a new version.

### `--auto`

`--auto` skips the review
([ADR 0018](../decisions/0018-start-auto.md)). Anything the bottle missed
comes to you as an approval at runtime. `BOT_BOTTLE_START_AUTO=1` makes it the
default, and `--no-auto` asks again for one run.

Without a terminal nothing prompts, so `--auto` is the only way to use a
proposal there. A proposal's edits are then skipped. Edits to other bottles
are skipped with a line saying so. Agent and credential edits are dropped
without one.

## Where it runs

The architect runs in its own built-in bottle, `bottle-architect`, which holds
only its model API:

- the model key, injected by the gateway
- no repos
- no secrets
- no approval tools
- an empty workspace

That bottle is what contains it, so any harness can be the architect. Each
proposal is a fresh headless call, with a 120-second timeout, so tasks never
share a conversation. When the connection changes, the next proposal replaces
the bottle with one on the new connection. Only the architect host boots it
(see [Choosing its host and model](#choosing-its-host-and-model)).

The host controller keeps the architect's bottle running, so a proposal
doesn't wait for a boot. `BOT_BOTTLE_ARCHITECT_ALWAYS_ON=0` boots it on demand
instead, and stops it after `BOT_BOTTLE_ARCHITECT_IDLE` seconds idle (default
600).

### What it sees

- the task, and your replies
- your bottles: names, about text, `extends`, what each allows, and which
  secrets each needs that this host lacks
- the project's `origin` URL, its project bottle's name, and its lockfile
  *names*, never their contents
- the forges this host connected, and known ones it hasn't
- secret *names* from the secrets file, never values

## Choosing its host and model

The architect is part of bot-bottle: its prompt, the JSON its answer follows
and its bottle upgrade with it, and no agent file is read for it. Two
settings choose where it runs:

- `bottle-architect.host`: the one host of your account that runs it. Paired,
  it's a host, or `off` (the rules path only). Nothing picks one for you, but
  a host that pairs while your account has none offers itself, and the
  console takes the first offer. An unpaired host has `local` (itself, the
  default) or `off`.
- `bottle-architect.connection`: what the architect host runs it on.

| Connection | Runs on |
|---|---|
| `auto` (default) | claude, else codex: the first installed and logged in on the host |
| `claude` | Claude Code, with the host's login |
| `codex` | Codex, with the host's login |
| `pi:<provider>/<model>` | pi on that model, with the host's pi config (`~/.pi/agent/models.json`, or pi's built-in provider of that name) and its key in the host secrets, as pi's starter uses them; e.g. `pi:openrouter/qwen/qwen3-coder:free` |

On a paired host both settings are your account's. Set them in the console's
Settings ("Bottle architect"), or with `bot-bottle config set
bottle-architect.host <host>` (`local` means this host) and `bot-bottle config
set bottle-architect.connection <value>` on any of your hosts: that asks the
console, so it needs the console link, and `config unset` is refused. The
console sends the values to each host, which keeps them while offline.

On an unpaired host they're its own: `config set` writes them, and `config
unset` goes back to the default.

Other hosts suggest with the rules path, and say why: the architect is off,
your account has no architect host, or it's another host (routing their
suggestions to it hasn't shipped). `bot-bottle status` shows where it runs
(`architect: this host, auto → claude`, `architect: delphi`), and the console
shows each host's.

A connection that isn't ready on the architect host (not installed, not
logged in, no pi key for that provider) is never swapped for another, except
under `auto`: the rules path answers and says why.

An `agents/bottle-architect.md` an earlier `setup` wrote is removed, if it's
unchanged, by `setup` and when the host controller starts. A copy you
changed stays as an agent like any other; the architect doesn't read it, and
`setup` and `bot-bottle doctor` say so.

## What it may propose

A proposal reuses or stacks your bottles, adds to them, or starts a new one.
bot-bottle prefers them in this order:

| Option | Means |
|---|---|
| `reuse` | run in existing bottles as they are |
| `stack` | stack existing bottles |
| `stack+additions` | stack them, plus a few hosts, repos, env names or credentials |
| `new-extending` | a new bottle that extends existing ones |
| `new` | a new bottle |

It can also propose edits that outlast the run:

| Edit | Changes | Example |
|---|---|---|
| `edits` | another bottle's routes, repos or env | add the project's repo to `./main` |
| `overlay_edits` | a host agent's image overlay | add `flyctl` to `claude` for a Fly deploy |
| `credential_edits` | a bottle's [`credentials:` block](credentials.md) | persist `fly-token` from the secret `FLY_API_TOKEN` |

The review offers them one at a time, agent edits first, then credential
edits, then bottle edits. Only the terminal review offers agent and
credential edits. The console's launch page offers bottle edits only.

### Agent edits

```json
{"agent": "claude", "apt": ["flyctl"], "why": "deploys to Fly"}
```

An agent edit adds apt packages to a host agent's
`agent_provider.overlay.apt`, or sets `overlay.dockerfile`. Packages already
listed aren't added twice. A `dockerfile` replaces the whole overlay,
`apt` included. The prompt tells the architect only `claude`, `codex` and
`pi` support an overlay.

### Credential edits

```json
{"label": "fly-token", "source": "secret",
 "settings": {"secret": "FLY_API_TOKEN"}, "bottle": "./main", "why": "..."}
```

A credential edit adds one entry to a bottle's `credentials:` block, under
its `label`. With no `bottle` it goes to the project bottle, `./main`. An
existing entry with that label is kept as it is. The bottle still needs an env
var or egress auth that names `@label` before the agent gets anything.

The prompt asks for `source: minter` over a host secret on an admin host,
in a host bottle, for labels the minter policy lists (see
[credentials](credentials.md)). The architect's input doesn't yet say whether
the host is an admin host, or what the minter policy lists.

### Constraints

Every proposal is checked. What fails a check is dropped with a note, rather
than failing the whole proposal.

- **No pass-through routes.** Every proposed route is inspected.
- **No secret values.** A credential is a secret's *name* and the host it goes
  to. The gateway adds the value at launch.
- **No secrets in env.** An env name that looks like a secret (`TOKEN`,
  `SECRET`, `PASSWORD`, `API_KEY`, …) is dropped, with a note to add it as a
  credential instead.
- **It loads.** The proposal is turned into a bottle and loaded with the real
  manifest loader, stacked as a launch would stack it.
- **Nothing the stacked bottles already allow.** A later route replaces an
  earlier one for the same host, so a repeat could narrow what a base bottle
  allows.
- **Grants only on known forges.** A repo grant is kept when this host
  connected its forge, a bottle describes it, or it's the project's `origin`.
  Otherwise it becomes a note.
- **Only secrets this host has.** A proposal that needs a secret this host
  lacks drops that part. When it can't do without it, it's marked
  **can't run**, and neither the review nor `--auto` runs it.
- **Bottle edits are checked before they're offered.** A bottle edit never
  touches a built-in bottle or an agent, and must load as if accepted.
- **Agent and credential edits are checked in their diff and on accept.**
  One that fails shows why under `d`, and `a` refuses it. See
  [Checks on agent and credential edits](#checks-on-agent-and-credential-edits).

## When the architect can't answer

A rules path answers instead, and the proposal's notes say why: the
architect is `off`, this isn't the architect host, its connection isn't
ready here, a timeout, or an answer that wasn't a proposal. `bottles suggest --rules` uses it on purpose.

The rules path never calls a model and ignores the task. It takes the first
that fits:

1. the project's `./main`, if it's trusted
2. `basic`, plus write access to the project's `origin`, when this host
   connected its forge
3. `basic`

## Checks on agent and credential edits

An agent or credential edit is written only when every check passes. A failed
check leaves the file untouched and shows why on the review.

| Edit | Check |
|---|---|
| agent | the name is a plain file name: no `/`, `\`, leading `.` or NUL, so it can't reach outside `~/.bot-bottle/agents/` |
| agent | the agent file exists there |
| agent | it adds at least one apt package or a dockerfile |
| agent | each package is a Debian package name, optionally with `:arch` and `=version` |
| agent | the edited file reads back as exactly the edit, and loads as an agent |
| credential | the label is lowercase letters, digits and hyphens, starting with a letter |
| credential | the source is set, and `settings` doesn't set `source` or `agent_can_read` |
| credential | a named bottle exists and isn't built in. `./main` is made when missing |
| credential | the entry loads as the manifest loader would load it in that bottle |

The last check applies the manifest's rules for project bottles. A project
bottle can't use a host-only credential such as a login or `source: minter`, and can't set
`agent_can_read`.

`settings` can't set `source` or `agent_can_read` because the review's summary
shows those from the edit's own fields. A setting could otherwise show a
`secret` that is really an agent-readable `file`.
