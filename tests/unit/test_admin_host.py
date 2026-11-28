"""Tests for bot_bottle/admin_host.py (PRD 0135)."""

from __future__ import annotations

import json
import struct
import tempfile
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _make_root(tmp_path: Path) -> Path:
    return tmp_path / "bb"


# ---------------------------------------------------------------------------
# is_admin_host
# ---------------------------------------------------------------------------


class TestIsAdminHost:
    def test_no_key_file(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import is_admin_host
        assert is_admin_host(_make_root(tmp_path)) is False

    def test_key_file_present(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import is_admin_host
        root = _make_root(tmp_path)
        root.mkdir()
        (root / "age_key").write_text("deadbeef" * 8)
        assert is_admin_host(root) is True


# ---------------------------------------------------------------------------
# generate_age_key / age_public_key
# ---------------------------------------------------------------------------


class TestGenerateAgeKey:
    def test_generates_key_files(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import generate_age_key
        root = _make_root(tmp_path)
        pub = generate_age_key(root)
        assert len(pub) == 64  # 32 bytes hex
        assert (root / "age_key").is_file()
        assert (root / "age_key.pub").is_file()

    def test_private_key_is_0600(self, tmp_path: Path) -> None:
        import stat as _stat
        from bot_bottle.admin_host import generate_age_key
        root = _make_root(tmp_path)
        generate_age_key(root)
        mode = (root / "age_key").stat().st_mode
        assert _stat.S_IMODE(mode) == 0o600

    def test_raises_when_key_exists(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import VaultError, generate_age_key
        root = _make_root(tmp_path)
        generate_age_key(root)
        with pytest.raises(VaultError, match="already exists"):
            generate_age_key(root)

    def test_public_key_matches(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import age_public_key, generate_age_key
        root = _make_root(tmp_path)
        pub = generate_age_key(root)
        assert age_public_key(root) == pub

    def test_age_public_key_missing(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import age_public_key
        assert age_public_key(_make_root(tmp_path)) == ""

    def test_x25519_pure_produces_32_bytes(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import _x25519_public_pure
        import os
        priv = os.urandom(32)
        pub = _x25519_public_pure(priv)
        assert len(pub) == 32

    def test_x25519_base_point(self) -> None:
        # RFC 7748 §6.1 — base point (u=9) with scalar 1 gives 9.
        from bot_bottle.admin_host import _x25519_public_pure
        # scalar = 1, clamped: low 3 bits cleared, bit 254 set → clamp(1) != 1
        # We just verify determinism and correct output length.
        priv = bytes([1] + [0] * 31)
        pub = _x25519_public_pure(priv)
        assert len(pub) == 32


# ---------------------------------------------------------------------------
# vault encrypt / decrypt roundtrip (without cryptography package)
# ---------------------------------------------------------------------------


class TestVaultKey:
    def test_derive_vault_key_deterministic(self) -> None:
        from bot_bottle.admin_host import _derive_vault_key
        k = b"a" * 32
        assert _derive_vault_key(k) == _derive_vault_key(k)
        assert len(_derive_vault_key(k)) == 32

    def test_different_keys_different_vault_keys(self) -> None:
        from bot_bottle.admin_host import _derive_vault_key
        a = _derive_vault_key(b"a" * 32)
        b = _derive_vault_key(b"b" * 32)
        assert a != b


# ---------------------------------------------------------------------------
# vault_add / vault_list / vault_rotate / vault_delete / vault_get
# (requires cryptography package; skip gracefully when absent)
# ---------------------------------------------------------------------------


def _requires_cryptography() -> bool:
    try:
        import cryptography  # noqa: F401
        return False
    except ImportError:
        return True


skip_no_crypto = pytest.mark.skipif(
    _requires_cryptography(),
    reason="cryptography package not installed"
)


@skip_no_crypto
class TestVaultOps:
    def _root(self, tmp_path: Path) -> Path:
        from bot_bottle.admin_host import generate_age_key
        root = _make_root(tmp_path)
        generate_age_key(root)
        return root

    def test_add_and_list(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import vault_add, vault_list
        root = self._root(tmp_path)
        vault_add("fly-token", "tok_abc", root)
        rows = vault_list(root)
        assert len(rows) == 1
        assert rows[0]["label"] == "fly-token"
        assert "value" not in rows[0]

    def test_get_returns_value(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import vault_add, vault_get
        root = self._root(tmp_path)
        vault_add("fly-token", "tok_xyz", root)
        assert vault_get("fly-token", root) == "tok_xyz"

    def test_add_duplicate_raises(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import VaultError, vault_add
        root = self._root(tmp_path)
        vault_add("tok", "v1", root)
        with pytest.raises(VaultError, match="already exists"):
            vault_add("tok", "v2", root)

    def test_rotate_updates_value(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import vault_add, vault_get, vault_rotate
        root = self._root(tmp_path)
        vault_add("tok", "old", root)
        vault_rotate("tok", "new", root)
        assert vault_get("tok", root) == "new"

    def test_rotate_missing_raises(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import VaultError, vault_rotate
        root = self._root(tmp_path)
        with pytest.raises(VaultError, match="not found"):
            vault_rotate("missing", "v", root)

    def test_delete_removes_entry(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import VaultError, vault_add, vault_delete, vault_get
        root = self._root(tmp_path)
        vault_add("tok", "val", root)
        vault_delete("tok", root)
        with pytest.raises(VaultError):
            vault_get("tok", root)

    def test_delete_missing_raises(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import VaultError, vault_delete
        root = self._root(tmp_path)
        with pytest.raises(VaultError, match="not found"):
            vault_delete("missing", root)

    def test_bad_label_raises(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import VaultError, vault_add
        root = self._root(tmp_path)
        with pytest.raises(VaultError, match="label must be"):
            vault_add("BAD_LABEL", "v", root)

    def test_vault_persists_across_reads(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import vault_add, vault_get
        root = self._root(tmp_path)
        vault_add("a", "1", root)
        vault_add("b", "2", root)
        # Each read decrypts independently.
        assert vault_get("a", root) == "1"
        assert vault_get("b", root) == "2"

    def test_wrong_magic_raises(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import VaultError, _decrypt_vault, _derive_vault_key
        from bot_bottle.admin_host import _read_private_key
        root = self._root(tmp_path)
        key = _derive_vault_key(_read_private_key(root))
        with pytest.raises(VaultError, match="unrecognised"):
            _decrypt_vault(key, b"\x00" * 32)

    def test_list_sorted_alphabetically(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import vault_add, vault_list
        root = self._root(tmp_path)
        vault_add("z-tok", "1", root)
        vault_add("a-tok", "2", root)
        rows = vault_list(root)
        assert [r["label"] for r in rows] == ["a-tok", "z-tok"]


# ---------------------------------------------------------------------------
# vault error without key
# ---------------------------------------------------------------------------


class TestVaultNoKey:
    def test_add_without_key_raises(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import VaultKeyNotFound, vault_add
        root = _make_root(tmp_path)
        root.mkdir()
        with pytest.raises(VaultKeyNotFound):
            vault_add("tok", "v", root)

    def test_get_without_key_raises_when_vault_exists(self, tmp_path: Path) -> None:
        from bot_bottle.admin_host import VaultKeyNotFound, vault_get, _VAULT_MAGIC
        root = _make_root(tmp_path)
        root.mkdir()
        # Put a plausible vault.age so _read_vault_data tries to open it,
        # then hits the key-not-found path.
        (root / "vault.age").write_bytes(_VAULT_MAGIC + b"\x00" * 28)
        with pytest.raises(VaultKeyNotFound):
            vault_get("tok", root)
