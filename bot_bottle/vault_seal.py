"""A vault value sealed in the browser to the admin host (ADR 0025).

The console never sees a vault value: the browser seals it to the admin
host's public key (`admin_host.age_public_key`, X25519, which the host
announces), and only the admin host can open it. The scheme uses what
WebCrypto has:

  ephemeral X25519 key pair; shared = X25519(ephemeral, admin public key)
  key   = HKDF-SHA256(shared, salt = ephemeral public || admin public,
                      info = "bot-bottle vault seal v1", 32 bytes)
  box   = AES-256-GCM(key, 12-byte random nonce, value,
                      aad = "bot-bottle vault seal v1|" + label)
  sealed = base64url(ephemeral public (32) || nonce (12) || box)

The label is bound, so a value sealed for one label can't be stored as
another's.
"""

from __future__ import annotations

import base64
import os

INFO = b"bot-bottle vault seal v1"
MAX_SEALED = 64 * 1024


class SealError(ValueError):
    """A sealed value that can't be opened; the message is shown."""


def _aad(label: str) -> bytes:
    return INFO + b"|" + label.encode()


def _key(shared: bytes, eph_pub: bytes, admin_pub: bytes) -> bytes:
    # pylint: disable=import-outside-toplevel
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=eph_pub + admin_pub,
                info=INFO).derive(shared)


def seal(value: str, label: str, admin_public: bytes) -> str:
    """`value` sealed for `label` to `admin_public` (what the browser does)."""
    # pylint: disable=import-outside-toplevel
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey, X25519PublicKey)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    eph = X25519PrivateKey.generate()
    eph_pub = eph.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    shared = eph.exchange(X25519PublicKey.from_public_bytes(admin_public))
    nonce = os.urandom(12)
    box = AESGCM(_key(shared, eph_pub, admin_public)).encrypt(nonce, value.encode(),
                                                               _aad(label))
    return base64.urlsafe_b64encode(eph_pub + nonce + box).decode().rstrip("=")


def open_sealed(sealed: str, label: str, admin_private: bytes) -> str:
    """The value `sealed` holds for `label`, opened with the admin host's
    private key. SealError when it isn't one, or not for this host or label."""
    # pylint: disable=import-outside-toplevel
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import (
        X25519PrivateKey, X25519PublicKey)
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    if not sealed or len(sealed) > MAX_SEALED:
        raise SealError("not a sealed value")
    try:
        raw = base64.urlsafe_b64decode(sealed + "=" * (-len(sealed) % 4))
    except ValueError as e:
        raise SealError("not a sealed value") from e
    if len(raw) < 32 + 12 + 16:
        raise SealError("not a sealed value")
    eph_pub, nonce, box = raw[:32], raw[32:44], raw[44:]
    me = X25519PrivateKey.from_private_bytes(admin_private)
    admin_pub = me.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    try:
        shared = me.exchange(X25519PublicKey.from_public_bytes(eph_pub))
        value = AESGCM(_key(shared, eph_pub, admin_pub)).decrypt(nonce, box, _aad(label))
    except (InvalidTag, ValueError) as e:
        raise SealError("that value wasn't sealed to this admin host for this label") from e
    return value.decode()


__all__ = ["INFO", "SealError", "open_sealed", "seal"]
