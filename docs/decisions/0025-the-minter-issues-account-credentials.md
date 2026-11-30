# ADR 0025: The minter issues the account's credentials; hosts keep only their own

- **Status:** Accepted
- **Date:** 2026-11-30
- **Deciders:** didericis

Amends [ADR 0021](0021-forge-connections-belong-to-the-account.md).

## Context

A bottle's credentials come from two kinds of place, and the code didn't tell
them apart:

- **Things a person set up on their own machine:** the host's secrets file,
  its Claude or Codex login, its AWS CLI profile, key files on its disk.
- **The account's credentials:** API keys, an AWS identity that roles are
  assumed from, a Gitea token that deploy keys are made with, forge
  connections.

Every host carried the second kind too. A Gitea token was entered on each
host that needed it, and each host minted its own deploy keys and AWS role
keys from parents it held. So the most powerful credentials sat on every
agent host, and revoking a host meant rotating them.

ADR 0021 kept forge tokens off the console for good reasons: the console
would become a target holding every account's push access, and it can set a
secret but never read one. It left room for "an end-to-end encrypted vault,
which the console can't read" as a second source. It kept GitHub connections
on each host, because a refresh token rotates on every refresh, so two
holders of one authorization lock each other out.

The admin host's vault and minter (PRD 0135, design repo) are that source.

## Decision

**A credential is Host or Minted.**

| Kind | Comes from | In a bottle |
|---|---|---|
| Host | the agent's own host: its secrets file, its logins (Claude, Codex, the AWS CLI), files on it | `source: host` with `type: secret`, `login` or `file` |
| Minted | the account's minter, on the admin host, per bottle: stored values (API keys, static tokens), AWS role keys, Gitea deploy keys, forge connections | `source: minter` with `credential:`, a label in the minter's policy |

`source:` names only where a credential comes from. A host login's `tool:`
(`claude`, `codex`, `aws`) says which login it is.

Nothing else supplies a value: env entries typed at launch (`"?message"`) and
values from the launching shell (`secret:${VAR}`) go.

**The minter holds the parents, and hosts get only what's issued.** An agent
host asks the admin host's minter over a direct iroh connection. Each end is
authenticated by its node id, and the console is never in the path. The
minter checks the policy's `allow_hosts` (node ids) on every request and
every renewal, so a policy change stops issuing. For a deploy key, the agent
host makes the key pair and sends only the public half, so the private key
never leaves it.

**Forge connections move to the minter.** The minter is the one carrier of
each connection. git-gate takes a launch's deploy keys, and GitHub's
short-lived access token, from it. As the only holder of a GitHub refresh
token, the minter can refresh it, which removes 0021's reason for keeping
GitHub on each host. The console keeps what 0021 gave it: connection
metadata, never a token.

**Harness logins stay on hosts.** A Claude or Codex subscription login isn't
minted. One access token used at once from many hosts looks like a shared or
stolen credential to the provider, and subscription terms are for one
person's use. bot-bottle still never spends a login's refresh token. Shared
model access goes through API keys, which are minted like any stored value.

Everything else in 0021 stands: connections are the account's, and every
runnable bottle declares the forge of each grant.

## Consequences

- An agent host holds no account credential. A compromised one can leak at
  most what it was issued: a one-hour role key, one repo's deploy key, the
  API keys its bottles use. Never the parents.
- Revoking a host is a policy edit on the admin host, not a rotation.
- An account needs an admin host for minted credentials. A single machine is
  its own.
- Agent hosts depend on reaching the admin host at launch and at each
  renewal. A bottle whose minted credential can't be renewed loses it at
  expiry.
- Bottles that use `aws_role` or `gitea_deploy_key` directly move to the
  minter's policy. Those sources warn for one release, then fail.

## Links

- [ADR 0021](0021-forge-connections-belong-to-the-account.md), amended here;
  [ADR 0012](0012-github-app-user-tokens.md) (GitHub App user tokens);
  [ADR 0007](0007-remote-access-terminates-in-host-controller.md) (remote
  access over iroh).
- [credentials.md](../reference/credentials.md),
  [git-gate.md](../reference/git-gate.md).
- PRD 0135 (design repo): the vault, the minter and the admin host.
