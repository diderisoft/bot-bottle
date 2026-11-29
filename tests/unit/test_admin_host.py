"""Tests for bot_bottle/admin_host.py (PRD 0135)."""

from __future__ import annotations

import unittest
from pathlib import Path

from tests.unit._tmp_case import TmpCase

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _requires_cryptography() -> bool:
    try:
        import cryptography  # noqa: F401  # pyright: ignore[reportUnusedImport]
        return False
    except ImportError:
        return True


skip_no_crypto = unittest.skipIf(_requires_cryptography(), "cryptography package not installed")


def _make_root(tmp_path: Path) -> Path:
    return tmp_path / "bb"


# ---------------------------------------------------------------------------
# is_admin_host
# ---------------------------------------------------------------------------


class TestIsAdminHost(TmpCase):
    def test_no_key_file(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import is_admin_host
        assert is_admin_host(_make_root(tmp_path)) is False

    def test_key_file_present(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import is_admin_host
        root = _make_root(tmp_path)
        root.mkdir()
        (root / "age_key").write_text("deadbeef" * 8)
        assert is_admin_host(root) is True


# ---------------------------------------------------------------------------
# generate_age_key / age_public_key
# ---------------------------------------------------------------------------


@skip_no_crypto
class TestGenerateAgeKey(TmpCase):
    def test_generates_key_files(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import generate_age_key
        root = _make_root(tmp_path)
        pub = generate_age_key(root)
        assert len(pub) == 64  # 32 bytes hex
        assert (root / "age_key").is_file()
        assert (root / "age_key.pub").is_file()

    def test_private_key_is_0600(self) -> None:
        tmp_path = self.tmp_path
        import stat as _stat
        from bot_bottle.admin_host import generate_age_key
        root = _make_root(tmp_path)
        generate_age_key(root)
        mode = (root / "age_key").stat().st_mode
        assert _stat.S_IMODE(mode) == 0o600

    def test_raises_when_key_exists(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import VaultError, generate_age_key
        root = _make_root(tmp_path)
        generate_age_key(root)
        with self.assertRaisesRegex(VaultError, "already exists"):
            generate_age_key(root)

    def test_public_key_matches(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import age_public_key, generate_age_key
        root = _make_root(tmp_path)
        pub = generate_age_key(root)
        assert age_public_key(root) == pub

    def test_age_public_key_missing(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import age_public_key
        assert age_public_key(_make_root(tmp_path)) == ""

    def test_x25519_rfc7748_vector(self) -> None:
        # RFC 7748 6.1: Alice's private key and public key.
        from bot_bottle.admin_host import _x25519_public  # pyright: ignore[reportPrivateUsage]
        priv = bytes.fromhex(
            "77076d0a7318a57d3c16c17251b26645df4c2f87ebc0992ab177fba51db92c2a")
        self.assertEqual(
            "8520f0098930a754748b7ddcb43ef75a0dbf3a0d26381af4eba4a98eaa9b4e6a",
            _x25519_public(priv).hex())

    def test_private_key_is_never_overwritten(self) -> None:
        from bot_bottle.admin_host import VaultError, generate_age_key
        root = _make_root(self.tmp_path)
        root.mkdir()
        (root / "age_key").write_text("existing", encoding="utf-8")
        with self.assertRaisesRegex(VaultError, "already exists"):
            generate_age_key(root)
        self.assertEqual("existing", (root / "age_key").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# vault encrypt / decrypt roundtrip (without cryptography package)
# ---------------------------------------------------------------------------


class TestVaultKey(TmpCase):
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


@skip_no_crypto
class TestVaultOps(TmpCase):
    def _root(self, tmp_path: Path) -> Path:
        from bot_bottle.admin_host import generate_age_key
        root = _make_root(tmp_path)
        generate_age_key(root)
        return root

    def test_a_failed_write_leaves_the_old_vault(self) -> None:
        from unittest import mock
        from bot_bottle.admin_host import vault_add, vault_get
        root = self._root(self.tmp_path)
        vault_add("tok", "kept", root)
        before = (root / "vault.age").read_bytes()
        with mock.patch("os.replace", side_effect=OSError("disk full")), \
                self.assertRaises(OSError):
            vault_add("other", "lost", root)
        self.assertEqual(before, (root / "vault.age").read_bytes())
        self.assertEqual("kept", vault_get("tok", root))
        self.assertEqual(["age_key", "age_key.pub", "vault.age"],
                         sorted(p.name for p in root.iterdir()))  # no temp file left

    def test_vault_is_0600(self) -> None:
        import stat as _stat
        from bot_bottle.admin_host import vault_add
        root = self._root(self.tmp_path)
        vault_add("tok", "v", root)
        self.assertEqual(0o600, _stat.S_IMODE((root / "vault.age").stat().st_mode))

    def test_add_and_list(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import vault_add, vault_list
        root = self._root(tmp_path)
        vault_add("fly-token", "tok_abc", root)
        rows = vault_list(root)
        assert len(rows) == 1
        assert rows[0]["label"] == "fly-token"
        assert "value" not in rows[0]

    def test_get_returns_value(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import vault_add, vault_get
        root = self._root(tmp_path)
        vault_add("fly-token", "tok_xyz", root)
        assert vault_get("fly-token", root) == "tok_xyz"

    def test_add_duplicate_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import VaultError, vault_add
        root = self._root(tmp_path)
        vault_add("tok", "v1", root)
        with self.assertRaisesRegex(VaultError, "already exists"):
            vault_add("tok", "v2", root)

    def test_rotate_updates_value(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import vault_add, vault_get, vault_rotate
        root = self._root(tmp_path)
        vault_add("tok", "old", root)
        vault_rotate("tok", "new", root)
        assert vault_get("tok", root) == "new"

    def test_rotate_missing_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import VaultError, vault_rotate
        root = self._root(tmp_path)
        with self.assertRaisesRegex(VaultError, "not found"):
            vault_rotate("missing", "v", root)

    def test_delete_removes_entry(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import VaultError, vault_add, vault_delete, vault_get
        root = self._root(tmp_path)
        vault_add("tok", "val", root)
        vault_delete("tok", root)
        with self.assertRaises(VaultError):
            vault_get("tok", root)

    def test_delete_missing_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import VaultError, vault_delete
        root = self._root(tmp_path)
        with self.assertRaisesRegex(VaultError, "not found"):
            vault_delete("missing", root)

    def test_bad_label_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import VaultError, vault_add
        root = self._root(tmp_path)
        with self.assertRaisesRegex(VaultError, "label must be"):
            vault_add("BAD_LABEL", "v", root)

    def test_vault_persists_across_reads(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import vault_add, vault_get
        root = self._root(tmp_path)
        vault_add("a", "1", root)
        vault_add("b", "2", root)
        # Each read decrypts independently.
        assert vault_get("a", root) == "1"
        assert vault_get("b", root) == "2"

    def test_wrong_magic_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import VaultError, _decrypt_vault, _derive_vault_key
        from bot_bottle.admin_host import _read_private_key
        root = self._root(tmp_path)
        key = _derive_vault_key(_read_private_key(root))
        with self.assertRaisesRegex(VaultError, "unrecognised"):
            _decrypt_vault(key, b"\x00" * 32)

    def test_list_sorted_alphabetically(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import vault_add, vault_list
        root = self._root(tmp_path)
        vault_add("z-tok", "1", root)
        vault_add("a-tok", "2", root)
        rows = vault_list(root)
        assert [r["label"] for r in rows] == ["a-tok", "z-tok"]


# ---------------------------------------------------------------------------
# vault error without key
# ---------------------------------------------------------------------------


class TestVaultNoKey(TmpCase):
    def test_add_without_key_raises(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import VaultKeyNotFound, vault_add
        root = _make_root(tmp_path)
        root.mkdir()
        with self.assertRaises(VaultKeyNotFound):
            vault_add("tok", "v", root)

    def test_get_without_key_raises_when_vault_exists(self) -> None:
        tmp_path = self.tmp_path
        from bot_bottle.admin_host import VaultKeyNotFound, vault_get, _VAULT_MAGIC
        root = _make_root(tmp_path)
        root.mkdir()
        # Put a plausible vault.age so _read_vault_data tries to open it,
        # then hits the key-not-found path.
        (root / "vault.age").write_bytes(_VAULT_MAGIC + b"\x00" * 28)
        with self.assertRaises(VaultKeyNotFound):
            vault_get("tok", root)


if __name__ == "__main__":
    unittest.main()
