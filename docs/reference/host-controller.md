# Host controller

The host controller is the per-host daemon behind every bottle operation.
The CLI, the orchestrator and remote consoles all go through it
(PRD 0092, design repo). Its code is in `control/hostctl/`.

It runs as the user and adds no privilege. It gives every caller one API,
and it is not a security boundary. Its routes are in
[runtime-contract.md](runtime-contract.md#host-controller-as-the-orchestrator-sees-it).

## Running

The CLI starts the host controller on demand. You can also run it directly:

```
python -m bot_bottle.control.hostctl
```

- It binds `127.0.0.1`, on `BOT_BOTTLE_HOSTCTL_PORT` or an ephemeral port.
- It answers on its control socket, `~/.bot-bottle/hostctl/control.sock`
  (0600, in a 0700 directory). Asked for `status`, it replies with its
  `{pid, port, build_id}`. That is how the CLI finds it.
- It checks, migrates and backs up the host database when it starts,
  without asking ([Host database](#host-database)).
- The CLI starts the daemon under a lock, so concurrent CLIs start only one.
- The daemon holds `~/.bot-bottle/hostctl/daemon.lock` (`flock`) for its
  whole life.
- A second one for the same root exits at once, before it touches the log,
  the host database or the control socket. Its status is 0, so nothing
  restarts it.
- It logs to `~/.bot-bottle/hostctl/hostctl.log`, whichever of the CLI,
  systemd or launchd started it. At 16 MiB the daemon moves it to
  `hostctl.log.1` and opens a fresh one, keeping 3 older files.
- Each line it logs there starts with a UTC timestamp
  (`2026-11-28T14:55:03.775Z bot-bottle: …`). Run by hand on a terminal, it
  logs without them. Output from the programs it starts (an image build, say)
  goes to the file as those programs write it.

### Restarts after an upgrade

The daemon's `build_id` is a hash of the package's `.py` files. The CLI
restarts a daemon whose `build_id` differs from its own.

| Case | What happens |
|---|---|
| The old daemon holds no bottles | The CLI restarts it. |
| It holds bottles, launch from a terminal | The launch asks first: "moves N running bottles to the new version". |
| It holds bottles, headless or non-terminal launch | The launch is refused. |
| It holds bottles, any other command | The command keeps using the old daemon. |
| `bot-bottle up --restart` | Restarts it on purpose, with the same question. |
| `bot-bottle up --restart --yes` | Answers the question, for scripts and services with no terminal. Without a terminal or `--yes`, the restart is refused. |

`up --restart` leaves a current orchestrator and gateway running.
`--restart-infra` reboots them too (see
[backends](backends.md#gateway-restarts)).

The daemon also refuses a launch itself once the code on disk no longer
matches its `build_id`. So no path, the phone included, runs a launch on
mixed code.

An upgrade under a running daemon is reported before a launch fails:

- `bot-bottle status` and `bot-bottle doctor` print "restart needed
  (installed version changed)" with the `up --restart` fix. The installer
  runs `doctor`.
- The console link's `host_stats.about` carries `restart_needed`.

Nothing restarts the daemon on its own.

### Listeners for the guests

The host controller adds one listener per backend, where that backend's
orchestrator guest reaches the host. It never binds `0.0.0.0`.

| Backend | Listens on |
|---|---|
| docker | the publish bridge |
| macos-container | the control network's vmnet gateway |
| firecracker | the orchestrator TAP |

Each listener accepts only peers on its link. It accepts only the guest
roles, `orchestrator` and `gateway`.

### As a service

`bot-bottle install` can add a launchd LaunchAgent or a `systemd --user`
unit. A crash is restarted. A clean exit is not.

- A refusal to start (status 78, a corrupt host database) isn't restarted by
  systemd (`RestartPreventExitStatus`).
- launchd retries it, at most once a minute (`ThrottleInterval`).

When the CLI finds no daemon answering, it has the service manager restart
the unit (`systemctl --user restart`, `launchctl kickstart -k`). A unit that
runs but doesn't answer is replaced, not left to time out.

Stopping the daemon stops only its own process (`KillMode=process`,
`AbandonProcessGroup`). So agents outlive a restart.

## Jobs

Launch, teardown and orchestrator bring-up run as jobs. Clients stream a
job's output from `GET /jobs/{id}/events`.

- Each job runs in its own thread.
- Its output is captured as events: `log` lines, then one `result` or
  `error`.
- Jobs are held in memory. They're dropped `RETENTION_SECONDS` after they
  finish.

A launch job prepares the plan without prompting, since the CLI has already
asked everything. It then hands the plan to a holder thread. That thread
stays inside `backend.launch(plan)` for the bottle's life, and tears the
bottle down when the agent exits.

A launch the host's budget can't fit is refused before it boots (see
[Bottles' budget](#bottles-budget)).

## Sessions

Each agent runs in tmux, on bot-bottle's own tmux server, never the user's.
Secrets never reach tmux's argv or environment.

- The pane runs `launch.py`. It fetches the real command and env once, over
  the control socket (`localsock.py`).
- tmux's `pane-died` hook runs `notify.py` to report the exit. The session's
  finisher then runs, and tmux detaches every viewer.
- Session records are rows of the host database's `sessions`, so a
  restarted daemon can take the sessions back. A record holds no label: the
  bottled agent's row keeps it.

### After a daemon restart

A restarted daemon re-adopts live sessions. It finishes the ones that died
while it was down. Without a record, `bot-bottle cleanup bots` removes the
bottle.

It then re-takes what running bottles hold in its process
(`BottleBackend.hold_adopted`). On Firecracker, that is the TAP slot lock of
each agent VM. Each VM's VMM runs in its own session for this reason.

A re-adopted session has no holder thread. So at launch the holder records how
to finish the bottle in its `bottled_agents` row (`backend/adoption.py`). It
holds no secrets:

- the container name
- the registry id
- the workspace layout
- deploy-key references

When an adopted session ends, the daemon:

1. saves the agent's work
2. tears the bottle down through `BottleBackend.adopted_bottle`
3. revokes its deploy keys, with tokens from the secrets file

A token that was only in the launching CLI's environment can't be found
then. That key is reported for revoking by hand.

### Status bar

The session's tmux status bar shows pending requests, blocked requests and
launch warnings. It sits outside the agent's pane, where the agent can't
fake or hide it.

**Requests.** The host controller polls the environment's orchestrator for
pending supervise proposals. It shows a one-line summary in the bar.

- The orchestrator is the one the environment's last bring-up recorded (see
  [architecture.md](architecture.md#components)).
- Each proposal is tagged with that orchestrator's URL. The terminal popup
  and the phone send the answer back there.

**Blocks.** The bar shows the gateway's block events as the audit journal
writes them, through `HostAudit.listen` (PRD 0099, design repo).

- Each block shows briefly as `⊘ <host> · <reason>`. A retry loop can't
  keep a notice up.
- The session's counts by reason stay beside it, as a letter and a number.
  They live in memory, and reset when the session or the daemon restarts.

| Letter | Reason (`reason_code`) |
|---|---|
| A | not on allowlist (`allowlist`) |
| R | outside the route's `methods` or `allow`, or git over HTTPS (`route`) |
| S | a secret in the request (`secret`) |
| I | an unsafe response (`inbound`) |
| M | a malformed request (`request`) |
| D | you denied it (`denied`) |
| P | git-gate rejected a push (`push`) |
| C | bottle config: a token unset, an unattributed request (`config`) |
| ? | an event without a code |

The console gets the same blocks, for the shield on the agent's page (see
[Blocks](#blocks)).

**Launch warnings.** A launch's warnings, such as an isolation gap or a
stale image, stay on the session as `@bb_warning`. A pending request takes
their place.

### Viewers

| Viewer | Code | Transport |
|---|---|---|
| local terminal | `cli/commands/attach.py` | `tmux attach` |
| WebSocket | `attach.py` | binary frames for terminal bytes, JSON text frames for control |
| remote console | `console_terminal.py` | an iroh stream |

Every non-local viewer starts read-only. It can type only if the agent's
manifest sets `remote.writable`.

The built-in agents and the starters that `bot-bottle setup` writes set it, so
a paired phone can talk to them. An agent written by hand is view-only unless
it says so.

## Transcripts

The host controller copies each session's harness transcript to the host as
it's written (PRD 0095, design repo). The copy is kept exactly as read,
unparsed and unmasked.

pi, Claude and Codex declare a transcript (`AgentProvider.transcript_glob`).
A provider that doesn't isn't followed.

Each copy is kept at:

```
~/.bot-bottle/transcripts/<session>/<activation>/<file>.jsonl
```

The file is 0600, in 0700 directories. The session and activation are
checked as ids when their row is written. Every path built from a row is
checked to stay under `transcripts/` before it's read or deleted.

Its row in the host database (`transcript_files`) holds:

- the guest path
- the offset read
- `start`: the guest offset the copy starts at, for a resumed run's copy
- the console agent id: the console's for a console launch, otherwise
  `terminal_agent_id`

Entries are parsed when read, by `AgentProvider.parse_transcript`. The
console reads them masked, over the link (see
[Reading transcripts](#reading-transcripts)).

| Audit event | When |
|---|---|
| `transcript.captured` | A copy's size and running SHA-256. Every five minutes while it grows, when a restarted daemon resumes it, and when it closes (`final: true`). |
| `transcript.rewritten` | A guest file shrank, or its bytes before the offset changed. |
| `transcript.deleted` | Retention deleted a run's copies. Lists each copy's size and SHA-256. |

`transcript.captured` marks its payload `agent-claimed`. The harness writes
the file inside the bottle, so it's the agent's account, not evidence. The
guest path is under `untrusted`.

**Rewrites.** When a guest file shrinks, or its bytes before the offset
change, its copy is kept as it was. The file is copied again from its start
to `<file>.rewrite-<n>.jsonl`.

**Retention.** A run's copies are deleted once the run is closed and
unchanged for the host's retention. That is 30 days by default. Set it
with:

```
bot-bottle audit transcript-retention [DAYS]
```

The check runs at start and daily after. A run's rows go with its copies.
They outlive the bottled agent, as the copies do, so the console can read a
stopped agent's conversation.

**After a restart.** A restarted daemon resumes each re-adopted session's
copies from the saved offsets. It execs through
`BottleBackend.attach_adopted`, which never tears the bottle down. Copies
of sessions that ended while it was down close with what they have.

### Details

At launch, a follower notes the files already matching the glob. Those are
another session's, and they're never copied. It records them with the run
(`transcript_runs`): the glob, those files, the agent id and the harness.

A resume keeps the bottle's home, and its harness continues its last
conversation. Claude's `--continue`, for example, appends to the file it
was writing.

- For a resume, the follower notes each file's size instead, in the run's
  row as `start`.
- What the agent adds to a file is copied from there.
- The earlier run's copy holds the rest.

Polling:

- The follower polls about once a second, backing off while the transcript
  is quiet, and once more after the agent exits.
- Each poll is one `exec` into the bottle. It reads each new file's new
  bytes by offset, up to 4 MiB a poll, plus the 64 bytes before the offset.
- That `exec` gives up after 60 seconds. So a wedged one can't hold the
  follower, or the teardown waiting to close it.
- The poll's script goes as an argument, not on stdin
  ([apple/container#2439](https://github.com/apple/container/issues/2439)).

The daemon's other background `exec`s are bounded too. These are reading a
bottle's secret and exporting a workspace's changes.

`bot_bottle/transcript.py` holds the entry type the parsers share. The
parsers are in `contrib/<harness>/transcript.py`. A tree-shaped transcript,
as pi's and Claude's are, has an active branch.
`AgentProvider.active_entries` chooses it.

## Bottles' budget

The budget sets what bottles may use on this host:

```
bot-bottle host budget --memory GB --disk GB
```

- 0 clears a limit. No flags shows them.
- It's stored in the host DB.
- It's read at each launch and each `host_stats` report, so a change
  applies at once.
- `bot-bottle host caps` is its deprecated old name.

### Memory is allocation

A bottle is given 2 GiB unless its `resources:` say otherwise (see
[backends.md](backends.md#memory-and-vcpus)).

| Backend | What is set |
|---|---|
| firecracker | the VM's memory |
| macos-container | the container's `--memory` |
| docker | the agent's `mem_limit` |

The session record keeps what each bottle was given, as `memory`.

Allocated memory is the sum over the bottles running. That counts bottles
that are held, adopted after a restart, launching, or with a running
session.

A VM usually uses less than it's given. So allocation can sit well above
the host-wide figure.

### Storage is bot-bottle's own

Storage counts bot-bottle's own directories, plus what the container
runtimes hold for it. A background thread measures it every five minutes.
Launches read the last result and never measure.

The directories are the state root and the artifact and firecracker caches.
They count in allocated blocks, so a sparse VM disk counts what it holds.

Every runtime on the PATH is asked too:

| Runtime | Asked through |
|---|---|
| Docker | `docker system df -v` |
| Apple `container` | `container image list`, and its store under `~/Library/Application Support/com.apple.container` (`containers/`, `volumes/`) |

| Category | Holds |
|---|---|
| `vm_disks` | firecracker run dirs, the infra VMs' disks, kept `home.ext4` disks, and this environment's Docker or `container` containers' writable layers and volumes, by its resource prefix |
| `transcripts` | transcripts, audit, logs |
| `images` | the rest of the caches, the build root, and the runtimes' `bot-bottle-*` images |
| `workspaces` | the rest of the state root |

Limits of the count:

- A runtime image's unique bytes count. The layers it shares count once,
  at the largest share. So runtime images are an estimate.
- Docker's build cache isn't attributable, and isn't counted.
- The caches and runtime images are shared by every environment on the
  host.
- A runtime that can't be asked is listed in `budget.storage.unmeasured`
  as `"docker: <why>"`. It isn't counted as zero.

### Launch admission

A launch is checked against the budget after it's prepared and before it
boots. One launch is admitted at a time, so two launches can't both take
the last room.

| Case | Result |
|---|---|
| The bottle's memory doesn't fit | Refused: "<label> needs 2 GB of memory; 0 GB left in the 8 GB budget. Stop a bottle (`bot-bottle bots`) or raise the budget (`bot-bottle host budget --memory …`)." |
| bot-bottle's storage is over its budget | Refused, naming `bot-bottle cleanup images` to free cached images. |
| Storage at 90% of the budget or more | Goes ahead with a warning. |
| No budget set | No check. |

A refusal fails the launch job. The console sees `agent_errored` with the
message. An admitted bottle counts as launching until its holder takes it.

## Forwarded host logins

The host controller keeps a forwarded Claude or Codex login fresh in the
bottles that use it. A bottle opts in with
`agent_provider.login: host`.

The login is read once at launch. The gateway injects it, and the agent
holds a placeholder. The host's own CLI keeps refreshing its login, so the
host controller re-reads it:

| Trigger | How often |
|---|---|
| The login file changed | checked every five seconds |
| A timer | every five minutes |

**The file watch.** The host's CLI revokes the old access token the moment
it rotates its login, so the timer alone would leave bottles on a revoked
token.

- The host controller watches the files each provider names
  (`AgentProvider.host_login_paths`).
- Those are Claude's `~/.claude/.credentials.json` and Codex's `auth.json`.
- When one changes and reads whole, the bottles forwarding that harness's
  login are refreshed at once, through the same path. A half-written file
  waits for the next look.
- The timer stays as the backstop. It is all a login kept outside a file
  gets, such as one in the macOS Keychain.

**The push.** A value that changed is pushed to the orchestrator that
registered the bottle (`POST /bottles/<id>/secret`). That is the
environment's recorded orchestrator. The gateway reads the value per
request.

A push that orchestrator can't take fails, naming it. It can be down,
reject the key, or not know the bottle.

Codex's placeholder `auth.json` in the guest carries the real token's
expiry. So it's rewritten when that moves.

### Details

This covers bottles the host controller launched and those it adopted after
a restart. The adoption record keeps which egress slots carry the login,
which is nothing secret. The bottle's `ENV_VAR_SECRET` is read back from
inside it.

A host login that's missing, expired or within six hours of expiring is
logged once, with what to run on the host. It's audited as
`credential.renew_failed`. A refresh is audited as `credential.renewed`.

bot-bottle doesn't spend the host's refresh token itself (#769).

## Bottle suggestions

Every bottle suggestion runs in the host controller. It keeps the bottle
architect's own bottle warm (see
[architect.md](architect.md#where-it-runs)).

The CLI asks over HTTP, with the `cli` role only:

| Request | Body | Does |
|---|---|---|
| `POST /suggest` | `task`, optional `cwd`, `rules`, `settings`, and `turns` | Starts a `bottle.suggest` job whose `result` is `{"proposal": ...}`. |
| `POST /architect/warm` | `settings` | Boots the warm bottle in the background and answers its `state`: `booting`, `ready`, `down` or `unavailable`. Nothing boots unless this is the architect host and its connection is ready; `error` says why. |
| `GET /architect` | none | The architect here, as `host_stats.architect` has it (see [The bottle architect's host](#the-bottle-architects-host)), plus `label` (`this host, auto → claude`, `delphi`, `off`, `none`), for `bot-bottle status`. |
| `POST /architect` | `{host?, connection?}`, or `{unset: "host" \| "connection"}` | `bot-bottle config set\|unset`. Unpaired, it sets this host's own values. Paired, it sends `architect.set` and answers once the console sends the account's values back, within 10 seconds; it's 409 when the link isn't up or nothing comes back, and `unset` is 400. Answers as `GET /architect`. |

`turns` is the conversation so far, after a reply.

The warm bottle:

- By default the host controller boots it when it starts, and keeps it up
  (`BOT_BOTTLE_ARCHITECT_ALWAYS_ON`). It has 512 MiB and one CPU.
- Without always-on, `bot-bottle start` sends the warm request as soon as
  it starts. The bottle stays up `BOT_BOTTLE_ARCHITECT_IDLE` seconds after
  its last suggestion, 600 by default.
- Either way, the host controller tears it down when it stops.
- It replaces one removed from under it on the next suggestion, and one on
  another connection once `bottle-architect.connection` changes.
- Its agent is written for the connection into the boot's stage directory, so
  no agent file in `~/.bot-bottle/agents/` is read for it.
- Its start and stop are audited like any bottle's, with agent
  `bottle-architect`.

The console starts the same flow over the link (see
[Bottle suggestions from the console](#bottle-suggestions-from-the-console)).

## Host database

The host controller is the only writer of the host database,
`~/.bot-bottle/db/bot-bottle.db`
([architecture.md](architecture.md#databases)). The CLI never opens it. It
asks over HTTP, with the `cli` role only:

| Request | Body | Does |
|---|---|---|
| `GET /host/config` | none | The host's settings: `audit_delivery`, `audit_forward`, `firehose`, `transcript_retention_days`, `audit_retention`, `host_budget`, `github_app`, `architect_host` and `architect_connection` (this host's own `bottle-architect.host` and `.connection`, in force while it's unpaired). |
| `POST /host/config` | any of those settings | Sets the ones given, all or none, and answers with every setting. A bad value is 400. |
| `POST /audit/query` | the `audit query` filters | Indexes new journal records, then answers `{"records": [...]}`. |
| `POST /audit/rebuild` | `{}` | Re-creates the audit index. Answers `{"indexed": n}`. |
| `POST /audit/import` | `{"segment": <absolute path>}` | Imports a segment as its own chain. Answers `chain`, `records`, `extended` and `already_imported`. |
| `GET /forges` | none | `{"forges": [...]}`: each connection with its users. |
| `POST /forges` | `{"forge", "user", "make_default"}` | Records the user connected on the forge. Answers `{"forge": ...}`. A malformed connection is 400. With `forge` alone, records an SSH server (kind `ssh`), keeping its keys. |
| `POST /forges/remove` | `{"host", "user"?}` | Disconnects the user, or the whole forge, and drops their tokens from the secrets file. Answers `{"removed": [...]}`. An SSH server goes with its key references; the files stay. |
| `POST /forges/keys` | `{"host", "key": {"repo", "path", "fingerprint", "write"}}` | Adds an SSH server's key (`repo` "" is its default). Answers `{"forge": ...}`. With `{"path", "fingerprint"}` instead, records a key file's new fingerprint on every reference to it: `{"changed": n}`. |
| `POST /forges/keys/remove` | `{"host", "repo"}` | Drops one key reference. Answers `{"key": ...}`. |
| `GET /trust` | none | `{"trusted": [...]}`: the trust records, oldest first. |
| `POST /trust` | a record: `hash`, `bottle`, `path`, `grants`, `trusted_at` | Keeps it, replacing the record for its path. Answers like `GET`. |
| `GET /pairing` | none | `{"pairing": ..., "link": ...}`: the pairing, with its tokens' secret names, and the link's last state. |
| `POST /pairing` | `{"changes": {...}, "new": bool}` | Sets the fields given. A new pairing clears the rest. Token values go to the secrets file. Answers like `GET`. |
| `GET /audit/passkeys` | none | The trusted passkeys: `origin`, `rp_id`, `passkeys`. |
| `POST /audit/passkeys` | the same shape | Trusts exactly those, keeping a passkey's counter where the same key was trusted. Answers like `GET`. |
| `GET /agent-prefs` | none | `{"default", "dirs"}`: the remembered agent and each directory's last one. |
| `POST /agent-prefs` | `{"agent", "dir"}` | Remembers the agent for the directory, or as the remembered one when `dir` is `""`. Answers like `GET`. |
| `GET /infra/state` | none | `{"state": {...}}`: what infra bring-up recorded. |
| `GET /bottled-agents` | none | `{"bottled_agents": [...]}`: every bottled agent this host records. |
| `POST /bottled-agents` | `{"metadata": {...}}`, or `{"identity", "changes": {...}}` | Records a launch, or changes a bottled agent's `label`, `origin`, `agent_id` or `parent`. A label is checked as a rename checks it. An identity is letters, digits, `-` and `_`, since it names a directory. Answers `{"bottled_agent": ...}`, null when nothing records it. |
| `POST /bottled-agents/remove` | `{"identity"}` | Deletes its state dir, snapshots and rows together. Answers `{"removed": bool}`. |
| `GET /workspace-disks` | none | `{"disks": {key: {...}}}`: each Firecracker workspace disk's project, agent, bottles, owner and last user. |
| `POST /workspace-disks/remove` | `{"key"}` | Deletes the disk, its lock file and its row unless a bottle has it. Answers `{"removed": bool}`. |
| `GET /projects` | none | `{"checkouts": [...]}`: the project checkouts this host keeps, each `path`, `repo`, `branch`, `added` and `last_used` ([Projects](#projects)). |
| `POST /projects` | `{"path"}` (absolute) | Keeps the checkout there, or refreshes its repo and branch. Answers `{"checkout", "note"}`; `note` says when it has no `.bot-bottle/` yet. A path not in a git work tree, or with no repo, is 400, saying why. |
| `POST /projects/remove` | `{"path"}` | Forgets the checkout. Answers `{"removed": bool}`. |

A journal that doesn't chain, or a segment that won't import, is 409.

These commands use the routes, and each starts the host controller if it
isn't running:

- `audit query`, `export`, `rebuild`, `import`, `delivery`,
  `transcript-retention`, `retention`, `forward`, `firehose` and `passkeys`
- `host budget`, `forge connect`, `list`, `show` and `remove`, `trust`, `pair`,
  `project add`, `list` and `remove`
- `start --dry-run`, `bots`, `resume`, `rename`, `commit`, `cleanup bots`,
  `cleanup workspaces`, a bare `bot-bottle`, `agents default`, the guided
  `start` and `forge connect github --app`

`status`, home and `doctor` read the pairing only from a running one.
`audit verify` reads only the journal's files.

What infra bring-up recorded (`infra_state`) is read only from a running host
controller, never starting one. Bring-up runs in the host controller, its only
writer. `down`, `doctor`, `version` and `resolve-canary` read it this way.

Code the CLI shares with the host controller reads forge connections, trust
records, bottled agents and the GitHub app the same way (`host_access.py`). In the host
controller it uses the tables directly.

### Checks and backups

The host controller won't start on a damaged host database.

```
bot-bottle host restore-db --list     # the backups, newest first
bot-bottle host restore-db [BACKUP]   # put one back: the newest, or the one named
bot-bottle host restore-db --yes      # without asking first
```

| When | What happens |
|---|---|
| It starts | `PRAGMA quick_check` on the file. On a failure it exits (status 78), naming the newest backup and when it was taken ([As a service](#as-a-service)). |
| It starts, and the check passes | It migrates the file. Any table no host store owns is dropped. |
| It answers on its control socket, and `index.db` is missing or fails the same check | In the background, it deletes `index.db` and rebuilds it from the journal. Audit queries and the prune wait for the check. `index.db` has no backups. |
| It has migrated, and every hour after | If the newest backup is a day old, or there is none, a new one: a `VACUUM INTO` copy in `~/.bot-bottle/db/backups/` (directory 0700, files 0600). It keeps the newest 3. |
| `host restore-db` | Refused while the host controller runs: it takes the daemon's lifetime lock, so none starts meanwhile. It says what comes back and asks first. Then it checks the backup, keeps the replaced file beside it as `bot-bottle.db.replaced-<time>`, and puts the backup in its place. |

Changes since the backup are lost on a restore. Trust records, audit
passkeys and forge connections come back as the backup has them, including
ones removed since. Backups stay on this host.

## Audit

The host controller is the host's only audit writer. Gateway events reach
it through the orchestrator (`POST /audit/append`).

The producers are:

- the host controller itself: `lifecycle.*`, `hostctl.*`
- the orchestrator
- the gateway's `egress`, `git-gate` and `supervise`

| Module | Does |
|---|---|
| `audit_journal.py` | JSONL segments in `~/.bot-bottle/audit/` (directory 0700, files 0600), which the writer only appends to. Each record hash-chains to the one before it across segments and restarts. An exclusive directory lock enforces one writer. Credential-shaped keys are refused and token-shaped values scrubbed before writing. `id` is the idempotency key, checked against the current segment. ([Segments and retention](#segments-and-retention)) |
| `audit_retention.py` | prunes old segments past the host's retention, at start and daily after |
| `audit_index.py` | a SQLite index of the journal in `~/.bot-bottle/db/index.db`, for `bot-bottle audit query`. It stops at the first record that doesn't chain. ([The index](#the-index)) |
| `audit_verify.py` | offline chain check (`bot-bottle audit verify`). Reports `truncated-tail`, `unreadable`, `edited`, `gap` and `chain-break`, and for the local journal `unrecorded-prune`. |
| `audit_forward.py` | at-least-once forwarding to an HTTPS endpoint, as native NDJSON or OCSF. The cursor advances only on a 2xx. |
| `audit_ocsf.py` | maps a journal record to OCSF 1.9.0. `restricted` records ship only the envelope and chain fields. |
| `audit_import.py` | stores segments from another host verbatim under `imported/<host>/<chain>/`, never joined to the local chain |

**What ran.** A bottled agent's start (`lifecycle.bottled_agent_start`)
keeps what it runs under in its payload, as `manifest`, so the journal says
what ran even after the files change or the bottle is removed:

- `bottle`: its whole bottle chain resolved into one document, as a bottle
  file writes it (`manifest/document.py`).
- `agent`: the resolved agent definition.

Values are recorded as the files hold them, so a reference (`secret:NAME`,
`${VAR}`) stays a name. What's kept out:

- a value from the host secrets file, wherever it appears, as
  `[secret:NAME]`;
- a token-shaped string, scrubbed as the journal scrubs any payload;
- under a key the journal reads as a credential's (`*_password`, `api_key`,
  the agent's `auth_token`, from `login.oauth_token`, …): a reference is kept
  as `<key>_ref`, and a value written in (pi's `settings.api_key`, a literal
  `DB_PASSWORD`) is replaced, as `<key>_redacted: [redacted]`.

A literal value under any other key (`MODE: fast`, or a secret pasted into an
ordinary env name) is recorded as written: write `secret:NAME` for anything
secret.

`manifest_digest`, on the start and on its stop or crash, is the SHA-256 of
that recorded content's canonical form, so it changes with any change to what
runs and the record checks against it. Since the secrets file's values are
kept out wherever they appear, rotating a secret that also appears in the
bottle's text changes the digest.

A journal that can't be written is logged, and the launch or teardown still
goes ahead. Where a bottle sets `audit.delivery: required`, egress and
git-gate refuse the action they couldn't record (see
[gateway.md](gateway.md)).

### Segments and retention

A segment closes at 64 MiB, and on the first record of a new UTC day. The
next record opens a new one, named for its UTC start time, so names sort in
chain order. The chain carries on across segments.

```
bot-bottle audit retention [--days N] [--max-gb N]
```

The journal keeps every segment until a retention is set. `0` means no limit.
The host controller prunes at start and daily after:

- It drops only whole segments, oldest first, never the current one.
- A segment the index hasn't read, or while forwarding is set the forwarder
  hasn't sent, stays.
- First it appends `journal.pruned`.

| It names | With |
|---|---|
| the dropped segments | and their size |
| the first and last dropped records | `epoch`, `seq` and time |
| the last dropped record's hash | the oldest kept record's `prev` |
| each dropped segment's last hash | `segment_last_hashes`, which a crash partway through the deletes leaves as the oldest kept `prev` |

- `audit verify` starts the chain from the `journal.pruned` record that names
  the oldest kept record's `prev`.
- A local journal starting anywhere else is `unrecorded-prune`, a break.
- An imported chain may start anywhere.

### The index

The audit index lives in `~/.bot-bottle/db/index.db`, not the host
database. It is derived from the journal, so it is never backed up.

- Each query first indexes records written since the last one.
- `audit rebuild`, or a missing or damaged `index.db` at start, replays the
  journal and the imported chains.
- A rebuild covers only the kept segments. The `journal.pruned` records say
  what went before them.
- A prune waits for the index to catch up, as does a query during a rebuild.

### What the chain proves

The chain catches accidental damage and a partial edit. It does not stop
someone with the host user's access from rewriting it.

- Each record's `hash` is a plain SHA-256 over the previous hash and the
  record, with no key. Nothing is signed or MACed.
- Append-only is how the writer behaves, not something the OS enforces.
  The files are ordinary files owned by the host user.
- `audit verify` catches a changed, dropped, inserted or reordered record.
- Anyone with the host user's access can rewrite the whole chain from the
  edited record onward, and it verifies clean.
- Whole records cut from the end of the newest segment also leave a valid,
  shorter chain.

Tamper evidence against that needs a copy off the host:

```
bot-bottle audit forward --url <https endpoint> [--secret <name>] [--format native|ocsf]
```

- The host controller POSTs each record, within seconds of writing, to a
  receiver you run elsewhere.
- The receiver then holds the chain as it was when sent.
- Records already sent can't be rewritten from the host.
- Whoever controls the host can still change or stop what hasn't been sent
  yet.
- Forwarding is off until you set it. `--off` stops it.

### Audit records on the console

A console agent's conversation is also kept on the console as audit
records. They're readable only through this host, and only once you unlock
with a passkey ([ADR 0013](../decisions/0013-audit-records-passkey-decrypt.md)).

| Module | Does |
|---|---|
| `audit_push.py` | encrypts and sends each conversation entry as `audit_record` |
| `audit_unlock.py` | checks a passkey's signature and issues an unlock token |
| `audit_link.py` | decrypts records for a session with a valid token |
| `audit_trust.py` | keeps the passkeys trusted to unlock |

**Sending.** Each entry of a running console agent's conversation is sent.
The entry is the masked host copy.

- It's encrypted with AES-256-GCM under `<root>/audit.key`. The key is
  created 0600 when first needed, and never sent.
- Each record is bound to its run and position.
- Each is hash-chained to the agent's previous record, across runs.
- At most 50 are sent a tick, every 5 s.
- How far each agent got is kept in the host database (`audit_push_cursors`,
  and `audit_push_runs` for each run's next record). So a restart, resume or
  re-adopted bottle never sends an entry twice.
- An agent with no cursor on this host sends nothing until the console says
  where its chain ends. The host asks `audit_head` (`agent_id`), at most once
  a minute. The console answers with:
  - the agent's `runs` from this host (`run_id`, and `next_seq`, its highest
    `seq` plus one)
  - its `last` record (`run_id`, `seq`, `ciphertext`, `chain_hash`), or null
- The host decrypts that record for the transcript position it carried. It
  never resets a cursor itself, which would send every entry again or none.
- A run this host keeps for another agent is ignored. A `last` outside the
  answer's runs, or that doesn't decrypt, is no answer, and the host asks
  again.
- `bot-bottle status` counts the agents still waiting on an answer, on its
  console link line.
- Terminal-started agents aren't sent.

**Unlocking.**

- `audit_unlock_challenge` (`session`) issues a single-use challenge for one
  console session. It lasts two minutes.
- `audit_unlock` (`session`, `assertion`) checks the passkey's WebAuthn
  signature on this host.
- The check (`webauthn.py`) covers ES256 and EdDSA, the console's origin and
  rp id, the challenge, and the signature counter.
- It then issues a token for that session. The token lasts 12 hours, or an
  hour unused.

**Decrypting.** `decrypt_audit_records` takes `session`, `token`, `run_id`
and `records`, up to 200. Each record is `id`, `seq` and `ciphertext`. The
reply is `audit_decrypted`.

- It needs a valid token.
- A record decrypts only with this host's key, bound to its run and `seq`.
  One that doesn't gets its own `error`.
- It allows at most 2000 records a minute.
- Each read is journalled as `audit.records_read`.

**Trusted passkeys.** They're kept in the host database (`audit_passkeys`),
with the origin and rp id they sign for and each one's signature counter.

- `bot-bottle pair` fetches the account's passkeys from the console
  (`GET /api/v1/hosts/passkeys`).
- It trusts them only once you confirm their fingerprints match the
  console's, under Settings, Passkeys.
- `bot-bottle audit passkeys [--trust]` lists or re-fetches them. Trusting a
  passkey again keeps its counter.
- The console can't change them.

Back up `audit.key`. Without it the records can't be read.

## Firehose

The firehose fans the gateway's per-request records out to
`bot-bottle audit tail` subscribers and to configured sinks. Nothing is
stored.

| Sink | Gets |
|---|---|
| `exec` | a command that gets JSON lines on stdin, restarted with backoff |
| `https` | NDJSON batches, with a bearer token from the secrets file |

- Each consumer has its own bounded queue.
- A consumer that falls behind drops its oldest records, and is told how
  many.
- When nothing is consuming, the gateway stops building records.
- Settings are re-read every `RELOAD_SECONDS`.

## Remote access

With `bot-bottle pair` or `pair on`, the host controller dials out to the
console over iroh. It accepts no inbound connections
([ADR 0007](../decisions/0007-remote-access-terminates-in-host-controller.md)).

The console is the first of:

1. the one `--console-url` or `BB_CONSOLE_URL` names
2. the one this host last paired with
3. the hosted console at `https://bot-bottle.app` (`login.DEFAULT_CONSOLE_URL`)

`setup` and `bootstrap` offer to pair with the same one.

- The host dials the console it logged in to, over ALPN `bb-console/1`.
- It refuses a console whose node id isn't the one pinned at login.
- A host behind NAT reaches the console through an iroh relay. When the link
  starts, the host asks the console which one (`GET <console>/api/v1/iroh/relay`,
  `link_relay`): a console that runs its own names it, and the host makes it
  its home relay, so traffic both ways goes through it. That relay lets in
  only its console and the hosts paired with it. A console that names none,
  or can't be asked, leaves iroh's public relays, which are rate-limited.
- The link has its own protocol version (`contract/console_link.py`,
  [ADR 0024](../decisions/0024-console-link-is-versioned.md)). The host's
  first message is `hello` with its `protocol` and `version`. The console
  marks a host outside its range outdated, and sends it only the hello,
  heartbeat (`ping` → `pong`) and upgrade messages until it's upgraded. A
  message type the host doesn't accept gets `unsupported`, and a warning in
  the host controller's log.
- Pairing keeps the console's URL, this host's id on it, the pinned console
  and whether the link is on in the host database (`pairing`).
- The console's tokens for this host are in the host secrets file, as
  `BB_HOST_CONSOLE_ACCESS_TOKEN` and `BB_HOST_CONSOLE_REFRESH_TOKEN`. No bottle
  can read those names. The `pairing` row names them.
- The iroh key stays a key file, `~/.bot-bottle/remote.key`.
- The link writes its state to `console_link`, for `bot-bottle status`, home
  and `doctor`. They ask a running host controller and start none.
- `pair`, `pair --password`, `pair on` and `off`, and token refreshes all
  change the pairing through the host controller (`POST /pairing`).

### What the console can reach

The console can list local agents (`list_local` -> `local_definitions`,
names only), launch one by name, stop one, and view or type into sessions. A launch takes an optional prompt, bottle names,
label and library commit (`library_commit`, see
[Launching at a library commit](#launching-at-a-library-commit)).

- A launch names an agent and bottles this host already has.
- Agent content sent with a launch is refused.
- Bottles are not read-only to the console. It can edit host bottles and
  the secrets file (see
  [What pairing lets the console do](#what-pairing-lets-the-console-do)).
  A later launch runs with those edits.

A launch, resume or stop runs beside the link, after that agent's previous
one. So the console's other requests are answered while it waits on the
bottle.

A resume of a bottle already running as that same agent answers
`agent_started` again, rather than an error. A bottle running as another
agent is refused.

### Console agents and terminal sessions

The console sees **every session on the host**, not only the ones it
launched. Each session record carries its `origin`: `console` or
`terminal`.

The link presents each running `terminal` session with `agent_present`.

- Its agent id is derived from its bottle and activation, as `t-…`. So it
  keeps the same id across reconnects and host controller restarts.
- The link sends this on every connect, and within a couple of seconds of a
  session starting.

After that, the session is one of the link's agents like any other:

- Its requests are raised on the phone.
- Its terminal is relayed. Typing still follows the agent's
  `remote.writable`.
- Its history and audit journal can be read.
- The console can stop it.

When the terminal and the phone both answer a request, the first answer
stands (see [gateway.md](gateway.md#supervise)).

A bottle remembers who started it. Its `bottled_agents` row records `origin`.
For the console, it also records the console's `agent_id`, written once the
agent runs and kept when a resume rewrites the row.

So `bot-bottle resume <bottle>` on the CLI brings a console bottle back as
**the same console agent**:

- The host takes the id from the bottle's own metadata. A request can't
  name one.
- It records the session as `console`.
- The link announces it with `agent_started`, and the conversation keeps
  its id.

A terminal bottle resumes as a terminal session.

### If the account is deleted

When the account is deleted, or the host removed from it, the console
closes the link as `unregistered host`. The console no longer knows this
host's node id.

The host only reports it:

- `status` shows the link as refused.
- `doctor` warns. Its `next:` is `bot-bottle pair --console-url <url>`.
- Home's status strip says to pair again.
- The link asks only every ten minutes, instead of on its short backoff.

It changes nothing on its own. The pairing, the iroh key and the link setting
stay.

`bot-bottle pair` then pairs it like a new machine, under the same iroh
key. That can be to a new account or the same console. The next accepted
connection clears the refusal.

Bottles, agents and the local audit journal on the host aren't affected.

### What pairing lets the console do

Pairing gives the console operator-level control over this host's bottles,
their egress policy and the host secrets file. That console is the hosted
one at `https://bot-bottle.app` unless you paired with another.

Trust it as you trust your own terminal. A compromised console, or a stolen
console session, can do what follows.

`bot-bottle pair off` turns the link off. The host controller drops it
within seconds. `bot-bottle pair on` turns it back on. A host that never
paired has no link.

Through the link the console can:

- **Run agents.** Launch, resume and stop agents. Type into their sessions
  where the agent is `remote.writable`. Read their conversations and
  terminal history. Upload files into a running bottle.
- **Answer supervise requests.** Allow egress. Connect a forge with a token
  it sends, through `forge_connect`. Grant repos (`add_repo_answer`). Create
  repos and launch child bottles.
- **See this host's forges and their repos.** `forge_status` and
  `forge_repos` ([Forges for the console](#forges-for-the-console)) report
  connections and the repos a connected user can reach, private ones
  included, with their permissions. Never a token or a secret's name.
  `forge_remove` disconnects a user's connection on this host.
- **Widen a running bottle's egress** without a request from the agent.
  `operator_egress_allow` (`host`, optional `keep`) adds a default route for
  a host the bottle was blocked from.
  - The route is read-only unless it injects a credential.
  - With `keep`, it's written into the bottle file too.
- **Write host bottles.** Host bottles run as written, with no trust prompt
  ([projects.md](projects.md)). So these edits apply at the next
  launch.
  - `bottle_write` replaces a host bottle in a running agent's chain with
    content the console sends.
  - `manifest_save` and `manifest_transfer` write a run's changes or picked
    elements into a host bottle or a new one.
  - `bottle_write` can't write a built-in or project bottle.
  - `manifest_transfer`, a kept approval and an accepted suggestion edit
    can change a project's bottle. The host then trusts it, and leaves it
    for you to commit.
  - All of these are described under
    [Console link protocol](#console-link-protocol).
- **Use the host secrets file.**
  - `list_secrets` -> `secrets_listed` lists the names in it, names only.
  - `set_secret` (`name`, `value`) -> `secret_set` sets a value. The value is
    never echoed in the reply or a log line. A reserved `BB_HOST_` name is
    refused.

Together these let a console point a route's credential at a host of its
choosing. So a compromised console can send a host secret off the host
through a bottle.

Beyond those, the one thing it can run on the host itself is an upgrade of
bot-bottle to a newer release, and only with a passkey this host trusts
([Upgrading from the console](#upgrading-from-the-console), ADR 0022).
Everything else the console starts runs in a bottle.

What it can't do:

- **Read a secret's value over the link.** `list_secrets` returns names.
  `set_secret` only writes. Replies and logs never carry a value. A bottle
  edit can still send one to a host of its choosing, as above.
- **Launch agent content of its own**, or write a built-in bottle.
- **Read the encrypted audit records it holds without a passkey-signed
  unlock** (see [Audit records on the console](#audit-records-on-the-console)).
  - The key, `audit.key`, never leaves this host.
  - A decrypt needs a token. Only a WebAuthn assertion from a passkey this
    host trusts can get one.
  - The trusted passkeys are set on the host at `bot-bottle pair`, after
    you confirm their fingerprints. The console can't change them.
  - This covers the stored records only. Conversations and terminal output
    read live over the link reach the console readable. Transcripts have
    host secret values and token shapes masked.
- **Connect to the host.** The link is dial-out only, to the node id pinned
  at login.

### Upgrading from the console

The console can upgrade bot-bottle on this host to a newer release, signed
by a passkey this host trusts ([ADR 0022](../decisions/0022-console-upgrades-hosts-with-a-passkey.md),
`upgrade_link.py`).

- `upgrade_challenge` (`session`, `version`) -> `upgrade_challenge`
  (`challenge`, `rp_id`, `credential_ids`, `expires_in`, `batch: 1`) or
  `error`. The
  version must be a release (`X.Y.Z`) newer than this host's, which must be
  known. The challenge is
  single use, lasts two minutes, and is bound to the session and the version.
  At most eight are outstanding at once; more are refused.
- `upgrade` (`session`, `assertion`) -> `upgrade_started` (`version`) or
  `error`. The host checks the passkey's signature itself, with user
  verification, that the version is still newer, that no upgrade is running,
  and that its `v<version>` tag exists on GitHub. It then fetches that tag's
  `install.sh` and runs it in its own session, with
  `BOT_BOTTLE_INSTALL_REF=v<version>` and no `BOT_BOTTLE_INSTALL_SPEC`,
  whatever this process's environment holds, followed by `bot-bottle up
  --restart --yes`. With `challenges`, it's one of several hosts signed for
  at once ([below](#several-hosts-one-passkey-prompt)).
- `upgrade_status` -> `upgrade_status` (`state`: `none`, `running`, `done` or
  `failed`; `version`, `started`; the log's last lines when it failed).

The installer's output is `~/.bot-bottle/logs/upgrade-<time>.log`, its exit
status beside it, and the last upgrade is `logs/upgrade.json`. The restart
adopts running bottles; the upgrade fails if the installer or the restart
does. Each upgrade, and each
refused signature, is journalled as `hostctl.upgrade`, with the passkey as
its actor. A host running from a source checkout refuses, as does one that
trusts no passkey yet (`bot-bottle audit passkeys --trust`).

#### Several hosts, one passkey prompt

An account upgrade (PRD 0131) upgrades several hosts with one passkey prompt.
`batch: 1` in a host's `upgrade_challenge` reply says it takes this; the
console signs one at a time for a host without it. The browser signs, in
place of a single challenge,

```
d = base64url( SHA-256( "bot-bottle upgrade batch v1\n" + "\n".join(sorted(challenges)) ) )
```

over every host's challenge (as issued, sorted by code point, no trailing
newline), and the console sends each host `upgrade` with the list as
`challenges`. The host:

1. refuses a list that isn't 1 to 64 distinct base64url strings of 16 to 128
   characters (`bad challenge list`);
2. checks the assertion's challenge is `d` for that list (`that signature
   isn't over these challenges`);
3. finds its own outstanding challenge in the list: exactly one, which is
   spent even if a later check fails, issued to the same session; the
   version is the one bound to it;
4. verifies the signature over `d` as for a single challenge, then carries
   on as above.

So a signature reaches only challenges the user's browser included, each
still single use and bound on its own host to the session and version, and
each host checks the signature itself. The prefix keeps a batch's digest from
ever being a single challenge. Each host keeps its own sign count.

## Console link protocol

The console and the host controller exchange these messages over the link.
An arrow shows a request and its reply.

The contract lists the console's requests (`CONSOLE_MESSAGES`), the card
answers (`CARD_ANSWERS`) and some of the host's pushes (`HOST_PUSH_MESSAGES`).
The console ignores a push type it doesn't know.

| Message | Section |
|---|---|
| `hello`, `ping` -> `pong`, `unsupported` | [Remote access](#remote-access) |
| `list_local` -> `local_definitions`, `launch`, `resume`, `stop` -> `agent_started` or `agent_errored`, `agents_running`, `agent_present` | [What the console can reach](#what-the-console-can-reach), [Console agents and terminal sessions](#console-agents-and-terminal-sessions) |
| `upgrade_challenge`, `upgrade`, `upgrade_status` | [Upgrading from the console](#upgrading-from-the-console) |
| `host_stats` | [Host stats](#host-stats) |
| `metrics_watch` -> `bottle_metrics` | [Live metrics](#live-metrics) |
| `agent_working` | [Working indicator](#working-indicator) |
| `blocked` | [Blocks](#blocks) |
| `input`, `resize`, `history` | [Terminal relay](#terminal-relay) |
| `transcript`, `transcript_appended`, `transcript_search` | [Reading transcripts](#reading-transcripts) |
| `snapshot` | [Snapshots](#snapshots) |
| `workspace_file` | [Workspace images](#workspace-images) |
| `put_workspace_file`, `upload_*` | [Uploading files to a running agent](#uploading-files-to-a-running-agent) |
| `rename` -> `renamed` | [Renaming a bottled agent](#renaming-a-bottled-agent) |
| `library_sync`, `library_moved`, `library_conflict`, `library_pushed`, `library_held` | [Library sync](#library-sync) |
| `library_builtins` | [The account's version](#the-accounts-version) |
| `architect`, `architect.set` | [The bottle architect's host](#the-bottle-architects-host) |
| `projects`, `project_bottles` | [Projects](#projects) |
| `launch` with `project`, `launch_trust`, `launch_trust_answer` | [Launching a project](#launching-a-project) |
| `github_authorize_start`, `github_status` | [GitHub through the bot-bottle app](#github-through-the-bot-bottle-app) |
| `forge_status`, `forge_repos`, `forge_remove` | [Forges for the console](#forges-for-the-console) |
| `bottle_suggest`, `bottle_suggest_status`, `bottle_suggestion_*` | [Bottle suggestions from the console](#bottle-suggestions-from-the-console) |
| `library` | [Library](#library) |
| `resolve` | [Resolving a launch](#resolving-a-launch) |
| `manifest`, `manifest_save`, `manifest_transfer` | [Manifest tab](#manifest-tab) |
| `bottle_chain`, `bottle_write` | [Bottle tab](#bottle-tab) |
| `audit_record`, `audit_head`, `audit_unlock_challenge`, `audit_unlock`, `decrypt_audit_records`, `audit_query` -> `audit_events` | [Audit records on the console](#audit-records-on-the-console) |
| `list_secrets`, `set_secret`, `operator_egress_allow`, `forge_connect` | [What pairing lets the console do](#what-pairing-lets-the-console-do) |
| `attention`, `activity`, `approval` -> `approval_answered`, `forge_connect_answer`, `add_repo_answer`, `create_repo_answer`, `launch_bottle_answer` | [Answering a card](#answering-a-card) |
| `canary_fired`, `resolve_canary` | [Canaries](#canaries) |
| `refresh_credentials` -> `credentials_refreshed`, `credential_status` -> `credentials_status` | [A running agent's credentials](#a-running-agents-credentials) |
| `admin_host_announce`, `minter_policy_report`, `minter` -> `minter_noted`, `minter_change_challenge`, `minter_change` -> `minter_changed`, `minter_move_challenge`, `minter_move` -> `minter_moved` | [The admin host](#the-admin-host) |

### Answering a card

A raised request shows on the console as an `attention` card. Its plain
Allow, Allow for project or Deny comes back as `approval` (`agent_id`,
`decision`, `since`). A card whose option is in `CARD_ANSWERS`
(`contract/console_link.py`) takes that message instead, and `approval`
only to deny it.

| Option | Answered by |
|---|---|
| `forge_connect` | `forge_connect_answer` |
| `add_repo` | `add_repo_answer` |
| `create_repo` | `create_repo_answer` |
| `launch_bottle` | `launch_bottle_answer` |

- The link raises each agent's oldest pending request, and only when it
  changes. Once nothing waits, it sends `activity` (`agent_id`) to clear
  the card.
- A `gitleaks-allow` card lists each finding the git-gate hook wrote, as
  `gitleaks: rule=… file=… line=…` ([git-gate.md](git-gate.md)).
- Findings are read only in the exact shape the hook writes them. Anything
  else in the request is the agent's text. The card then shows no findings,
  only that it can't read them, so a finding the agent wrote never shows
  beside the real ones.

- From link protocol 2, the console sends `approval` with a `request_id`.
  The host replies `approval_answered` with a `message` once it's applied,
  or an `error` when it wasn't. The console shows either on the card.
- When it wasn't applied, the request stays waiting and its card is raised
  again. The host controller's log names the bottle, the tool and the
  decision.
- A plain allow on a card that takes its own answer (`add-repo`,
  `launch-bottle`) is refused with an error that the console may need
  updating.
- A console of protocol 1 sends no `request_id` and gets no reply.

### Canaries

The link tells the console when a running agent's canary fires, as
`canary_fired`. The console's resolution comes back as `resolve_canary`.

- `canary_fired` carries `agent_id`, `event_id`, `bottle_slug`, `reason`,
  `request_path` and `fired_at`. It's sent once per event per connection.
- `resolve_canary` (`event_id`, `bottle_slug`, `action`) is passed to the
  orchestrator. An event still unresolved after it is sent again.

### A running agent's credentials

Two requests act on a running agent's credentials. Neither reply carries a
value.

| Request | Reply | Does |
|---|---|---|
| `refresh_credentials` (`agent_id`) | `credentials_refreshed` | re-reads its [forwarded host login](#forwarded-host-logins) now and pushes it to the gateway |
| `credential_status` (`agent_id`) | `credentials_status` | lists its [`credentials:` block](credentials.md) credentials: `label`, `kind`, `principal`, `expires_at`, `agent_can_read`, `source`, `renewal_failing` |

An agent that isn't running on this host gets an `error` in place of the
result.

### The admin host

On each connect the host says whether it's the admin host, with
`admin_host_announce`. An admin host also sends its minter policy, as
`minter_policy_report` (see [credentials](credentials.md)).

```
{"type": "admin_host_announce", "admin": true, "public_key": "<hex>"}
{"type": "admin_host_announce", "admin": false}
{"type": "minter_policy_report",
 "credentials": [{"label", "source", "settings", "allow_hosts", "agent_can_read",
                  "project_bottles"}]}
```

- A host is the admin host while it holds the vault's age key.
- The console marks an admin host's role, and clears the role and its
  reported policy from a host that says `admin: false`.
- The policy report never holds a value.
- Both are pushes, with no `request_id` and no reply.

#### Changing the minter from the console

The console's Minter page changes the admin host's policy and vault, a
passkey per change, as an upgrade is (`minter_edit.py`):

- `minter_change_challenge` (`session`, `change`) -> a challenge, once the
  change is checked as it would be made. `change.op` is `set_credential`
  (`label`, `entry` as in `minter.yml`), `remove_credential`, `set_host`
  (`name`, `node_id`), `remove_host`, `vault_set` (`label`, `sealed`) or
  `vault_delete`.
- `minter_change` (`session`, `assertion`) -> `minter_changed` (`op`) or
  `error`. The signature must be a passkey this host trusts, with user
  verification, over the challenge issued for that change, to that session,
  within two minutes. Then `minter_policy_report` goes again.

A vault value never reaches the console: the browser seals it to the admin
host's public key, for its label (`vault_seal.py`: X25519, HKDF-SHA256,
AES-256-GCM, all in WebCrypto), and only the admin host opens it. The policy
report lists the vault's labels and dates, never a value.

#### Making a host the minter

The console makes a host the account's admin host, its one minter, with one
passkey prompt for every host involved (`minter_move.py`,
`minter_handover.py`). It only relays, so it can't make a host the minter, or
move a host to one, by itself.

1. `minter_move_challenge` (`session`, `role`, `new_node`) goes to each host.
   Each checks its part before issuing a challenge:
   - **new** (with `old_node` and `old_name` when there's an admin host) isn't
     the admin host now, and has the vault's `cryptography`;
   - **old** is the admin host, and `new_node` is a host its policy names. So
     the minter's secrets go only to a host you named.
   - **agent** is any other online host.
2. The browser signs every challenge at once: SHA-256 of
   `"bot-bottle minter move v1
"` and the challenges, sorted, one per line.
3. `minter_move` (`session`, `assertion`, `challenges`) goes to the new host
   first, then the old one, then the rest. Each checks that its own challenge
   is among those signed, for its session, within two minutes, with a passkey
   it trusts and user verification. Then:
   - **new**, the account's first: becomes the admin host.
   - **new**, otherwise: waits up to five minutes for the old host's handover.
   - **old**: sends a `handover` over the minter link to the new host, which
     takes it only from the host it awaits. The handover holds the vault's
     values (re-encrypted under the new host's key), the policy (hosts
     adjusted: the old host becomes one), the live leases and the forge
     connections (their tokens, a GitHub token's refresh companions, and an
     `ssh` forge's key files, kept in `~/.bot-bottle/forge-keys/`). Once it's
     taken, the old host moves its key, vault and policy aside
     (`*.moved-<time>`), forgets its leases and forge connections, and
     switches to the new minter.
   - **agent**: switches to the new minter.
4. If the handover fails, the old host changes nothing.
5. Each host announces its new role. A host that was offline, or trusts no
   passkey, refuses the new minter when the console names it, until it's
   switched with its own passkey or `bot-bottle minter trust`.

Every host serves the minter link's ALPN. Only the admin host answers minter
requests. A host waiting for a handover takes one, from that node only.

#### The minter link

Agent hosts ask the admin host's minter for `source: minter` credentials over
iroh, host to host (ADR 0025, `minter_link.py`). The console never carries a
request.

- **Which node is the minter.** The console names it with `minter`
  (`node_id`: its admin host's iroh node id), on each connect. The host pins
  the first one in `~/.bot-bottle/minter_node`. A different node later is
  refused (`minter_noted` with `pinned: false`) until someone on the host
  accepts it with `bot-bottle minter trust <node-id>`. So a console can't
  move a host to a minter of its own.
- **The admin host serves it.** Its console link's endpoint also accepts
  ALPN `bot-bottle/minter/1`, and answers each request as the asking host's
  node id, which iroh authenticates. A node the policy doesn't know (not
  named in `minter.yml`'s `hosts`) is refused. It also gives the account's
  forges, a user's token and an `ssh` forge's key
  ([git-gate.md](git-gate.md#forges-on-the-minter)). When `minter.yml` changes, the
  admin host sends `minter_policy_report` again, with its `hosts`. See [credentials](credentials.md#leases)
  for the requests, leases and limits.
- **An agent host asks it** on the same endpoint, while its console link is
  up. With none pinned yet, no console link, or the minter not answering in
  20 seconds, a launch needing a minter credential fails, saying which.
- **A renewal that fails** is tried again after a minute, doubling to five.
  `credential_status` gives its reason as `renewal_failing`, so the console
  can show a bottle at risk of losing it.

### Library sync

A paired host's `~/.bot-bottle` repo (`agents/`, `bottles/`) syncs with the
account's library on the console while the console says so (PRD 0131,
`library_link.py`):

- `library_sync` (`enabled`), from the console on each connect. A host syncs
  only while enabled; one with no console never does. (`library` is the
  console's request for the host's agents and bottles: [Library](#library).)
- `library_moved` (`head`), from the console: the account's `main` moved. The
  host fetches it and fast-forwards.
- `library_conflict` (`files`), from the console: this host's branch didn't
  merge. The host keeps its own version, logs that a conflict is pending, and
  keeps pushing new commits until it's resolved in the console (see
  [A pending conflict](#a-pending-conflict)).
- `library_pushed` (`head`), from the host, after it pushed its branch.
- `library_held` (`files`), from the host: files it committed but holds back
  from sync because they don't parse (see [Held back](#held-back)).

The host syncs when enabled, after each new local commit (it watches the
repo's refs), on `library_moved`, and before a CLI launch: the CLI asks the
host controller (`POST /library/sync`), which waits two seconds at most and
otherwise launches the local copy, saying so. Bursts are one sync, and
launches meanwhile wait on the same one.

**Hand edits** are committed as they settle: on the link's watch loop (every
two seconds) the host controller looks at `git status` for `agents/` and
`bottles/`, with each changed file's modification time, and once that has
stayed the same for two seconds (`library_watch.QUIET_SECONDS`) commits it as
"edited by hand", then syncs. Editors save in bursts: each save, even of the
same text, starts the wait again, so a burst is one commit. A commit refused
for holding a secret's value is logged, and not tried again until the files
change. Editors' temporary files beside them (swap, lock, backup and autosave
files such as `.dev.md.swp`, `dev.md~`, `.#dev.md`, `#dev.md#`) are never
versioned: bot-bottle lists them in the repo's `.git/info/exclude`.

**Authorship:** while the library is on, the host names itself in the repo's
config (`botbottle.author`), and every commit bot-bottle makes there, the
CLI's writes and hand edits alike, carries that name as its git author, so
the library's history reads "edited on delphi". The name is the label the
host was paired as (`bot-bottle pair --label`, by default the hostname),
kept with the pairing; a pairing from before that was kept uses the short
hostname. It's kept to one line of printable text, without `<` or `>`, at
most 64 characters. `library_sync` with `enabled` false removes it, and a host
that was never paired authors as `bot-bottle`, as before (so commits it made
before pairing read as `bot-bottle` in the library's history).

A sync fetches the library's `main` (by name: the library serves git's
protocol v0 only), commits hand edits ("edited by hand"), then either
fast-forwards to `main`, or pushes this host's commits to its branch,
`hosts/<host id>`, and waits for the console to merge them. The host never
merges. The commit and the fast-forward hold the lock bot-bottle's own writes
take, so a CLI write never lands between them; uncommitted work is committed
first, and a fast-forward that would overwrite a file changed since stops
instead. A symlink in the library checks out as a plain file holding its
target, so nothing synced points bot-bottle outside `~/.bot-bottle`. A push
the branch refuses as not a fast-forward (its history isn't this repo's: the
repo was made anew, reset, or re-paired onto an earlier host's branch) is made
again forced: the branch is this host's alone, and what it pushes was checked
first. That clears a conflict pending on what the branch held.

Git talks smart HTTPS to the library URL (only HTTPS, or HTTP to this
machine) with a short-lived token from the console (`POST
/api/v1/hosts/library-token`, with the host's access token), handed to git by
an inline credential helper, for the library's host only, that reads it from
the child's environment: no remote or token is written to the repo's config,
and none of the user's credential helpers, hooks or fsmonitor run. Redirects
aren't followed, fetched objects are checked (`fetch.fsckObjects`), and a
fetch or push is stopped after a minute. A token the library refuses is
replaced once at once; otherwise a new one is fetched shortly before it
expires.

A failed sync is logged once (until its reason changes) and tried again
after 30 seconds, doubling to ten minutes, or at once on a new commit or
`library_moved`; a CLI launch meanwhile uses the local copy without waiting.
A refusal that won't pass by itself waits an hour: the library refusing the
host (403, a deleted account), a push past the library's size limits (413),
a push its checks reject, or a console whose library is off.

Every fast-forward is journalled as `library.updated` (sensitivity
`security`): the old and new commit, the agent and bottle files that changed
(and which were `added` and `deleted`), and who made the commits. The
library's history is the console's to write; the journal is this host's
record of every policy change that reached it.

### A pending conflict

When the console says `library_conflict`, the host keeps the files it named,
when it first said so, and the commit the host's `main` was at then, in the
host DB (`library_conflict`), so a restarted host controller still knows. A
repeat while one is pending replaces the files and commit and keeps the time.
The files are checked first: text paths with no control characters, at most
50 of 300 characters each; anything else is dropped. A message older than the
host's last fetch (the `main` it fetched already contains its commit) is
ignored.

- **It clears on its own:** once a fetched `main` contains that commit (the
  console merged the branch, or resolved the conflict with a merge of it),
  and `main` fast-forwards here as usual. If this host committed again
  meanwhile, that commit is pushed and merged like any other. `library_sync`
  with `enabled` false clears it too: once the library is back on, the next
  push hears of a conflict anew (the console answers every push of a
  conflicting branch).
- **Pushes keep going:** each sync pushes `main` to `hosts/<host id>` while
  it isn't in the library's `main`, so new local commits reach the console,
  which merges the branch whole once it's resolved, and a branch the console
  dropped (a re-paired host folded into its first record) is pushed again.
- **Files the library doesn't take** (anything but `agents/<name>.md` and
  `bottles/<name>.md`) can't be resolved in the console: the host says to fix
  them here, where changing the file to match the library's merges cleanly.
- **CLI launches say so:** after the pre-launch sync, `POST /library/sync`
  answers with a note like `library: dev has a conflict waiting in the
  console; launching delphi's version` (bottles by name, `agent <name>` for
  agents), after the sync's own note if it has one, and the launch uses this
  host's version. Also before the link connects, while the host is paired
  with the link on.
- **`bot-bottle status` says so:** `GET /pairing`'s `link.library` is
  `{"state": "conflict", "files", "on_host", "since"}`, `{"state": "synced" |
  "syncing", "head", "main"}` or `{"state": "off"}`, with `error` and
  `retry_in` (seconds) while the last sync failed. Shown as `library:
  conflict pending in the console (bottles/dev.md) since 2h ago`, `library:
  in sync at abc1234`, `library: at abc1234, syncing with the console (its
  main is at def5678)` or `library: off`, plus `; last sync failed (…), next
  try in 9m`.

### Held back

Only bottles that parse sync. Before a push, the host checks every `*.md`
directly under `agents/` and `bottles/` that the push would bring to `main`:
each that differs at `HEAD` from where `HEAD` and the fetched `main` part (all
of them when they share nothing, as on a first sync), except one that's as it
was in the last commit pushed (`refs/library/pushed`), which was checked then.
The check is by content, not by commits, so a reset or a rewritten history
can't skip a file. It reads the file as the loaders do: UTF-8, its
frontmatter, keys and values (`manifest/parse_check.py`). What depends on the
host (an `extends:` parent, forge connections, trust) isn't checked here. A
file deleted since is fine.

If any doesn't parse, the host keeps the commit but doesn't push, keeps the
files in the host DB (`library_held`), and tells the console:

```json
{"type": "library_held", "files": [{"path": "bottles/dev.md", "error": "yaml-subset: unterminated `[` on line 1"}]}
```

`error` is the parser's message on one printable line, at most 300
characters, and at most 50 files are named (more are held all the same). An
older bad commit under newer good ones is still held, unless a newer one fixed
the file (its bad version is then in the pushed history, but never at a tip
any host checks out). Once they
all parse, the host pushes as usual and sends `{"type": "library_held",
"files": []}`. It sends `library_held` when the held files change, and once
on each connection's first sync whatever they are, so a reconnecting console
learns the state. A fast-forward to `main` (nothing of the host's left to
push) clears it too, as does `library_sync` with `enabled` false.

`bot-bottle status` shows it from `GET /pairing`'s `link.library.held`
(`{"files": [{"path", "error"}], "since"}`), instead of the sync line:
`library: dev doesn't parse; not synced (bottles/dev.md: yaml-subset:
unterminated ...)`, after the conflict's line if one is pending too.

### The account's version

`bot-bottle.lock`, at the library's root, names the account's bot-bottle
release (PRD 0131): `version = "0.1.17"` on one line. Only the console writes
it, after an account upgrade. A host tracks it (it's committed past the
library's ignore file, `git add -f`, so a hand edit of it is committed and
pushed like any, but the console's merge keeps `main`'s lock, so the next
fast-forward puts it back) and never writes it. Launches don't read it: a host launches on its own installed
built-ins, and the start event's `bottle_versions.builtins` records which
release that was.

- **`library_builtins`**, from the host on each connect: the installed
  release's built-ins, packaged, whether or not their harness is ready here,
  so the console can list them and say what a release changed in them. Not
  sent from a source checkout or an unknown version, and kept within what the
  console takes (32 files, 64 KiB each).

  ```json
  {"type": "library_builtins", "version": "0.1.17",
   "files": {"bottles/basic.md": "...", "agents/claude.md": "...", "agents/codex.md": "..."}}
  ```

- **Behind:** a host on a release older than the lock's says so in `bot-bottle
  status` (`library: this host is behind the account's bot-bottle 0.1.17; ...`,
  from `link.library.behind`).
- **Copies of built-ins** carry `copied_from: <name>@<X.Y.Z>` as their
  frontmatter's first line (the console's Copy to library writes it). The key
  is accepted in bottles and agents and means nothing at launch.

#### A release's changes reaching a copy

When a sync leaves this host's `main` at the library's, and the lock there
names exactly the release this host runs, the host looks at each copy whose
marker names an older release V (a copy of a newer release than the lock's
waits; it's never merged backwards). For the first that can merge, it builds a
commit U, without the working tree, and pushes it as its branch, forced:

- **K**, U's parent: the newest commit in `main`'s history whose copy is
  exactly the built-in at V with the marker (where Copy made it). None: the
  copy wasn't made by Copy, and is left alone.
- U's tree: K's, with the copy as the built-in at the lock's release, marked
  with it. Author and committer `bot-bottle <release> <bot-bottle@localhost>`,
  both dated as K was committed, message `bot-bottle 0.1.17: bottle basic`.
  Every host on the release builds the same U.

The console merges U like any host branch, three-way with base K: the
release's changes and the copy's own combine, and the marker moves on. An
overlap is a conflict, resolved in the console; its resolution contains U, so
it clears here as any conflict does.

- **One at a time,** and only while `main` holds this host's branch (its own
  pushes and any earlier U merged, no conflict pending). A U `main` already
  holds isn't proposed again, so a conflict resolved as the library's version
  stays resolved.
- **The host's own work comes first:** its next push replaces a U on its
  branch (forced), which clears a conflict
  pending on the U; the U is proposed again, the same commit, once that's
  merged. The host's `main` never moves to a U.
- **The built-in at V** is the installed package's when V is installed, else
  from `~/.bot-bottle/builtins/<V>/` (the host controller keeps each release
  it runs there, on start), else fetched from the release's tag on GitHub
  (`raw.githubusercontent.com/diderisoft/bot-bottle/v<V>/...`, where releases
  are published) and kept. If neither works, the copy waits for the next
  sync (GitHub out of reach is tried again after 10 minutes), and `bot-bottle status` says why (`link.library.upstream`), as it
  does for a copy no commit holds as made.

### Launching at a library commit

While the library is on, the console's `launch` and `resume` messages (a
retry or a duplicate is a `launch`) carry `library_commit`: the 40-character
sha of the account's `main` the user was looking at. Anything else is refused
with `agent_errored`. The host then:

1. Makes sure it has the commit, in the library's `main` or its own
   history: never any other object. If not, the host fetches the library's
   `main` as a sync does (only `refs/remotes/library/main` moves). Still
   missing (or the library unreachable), the launch fails, saying so.
2. Resolves library bottles and agents from that commit: its `agents/` and
   `bottles/` are copied into `~/.bot-bottle/library-commits/<sha>/` and
   resolved from there first. Only files are copied: a symlink becomes a file
   holding its target, as in the working tree. The last eight copies are kept,
   and any used in the last hour. The working tree and `main` are untouched,
   and no hand edits are committed, so a host whose `main` has diverged (a
   pending conflict) still launches the console's version. A name the commit
   lacks resolves from the host's own copy, so a host whose first sync hasn't
   merged still launches the bottles it had. Project bottles and built-ins
   resolve as ever. An agent named is looked for there too, not only in the
   host's own list.
3. Records the commit as the launch's host version: the start event's
   `bottle_versions.host`, and what the console's "changed since launch"
   marker compares. Each bottle's launch fingerprint is taken at the commit
   too.

A `resume` resolves at the commit it names (the console's `main` then), as a
CLI resume reads the files as they are now. Without `library_commit` (CLI
launches and resumes, the library off or down, older consoles), launches
resolve from `~/.bot-bottle` as it is. `POST /bottles` takes the same
`library_commit` field, checked the same way, from the `cli` role only.

### Projects

The console lists a project for each repo its hosts keep a checkout of, and
can list a checkout's bottles at any branch (PRD 0131). Projects don't need
the library: a host reports its checkouts, and answers, whether or not
library sync is on. The code is `checkouts.py`, `project_bottles.py` and
`project_link.py`.

**A checkout** is a directory holding a project's `.bot-bottle/` (where a
project launch runs), in a git work tree. Its repo is its remote's URL
(`origin`, else the only remote), normalized to `host/owner/repo`: the host
lowercased, without user, password or port, and the path without `.git`, so
`git@github.com:acme/app.git` and `https://github.com/acme/app` agree. GitLab
subgroups keep their segments. A local path, a `file://` URL or a path with
one segment names no repo.

The host keeps checkouts in the host database (`project_checkouts`): the
resolved path, repo, current branch (`""` when detached), when it was added
and when it was last launched from. It learns one two ways, never by
scanning the disk:

- `bot-bottle project add [path]` (default: here), through `POST /projects`.
  It refuses a path that isn't in a git work tree or has no repo, saying why.
  A path without `.bot-bottle/` is kept with a note. `project list` shows
  them, and `project remove [path]` forgets one.
- A launch from a project's directory, from the CLI or the console, keeps
  its checkout as used now. One with no repo isn't kept.

On each connect and each minute, the host re-reads every checkout (beside
the link, so a slow disk holds up nothing else): one gone from disk, out of a
work tree or with no repo now is dropped; the rest get their repo and branch.

**`projects`**, from the host: every checkout, the full list each time, on
each connect (at once, from the database; again once the re-read changes
anything) and within two seconds of a change (an add or remove, a launch,
or a re-read that dropped one or saw a new repo or branch):

```json
{"type": "projects",
 "checkouts": [{"path": "/home/eric/code/app", "repo": "github.com/acme/app",
                "branch": "feat/x", "added": "2026-11-14T10:00:00Z",
                "last_used": "2026-11-14T12:30:05Z"}]}
```

`last_used` is null until a launch there. At most 500, most recently used
first; one the console wouldn't take (a path over 1024 characters, a branch
over 255) is left out.

**`project_bottles`** (`request_id`, `repo`, `path`, `branch`) -> a reply of
the same type: a checkout's bottles and agents at a branch.

- `path` must be a checkout the host reported, exactly as reported, with
  that `repo`. The host never reads another path the console names.
- `branch` is a branch name, or `""` for the checkout's `HEAD`. One starting
  with `-`, or that `git check-ref-format --branch` refuses, is refused.
- The host fetches the remote first, with the user's own git credentials,
  never prompting (no terminal, no ssh or credential-manager window), killed
  after ten seconds. A failed fetch isn't an error: the reply says
  `"fetched": false`. The checkout's own config runs nothing for it: git runs
  there with no hooks and no fsmonitor.
- The branch resolves locally (`refs/heads/<branch>`), else from the remote
  (`refs/remotes/<remote>/<branch>`); neither is an error.
- The files are read at that commit with `git ls-tree` and `git cat-file`,
  as committed (no filter or textconv): the regular `<name>.md` files right
  in the project's `.bot-bottle/bottles/` and `agents/` (under its directory
  in the repo), never a symlink. Nothing is checked out, committed or
  stored, so the working tree is untouched.

```json
{"type": "project_bottles", "request_id": "0123456789abcdef",
 "repo": "github.com/acme/app", "path": "/home/eric/code/app",
 "branch": "main", "commit": "<40 hex>", "fetched": true,
 "bottles": [{"name": "dev", "file": ".bot-bottle/bottles/dev.md",
              "content": "..."}],
 "agents": [], "branches": ["feat/x", "main"]}
```

At most 200 bottles and 200 agents, sorted by name; a file over 256 KiB has
`"content": null, "too_large": true`, and so do the files past 8 MiB of text
in all (bottles first), so a reply stays well under the link's 16 MiB line. `branches` are the local branches and
the remote's, without its `HEAD`, at most 200. A refusal is `error`, one line
of at most 300 characters. The request is answered beside the link, two at a
time, so a slow fetch holds up nothing else.

### Launching a project

A console `launch` may name a `project`: run at a commit of a checkout this
host reported, as a CLI launch from that checkout would (PRD 0131). The code
is `project_launch.py` and `project_worktrees.py`.

```json
{"type": "launch", "agent_id": "6f1c…", "definition": {"name": "claude"},
 "bottles": ["./dev"], "library_commit": "<40 hex>",
 "project": {"repo": "github.com/acme/app", "path": "/home/eric/code/app",
             "branch": "feat/x", "commit": "<40 hex>"}}
```

- `path` must be a checkout the host reported, exactly as reported, with
  that `repo`. `branch` is shown and recorded only (`""`: the checkout's
  `HEAD`); one starting with `-`, or that `git check-ref-format --branch`
  refuses, is refused. The launch runs `commit`, the one the console showed,
  wherever the branch is now. A commit the checkout lacks is fetched for as
  `project_bottles` fetches; still missing, the launch is refused.
- `bottles` may name the project's bottles as `./<name>`, and
  `definition.name` a project agent (it wins a name clash, as in the CLI).
- A refusal is `agent_errored`, before anything is made.

**The worktree.** The host makes a detached, locked worktree of the checkout
at `commit`, under `<bot_bottle_root>/project-worktrees/<agent_id>/`
(`git worktree add --detach --lock`). The checkout you work in is never
switched; `git worktree prune` there leaves it. The launch runs from the
checkout's place in the worktree, with `copy_cwd` off, as console launches
are. It records the project's commit as any project launch does, and keeps
the **checkout** (never the worktree) as used, so `projects` is sent again.

The host database's `project_launches` keeps one row per project launch:
the checkout, repo, branch, commit, worktree and state (`starting`, `trust`,
`running`, or `errored` until a console hears a restart ended it). The
worktree is removed (`worktree unlock`, `remove --force`, `prune`, git run
from the worktree itself so a checkout moved since keeps no locked entry):

- when its bottle is torn down: wherever `agent_stopped` is sent for it (the
  console's `stop`, the agent exiting, `bot-bottle stop`);
- when the launch fails, its trust is declined, or the trust prompt times
  out;
- on host controller start, for every bottle that isn't running, and any
  directory there with no row. A launch still starting or waiting on trust
  then is reported to the next console connect, after `agents_running`, as
  `agent_errored`: "the host restarted before this launch finished; try
  again".

The row stays while the bottle's saved state does. A resume (console or CLI)
makes the worktree again from it, at the same commit; with the row gone, or
the checkout lacking the commit, the resume fails: "its project checkout is
gone; start fresh instead".

**Trust, asked in the console.** Trust is the CLI's ([projects.md](projects.md#project-bottles)):
per host and per content hash, so a bottle trusted in the checkout is
trusted in its worktrees too. When the launch needs project bottles or
agents the host hasn't trusted, it finds every one (each found one counts as
trusted, in memory only, to find the next), keeps the launch waiting with its
worktree, and sends:

```json
{"type": "launch_trust", "agent_id": "6f1c…",
 "since": "2026-11-14T12:00:00.123456+00:00",
 "repo": "github.com/acme/app", "path": "/home/eric/code/app",
 "branch": "feat/x", "commit": "<40 hex>",
 "items": [{"kind": "bottle", "name": "dev", "file": ".bot-bottle/bottles/dev.md",
            "hash": "<64 hex>", "grants": ["reach   api.stripe.com  GET, POST"],
            "previous": null}]}
```

- `items` (at most 16): `kind` (`bottle` or `agent`), `name` (the file's
  stem), `file` (relative to the repo's top, never the worktree's path),
  `hash`, `grants` as the CLI's prompt lists them, and `previous`
  (`{trusted_at, grants}`): the record for the checkout's copy of the file,
  or null. Grants are cut to 200 lines of 300 characters, never silently: a
  cut line ends in `…`, and the last says how many more there are.
- It's sent again, with the same `since`, on each connect until answered.
  Unanswered for 30 minutes, the launch ends: `agent_errored`, "not started:
  trust wasn't answered in 30 minutes".

**`launch_trust_answer`** (`agent_id`, `since`, `decision`, `hashes`), from
the console. It needs only the signed-in session, as an approval's answer
does. The host acts only on the pending prompt with that exact `since`;
anything else is ignored.

- `decline` ends the launch: `agent_errored`, "not started: ./dev stays
  untrusted on this host (`bot-bottle trust ./dev` in <path> to review it)".
- `trust`, with `hashes` exactly the pending items' (as a set), records
  each as the CLI's y/N does, with the checkout's path of the file, so
  `bot-bottle trust --list` and a CLI launch from the checkout see it. The
  launch then resolves again and goes on: `agent_stage`s, then
  `agent_started` or `agent_errored` (or a new `launch_trust`, with a new
  `since`, if a file changed since it asked). Other `hashes` are ignored.
  What was trusted is what was asked about: the records are the host's own,
  kept from when it asked, never taken from the answer.

### Host stats

`host_stats` reports this host's storage and memory, all in bytes. It's sent
on each connect and every 60 seconds.

```
{"storage": {"used", "total", "cap"},
 "memory": {"used", "total", "cap"},
 "budget": {
   "memory": {"allocated", "budget", "bottle_size",
              "bottles": [{"id", "label", "memory", "cpu_pct", "mem_used"}]},
   "storage": {"used", "budget",
               "categories": {"vm_disks", "images", "workspaces", "transcripts"},
               "unmeasured": ["<runtime>: <why>"]}},
 "about": {"os", "backend", "version", "commit", "restart_needed"},
 "forge_alerts": [{"key", "kind", "forge", "message", "since"}],
 "architect": {"host", "connection", "is_architect", "ready", "runs_on" | "reason"}}
```

It covers the host as a whole, and the bottles against their budget (see
[Bottles' budget](#bottles-budget)).

| Field | Means |
|---|---|
| `storage` | the filesystems holding the state root and the caches, each counted once |
| `memory` | what the kernel reports in use: `MemTotal - MemAvailable` on Linux, free and inactive pages on macOS |
| `cap` | repeats the budget, for consoles that predate the `budget` block |
| `budget.*.budget` | 0 means none is set |
| `budget.storage` | left out until the first storage walk after the daemon starts |
| `about.restart_needed` | true once bot-bottle was upgraded under the running daemon, which refuses launches until `bot-bottle up --restart` |

**`about`** holds the OS (`macOS`, or a Linux's `NAME` from
`/etc/os-release`), the backend its last bring-up recorded (`""` before one),
and this install's version and short commit.

**`architect`** is the bottle architect as this host has it (see
[The bottle architect's host](#the-bottle-architects-host)).

### The bottle architect's host

One host per account runs the bottle architect
([architect.md](architect.md#choosing-its-host-and-model)), on a connection
(`architect_setting.py`, `lib/architect_values.py`):

- `bottle-architect.host`: the account's is a host id (as pairing gives it,
  matching `^[A-Za-z0-9][A-Za-z0-9._-]*$`) or `off`. An unpaired host's own
  is `local` (the default) or `off`.
- `bottle-architect.connection`: `auto` (the default), `claude`, `codex` or
  `pi:<provider>/<model>`, matching
  `^(auto|claude|codex|pi:[A-Za-z0-9._-]+/[A-Za-z0-9._:/@+-]+)$`.

Each is at most 200 characters. The link carries the account's:

| Message | Direction | Fields |
|---|---|---|
| `architect` | console -> host | `host` (an id, `off`, or `""` when the account has none), `connection`, and optionally `label` (that host's name). Sent on each connect and whenever they change. An invalid `host` is `""`, an invalid `connection` `auto`. |
| `architect.set` | host -> console | `host` and/or `connection`: a change for the account; `adopt: true` when it's an adoption offer, which the console takes only while the account has no architect host. The console answers with its next `architect`. |

- **Kept.** The host keeps the account's values in the host DB, so they hold
  across restarts and while offline. A change is reported at once in a
  `host_stats`.
- **In force.** Paired, the account's: the host is the architect only when
  `host` is its own id. Unpaired, its own: `local` is the architect.
- **Set.** `bot-bottle config set` on a paired host sends `architect.set`
  and waits for the console's `architect`; it never writes the account's
  values itself. Without the link it fails ("can't reach the console; the
  architect setting is the account's"), and nothing is queued.
- **Adoption.** A paired host sent `host: ""` whose own `host` is `local`
  sends `architect.set` with its id, its own connection and `adopt: true`,
  once per connect. The console takes the first offer and ignores the rest.

**`host_stats.architect`** reports it: `host` and `connection` in force,
`is_architect`, `ready`, and either `runs_on` (the harness: `claude` or
`codex`, which for `auto` is the one it picked, or `pi`) when ready, or
`reason` when not. A host that isn't the architect is never ready, and its
`reason` is one of:

- `the bottle architect is off`
- ``No architect host: choose one in Settings, or `bot-bottle config set bottle-architect.host <host>`.``
- `The architect host is <label or id>; suggestions from other hosts reach it once routing ships.`

Suggestions there take the rules path, and say why. On the architect host a
connection that isn't ready isn't swapped for another (only `auto` picks).

**Bottle CPU and memory.** Each running bottle's `cpu_pct` and `mem_used`
(bytes) are left out when they can't be read. CPU % is a share of the
bottle's CPUs, 0-100.

- A Firecracker VM's share is of its vCPUs, from its `config.json`. One
  busy vCPU of two is 50%.
- A container's is its `stats` figure, capped at 100. Bottles set no
  container CPU limit to scale it by.

**`forge_alerts`** are forge tokens that stopped working for good. There is
one per credential, oldest first. `key` is the host secret's name.

| `kind` | Raised when |
|---|---|
| `github_reauthorize` | The GitHub authorization can't be renewed: its refresh token expired or was revoked. Raised by the git-gate token renewer. |
| `gitea_token_refused` | The forge answered 401/403 when a launch, grant or teardown used the token. |

- Each is raised once per failure state.
- It's cleared when the credential works again, or is replaced with
  `forge connect`.
- Network trouble is only a warning.
- Alerts live in the host controller's memory. After a restart, the next
  renewal or launch raises them again.

### Live metrics

`metrics_watch` sets which bottles the console's live gauge watches. Its
`bottles` list of bottle ids replaces the link's watched set. An empty list
stops it.

- While the set is non-empty, the link samples the watched bottles it has
  running. It does this in one pass every 3 seconds, on every backend.
- It sends `bottle_metrics`: `at`, and `bottles` with `id`, `cpu_pct`,
  `mem_used` and `memory`.
- A pass still running when the next is due skips it.
- The set belongs to the connection, capped at 32. A reconnecting console
  sends it again.
- The live samples keep their own CPU baseline. So the minute `host_stats`
  figure still covers its whole minute.

### Working indicator

`agent_working` tells the console whether a running agent is working on a
prompt. It's sent when that changes, and once per agent on each connect.

The harness decides from the newest lines of its copy
(`AgentProvider.working`):

| Harness | Working |
|---|---|
| Claude | starts with a prompt or a tool call, ends at `turn_duration` or a reply that ends the turn |
| Codex | from `task_started` to `task_complete` or `turn_aborted` |
| no markers (the default) | while its copy grew within the last 20 seconds |

It's the agent's own output. So it's an indicator for the console only,
never a security decision.

### Blocks

The link sends the gateway's blocks to the console, for the shield on the
agent's page. They're alerts, not requests. Nothing waits on them.

Every couple of seconds the link sends `blocked` per running agent, host
and reason. Repeats are merged with a `count`, at most 20 at a time.

| Field | Holds |
|---|---|
| `agent_id` | the agent |
| `host` | the blocked host |
| `reason` | the code from the [status bar](#status-bar) table |
| `at` | when |
| `detail` | for a secret or a rejected push only: the gateway's own words, which name the detector, never the value |

A block never carries a path or a body, which can hold the secret. A
connection that opens gets the last five minutes' blocks. The audit journal
keeps the record.

### Terminal relay

The console's relay is one tmux client per agent. The console's `resize`
sizes it, to the most recent viewer's terminal.

- `input` (`agent_id`, `data`) types into the agent's terminal. It's dropped
  unless the agent is `remote.writable`.
- `history` (`agent_id`, `lines`) -> `history` (`text`, `size`, `limit`)
  returns scrolled-off history, at most 3000 lines. An agent with no relay
  gets empty text.

The link keeps the last size asked for each running agent. It opens every
new relay, including one reopened after a broken stream, at that size.

### Reading transcripts

The console reads a conversation over the link. Entries are masked before
they leave the host. The host's copy itself stays as read.

| Message | Does |
|---|---|
| `transcript` | returns a page of the agent's entries, on the harness's active branch |
| `transcript_appended` | tells the console when more landed |
| `transcript_search` | finds the newest entries containing a query, optionally of given kinds, with a snippet around each match |

Masking uses the egress scanner's `redact_tokens`. It masks token patterns,
and every value in the host's secrets file in its common encodings.

Search is case-insensitive, over the masked text. So a query can't confirm
a secret.

**How a page is built.** Each session file is put together from its copies,
across the bottle's runs, in the order they were made. A `/clear` starts a
new session file.

- A resumed run's copy continues at its `start`.
- A rewrite starts the file over.
- An entry's `seq` is its place in its file, plus a stride per earlier
  session. So it never moves, or names another entry.

**Which entries a page covers.** A page is from the current session, since
the last `/clear`. `first` and `last` bound it. These read the whole history
instead:

- a cursor, `before` or `around`, into an earlier session, such as a search
  hit from before a `/clear`
- `all: true`
- a current session with nothing in it yet

`scope` says which was read, `current` or `all`. Seqs are the same in both.

### Snapshots

The console asks the link for `snapshot`. Restoring is not built yet.

1. The host attaches to the running bottle through its adoption record
   (`BottleBackend.attach_adopted`).
2. It takes the copied git workspace's patch since launch. That is the patch
   teardown saves.
3. It keeps it as
   `~/.bot-bottle/snapshots/<session>/<activation>/<taken>.patch` (0600).
4. A row of the host database's `snapshots` points at it. It holds when,
   the conversation's newest `seq` then, files and lines changed, size and
   SHA-256.
5. Each is audited as `snapshot.taken`.

A workspace that isn't a git copy can't be snapshotted. Removing the
bottled agent deletes its snapshots, rows and patches.

### Workspace images

The console fetches an image file from a running agent's workspace with
`workspace_file`.

- The request is `agent_id` and `path`.
- The reply `workspace_file` carries `content_type`, `data` (base64) and
  `size`, or `error`.

The host attaches to the running bottle as for a snapshot. It reads the
file there, through `Bottle.exec`, never from a host path.

- It reads only absolute, normalized paths under `/home/node` or `/tmp`.
- The extension must be png, jpg, gif, webp or svg.
- The guest resolves symlinks with `readlink -f`. The resolved path must
  pass the same checks, there and again on the host.
- The content type comes from the extension, never from the guest.
- Files over 10 MiB are refused.

The console serves the bytes with `nosniff` and a sandboxing CSP. It shows
them only through `<img>`, so an SVG's script never runs.

### Uploading files to a running agent

The console uploads a file into a running agent's workspace.

A small file goes in one message, `put_workspace_file`.

- The request is `agent_id`, `path` and `data` (base64).
- The reply `workspace_file_put` carries `path` and `size`, or `error`.
- The host writes the file inside the running bottle through `Bottle.exec`,
  never to a host path.
- Only absolute, normalized paths under `/home/node/uploads` are accepted.
  The guest checks the prefix again before writing.
- Files over 5 MiB are refused.

Larger files go in chunks, so no single link message holds the whole file:

| Request | Reply | Does |
|---|---|---|
| `upload_begin` (`agent_id`, `path`, `size`) | `upload_begun` with `upload_id`, `max_bytes`, `chunk_bytes` | creates `<path>.partial-<id>` in the bottle |
| `upload_chunk` (`upload_id`, `seq`, `data` base64) | `upload_chunk_ack` with `received` | appends the chunk to the partial |
| `upload_end` (`upload_id`, `sha256`) | `upload_done` with the final `path` and `size` | checks the upload and moves it into place |
| `upload_abort` (`upload_id`) | `upload_aborted` | removes the partial |

- `max_bytes` is the host's ceiling, 1 GiB. `chunk_bytes` is 4 MiB.
- Chunks come in order, with `seq` from 0. Each is at most `chunk_bytes`,
  and never past the declared `size`.
- At `upload_end`, the size and SHA-256 are checked over what was written.
  They're checked in the guest too, when it has `sha256sum`.
- The partial is then moved into place without overwriting. A taken name
  becomes `name-1.ext`, `name-2.ext`…

Limits:

- An upload belongs to the agent that began it.
- At most 8 are in flight on a host.
- One with no chunk for 2 minutes is dropped, with its partial.
- Any step's refusal is its reply with `error`.
- The console waits for each reply before the next chunk.
- The console's own limit, the user's setting, is below the host's.

### Renaming a bottled agent

A rename changes a bottled agent's label, never its identity. The label is
what people call it. The identity is what the host keys everything by.

The identity covers the state dir, VM, transcripts, deploy keys and commit
trailers.

The console asks the link for `rename` (`agent_id`, `bottle`, `label`).
The reply `renamed` carries the cleaned `label`, or `error`.

- A running agent's bottle is the one the link runs it in.
- A stopped one's is the `bottle` the console names.
- A label is trimmed, 1 to 128 characters, with no control characters.
- The host writes it to the bottled agent's row, the one place it's kept.
  So `bot-bottle bots`, the console's listings, its session and a later
  resume all use it.

`bot-bottle rename <bottled agent> <label>` does the same from the CLI. A
console paired with the host keeps its own name until it's renamed there.

### GitHub through the bot-bottle app

The console connects github.com through the bot-bottle GitHub App's device
flow (ADR 0012). The token never reaches the console.

**Connecting.** `github_authorize_start` starts the flow. Its reply,
`github_authorize`, carries `user_code`, `verification_uri` and
`expires_in`, or `error`. The host then polls GitHub itself. It records the
connection in the host database when the operator enters the code.

**Status.** `github_status` answers `github_status`. It asks GitHub each
time, so the console can poll it while the operator installs the app.

| Field | Holds |
|---|---|
| `app`, `install_url` | the app's slug and install link |
| `client_id_set` | whether a client id is set |
| `flow` | the flow's `state`: `idle`, `waiting` with the code, `connected` with `login`, or `error` |
| `connected` | each user connected on github.com through the app: `login`, `default`, and the app's `installations` (`id`, `account`, `repository_selection`), or `error` |
| `needs_install` | authorized, but the app is installed nowhere |

**Cards.**

- An agent's `forge-connect` for github.com gets a card with the install
  link and the `github_authorize` option. It never gets a token field.
- Once GitHub is connected, that request is refused with a note to use
  `add-repo`.
- An `add-repo` card for a repo the token can't reach carries `install:`.
- One whose authorization is gone carries `reauthorize:`, and
  `github_authorize` beside the grant options.
- A `create-repo` card whose owner lacks the app, or its Administration
  permission, carries `install:`.

While any of those is shown, the host asks GitHub again every ten seconds,
for fifteen minutes (`remote_actions.card_changed`). It raises the card
again when that changes. So the card turns grantable once the app is
installed.

### Forges for the console

The console keeps the account's forge connections from what its hosts
report, never a token ([ADR 0021](../decisions/0021-forge-connections-belong-to-the-account.md)).
A host that holds a connection's token answers for it (`forge_link.py`).

**`forge_status`** answers `forge_status`, with `forges`: each connection's
`host`, `kind`, `url`, `ssh` and `users`. Each user has `login`, `default`,
`app`, `transport`, a `state` and a `message`:

| `state` | Means |
|---|---|
| `ok` | a token is here; through the app it's also checked with GitHub, and the app is installed somewhere (`installations`) |
| `needs_install` | authorized through the app, installed nowhere |
| `expired` | GitHub won't renew the token; connect again |
| `missing` | the token isn't in the host secrets file |
| `error` | the forge couldn't be asked; `message` says why |

An SSH server ([git-gate.md](git-gate.md#ssh-servers)) has no `url` (`""`)
and no users. It has `keys` instead, each with `repo` (the repo's path on
the server as grants name it, verbatim: `org/lib`, `srv/git/app.git`; or
null for the default), `default`, `write`, `fingerprint` (`SHA256:…`), a
`state` and a `message`. Never a key's path or contents:

| `state` | Means |
|---|---|
| `ok` | the file is here and has the fingerprint recorded |
| `changed` | the file was replaced; `fingerprint` is the new one, which the next launch uses and records |
| `missing` | the file isn't here |
| `unusable` | it's here but can't be used (readable by others, another user's, a passphrase, or not a private key) |

Two forges with the same `fingerprint` share a key.

**`forge_repos`** (`forge`, optional `login`, else the forge's default user)
answers `forge_repos` with `forge`, `login`, `repos` and `truncated`, or
`error`. Each repo has `full_name`, `private`, `permissions` (`pull`, `push`,
`admin`) and `installed`: true through the GitHub App (whose token reaches
only the repos it's installed on, so a repo where it isn't can't be listed),
otherwise null. On Gitea it's the user's repos and those of each org the user
is in. The list is sorted, capped at 1,000 repos and 60 seconds (`truncated`
then), and read with the user's token, read-only.

An SSH server can't be asked: its `repos` are those this host holds a key
for (`full_name` is the key's path, verbatim, which may not be
`<owner>/<repo>`), `private` null, `push` as the key was added, `login`
`""`, with `default_key` (`write`, `fingerprint`, or null) for the repos its
default key reaches.

**`forge_remove`** (`forge`, `login`) answers `forge_removed` with `removed`,
or `error`: the console's Disconnect for this host. It drops that user's
connection and token here, as `bot-bottle forge remove <forge> --user
<login>` does; a forge goes with its last user, and when the default user
goes, the earliest connected user left becomes the default. The login
matches regardless of case. Both fields are required, so a message can't
remove every user by leaving one out. An SSH server has no users to
remove this way; its keys are removed on the host. Bottles already running keep what
they were given until they stop.

`forge_status` and `forge_repos` ask the forge page after page, so the link
runs them beside its other traffic: a slow forge doesn't hold up an agent's
input or a stop. An error names the HTTP status or that the forge was
unreachable, never the forge's response.

### Bottle suggestions from the console

The console's launch page asks the host to propose a bottle for a task. This
starts the same flow as `bot-bottle bottles suggest`.

That flow runs `bottle-architect` in its warm bottle, falling back to the
rules path. The proposal is validated against the host's bottles (see
[architect.md](architect.md)).

| Request | Reply | Does |
|---|---|---|
| `bottle_suggest` (`task`, optional `cwd`) | `bottle_suggestion` (`job`, `state` `running`, or `error`) | starts a suggestion |
| `bottle_suggest_status` (`job`) | `bottle_suggestion` | follows it |
| `bottle_suggestion_edit` (`job`, `decision` `accept` or `skip`) | `bottle_suggestion` | decides the first pending edit |
| `bottle_suggestion_reply` (`job`, `reply`) | `bottle_suggestion` | asks the architect again on the same job |
| `bottle_suggestion_accept` (`job`, optional `name`) | `bottle_suggestion_accepted` (`bottles`, `written`, or `error`) | writes the proposed bottle |

These actions take no manifest from the console. They write only what this
host proposed. Other console actions do write bottles and secrets from what
the console sends (see
[What pairing lets the console do](#what-pairing-lets-the-console-do)).

**`cwd`** is a project directory on this host. It must be an existing
directory under the user's home, not the home itself.

- With it, the proposal sees the project's bottle, origin and lockfiles.
- Without it, the proposal says it had no project to look at.

**Running.** The job runs off the link, so the reply comes at once.

- At most four run at a time.
- One still running after 150 seconds is reported failed.
- A finished job is kept ten minutes.

**Status.** `bottle_suggestion` carries `state` `running`, `done` with
`proposal`, or `error`. It also carries `replies`, what was said so far,
and `decided`, each accepted edit as written.

The `proposal` holds:

- its `option`, the `bottles` it stacks, and a `new_bottle` name, extends
  and about
- whether it `writes` a bottle
- the `egress` hosts, `repos`, `env` names and `credentials` names and
  routes it adds, never a secret's value
- `similar`, `notes`, and `source`, which is `architect` or `rules`

It also holds the guided start's review:

- the `gist`
- the `new` grants
- `connect`: each forge to connect first, with the `forge connect` command
  to run here
- `edits`: each pending edit to another bottle, with its `bottle`, what it
  `adds`, `why`, the forges it `waits_on`, and its `diff`

**Editing.** An accepted edit is written here as `bot-bottle start` writes
it. A project bottle is trusted, a host bottle gets a new version, and
comments are kept. The proposal is then validated again.

**Replying.** A reply replays the conversation to the architect. At most
eight replies are allowed.

**Accepting.** `bottle_suggestion_accept` writes the bottle the host
proposed, if it makes one, into the host's bottles as a new version. It
refuses while an edit is pending. It answers the bottles to launch with:

- the existing ones, for a reuse or stack
- those plus the new one, for additions
- or just the new one

### Library

The console's Library asks for the host's `library`. The console mirrors it
read-only, and keeps the last copy for while the host is offline.

- It holds each home agent and bottle under `~/.bot-bottle/`.
- It holds the built-in bottles a home one doesn't shadow, and the built-in
  agents too where their harness is set up. Each says whether it's `builtin`.
- Each comes with its text, cut at 64 KiB.
- Project bottles aren't sent.

### Resolving a launch

The console's launch page asks to `resolve` an agent, by name, in an
ordered list of bottles before it launches. The reply shows what that launch
would run with (`library.resolved_manifest`).

- `text` and `data` are the bottles merged in order, as a launch merges
  them, as one bottle file's YAML.
- No bottles means the built-in `basic`.
- `elements` lists each env var, egress route, repo and forge with the file
  it comes from, as the Manifest tab's Pretty view does.
- A later bottle wins a clash, so it's the source.
- The reply is `error` when it doesn't resolve.
- Names are checked as a launch's are.

### Manifest tab

The console's Manifest tab asks for a running agent's `manifest`. The reply
shows the agent's manifest versions, what it runs with, and what changed in
this run.

**Versions.** Each bottled agent has manifest versions. Each version's
document is `state/<bottle>/manifest/vNNNN.yaml`. When and why it was written
is a row of `run_manifest_versions` in the host database.

- Version 1 is its whole bottle chain flattened into one document,
  recorded at launch.
- A resume adds a version only if the files changed.
- Each launch and resume also records a row of `run_manifest_launches`. It
  holds every bottle in the chain's fingerprint, and the host's bottle
  version then.
- A fingerprint is a SHA-256 of the bottle's full resolution, with
  `extends` merged. It's in a canonical order, so key, route and repo order
  don't count.

**`bottle_versions`** lists the chain in order.

- Each says whether it still resolves to what it launched with, as
  `latest`. A change to a bottle it extends counts.
- A host bottle also carries that version, as `version` and `version_at`.
- A project's bottle is versioned by its repo, and a built-in one has no
  version.

**`current`** is the latest version, with the supervisor's changes since:

- egress routes the live policy has beyond the launch routes
  (`state/<bottle>/egress/routes.yaml`)
- repos granted while it runs

It also lists what can't be kept, such as a route carrying a credential,
and a digest.

**`elements`** lists everything the agent runs with. Each egress route,
repo, forge and env var is keyed `<kind>:<name>`, with its source.

- The source is the nearest bottle file in the chain that declares it. The
  others are listed too.
- The source can also be "this run" or "agent provider".
- A repo granted this run shows its grant.
- The forge it's on is listed with the source "this host", its connection,
  when nothing in the chain describes it.
- Copying a granted repo into a bottle writes the forge's description with
  it, never a token (ADR 0019).

**`manifest_save`** writes `current` as the next version, if the digest
still matches.

| Option | Effect |
|---|---|
| `bottle` | also writes the run's changes into that bottle, one of the reply's `bottle_targets`: the launch's chain, then the host's other bottles |
| `new_bottle` | writes a new host bottle of that name instead, recorded as a version too, and refused if the name is taken |
| no `extend` | the bottle is flattened: the whole chain, no `extends` |
| `extend` | it extends the bottles it launched in, and holds only the run's changes |
| `keys` | limits any of these to some of the run's changes: `egress:<host>`, `repo:<name>` |
| `remove` | takes those changes away from the running bottle instead |

- Adding a route for a host a bottle already has merges in the new matches
  (`approvals.with_routes`). So nothing it allowed is dropped.
- With `remove`, the bottle's live policy is rendered again with those
  routes as they launched, or without them. It's then set on the
  orchestrator.
- With `remove`, repos granted while it runs are revoked
  (`git_gate.live_grant.revoke_live`). A repo it launched with is refused.

**`manifest_transfer`** copies picked elements into a bottle, or moves them
out of the file they came from.

- A built-in bottle's elements, and this run's, are copied.
- With `delete`, it takes picked elements out of the file they come from.
  The running agent keeps them until its next launch.
- With `delete`, this run's elements are taken out of the running bottle.
- A built-in bottle's elements and the provider's stay.
- Each file changed is saved as a new version.

### Bottle tab

The console's editable Bottle tab reads the agent's chain with
`bottle_chain`. It writes one host bottle with `bottle_write`. Changes apply
from the next launch, and the running bottle is unaffected.

`bottle_chain` returns every bottle file the agent's bottle is built from,
in merge order. Each pick's parents come before it, and a later one wins.
Each file carries:

- `kind`: `host`, `builtin` or `project`
- `writable`, for host bottles only
- `digest` and `content`
- parsed `frontmatter` and `body`

It also returns this run's additions (`run`) and the writable `targets`.

`bottle_write` takes `bottle`, `digest`, and either `frontmatter` with
`body` or raw `content`. It writes one host bottle of that chain.

- It never writes a built-in or project bottle, nor a name outside the
  chain.
- The host serializes data itself.
- It refuses text that doesn't parse, or that holds a secrets-file value.
- It puts the file back if the agent's manifest no longer loads.
- It records a version.
- A digest that no longer matches replies `stale`.

## Code map

Paths are under `bot_bottle/control/hostctl/` unless shown otherwise.

| Part | Code |
|---|---|
| Running | `runner.ensure_running`, `runner.read_state`, `localsock.py`, `listeners.py`, `service_unit.py` |
| Host database | `host_db.py`, `host_state.py`, `bot_bottle/cli/host_state_client.py`, `bot_bottle/lib/db_store.py` |
| Jobs | `jobs.py`, `bottles.py` |
| Sessions | `sessions.py`, `launch.py`, `localsock.py`, `notify.py`, `bot_bottle/backend/adoption.py` |
| Status bar | `requests.py`, `blocks.py` |
| Transcripts | `transcripts.py`, `transcript_retention.py`, `bot_bottle/transcript.py` |
| Bottles' budget | `bot_bottle/backend/bottle_size.py`, `bot_bottle/backend/runtime_store.py`, `budget.StorageMeter`, `BottleService._launch` |
| Forwarded host logins | `credential_refresh.py`, `AgentProvider.refresh_credentials` |
| Bottle suggestions | `architect_bottle.py`, `architect_setting.py`, `suggest_link.py` |
| Firehose | `firehose.py`, `firehose_sinks.py` |
| Remote access | `remote.py`, `pairing.py`, `link_refusal.py`, `link_relay.py`, `link_protocol.py`, `bot_bottle/contract/console_link.py` |
| Answering a card | `approval_answer.py`, `remote_actions.py`, `bot_bottle/approvals.py` |
| Canaries | `canary_link.py` |
| A running agent's credentials | `credential_renewer.py`, `remote_actions.refresh_credentials` |
| The admin host | `admin_service.py`, `bot_bottle/admin_host.py`, `bot_bottle/minter.py` |
| Host stats | `host_stats.py`, `bot_bottle/forge_alerts.py`, `bottle_metrics.py` |
| Live metrics | `live_metrics.py` |
| Blocks | `block_link.py` |
| Reading transcripts | `transcript_serve.py` |
| Snapshots | `snapshots.py` |
| Workspace images and uploads | `workspace_files.py`, `uploads.py` |
| Renaming | `relabel.py` |
| GitHub | `bot_bottle/github_connect.py` |
| Library | `library.py` |
| Projects | `checkouts.py`, `project_bottles.py`, `project_link.py`, `project_launch.py`, `project_worktrees.py`, `bot_bottle/cli/commands/project.py` |
| Manifest tab | `manifest_view.py`, `bot_bottle/run_manifest.py`, `bot_bottle/manifest/document.py`, `bot_bottle/manifest/fingerprint.py`, `manifest_elements.py` |
| Bottle tab | `bottle_chain.py` |
