# Credentials

A bottle's `credentials:` block names each credential once, by a label. Env
entries, egress routes and git-gate repos then use it as `@label`. The host
controller obtains each one at launch, renews it before it expires and retires
it at teardown (PRD 0097).

Code is in `credentials.py` (the sources), `manifest/credentials.py` (the
block) and `control/hostctl/cred_block.py` and `credential_renewer.py` (the
lifecycle). Plain `secret:NAME` values are in [secrets.md](secrets.md).

## The block

```yaml
credentials:
  gh-token: {source: host, type: secret, secret: GH_PAT}
  claude:   {source: host, type: login, tool: claude}
  aws-dev:  {source: host, type: login, tool: aws, profile: dev}
  ssh-key:  {source: host, type: file, kind: ssh-key, private_key_path: ~/.ssh/id_ed25519}
  openai:   {source: minter, credential: openai-key}

env:
  GH_TOKEN: "@gh-token"

egress:
  routes:
    - host: api.github.com
      auth: {type: bearer, value: "@gh-token"}
    - host: s3.us-east-1.amazonaws.com
      auth: {type: aws-sigv4, keys: "@aws-dev"}
    - host: api.openai.com
      auth: {type: bearer, value: "@openai"}

git_gate:
  repos:
    app:
      url: ssh://git@git.example.com:2222/acme/app.git
      key: "@ssh-key"
      host_key: ssh-ed25519 AAAA...
```

The agent's `GH_TOKEN` is the string `@gh-token`, a placeholder. The gateway
puts the real token on `api.github.com`. Quote every `@label`, since YAML
reserves a leading `@`.

| Field | Means |
|---|---|
| label (the key) | kebab-case: `a-z`, `0-9` and `-`, starting with a letter |
| `source` | where it comes from: `host` or `minter` ([ADR 0025](../decisions/0025-the-minter-issues-account-credentials.md)). Required. |
| `type` | for `source: host`: `secret`, `login` or `file`. Required. |
| `tool` | for `type: login`: `claude`, `codex` or `aws`. Required. |
| `credential` | for `source: minter`: a label in the [minter's policy](#the-minter). Required. |
| `kind` | what it is: `token`, `aws` or `ssh-key`. Only for `type: secret` and `type: file`, which can hold more than one. |
| `agent_can_read` | `true` lets the agent fetch the real value. See [Readable credentials](#readable-credentials). |
| anything else | the type's settings, below. Unknown ones fail at load. |

`kind` isn't `tool`: `kind: aws` is AWS keys, `tool: aws` is the AWS login.

## Kinds

| Kind | Fields | Used by |
|---|---|---|
| `token` | `token` | `env:`, and route `auth` of `type: bearer`, `token` or `header` |
| `aws` | `access_key_id`, `secret_access_key`, optional `session_token` | route `auth` of `type: aws-sigv4` ([gateway.md](gateway.md#aws-sigv4-re-signing)) |
| `ssh-key` | `private_key`, `public_key` | a git-gate repo's `key:` |

A login's kind follows from its tool: a token for `claude` and `codex`, AWS
keys for `aws`. A `secret` defaults to `token`, a `file` to `ssh-key`, and a
minter credential is a token.

## Host credentials

`source: host` is something set up on the host the agent runs on.

| Type | Kinds | Settings | Project bottles | Lifetime |
|---|---|---|---|---|
| `secret` | `token`, `aws`, `ssh-key` | see below | allowed | doesn't expire |
| `login`, `tool: claude` or `codex` | `token` | none | host only | the login's, renewed |
| `login`, `tool: aws` | `aws` | `profile` (default `default`) | host only | the profile's, renewed |
| `file` | `ssh-key`, `token` | `private_key_path`, optional `public_key_path` (ssh-key), or `path` (token) | host only | doesn't expire |

"Host only" types spend something personal to the host: your login, a key
file, a whole AWS profile. A project's bottle (`./<name>`, the repo's) naming
one fails at load, as does one setting `agent_can_read`. A host bottle it
extends may use them, since the host's operator wrote it.

With `extends:`, credentials merge per label. The child's, or a later
parent's, wins.

### `secret`

Each setting is a bare secrets-file name, not `secret:NAME`.

| Kind | Settings |
|---|---|
| `token` | `secret: NAME` |
| `aws` | `access_key_id: NAME`, `secret_access_key: NAME`, optional `session_token: NAME` |
| `ssh-key` | `private_key: NAME`, `public_key: NAME` |

A `token` or `aws` credential behaves exactly as a route's
`auth.value: secret:NAME`. It isn't obtained. The gateway's token is read from
the secrets file as for any route ([secrets.md](secrets.md#route-tokens)).

### What obtaining does

| Type | Obtaining |
|---|---|
| `login`, `claude` or `codex` | reads the host's login for that harness, as `login: host` does ([secrets.md](secrets.md#harness-logins)). A missing login fails the launch. |
| `login`, `aws` | runs `aws configure export-credentials --profile <profile> --format process` on the host, with a 30-second timeout. Needs the `aws` CLI. |
| `file` | reads the file. `~` is expanded. A token is the trimmed content. The public key defaults to the private key's path plus `.pub`, and is empty when that file is missing. |

## Minter credentials

`source: minter` names a credential the account's [minter](#the-minter)
issues, by its label in the minter's policy. The policy says what it is.

| Setting | Project bottles | Lifetime |
|---|---|---|
| `credential` | if its policy entry has `project_bottles: true` | its lease's, renewed |

The admin host asks its own minter. Every other host asks the admin host's
over iroh. It knows which node that is from the console, pinned on first use
([the minter link](host-controller.md#the-minter-link)). A minter that can't
be reached fails a launch, saying why.

### Leases

Each issue is a lease: which host (by node id) and bottle has which
credential, until when. It's kept in the admin host's database
(`minter_leases`), never with a value.

- A lease lasts 30 minutes from its issue or last renewal.
- Every request is checked against the policy as it stands: `allow_hosts`,
  and `project_bottles` for a project bottle. A policy edit stops renewal.
- Every minute the admin host retires leases that ran out, and ones the
  policy no longer allows. Retiring revokes what the lease made, where that
  can be revoked.
- A bottle's teardown retires its leases at once.

Per host, the minter answers at most 60 requests a minute (a burst of 20) and
10 failed ones, and keeps at most 500 live leases. Past a limit it answers
`rate_limited`, with how long to wait. The protocol is
`contract/minter_link.py`.

## Minted credentials

The minter can make a credential per bottle, rather than hand out a stored
value: a policy entry says `mint:` in place of `source:` (see
[the minter](#the-minter)). The bottle names it as any minter credential, with
the `kind` it makes:

```yaml
credentials:
  aws:  {source: minter, credential: deploy-aws, kind: aws}
  repo: {source: minter, credential: repo-key, kind: ssh-key}
```

| `mint` | Kind | Settings | Made |
|---|---|---|---|
| `aws_role` | `aws` | `role_arn` (required); `access_key_id`, `secret_access_key` (required) and `session_token`, each `vault:<label>` or `secret:<NAME>`; `session_name`, `duration_seconds`, `external_id`, `region` | STS `AssumeRole` into `role_arn`, as the base keys the minter holds. Made again at each renewal; the keys run out on their own. |
| `gitea_deploy_key` | `ssh-key` | `repo`, `api_url`, `token` (a `vault:` or `secret:` reference; all required); `read_only` (default `true`) | the agent host makes an ed25519 key pair and sends only its public half. The minter registers it on `repo`, titled `bot-bottle:<bottle>:<label>`, and deletes it when the lease ends. |

- The bottle's `kind` must be what the minter makes: another fails, as the
  bottle would route it wrongly.
- Defaults: `session_name` is the label with `-` as `_`, `duration_seconds` is
  3600, and `region` is `us-east-1`.
- A deploy key's private half never leaves the agent host. Renewing extends
  its lease and leaves the key as it is.
- A key the minter couldn't delete stays on its lease, run out, and the next
  sweep tries again.

### Made on the agent host (deprecated)

Before 0.1.26 a bottle named these directly, and the agent host made them.
They still work, with a warning, for one release:

| Source | Kinds | Settings | Lifetime |
|---|---|---|---|
| `aws_role` | `aws` | `role_arn` (required), `base`, `session_name`, `duration_seconds`, `external_id`, `region` | `duration_seconds`, renewed |
| `gitea_deploy_key` | `ssh-key` | `api_url`, `token`, `repo` (all required), `read_only` (default `true`) | until teardown, then revoked |

`base: "@label"` names the `aws` credential to call STS as. A named base that's
missing fails. With no `base`, `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY`
from the host controller's environment are used. To move one, put it in the
admin host's `minter.yml` as `mint:` and name it `source: minter`.

## Old source names

These load, with a warning naming the current form, and `bot-bottle bottles
migrate <name>` rewrites them:

| Before | Now |
|---|---|
| `source: secret` | `source: host, type: secret` |
| `source: host_login, harness: H` | `source: host, type: login, tool: H` |
| `source: aws_profile` (`profile` before 0.1.25) | `source: host, type: login, tool: aws` |
| `source: file` | `source: host, type: file` |
| `source: vault, label: L` | `source: minter, credential: L` |
| `source: assume_role` | `source: aws_role` |

### User sources

A file `~/.bot-bottle/contrib/<name>/credential_provider.py` that defines a
`CredentialProvider` subclass adds a source. One with a built-in's `source`
name replaces the built-in. Its settings aren't checked at load. A plugin that
fails to load is logged and skipped.

A source implements `obtain()`, which returns a `LiveCredential`. One
written before 0.1.26 implements `mint()` and uses `MintedCredential`. That
still works, with a warning.

## `@label` references

```yaml
env:
  OPENAI_API_KEY: "@openai"
```

| Where | Takes kind | The agent holds |
|---|---|---|
| an `env:` value | `token` | the string `@label` |
| route `auth.value`, `type: bearer`, `token` or `header` | `token` | nothing |
| route `auth.keys`, `type: aws-sigv4` | `aws` | placeholder AWS keys |
| a git-gate repo's `key:` | `ssh-key` | nothing |
| another credential's setting | any | nothing |

These fail at load:

- a label not declared in `credentials:`
- a reference to the wrong kind
- an `env:` reference with no route or git-gate key using the same label. Its placeholder would never be swapped.
- references between credentials that form a cycle
- `@` followed by anything but a valid label

`@@` at the start of a value is a literal `@`. So `@@home` is delivered as
`@home`.

A credential's settings may use `@label` in any order. Minting follows the
dependencies. A `token` reference becomes the token's value. A multi-field
reference stays `@label`, for a source such as `aws_role` that reads the
whole credential. Other value forms in a setting (`secret:NAME`, `${VAR}`)
pass the load check but are delivered as written. `?` and `secret:${VAR}`
are refused, as everywhere ([secrets.md](secrets.md#values-supplied-at-launch)).

## Lifecycle

| When | What happens | Audited as |
|---|---|---|
| Launch | each credential is obtained, dependencies first. A failure fails the launch. | `credential.obtained` |
| Running | the renewer refreshes credentials before they expire | `credential.renewed`, `credential.renew_failed` |
| Host controller restart | adopted bottles' credentials are obtained again | |
| Teardown | each credential is retired. A Gitea deploy key is deleted. | `credential.retired` |

The trust prompt lists every credential but a host secret (`type: secret`) as
`cred <label> from <where>`. The audit events carry label, kind, source and
principal, never a value.

### Where obtained values go

| Kind | Goes to |
|---|---|
| `token` | the orchestrator, as an egress token the gateway injects |
| `aws` | the orchestrator, as three egress tokens (`_AKID`, `_SECRET`, `_SESSION`) for re-signing |
| `ssh-key` | git-gate, written as the repo's key file |

The orchestrator encrypts them like every other egress token
([secrets.md](secrets.md#where-each-value-goes)).

### Renewal

The renewer checks every 60 seconds. It renews a credential with an expiry
when the time left is at most the larger of 10 minutes and 20% of its
lifetime.

| Constant | Value |
|---|---|
| `RENEW_CHECK_SECONDS` | 60 |
| `MIN_RENEW_BEFORE` | 10 minutes |
| `RENEW_BEFORE_FRACTION` | 0.20 |

A credential without an expiry is never renewed. So a running bottle keeps
secrets, files and deploy keys from launch. A minter credential lasts as long
as its [lease](#leases), 30 minutes, so the renewer asks again about every 20.
A rotated value reaches running bottles that way.

- A renewed credential's fields reach the orchestrator in one update,
  `POST /bottles/<id>/secrets`. The gateway never sees half an old credential
  and half a new one.
- A field the fresh credential lacks, such as an AWS session token, is cleared.
- A failure is logged once per distinct message and audited. The other
  credentials still renew.

### After a host controller restart

The host controller obtains again each adopted bottle's credentials from the host
secrets file and pushes them to the same egress slots. `@label` settings are
resolved as at launch. It rewrites git-gate key files at mode 0600, then
registers them for renewal.

A Gitea deploy key is made again: the old one's private half went with the
restart. Gitea refuses a second key of the same title, so the old key, titled
`bot-bottle:<bottle>:<label>`, is deleted first.

The adoption record keeps each credential's label, source, kind, settings,
egress slots, repo names and `agent_can_read`, never a value. Only
credentials that need a live value are kept:

- those not a host secret that fill an egress slot
- every `ssh-key` that backs a git-gate repo
- every readable credential, whose values the orchestrator holds in memory
  only. Obtaining them again gives them to it again, and later renewals push them too.
- every credential one of those names in a setting, such as a deploy key's
  Gitea token

## Readable credentials

```yaml
credentials:
  registry:
    source: host
    type: file
    kind: token
    path: ~/.config/registry-token
    agent_can_read: true
```

```sh
bb-credential get registry
```

`agent_can_read: true` lets the agent fetch the real value. The launch warns
that it will be readable inside the bottle.

| Command | Prints |
|---|---|
| `bb-credential get <label> [field]` | one field, by default the first |
| `bb-credential aws <label>` | `credential_process` JSON for the AWS CLI and SDKs |
| `bb-credential git get` | a git credential helper answer. The label is the request's `username`, else `BB_CRED_LABEL`. |
| `bb-credential k8s <label>` | an `ExecCredential` for `kubectl` |
| `docker-credential-bb get` | a Docker credential helper answer, for the label in `BB_CRED_LABEL` |

`bb-credential` is in the Claude, Codex and pi images. It exits 1 when the
credential is missing or not readable, and 2 on a usage error.

### How a fetch works

1. The host controller pushes the values to the orchestrator at launch and
   after each renewal. The orchestrator keeps them in memory only.
2. `bb-credential` calls `GET /bb-credential/<label>` on the gateway's
   supervise port (9100), with the identity token from its proxy settings.
3. The gateway asks the orchestrator, which attributes the caller by source
   IP and identity token. A bottle can read only its own credentials.
4. The gateway records `credential.fetched`, best effort.

The values are dropped when the bottle deregisters.

## Credential status

The console's `credential_status` query lists a running bottle's obtained
credentials, never their values.

| Field | Example |
|---|---|
| `label` | `aws-dev` |
| `kind` | `aws` |
| `principal` | `aws_role:arn:aws:iam::123456789012:role/dev` |
| `expires_at` | an ISO 8601 time, or none |
| `agent_can_read` | `false` |
| `source` | `host` or `minter` |
| `renewal_failing` | why its last renewal failed, or none |

The principal names who the credential acts as, such as `host_login:codex`,
`aws_profile:dev`, `file:<path>`, `gitea_deploy_key:<repo>` or `minter:<label>`.
Host secrets (`type: secret`) aren't obtained, so they aren't listed.

## Admin host

An admin host is the host that holds the age key. It keeps a vault of
secrets and runs the minter, which issues them to bottles (PRD 0135).

```sh
bot-bottle vault init
bot-bottle vault add fly-token          # asks for the value, unechoed
op read op://ci/fly | bot-bottle vault add fly-token
bot-bottle vault rotate fly-token
bot-bottle vault delete fly-token
bot-bottle vault list                   # labels and dates, no values
```

`add` and `rotate` read the value from a prompt that doesn't echo, or from
stdin when it isn't a terminal. One trailing newline is dropped. A value
given as an argument is refused, since it would show in `ps` and your shell
history.

| Command | Does | Fails when |
|---|---|---|
| `init` | makes the key pair. The vault file appears on the first `add`. | a key already exists |
| `add <label>` | stores a new value | the label exists, or isn't kebab-case |
| `rotate <label>` | replaces the value and records when | the label doesn't exist |
| `delete <label>` | removes it | the label doesn't exist |
| `list` | prints each label with its created and rotated dates | |

The vault needs the `cryptography` package, from the `remote` extra
(`bot-bottle[remote]`).

### Files

| File | Holds | Written |
|---|---|---|
| `~/.bot-bottle/age_key` | the private key: 32 random bytes, hex | once, at mode 0600, created exclusively. It is never written over an existing key or through a symlink. |
| `~/.bot-bottle/age_key.pub` | its X25519 public key, hex | beside it, at the default mode |
| `~/.bot-bottle/vault.age` | the encrypted entries | atomically: a new 0600 file, synced, then renamed over the old one |
| `~/.bot-bottle/minter.yml` | the [minter policy](#the-minter) | by you. bot-bottle's own writes are atomic, at mode 0600. |

`vault.age` is a 4-byte header, a 12-byte random nonce and the ChaCha20-Poly1305
ciphertext of a JSON map. The key is HMAC-SHA256 of the private key over
`bot-bottle vault key v1`. The files are named for age but aren't in age's
format.

Each entry keeps its value and its `created` and `rotated` times.

### The minter

```yaml
# ~/.bot-bottle/minter.yml
hosts:
  delos: <delos's node id>
credentials:
  fly-token:
    source: vault:fly-token
    allow_hosts: ["*"]
    why: Fly.io deploy token
  gh-token:
    source: secret:GH_PAT
    allow_hosts: [delos]
  deploy-aws:
    mint: aws_role
    settings:
      role_arn: arn:aws:iam::123456789012:role/deploy
      access_key_id: vault:aws-id
      secret_access_key: vault:aws-secret
    allow_hosts: ["*"]
```

```yaml
# a host bottle on the admin host
credentials:
  fly:
    source: minter
    credential: fly-token
egress:
  routes:
    - host: api.machines.dev
      auth: {type: bearer, value: "@fly"}
```

The policy says which credentials the minter issues and to whom. Edit it on
the admin host with `bot-bottle minter`, or by hand:

| Command | Does |
|---|---|
| `bot-bottle minter` | prints this host's node id, and which node it trusts as the minter |
| `bot-bottle minter host add <name> <node-id>` | names one of the account's hosts. Run `bot-bottle minter` on that host for its node id. |
| `bot-bottle minter host remove <name>` | forgets it, once no entry names it |
| `bot-bottle minter add <label> --source vault:<l>` | a stored value (`secret:<NAME>` too). `--allow HOST` (repeat; default `*`), `--project-bottles`, `--agent-can-read`, `--why TEXT` |
| `bot-bottle minter add <label> --mint aws_role --set role_arn=... --set access_key_id=vault:...` | a [minted credential](#minted-credentials) and its settings |
| `bot-bottle minter edit <label> ...` | the same options; `--allow` replaces the list, `--unset KEY` drops a setting, `--no-project-bottles` |
| `bot-bottle minter list` | the credentials and hosts, never a value |
| `bot-bottle minter remove <label>` | drops it; its leases end at the next sweep |

The console's Minter page makes the same changes, and stores vault values,
a passkey per change ([host-controller.md](host-controller.md#changing-the-minter-from-the-console)).
It also makes a host the account's admin host, its one minter, moving
everything from the old one, with one passkey prompt
([host-controller.md](host-controller.md#making-a-host-the-minter)).

On one machine, the admin host is also where the bottles run: `bot-bottle vault
init`, `bot-bottle vault add <label>`, `bot-bottle minter add <label> --source
vault:<label>`, and a bottle names it `source: minter`. No host needs naming.

A request from a node the minter doesn't know, one that isn't the admin host,
named in `hosts` or named by node id in an entry, is refused before anything
else: anyone can run an iroh node and dial the admin host.

| Policy field | Means |
|---|---|
| label (the key) | kebab-case. A bottle's `source: minter` names it in `credential:`. |
| `source` | a stored value, handed out as it is: `vault:<label>` reads the vault, `secret:<NAME>` the admin host's secrets file. |
| `mint` | in place of `source`: made per bottle, `aws_role` or `gitea_deploy_key` ([minted credentials](#minted-credentials)). |
| `hosts` (top level) | the account's other hosts, name to iroh node id |
| `allow_hosts` | the hosts it may go to: names from `hosts`, node ids, or `"*"` for the admin host and every named host (never any other node). A single string is one. |
| `settings` | a mint's settings; kept and reported |
| `agent_can_read` | whether a bottle may set `agent_can_read` on it. A launch asking to read one the policy doesn't allow fails. |
| `project_bottles` | `true` lets a project bottle (a repo's own) have it. Default `false`. |
| `why` | a note for people |

A request is checked against the policy as it stands: `allow_hosts` against
the asking host's node id (iroh authenticates it), and `project_bottles`. A
stored value is a `token` with principal `minter:<label>`. A host without a
node id (no `remote` extra) matches only `"*"`.

### What the console sees

On every connection to the console the host controller announces its role.

| Message | Sent | Carries |
|---|---|---|
| `admin_host_announce` | always | `admin: true` and the public key, or `admin: false` |
| `minter_policy_report` | on the admin host | each entry's label, source (`mint:<what>` for a minted one), `mint`, settings, `allow_hosts`, `agent_can_read` and `project_bottles`, never a value |

The console marks the host as the admin host, or clears the role and its
reported policy from a host that no longer is one.

## Limits

- **The minter is one host.** While the admin host is down or unreachable, no
  bottle can obtain a minter credential, and running bottles' renewals fail
  until their leases run out.
- **Readable credentials are in the orchestrator's memory only.** An
  orchestrator restart loses them until the next renewal, or a host
  controller restart, gives them again.
- A readable credential is the real value. The agent can send it to any host
  its bottle allows.
