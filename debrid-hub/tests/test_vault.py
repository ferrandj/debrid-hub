from __future__ import annotations

import os

import pytest
from cryptography.fernet import Fernet

from debrid_hub import vault
from debrid_hub.store import AddonStore, DownloadStore, SecretStore


def _legacy_write(data_dir, name, payload: bytes, key: bytes):
    os.makedirs(data_dir, exist_ok=True)
    open(f"{data_dir}/{name}", "wb").write(Fernet(key).encrypt(payload))


class TestVault:
    def test_roundtrip_and_header_is_hybrid_kem(self, tmp_path):
        v = vault.open_vault(tmp_path)
        blob = v.seal(b"hello")
        assert blob[:4] == b"DHQ2"
        # X25519 ephemeral (32) + ML-KEM-1024 ciphertext (1568) sit in the header
        assert len(blob) == vault.HEADER_LEN + vault.NONCE_LEN + len(b"hello") + 16
        assert v.open(blob) == b"hello"

    def test_every_seal_uses_a_fresh_key(self, tmp_path):
        v = vault.open_vault(tmp_path)
        assert v.seal(b"x") != v.seal(b"x")

    def test_other_key_cannot_open(self, tmp_path):
        a = vault.open_vault(tmp_path / "a")
        b = vault.open_vault(tmp_path / "b")
        with pytest.raises(vault.DecryptError):
            b.open(a.seal(b"secret"))

    def test_tampering_is_detected(self, tmp_path):
        v = vault.open_vault(tmp_path)
        blob = bytearray(v.seal(b"secret"))
        for pos in (6, 20, 500, len(blob) - 1):  # header (both KEMs), ciphertext
            bad = bytearray(blob)
            bad[pos] ^= 1
            with pytest.raises(vault.DecryptError):
                v.open(bytes(bad))

    def test_master_key_is_stable_and_private(self, tmp_path):
        v1 = vault.open_vault(tmp_path)
        v2 = vault.open_vault(tmp_path)
        assert v2.open(v1.seal(b"x")) == b"x"
        assert os.stat(tmp_path / "master.key").st_mode & 0o777 == 0o600

    def test_passphrase_mode_is_stable_across_restarts(self, tmp_path):
        v1 = vault.open_vault(tmp_path, "my passphrase")
        vault._scrypt.cache_clear()
        v2 = vault.open_vault(tmp_path, "my passphrase")
        assert v2.open(v1.seal(b"x")) == b"x"
        assert not (tmp_path / "master.key").exists()
        with pytest.raises(vault.DecryptError):
            vault.open_vault(tmp_path, "another").open(v1.seal(b"x"))


class TestMigration:
    def test_generated_key_store_is_migrated_at_first_use(self, data_dir):
        key = Fernet.generate_key()
        _legacy_write(data_dir, "secrets.enc", b'{"torbox":"old-key"}', key)
        open(f"{data_dir}/secret.key", "wb").write(key)
        assert SecretStore(data_dir).load() == {"torbox": "old-key"}
        raw = open(f"{data_dir}/secrets.enc", "rb").read()
        assert raw[:4] == b"DHQ2" and b"old-key" not in raw
        # old file + key moved into the backup, no old key left next to the data
        assert os.path.exists(f"{data_dir}/legacy-backup/secrets.enc")
        assert os.path.exists(f"{data_dir}/legacy-backup/secret.key")
        assert not os.path.exists(f"{data_dir}/secret.key")

    def test_passphrase_store_is_migrated_with_the_same_passphrase(self, data_dir):
        import base64, hashlib
        legacy = base64.urlsafe_b64encode(hashlib.sha256(b"my-passphrase").digest())
        _legacy_write(data_dir, "secrets.enc", b'{"realdebrid":"rd"}', legacy)
        _legacy_write(data_dir, "addons.enc", b'{"a":{"id":"a","url":"https://x/SECRET/manifest.json"}}', legacy)
        assert SecretStore(data_dir, "my-passphrase").load() == {"realdebrid": "rd"}
        assert AddonStore(data_dir, "my-passphrase").get_url("a") == "https://x/SECRET/manifest.json"
        assert open(f"{data_dir}/addons.enc", "rb").read()[:4] == b"DHQ2"

    def test_migration_is_idempotent(self, data_dir):
        key = Fernet.generate_key()
        _legacy_write(data_dir, "secrets.enc", b'{"torbox":"k"}', key)
        open(f"{data_dir}/secret.key", "wb").write(key)
        assert vault.migrate_legacy(data_dir) == ["secrets.enc"]
        assert vault.migrate_legacy(data_dir) == []
        assert SecretStore(data_dir).load() == {"torbox": "k"}

    def test_wrong_passphrase_changes_nothing(self, data_dir):
        key = Fernet.generate_key()
        _legacy_write(data_dir, "secrets.enc", b'{"torbox":"k"}', key)
        before = open(f"{data_dir}/secrets.enc", "rb").read()
        with pytest.raises(vault.DecryptError):
            vault.migrate_legacy(data_dir, "wrong")
        assert open(f"{data_dir}/secrets.enc", "rb").read() == before
        assert not os.path.exists(f"{data_dir}/legacy-backup")

    def test_purge_removes_the_backup(self, data_dir):
        key = Fernet.generate_key()
        _legacy_write(data_dir, "secrets.enc", b'{"torbox":"k"}', key)
        open(f"{data_dir}/secret.key", "wb").write(key)
        vault.migrate_legacy(data_dir)
        assert vault.purge_legacy(data_dir) is True
        assert not os.path.exists(f"{data_dir}/legacy-backup")
        assert vault.purge_legacy(data_dir) is False

    def test_status_reports_formats(self, data_dir):
        key = Fernet.generate_key()
        _legacy_write(data_dir, "secrets.enc", b'{"torbox":"k"}', key)
        assert vault.status(data_dir)["files"] == {"secrets.enc": "legacy-fernet"}


class TestAfterAnOlderImageRan:
    """A Fernet version ran again on a store that was already post-quantum."""

    def _legacy_key(self):
        import base64, hashlib
        return base64.urlsafe_b64encode(hashlib.sha256(b"pw").digest())

    def test_download_queue_is_migrated_next_to_pq_keys(self, data_dir):
        SecretStore(data_dir, "pw").set("torbox", "k")
        _legacy_write(data_dir, "downloads.enc", b'[{"id":"d1","url":"https://x/SECRET"}]', self._legacy_key())
        assert vault.migrate_legacy(data_dir, "pw") == ["downloads.enc"]
        assert open(f"{data_dir}/downloads.enc", "rb").read()[:4] == b"DHQ2"
        assert DownloadStore(data_dir, "pw").load() == [{"id": "d1", "url": "https://x/SECRET"}]
        assert SecretStore(data_dir, "pw").load() == {"torbox": "k"}

    def test_unreadable_queue_does_not_block_the_keys(self, data_dir):
        SecretStore(data_dir, "pw").set("torbox", "k")
        _legacy_write(data_dir, "downloads.enc", b"[]", Fernet.generate_key())
        assert SecretStore(data_dir, "pw").load() == {"torbox": "k"}

    def test_second_migration_keeps_the_first_backup(self, data_dir):
        for value in (b"one", b"two"):
            _legacy_write(data_dir, "secrets.enc", b'{"torbox":"' + value + b'"}', self._legacy_key())
            assert SecretStore(data_dir, "pw").load() == {"torbox": value.decode()}
        assert sorted(os.listdir(f"{data_dir}/legacy-backup")) == ["secrets.enc", "secrets.enc.1"]
