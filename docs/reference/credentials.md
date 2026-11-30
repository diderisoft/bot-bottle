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
  gh-token: {source: secret, secret: GH_PAT}
  aws-dev: {source: aws_role, role_arn: "arn:aws:iam::123456789012:role/dev"}
  gitea-pat: {source: secret, secret: GITEA_PAT}
  app-deploy:
    source: gitea_deploy_key
    api_url: https://git.example.com/api/v1
    token: "@gitea-pat"
    repo: acme/app
    read_only: false

env:
  GH_TOKEN: "@gh-token"

egress:
  routes:
    - host: api.github.com
      auth: {type: bearer, value: "@gh-token"}
    - host: s3.us-east-1.amazonaws.com
      auth: {type: aws-sigv4, keys: "@aws-dev"}

git_gate:
  repos:
    app:
      url: ssh://git@git.example.com:2222/acme/app.git
      key: "@app-deploy"
      host_key: ssh-ed25519 AAAA...
```

The agent's `GH_TOKEN` is the string `@gh-token`, a placeholder. The gateway
puts the real token on `api.github.com`. Quote every `@label`, since YAML
reserves a leading `@`.

| Field | Means |
|---|---|
| label (the key) | kebab-case: `a-z`, `0-9` and `-`, starting with a letter |
| `source` | how it's made. Required. See [Sources](#sources). |
| `kind` | what it is: `token`, `aws` or `ssh-key`. Usually implied by the source. |
| `agent_can_read` | `true` lets the agent fetch the real value. See [Readable credentials](#readable-credentials). |
| anything else | the source's settings. Unknown ones fail at load. |

## Kinds

| Kind | Fields | Used by |
|---|---|---|
| `token` | `token` | `env:`, and route `auth` of `type: bearer`, `token` or `header` |
| `aws` | `access_key_id`, `secret_access_key`, optional `session_token` | route `auth` of `type: aws-sigv4` ([gateway.md](gateway.md#aws-sigv4-re-signing)) |
| `ssh-key` | `private_key`, `public_key` | a git-gate repo's `key:` |

A source that makes one kind implies it. `file` implies `ssh-key`, and
`secret` defaults to `token`. Naming a kind the source can't make fails at
load.

## Sources

| Source | Kinds | Settings | Project bottles | Lifetime |
|---|---|---|---|---|
| `secret` | `token`, `aws`, `ssh-key` | see below | allowed | doesn't expire |
| `host_login` | `token` | `harness` (required) | host only | until the host login expires, renewed |
| `file` | `ssh-key`, `token` | `private_key_path`, optional `public_key_path` (ssh-key), or `path` (token) | host only | doesn't expire |
| `gitea_deploy_key` | `ssh-key` | `api_url`, `token`, `repo` (all required), `read_only` (default `true`) | allowed | until teardown, then revoked |
| `aws_profile` | `aws` | `profile` (required) | host only | the profile's, renewed |
| `aws_role` | `aws` | `role_arn` (required), `base`, `session_name`, `duration_seconds`, `external_id`, `region` | allowed | `duration_seconds`, renewed |
| `vault` | `token` | `label` | host only | read again every few minutes |

"Host only" sources spend something personal to the host, such as your login,
a key file or a whole AWS profile. A project's bottle (`./<name>`, the repo's)
naming one fails at load, as does one setting `agent_can_read`. A host bottle
it extends may use them, since the host's operator wrote it.

With `extends:`, credentials merge per label. The child's, or a later
parent's, wins.

`aws_profile` and `aws_role` were `profile` and `assume_role` until 0.1.24.
The old names still load, with a warning, and `bot-bottle bottles migrate
<name>` rewrites them.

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

### The other sources

| Source | What obtaining does |
|---|---|
| `host_login` | reads the harness's host login, as `login: host` does ([secrets.md](secrets.md#harness-logins)). A missing login fails the launch. |
| `file` | reads the file. `~` is expanded. A token is the trimmed content. The public key defaults to the private key's path plus `.pub`, and is empty when that file is missing. |
| `gitea_deploy_key` | makes an ed25519 key pair and registers the public half on `repo`, titled `bot-bottle:<bottle>:<label>`. Teardown deletes it. `token` is a Gitea token, usually `@label`. |
| `aws_profile` | runs `aws configure export-credentials --profile <profile> --format process` on the host, with a 30-second timeout. Needs the `aws` CLI. |
| `aws_role` | calls STS `AssumeRole`, signed with the stdlib. `base: "@label"` names the `aws` credential to call as, obtained or `secret`, at launch and at each renewal. A named base that's missing fails. With no `base`, `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` from the host controller's environment are used. |
| `vault` | asks the [minter](#the-minter) for its policy entry `label` (default: this credential's label). Works only on the [admin host](#admin-host). |

`aws_role` defaults: `session_name` is the label with `-` as `_`,
`duration_seconds` is 3600 and `region` is `us-east-1`, the global endpoint.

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
whole credential. Other value forms in a setting (`secret:NAME`, `${VAR}`,
`?`) pass the load check but are delivered as written.

## Lifecycle

| When | What happens | Audited as |
|---|---|---|
| Launch | each credential is obtained, dependencies first. A failure fails the launch. | `credential.obtained` |
| Running | the renewer refreshes credentials before they expire | `credential.renewed`, `credential.renew_failed` |
| Host controller restart | adopted bottles' credentials are obtained again | |
| Teardown | each credential is retired. A Gitea deploy key is deleted. | `credential.retired` |

The trust prompt lists every credential not from `source: secret` as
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
`secret`, `file` and deploy-key values from launch. A `vault` credential
stands for 15 minutes (`VAULT_RECHECK`), so the renewer reads the vault again
about every 5. A rotated value reaches running bottles that way.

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

- those not from `source: secret` that fill an egress slot
- every `ssh-key` that backs a git-gate repo
- every readable credential, whose values the orchestrator holds in memory
  only. Obtaining them again gives them to it again, and later renewals push them too.
- every credential one of those names in a setting, such as a deploy key's
  Gitea token

## Readable credentials

```yaml
credentials:
  registry:
    source: file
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

The principal names who the credential acts as, such as `host_login:codex`,
`aws_profile:dev`, `file:<path>`, `gitea_deploy_key:<repo>` or `minter:<label>`.
`source: secret` credentials aren't obtained, so they aren't listed.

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
credentials:
  fly-token:
    source: vault:fly-token
    allow_hosts: ["*"]
    why: Fly.io deploy token
  gh-token:
    source: secret:GH_PAT
    allow_hosts: ["<this host's node id>"]
```

```yaml
# a host bottle on the admin host
credentials:
  fly:
    source: vault
    label: fly-token
egress:
  routes:
    - host: api.machines.dev
      auth: {type: bearer, value: "@fly"}
```

The policy says which credentials the minter issues and to whom. No command
edits it yet.

| Policy field | Means |
|---|---|
| label (the key) | kebab-case. A bottle's `source: vault` names it in `label:`. |
| `source` | `vault:<label>` reads the vault. `secret:<NAME>` reads the host secrets file. |
| `allow_hosts` | the hosts it may go to, by iroh node id (the console's host page shows it). `"*"` is any. A single string is one. |
| `settings` | kept and reported |
| `agent_can_read` | whether a bottle may set `agent_can_read` on it. A launch asking to read one the policy doesn't allow fails. |
| `why` | a note for people |

A `vault` credential is obtained on this host by reading the policy, checking
`allow_hosts` against this host's node id, then reading the source. The
bottle is on this host, so this host is the one asking. A host without a node
id (no `remote` extra) matches only `"*"`. The result is a `token` with no
expiry and principal `minter:<label>`. On any other host the launch fails,
saying this host isn't the admin host.

### What the console sees

On every connection to the console the host controller announces its role.

| Message | Sent | Carries |
|---|---|---|
| `admin_host_announce` | always | `admin: true` and the public key, or `admin: false` |
| `minter_policy_report` | on the admin host | each entry's label, source, settings, `allow_hosts` and `agent_can_read`, never a value |

The console marks the host as the admin host, or clears the role and its
reported policy from a host that no longer is one.

## Limits

- **The vault is local.** Only bottles on the admin host can use
  `source: vault`, so `allow_hosts` only ever sees the admin host's own node
  id. No host can ask another host's minter yet.
- **Readable credentials are in the orchestrator's memory only.** An
  orchestrator restart loses them until the next renewal, or a host
  controller restart, gives them again.
- A readable credential is the real value. The agent can send it to any host
  its bottle allows.
