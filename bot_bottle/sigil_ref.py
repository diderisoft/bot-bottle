"""Where a manifest value comes from: an env entry's value, a route's
`auth.value`, a credential setting, an agent's `login`.

  "${VAR}"                HOST_ENV: VAR from the launching process's env
  "secret:NAME"           STORED: NAME from the host secrets store; secret
  "@label"                CRED_REF: the minted value of credential `label`
  "@@"                    literal "@" (escape)
  anything else           LITERAL

Values supplied at launch went in 0.1.26 (ADR 0025): `?` / `?<message>` /
`secret:?<message>` (typed) and `secret:${VAR}` (the launching shell's) still
parse, as PROMPT and a secret HOST_ENV, so `problem` can say what replaces
them.

A secret is push-scanned, masked in transcripts and listed as a secret in the
trust prompt. Every non-literal value, secret or not, is kept out of argv,
files and logs. A literal can't start with "secret:"; that is always a
reference. Names starting with `HOST_PREFIX` (`BB_HOST_`) are bot-bottle's
own (console and forge tokens) and no manifest may name them. Imports nothing
from the manifest package, so the manifest can use it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

PROMPT = "prompt"
HOST_ENV = "host_env"
STORED = "stored"
CRED_REF = "cred_ref"
LITERAL = "literal"

SECRET_PREFIX = "secret:"
# Every secret bot-bottle writes for itself starts with this. No manifest
# value, route or env entry may read one: they'd reach the agent or egress.
HOST_PREFIX = "BB_HOST_"
STORED_PREFIX = SECRET_PREFIX
_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_HOST_ENV_RE = re.compile(r"^\$\{([A-Za-z_][A-Za-z0-9_]*)\}$")
_CRED_LABEL_RE = re.compile(r"^@([a-z][a-z0-9-]*)$")
# A name that looks like it holds a secret, for the loader's warning.
_SECRET_LOOKING_RE = re.compile(
    r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|PAT|CREDENTIALS?)$", re.IGNORECASE)


@dataclass(frozen=True)
class Ref:
    """A parsed value: its `kind`, whether it is `secret`, and its `name`
    (the store's NAME, the env's VAR, or the credential label) or prompt
    `message`."""

    kind: str
    secret: bool = False
    name: str = ""
    message: str = ""


def parse(raw: str) -> Ref:
    """`raw` as a `Ref` (unchecked; see `problem`)."""
    # @@ is a literal @; @label is a credential reference.
    if raw.startswith("@"):
        if raw.startswith("@@"):
            return Ref(LITERAL)
        m = _CRED_LABEL_RE.match(raw)
        if m:
            return Ref(CRED_REF, name=m.group(1))
        # @ but not a valid label — problem() reports the error.
        return Ref(LITERAL)
    secret = raw.startswith(SECRET_PREFIX)
    rest = raw[len(SECRET_PREFIX):] if secret else raw
    if rest.startswith("?"):
        return Ref(PROMPT, secret, message=rest[1:])
    m = _HOST_ENV_RE.match(rest)
    if m:
        return Ref(HOST_ENV, secret, name=m.group(1))
    if secret:
        return Ref(STORED, True, name=rest)
    return Ref(LITERAL)


def kind(raw: str) -> str:
    """PROMPT, HOST_ENV, STORED, CRED_REF or LITERAL."""
    return parse(raw).kind


def is_secret(raw: str) -> bool:
    """Whether `raw` is marked secret (starts with "secret:")."""
    return raw.startswith(SECRET_PREFIX)


def is_cred_ref(raw: str) -> bool:
    """True if `raw` is an `@label` credential reference."""
    return parse(raw).kind == CRED_REF


def cred_label(raw: str) -> str:
    """The credential label if `raw` is `@label`, else ''."""
    ref = parse(raw)
    return ref.name if ref.kind == CRED_REF else ""


def prompt_message(raw: str) -> str:
    """A PROMPT value's message (after the "?"); "" means the default."""
    ref = parse(raw)
    return ref.message if ref.kind == PROMPT else ""


def host_var(raw: str) -> str:
    """A HOST_ENV value's variable name, else ""."""
    ref = parse(raw)
    return ref.name if ref.kind == HOST_ENV else ""


def stored_name(raw: str) -> str:
    """A STORED value's secret name (unchecked; see `problem`), else ""."""
    ref = parse(raw)
    return ref.name if ref.kind == STORED else ""


def is_name(name: str) -> bool:
    """Whether `name` is env-var shaped (`[A-Za-z_][A-Za-z0-9_]*`)."""
    return bool(_NAME_RE.match(name))


def secret_looking(name: str) -> bool:
    """Whether a variable's name says it holds a secret (ends in KEY, TOKEN,
    SECRET, PASSWORD, PASSWD, PAT or CREDENTIAL(S), any case)."""
    return bool(_SECRET_LOOKING_RE.search(name))


def is_reserved(name: str) -> bool:
    """Whether `name` is one of bot-bottle's own secrets (`BB_HOST_...`)."""
    return name.upper().startswith(HOST_PREFIX)


def reserved_problem(name: str) -> str:
    """Why a manifest can't name `name`, or "" when it can."""
    if is_reserved(name):
        return (f"{name} is reserved: names starting with {HOST_PREFIX} hold "
                "bot-bottle's own tokens, which no bottle or agent may read")
    return ""


def problem(raw: str) -> str:
    """Why `raw` isn't a usable value, or "" when it is.

    Catches: a "secret:" that names neither a prompt, an env var nor a valid
    secret name; a reference to a reserved name; a bare "@" or "@BadLabel"
    that isn't a valid credential reference."""
    # A leading @ that isn't @@ (escape) and doesn't match @label is an error.
    if raw.startswith("@") and not raw.startswith("@@") and not _CRED_LABEL_RE.match(raw):
        return (f"{raw!r}: '@' must be followed by a credential label "
                f"(a-z, 0-9, hyphen, starting with a letter), "
                f"or use '@@' for a literal '@'")
    ref = parse(raw)
    if ref.kind == PROMPT:
        return (f"{raw!r}: a value typed at launch ('?') was removed in 0.1.26 (ADR 0025): "
                "put NAME=<value> in ~/.bot-bottle/secrets and write secret:NAME, or name "
                "a credential (@label)")
    if ref.kind == HOST_ENV and ref.secret:
        return (f"{raw!r}: a secret from the launching shell was removed in 0.1.26 (ADR "
                f"0025): put {ref.name}=<value> in ~/.bot-bottle/secrets and write "
                f"secret:{ref.name}")
    if ref.kind == STORED and not is_name(ref.name):
        return (f"{raw!r} names no valid secret: write secret:NAME (NAME made of "
                "letters, digits and _, not starting with a digit)")
    if ref.kind in (STORED, HOST_ENV):
        return reserved_problem(ref.name)
    return ""


def source_label(raw: str) -> str:
    """Where the value comes from, for people: "asks", "env VAR",
    "secrets file NAME", "credential LABEL"; "" for a literal."""
    ref = parse(raw)
    if ref.kind == PROMPT:
        return "asks"
    if ref.kind == HOST_ENV:
        return f"env {ref.name}"
    if ref.kind == STORED:
        return f"secrets file {ref.name}"
    if ref.kind == CRED_REF:
        return f"credential {ref.name}"
    return ""


def literal(raw: str) -> str:
    """A LITERAL value as it's delivered: a leading `@@` becomes `@`.
    Any other value is returned unchanged."""
    return raw[1:] if raw.startswith("@@") else raw


def stored(name: str) -> str:
    """The value that reads `name` from the host secrets store."""
    return f"{SECRET_PREFIX}{name}"


__all__ = [
    "CRED_REF", "HOST_ENV", "HOST_PREFIX", "LITERAL", "PROMPT",
    "Ref", "SECRET_PREFIX", "STORED", "STORED_PREFIX",
    "cred_label", "host_var", "is_cred_ref", "is_name", "is_reserved",
    "is_secret", "kind", "literal", "parse", "problem", "prompt_message",
    "reserved_problem", "secret_looking", "source_label", "stored",
    "stored_name",
]
