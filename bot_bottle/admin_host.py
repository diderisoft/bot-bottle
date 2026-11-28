"""Admin host: age key pair, encrypted vault, admin role (PRD 0135).

An admin host is a designated bot-bottle host that runs the minter (credential
issuance) service and the architect. It is identified by the presence of an
age key pair in the bot-bottle root:

  ~/.bot-bottle/age_key         private key (32 random bytes, hex-encoded)
  ~/.bot-bottle/age_key.pub     public key (hex; derived from private key)

The vault (`~/.bot-bottle/vault.age`) holds base secrets as an encrypted JSON
dict. It is encrypted with ChaCha20Poly1305 using a key derived from the age
private key via HKDF-SHA256. Only the admin host (which holds age_key) can
read it.

Encryption requires the `cryptography` package (the `remote` extra). The
vault commands refuse to run without it.

Format of vault.age:
  12 bytes  nonce (random, per write)
  N bytes   ChaCha20Poly1305 ciphertext of utf-8 encoded JSON
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
from pathlib import Path
from typing import Any

_INFO = b"bot-bottle vault key v1"


class VaultError(ValueError):
    """Why a vault operation failed; the message is shown."""


class VaultKeyNotFound(VaultError):
    """The admin host's age key isn't present."""


# --- key pair ----------------------------------------------------------------


def _age_key_path(root: Path) -> Path:
    return root / "age_key"


def _age_pub_path(root: Path) -> Path:
    return root / "age_key.pub"


def _derive_vault_key(private_key_bytes: bytes) -> bytes:
    """32-byte symmetric vault key derived from the age private key."""
    return hmac.new(private_key_bytes, _INFO, hashlib.sha256).digest()


def is_admin_host(root: Path | None = None) -> bool:
    """True when this host has an age key (is designated as the admin host)."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    return _age_key_path(root).is_file()


def generate_age_key(root: Path) -> str:
    """Generate a new age key pair in `root`, returning the public key (hex).
    Raises VaultError if a key already exists."""
    private_path = _age_key_path(root)
    if private_path.is_file():
        raise VaultError(
            f"age key already exists at {private_path}; "
            "remove it manually to regenerate")
    private_bytes = os.urandom(32)
    public_bytes = _x25519_public(private_bytes)
    root.mkdir(parents=True, exist_ok=True)
    private_path.write_text(private_bytes.hex(), encoding="utf-8")
    private_path.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 0600
    pub_path = _age_pub_path(root)
    pub_path.write_text(public_bytes.hex(), encoding="utf-8")
    return public_bytes.hex()


def age_public_key(root: Path | None = None) -> str:
    """The admin host's public key (hex), or "" when not an admin host."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    pub = _age_pub_path(root)
    return pub.read_text(encoding="utf-8").strip() if pub.is_file() else ""


def _read_private_key(root: Path) -> bytes:
    path = _age_key_path(root)
    if not path.is_file():
        raise VaultKeyNotFound(
            f"age key not found at {path}; run 'bot-bottle vault init' first")
    return bytes.fromhex(path.read_text(encoding="utf-8").strip())


def _x25519_public(private_bytes: bytes) -> bytes:
    """Derive the X25519 public key from a 32-byte private key scalar."""
    # Use the cryptography library when available; fall back to a minimal
    # Curve25519 scalar multiplication using Python's built-in bignum.
    try:
        from cryptography.hazmat.primitives.asymmetric.x25519 import (  # pylint: disable=import-outside-toplevel
            X25519PrivateKey,
        )
        priv = X25519PrivateKey.from_private_bytes(private_bytes)
        return priv.public_key().public_bytes_raw()
    except ImportError:
        return _x25519_public_pure(private_bytes)


def _x25519_public_pure(k: bytes) -> bytes:
    """Pure-Python X25519 scalar base multiplication (rfc7748)."""
    P = (1 << 255) - 19
    A24 = 121665
    u = 9  # base point

    def clamp(k_int: int) -> int:
        k_int &= ~7
        k_int &= ~(128 << (8 * 31))
        k_int |= 64 << (8 * 31)
        return k_int

    def mul(k_int: int, u_in: int) -> int:
        x1, x2, z2, x3, z3 = u_in, 1, 0, u_in, 1
        swap = 0
        for t in range(254, -1, -1):
            k_t = (k_int >> t) & 1
            swap ^= k_t
            if swap:
                x2, x3 = x3, x2
                z2, z3 = z3, z2
            swap = k_t
            A = (x2 + z2) % P
            AA = A * A % P
            B = (x2 - z2) % P
            BB = B * B % P
            E = (AA - BB) % P
            C = (x3 + z3) % P
            D = (x3 - z3) % P
            DA = D * A % P
            CB = C * B % P
            x3 = pow(DA + CB, 2, P)
            z3 = x1 * pow(DA - CB, 2, P) % P
            x2 = AA * BB % P
            z2 = E * (AA + A24 * E) % P
        if swap:
            x2, x3 = x3, x2
            z2, z3 = z3, z2
        return x2 * pow(z2, P - 2, P) % P

    k_int = clamp(int.from_bytes(k, "little"))
    result = mul(k_int, u)
    return result.to_bytes(32, "little")


# --- vault -------------------------------------------------------------------

_VAULT_NONCE_LEN = 12
_VAULT_MAGIC = b"\xbbv1\x00"  # 4-byte magic, version=1


def _vault_path(root: Path) -> Path:
    return root / "vault.age"


def _encrypt_vault(vault_key: bytes, plaintext: bytes) -> bytes:
    """Encrypt `plaintext` → magic + nonce + ciphertext."""
    nonce = os.urandom(_VAULT_NONCE_LEN)
    try:
        from cryptography.hazmat.primitives.ciphers.aead import (  # pylint: disable=import-outside-toplevel
            ChaCha20Poly1305,
        )
        ciphertext = ChaCha20Poly1305(vault_key).encrypt(nonce, plaintext, None)
    except ImportError:
        raise VaultError(
            "the 'cryptography' package is required for vault operations; "
            "install it with: pip install bot-bottle[remote]") from None
    return _VAULT_MAGIC + nonce + ciphertext


def _decrypt_vault(vault_key: bytes, data: bytes) -> bytes:
    """Decrypt `data` → plaintext.  VaultError on bad data or key."""
    if not data.startswith(_VAULT_MAGIC):
        raise VaultError("vault.age: unrecognised format or corrupt file")
    nonce = data[4:4 + _VAULT_NONCE_LEN]
    ciphertext = data[4 + _VAULT_NONCE_LEN:]
    try:
        from cryptography.hazmat.primitives.ciphers.aead import (  # pylint: disable=import-outside-toplevel
            ChaCha20Poly1305,
        )
        return ChaCha20Poly1305(vault_key).decrypt(nonce, ciphertext, None)
    except ImportError:
        raise VaultError(
            "the 'cryptography' package is required for vault operations; "
            "install it with: pip install bot-bottle[remote]") from None
    except Exception as exc:
        raise VaultError("vault.age: decryption failed (wrong key or corrupt)") from exc


def _read_vault_data(root: Path) -> dict[str, Any]:
    path = _vault_path(root)
    if not path.is_file():
        return {}
    private = _read_private_key(root)
    vault_key = _derive_vault_key(private)
    plain = _decrypt_vault(vault_key, path.read_bytes())
    return json.loads(plain.decode("utf-8"))


def _write_vault_data(root: Path, data: dict[str, Any]) -> None:
    private = _read_private_key(root)
    vault_key = _derive_vault_key(private)
    path = _vault_path(root)
    plain = json.dumps(data, separators=(",", ":")).encode("utf-8")
    path.write_bytes(_encrypt_vault(vault_key, plain))
    path.chmod(stat.S_IRUSR | stat.S_IWUSR)  # 0600


# --- public vault API --------------------------------------------------------


def vault_add(label: str, value: str, root: Path | None = None) -> None:
    """Add a secret to the vault.  VaultError if the label already exists."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    if not _label_ok(label):
        raise VaultError(f"{label!r}: label must be lowercase letters, digits and hyphens")
    data = _read_vault_data(root)
    if label in data:
        raise VaultError(
            f"label {label!r} already exists; use 'vault rotate' to update it")
    data[label] = {"value": value, "created": _now_iso()}
    _write_vault_data(root, data)


def vault_rotate(label: str, new_value: str, root: Path | None = None) -> None:
    """Update a secret's value.  VaultError if the label doesn't exist."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    data = _read_vault_data(root)
    if label not in data:
        raise VaultError(f"label {label!r} not found; use 'vault add' to create it")
    data[label] = {**data[label], "value": new_value, "rotated": _now_iso()}
    _write_vault_data(root, data)


def vault_delete(label: str, root: Path | None = None) -> None:
    """Remove a secret from the vault.  VaultError if not found."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    data = _read_vault_data(root)
    if label not in data:
        raise VaultError(f"label {label!r} not found")
    del data[label]
    _write_vault_data(root, data)


def vault_list(root: Path | None = None) -> list[dict[str, str]]:
    """Labels, created dates, and rotation dates — no values."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    data = _read_vault_data(root)
    out = []
    for label, entry in sorted(data.items()):
        row: dict[str, str] = {"label": label, "created": str(entry.get("created", ""))}
        if "rotated" in entry:
            row["rotated"] = str(entry["rotated"])
        out.append(row)
    return out


def vault_get(label: str, root: Path | None = None) -> str:
    """The raw value for `label`.  Used by the minter at credential issue time."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    data = _read_vault_data(root)
    if label not in data:
        raise VaultError(f"vault secret {label!r} not found")
    return str(data[label]["value"])


# --- migration ---------------------------------------------------------------


def migrate_from_plaintext(secrets_path: Path, root: Path | None = None) -> int:
    """Read `secrets_path` (the old plaintext YAML secrets file) and add each
    entry to the vault.  Renames the plaintext file to `secrets.migrated`.
    Returns the number of entries migrated."""
    if root is None:
        from .paths import bot_bottle_root  # pylint: disable=import-outside-toplevel
        root = bot_bottle_root()
    if not secrets_path.is_file():
        return 0
    # pylint: disable=import-outside-toplevel
    from .contract.yaml_subset import parse_yaml_subset
    raw = parse_yaml_subset(secrets_path.read_text(encoding="utf-8"))
    entries = {k: v for k, v in raw.items() if isinstance(v, str)}
    count = 0
    for label, value in entries.items():
        if not _label_ok(label):
            continue
        try:
            vault_add(label, str(value), root)
            count += 1
        except VaultError:
            pass  # already exists, skip
    if count > 0:
        secrets_path.rename(secrets_path.with_suffix(".migrated"))
    return count


# --- helpers -----------------------------------------------------------------


def _label_ok(label: str) -> bool:
    import re  # pylint: disable=import-outside-toplevel
    return bool(re.match(r"^[a-z][a-z0-9-]*$", label))


def _now_iso() -> str:
    import datetime  # pylint: disable=import-outside-toplevel
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


__all__ = [
    "VaultError",
    "VaultKeyNotFound",
    "age_public_key",
    "generate_age_key",
    "is_admin_host",
    "migrate_from_plaintext",
    "vault_add",
    "vault_delete",
    "vault_get",
    "vault_list",
    "vault_rotate",
]
