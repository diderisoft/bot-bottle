# Architecture

How bot-bottle is put together today. Pages in `docs/reference/` describe the
current system and are edited in place, so a change updates the pages it
affects.

Why it got this way is in [`docs/decisions/`](../decisions/README.md). PRDs
mentioned by number live in the private design repo (ADR 0010). Nothing here
depends on them.

## How the pieces fit

The CLI asks a per-host host controller to launch a bottle. Each bottle is one
agent runtime, and its traffic leaves only through a shared gateway.

```
  CLI ──► host controller ──► backend
              │  ▲                │ starts
              │  │ /bottles/live  ▼
              │  └──────── orchestrator ◄──── gateway ◄──── agent
              │   audit,      registry,      egress,       proxy URLs
              │   firehose    tokens,        git-gate,     only
              └──────────────► queue         supervise
```

- Agents reach only the gateway.
- The gateway reaches the orchestrator over a separate control network.
- The orchestrator reaches the host controller on port 8098 of its own
  network, never `0.0.0.0`.

## Components

Each host runs one **host controller**, one **orchestrator** and one
**gateway**. Each bottle adds one **agent runtime**.

| Component | Runs as | Owns | Code |
|---|---|---|---|
| CLI | the user, on the host | prompts, pickers, secrets from the env. It talks only to the host controller | [`cli/`](../../bot_bottle/cli/) |
| Host controller | per-host daemon, as the user | launch, teardown, listing, tmux sessions, attach, obtaining and renewing [`credentials:`](credentials.md) credentials, the audit journal, the firehose, remote access, the host database `bot-bottle.db` | [`control/hostctl/`](../../bot_bottle/control/hostctl/) |
| Backend | library inside the host controller | building images and starting the agent and infra in containers or microVMs | [`backend/`](../../bot_bottle/backend/) |
| Orchestrator | per-host service in a container or microVM | the bottle registry, egress tokens (encrypted at rest), the supervise queue, the control-plane signing key. It is the only opener of its own database, `registry.db` | [`orchestrator/`](../../bot_bottle/orchestrator/) |
| Gateway | per-host service in a container or microVM | the egress proxy, git-gate, the supervise MCP server, the mitmproxy CA | [`gateway/`](../../bot_bottle/gateway/) |
| Agent runtime | one container or microVM per bottle | the model harness (claude, codex, pi) and the workspace | `contrib/<provider>/` |

The orchestrator and gateway are the **infra pair**. They start on first
launch, are adopted if already healthy, and keep running between bottles.
[backends.md](backends.md) says how each backend builds them.

### One orchestrator per environment

An environment ([install.md](install.md#environments)) runs exactly one
orchestrator. Each bring-up records which backend's orchestrator it is, and
its host URL, in the host database (`infra_state`).

A bring-up is `bot-bottle up` or a launch's implicit one
(`InfraService.ensure_running`). Everything that talks to "the orchestrator"
uses that record and never probes another backend's:

- credential refresh
- supervise requests and answers
- the console relay
- the running manifest view
- `status` and `doctor`

With none recorded, or the recorded one down, they say so and point at
`bot-bottle up`.

Bringing up a second backend's pair in the same environment is refused while
the recorded one still answers. Stop the first (`bot-bottle down --backend
<it>`) or use another environment.

`status` and `doctor` warn about other bot-bottle orchestrators answering at a
backend's well-known address, such as a leftover test run's. They say how to
remove them ([`control/client.py`](../../bot_bottle/control/client.py)).

### From the agent's side

Every backend builds the same shape. Each agent session runs in tmux, so it
outlives the terminal that started it and can have several viewers
([host-controller.md](host-controller.md#sessions)).

```
  host CLI ──► host controller ──► backend (launch / teardown)
                                       │
  ┌──────────── per host ──────────────┼──────────────────────────────────┐
  │                                    ▼                                  │
  │  ┌───────────────┐       ┌─────────────────────────┐                  │
  │  │ agent         │ HTTPS │ gateway                 │ HTTPS to         │
  │  │ (claude,      │──────►│  egress proxy (DLP,     │──► allowlisted   │
  │  │  codex, pi)   │       │   token injection)      │    hosts         │
  │  │               │  git  │  git-gate (gitleaks)    │ SSH push to      │
  │  │ env: proxy    │──────►│  supervise              │──► upstreams     │
  │  │ URLs only,    │       └────────────┬────────────┘                  │
  │  │ no real       │                    │ control network               │
  │  │ tokens        │       ┌────────────▼────────────┐                  │
  │  └───────────────┘       │ orchestrator            │                  │
  │   one per bottle;        │  registry, signing key, │                  │
  │   no route to the        │  approval queue         │                  │
  │   control plane          └─────────────────────────┘                  │
  └───────────────────────────────────────────────────────────────────────┘
```

Each backend confines the agent to that picture in its own way: a host-only
network plus a pf anchor, a TAP plus an nft table, or an `--internal` network.
The comparison is in [backends.md](backends.md#comparison).

## Launch

A launch goes from the CLI through the host controller to a running,
probed agent.

1. **CLI** resolves the agent, bottles, label and secrets. It sends a
   `LaunchRequest` to the host controller.
2. **Host controller** starts a launch job. The backend `prepare`s a plan: it
   validates the manifest and builds the egress, git-gate, supervise, env and
   workspace plans. The host controller then obtains the bottle's
   [`credentials:`](credentials.md) block into the plan.
3. **Backend** builds or loads the agent image and ensures the infra pair is
   up.
4. **Registration.** The launcher mints any git-gate deploy keys. It registers
   the bottle with the orchestrator (source IP, policy, egress tokens) and gets
   back a `bottle_id` and an identity token.
5. **Gateway provisioning.** The launcher provisions the bottle's git-gate
   repos and credentials into the gateway.
6. **Agent start.** The agent starts on its pinned source IP with
   `HTTP(S)_PROXY=http://<bottle_id>:<identity token>@<gateway>`, the gateway
   CA, and git-gate and supervise URLs. Real tokens stay in the orchestrator.
7. **Isolation probe.** From inside the agent, the launcher checks that the
   host and a public address are unreachable without the gateway. It refuses
   to continue if either is reachable. See [backends.md](backends.md).
8. **Session.** The agent runs in a tmux session on bot-bottle's own tmux
   server. The CLI attaches. Ctrl-] detaches and leaves it running.
9. **Teardown** on agent exit: deregister from the orchestrator, revoke
   deploy keys, remove the container or VM. The infra pair keeps running.

## Attribution

Each request is tied to a bottle by the pair **(source IP, identity token)**.
One gateway serves every bottle, so it needs that pair.

- The backend pins the agent's source IP, and the agent can't change it. On
  macos-container, an agent that can get root can
  ([backends](backends.md#agents-cant-reach-each-other)).
- The identity token is the password in the agent's proxy URL
  (`Proxy-Authorization: Basic`). For git-gate it is the
  `x-bot-bottle-identity` header.

Each gateway service resolves the pair through the orchestrator's
`POST /resolve` on every request, with no cache. An unknown pair or an
unreachable orchestrator fails closed.

The orchestrator's `reconcile` loop removes rows for bottles that are no
longer running. So a recycled IP can't inherit an old bottle's policy.

## Trust

Two signing domains keep services from minting each other's credentials
(PRD 0079, design repo).

| Domain | Key holder | Mints |
|---|---|---|
| `control-plane` | the orchestrator | `cli` and `gateway` tokens |
| `host-control` | the host controller | an `orchestrator` token for the orchestrator |

The orchestrator never gets the `host-control` key. So it can't forge a `cli`
token for the host controller that starts and stops it.

Roles, routes and env vars are in [runtime-contract.md](runtime-contract.md).

## State

Where each kind of state lives, and what owns it.

| What | Where | Owner |
|---|---|---|
| User agents and bottles | `~/.bot-bottle/{agents,bottles}/`, versioned ([below](#versioned-user-files)) | user |
| Project agents and bottles | `<repo>/.bot-bottle/`, run only once trusted. Trust is kept in the host database ([projects.md](projects.md)) | repo |
| Host settings, forge connections, bottled agents and their sessions, audit forwarding cursors | `~/.bot-bottle/db/bot-bottle.db` ([below](#databases), [forge connections](#forge-connections), [bottled agents](#bottled-agents)) | host controller |
| The audit index | `~/.bot-bottle/db/index.db`, rebuilt from the journal ([below](#databases)) | host controller |
| Daily backups of `bot-bottle.db` | `~/.bot-bottle/db/backups/`, mode 0700, files 0600 ([checks and backups](host-controller.md#checks-and-backups)) | host controller |
| Registry, supervise queue, encrypted egress secrets, canary events | `registry.db` ([below](#databases)) | orchestrator |
| Current values of `agent_can_read` credentials | the orchestrator's memory, dropped when the bottle deregisters | orchestrator |
| What infra bring-up recorded: the environment's orchestrator (backend and host URL), each backend's infra settings, docker's subnet and ports | `bot-bottle.db`'s `infra_state`, written by each bring-up | host controller |
| Host secrets: route tokens, logins, model keys, forge tokens, `secret:NAME` values | `~/.bot-bottle/secrets`, mode 0600 ([secrets.md](secrets.md)) | user, and bot-bottle's own writes |
| An admin host's vault, its age key pair and the minter policy | `~/.bot-bottle/vault.age`, `age_key`, `age_key.pub` and `minter.yml` ([credentials.md](credentials.md)) | user: `bot-bottle vault` writes the vault and key, `minter.yml` is edited by hand |
| Signing keys | `~/.bot-bottle/<key file>`, mode 0600, pushed to the key holder | host |
| Gateway CA | `~/.bot-bottle/gateway-ca/`, mounted at mitmproxy's confdir (firecracker: `~/.bot-bottle/infra/gateway-ca/`, pushed into the gateway VM) | gateway |
| Audit journal | `~/.bot-bottle/audit/` | host controller |
| Audit record key, which encrypts the conversation records sent to the console | `~/.bot-bottle/audit.key`, mode 0600, never sent. Back it up: without it the sent records can't be read ([host-controller.md](host-controller.md#audit)) | host controller |
| Per-bottle files: compose files, env and prompt files, logs, the preserve marker, its manifest versions' documents (`manifest/vNNNN.yaml`; their log is in `bot-bottle.db`), git-gate's re-provisioning state ([git-gate.md](git-gate.md#re-provisioning-state), an [ADR 0020 exception](../decisions/0020-where-host-state-lives.md#exceptions)) | `~/.bot-bottle/state/<identity>/` | backend |
| Image and kernel caches, VM run dirs, firecracker's build store | `~/.cache/bot-bottle/`, and the runtime's own image store ([backends.md](backends.md#image-caches)). Only what can be downloaded or rebuilt | backend |

Paths are the live environment's. A named environment, picked by `BOT_BOTTLE_ENV`, keeps
the same layout under `~/.bot-bottle-envs/<name>/`. It prefixes its
containers, VMs, networks and volumes `bb-<name>-`, and shares the caches
([install.md](install.md#environments)).

The gateway keeps no durable per-bottle state. When it restarts, the launcher
re-provisions every running bottle: CA, git-gate repos and credentials, and
egress tokens (PRD 0081, design repo).

### Databases

Each database has one job and one writer
([ADR 0020](../decisions/0020-where-host-state-lives.md)).

| Database | Holds | Writer | Where |
|---|---|---|---|
| `bot-bottle.db` | the host's own state: settings (`bot_bottle_config`), forge connections (`forge_connections`, `forge_users`, `forge_keys`), trust records (`trust_records`), the console pairing and its link's state (`pairing`, `console_link`), trusted audit passkeys (`audit_passkeys`), bottled agents (`bottled_agents`) and their tmux sessions (`sessions`), each one's manifest versions and what it launched with (`run_manifest_versions`, `run_manifest_launches`), the remembered agent (`agent_prefs`), transcript copies' offsets (`transcript_runs`, `transcript_files`), snapshots (`snapshots`), isolation passes (`isolation_passes`), what infra bring-up recorded (`infra_state`), Firecracker workspace disks' owners (`workspace_disks`), what re-provisioning a bottle's git-gate needs (`git_gate_upstreams`, `git_gate_live_grants`, `git_gate_trailers`), the audit forwarder's and console push's cursors (`audit_forward_cursor`, `audit_push_cursors`, `audit_push_runs`), a library conflict pending on the console (`library_conflict`), library files held back from sync (`library_held`), the project checkouts the console lists (`project_checkouts`) and the console's project launches in their worktrees (`project_launches`) | host controller | `~/.bot-bottle/db/` |
| `index.db` | indexes derived from logs: the audit index (`audit_events`, `audit_index_cursor`) | host controller | `~/.bot-bottle/db/` |
| `registry.db` | the orchestrator's working state: the bottle registry, encrypted egress secrets, the supervise queue and its answers, canary events | orchestrator | docker: `~/.bot-bottle/registry/` (0700), the orchestrator's only mount. macOS: a container volume. Firecracker: the orchestrator VM's `/dev/vdb` volume, `~/.bot-bottle/infra/registry.ext4` |

- One helper opens every connection ([`lib/db_store.connect`](../../bot_bottle/lib/db_store.py)), in WAL mode
  with a 5 s busy timeout.
- Each writer migrates its database when it starts, without asking. It drops
  any table none of its stores' `TABLES` names, such as what an older version
  kept there, and then VACUUMs.
- A store that reads rows and writes from them does both in one
  `BEGIN IMMEDIATE` transaction ([`db_store.immediate`](../../bot_bottle/lib/db_store.py)).
- The CLI reads and changes host state through the host controller's API
  ([host-controller.md](host-controller.md#host-database)). Only
  `bot-bottle uninstall` and `host restore-db` touch the file itself.
- The host controller checks `bot-bottle.db` at start and keeps a daily
  backup ([checks and backups](host-controller.md#checks-and-backups)).
- `index.db` has no backup. A missing or damaged one is deleted and rebuilt
  from its log at start. A new derived index goes here, never in
  `bot-bottle.db` ([`index_db.py`](../../bot_bottle/control/hostctl/index_db.py)).
- Each store marks its tables portable, machine-specific or mixed (`TABLES`,
  and a mixed table's `COLUMNS`), for restoring host state onto another
  machine. Nothing reads the marks yet.
- No secret value is in `bot-bottle.db` or `index.db`. A row names a secret
  in the host secrets file (`secret:NAME`), as forge users and the pairing's
  console tokens do.

### Versioned user files

`~/.bot-bottle/` holds a git repo that tracks only `agents/` and `bottles/`
([`manifest/versions.py`](../../bot_bottle/manifest/versions.py), PRD 0103 in the design repo).

- bot-bottle commits its own writes.
- Hand edits are committed as "edited by hand" before a launch reads them.
- It refuses a commit holding a value from the secrets file.
- The launch audit event records the version (`bottle_versions`) and what
  ran, resolved (`manifest`; [host-controller.md](host-controller.md#audit)).
- `bot-bottle bottles history` and `revert` read and restore versions.
- `bottles migrate` ([`manifest/migrate.py`](../../bot_bottle/manifest/migrate.py)) rewrites an old-format bottle as
  forge grants, as a version.

### Forge connections

`bot-bottle.db` holds each forge this host connected, keyed by host
([`forge_connections.py`](../../bot_bottle/forge_connections.py)). `bot-bottle forge list` prints them.

| Table | Row |
|---|---|
| `forge_connections` | a forge's kind, URL, SSH address and pinned host key |
| `forge_users` | a user on it: its token's secret name (`secret:NAME`), the default flag, and GitHub's `app` and `transport` |
| `forge_keys` | a plain SSH server's keys: per repo path, or its default, the key file's path and fingerprint, never the key |

- Only `forge connect`, the console's connect and `forge remove` change them,
  through the host controller.
- Grants resolve through them, never through a bottle's description of the
  forge ([ADR 0019](../decisions/0019-forges-are-described-in-bottles-connected-on-hosts.md)).
- On a host whose account has an admin host, and that isn't it, the
  connections are the minter's: the tables aren't read, and a forge is
  connected on the admin host ([git-gate.md](git-gate.md#forges-on-the-minter)).

### Bottled agents

A bottled agent is a row of `bot-bottle.db`'s `bottled_agents`, with these
fields:

`identity`, `agent_name`, `cwd`, `copy_cwd`, `started_at`, `compose_project`,
`backend`, `label`, `color`, `bottle_names`, `origin`, `agent_id`, `parent`.

- The label is kept only here. Its session record points at the row by
  identity, so a rename changes one place.
- `parent` is the parent bottle's identity when launched via `launch-bottle`
  (PRD 0106), and empty otherwise.
- Once it runs, the row also holds how a restarted host controller finishes
  it ([host-controller.md](host-controller.md#after-a-daemon-restart)).
- Removing a bottled agent deletes its state dir, snapshots and rows
  (`bottled_agents`, `sessions`, `snapshots`, `run_manifest_*`) in one call
  to the host controller. Listings read the rows, never the directories.
- `cleanup` removes a bottled agent whose bottle isn't live, unless it's kept
  for resume. It also removes one that records no backend, and a state dir
  no row records, which nothing can resume.

## Other reference pages

Every reference page is listed in the [reference index](README.md).

## Source layout

### Layers

The orchestrator and gateway images copy only
[`contract/`](../../bot_bottle/contract/), [`lib/`](../../bot_bottle/lib/) and
their own package. So service code can't import host code, and a CLI change
doesn't rebuild them. [`image_inputs.py`](../../bot_bottle/image_inputs.py)
hashes the same paths.

[`bot_bottle/`](../../bot_bottle/) has four layers, enforced by
[`tests/unit/test_layering.py`](../../tests/unit/test_layering.py) (PRD 0087,
design repo).

| Layer | Packages | May import |
|---|---|---|
| contract | [`contract/`](../../bot_bottle/contract/) | stdlib, `contract` |
| lib | [`lib/`](../../bot_bottle/lib/) | stdlib, `lib` |
| services | [`orchestrator/`](../../bot_bottle/orchestrator/), [`gateway/`](../../bot_bottle/gateway/) | stdlib, their pinned deps, `contract`, `lib`, themselves |
| host | everything else | anything |

[`contract/`](../../bot_bottle/contract/) is the wire format between host and services. It is specified in
[runtime-contract.md](runtime-contract.md).

### Code map

| Package / module | Does |
|---|---|
| [`manifest/`](../../bot_bottle/manifest/) | loads agent and bottle Markdown files, resolves `extends:`, seals the bottle, project bottle and agent trust |
| [`agent_provider.py`](../../bot_bottle/agent_provider.py), [`contrib/`](../../bot_bottle/contrib/) | per-harness image, command, auth and egress routes |
| [`credentials.py`](../../bot_bottle/credentials.py), [`control/hostctl/cred_block.py`](../../bot_bottle/control/hostctl/cred_block.py), [`admin_host.py`](../../bot_bottle/admin_host.py), [`minter.py`](../../bot_bottle/minter.py) | the `credentials:` block's sources, minting at launch, an admin host's vault and minter |
| [`egress/`](../../bot_bottle/egress/), [`git_gate/`](../../bot_bottle/git_gate/), [`supervisor/`](../../bot_bottle/supervisor/) | host-side plans for each gateway service, built from the sealed bottle |
| [`backend/base.py`](../../bot_bottle/backend/base.py) | `BottleBackend`: `prepare` → `launch` → `provision` → teardown |
| [`backend/launch_common.py`](../../bot_bottle/backend/launch_common.py), [`provision_gateway.py`](../../bot_bottle/backend/provision_gateway.py), [`gateway_attach.py`](../../bot_bottle/backend/gateway_attach.py) | launch steps every backend shares |
| `backend/{docker,firecracker,macos_container}/` | per-backend launch, infra, cleanup, freeze |
| [`control/`](../../bot_bottle/control/) | host side of the control plane: orchestrator client and lifecycle, registration, git-gate render, CA rotation |
| [`control/hostctl/`](../../bot_bottle/control/hostctl/) | the host controller daemon |
| [`contract/`](../../bot_bottle/contract/) | routes, token roles, shared constants, the YAML subset parser |
| [`orchestrator/`](../../bot_bottle/orchestrator/) | FastAPI control plane and its SQLite stores |
| [`gateway/`](../../bot_bottle/gateway/) | mitmproxy addon, git smart-HTTP server, supervise server, bootstrap |
| [`lib/`](../../bot_bottle/lib/) | stdlib-only helpers shared by host and services |
