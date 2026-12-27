"""Post-quantum encryption of the credential store (same design as Backupator).

* **Key encapsulation**: every write starts with a fresh *hybrid* KEM encapsulation -- ML-KEM-1024 (FIPS 203,
  NIST category 5) **and** X25519. The file key is derived from both shared secrets (SHA3-256 combiner, bound to the
  header and both public keys), so an attacker must break *both* to read anything.
* **Data encryption**: ChaCha20-Poly1305, 256-bit key (Grover only halves that to 128 bits), authenticated, with the
  header as associated data. A fresh key per write means the nonce can never be reused with a key.
* **Master secret**: 64 random bytes in `<data>/master.key` (0600), *or* derived from `DEBRID_HUB_SECRET_KEY` with
  scrypt (64 MiB) and a random salt in `<data>/kdf.salt`. Both KEM key pairs are derived from it deterministically.
* **Migration**: stores written by older versions (Fernet = AES-128-CBC + HMAC, key derived from a bare SHA-256 of
  the passphrase) are re-encrypted once, automatically, the first time the store is opened. The old files are kept in
  `<data>/legacy-backup/` until `debrid-hub config purge-legacy`.

File layout: ``DHQ2`` | version(1) | reserved(3) | X25519 ephemeral public key(32) | ML-KEM-1024 ciphertext(1568) |
nonce(12) | ChaCha20-Poly1305 ciphertext+tag.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import logging
import os
import secrets
import shutil
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import mlkem, x25519
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger("debrid_hub")

MAGIC = b"DHQ2"
FORMAT_VERSION = 1
MASTER_LEN = 64
MLKEM_CT_LEN = 1568
HEADER_LEN = 8 + 32 + MLKEM_CT_LEN
NONCE_LEN = 12

MASTER_FILE = "master.key"
SALT_FILE = "kdf.salt"
LEGACY_KEY_FILE = "secret.key"
LEGACY_DIR = "legacy-backup"
STORE_FILES = ("secrets.enc", "addons.enc", "downloads.enc")
# Losing the download queue is harmless: if it cannot be read it must not block access to the provider keys.
_OPTIONAL_FILES = ("downloads.enc",)
_KEY_PREFIX = "DHQ2-"


class DecryptError(RuntimeError):
    """The data is corrupt, or was encrypted with another key."""


def _chmod_600(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # e.g. Windows / exotic filesystems -- best effort


def _derive(label: str, master: bytes, length: int) -> bytes:
    return HKDF(algorithm=hashes.SHA512(), length=length, salt=None, info=f"debrid-hub 2026 v1 {label}".encode()).derive(master)


class Vault:
    """The two hybrid key pairs and the seal/open operations, all derived from one 64-byte master secret."""

    def __init__(self, master: bytes) -> None:
        if len(master) != MASTER_LEN:
            raise ValueError("master secret must be 64 bytes")
        self._mlkem = mlkem.MLKEM1024PrivateKey.from_seed_bytes(_derive("ML-KEM-1024 seed", master, 64))
        self._mlkem_pub = self._mlkem.public_key().public_bytes_raw()
        self._x = x25519.X25519PrivateKey.from_private_bytes(_derive("X25519 secret", master, 32))
        self._x_pub = self._x.public_key().public_bytes_raw()

    def _combine(self, ss_m: bytes, ss_x: bytes, header: bytes) -> bytes:
        h = hashlib.sha3_256()
        h.update(b"debrid-hub 2026 v1 hybrid ML-KEM-1024 + X25519")
        for part in (ss_m, ss_x, header, self._x_pub, self._mlkem_pub):
            h.update(part)
        return h.digest()

    def seal(self, plaintext: bytes) -> bytes:
        eph = x25519.X25519PrivateKey.generate()
        eph_pub = eph.public_key().public_bytes_raw()
        ss_x = eph.exchange(x25519.X25519PublicKey.from_public_bytes(self._x_pub))
        ss_m, ct_m = self._mlkem.public_key().encapsulate()
        header = MAGIC + bytes([FORMAT_VERSION, 0, 0, 0]) + eph_pub + ct_m
        assert len(header) == HEADER_LEN
        key = self._combine(ss_m, ss_x, header)
        nonce = secrets.token_bytes(NONCE_LEN)
        return header + nonce + ChaCha20Poly1305(key).encrypt(nonce, plaintext, header)

    def open(self, blob: bytes) -> bytes:
        if len(blob) < HEADER_LEN + NONCE_LEN + 16 or blob[:4] != MAGIC:
            raise DecryptError("not a Debrid Hub encrypted file")
        if blob[4] != FORMAT_VERSION:
            raise DecryptError(f"unsupported store format version {blob[4]}")
        header, rest = blob[:HEADER_LEN], blob[HEADER_LEN:]
        eph_pub = x25519.X25519PublicKey.from_public_bytes(header[8:40])
        ss_x = self._x.exchange(eph_pub)
        # ML-KEM decapsulation never fails (implicit rejection): a wrong key just gives a random secret, and the
        # AEAD tag then refuses to open.
        ss_m = self._mlkem.decapsulate(header[40:])
        key = self._combine(ss_m, ss_x, header)
        try:
            return ChaCha20Poly1305(key).decrypt(rest[:NONCE_LEN], rest[NONCE_LEN:], header)
        except InvalidTag as exc:
            raise DecryptError("wrong key or corrupted data") from exc


# --------------------------------------------------------------------------- master secret


@functools.lru_cache(maxsize=8)
def _scrypt(passphrase: str, salt: bytes) -> bytes:
    # 64 MiB, ~0.2 s on a NAS; cached so it is paid once per process.
    return hashlib.scrypt(passphrase.encode(), salt=salt, n=2**16, r=8, p=1, maxmem=128 * 1024 * 1024, dklen=MASTER_LEN)


def _write_secret_file(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    _chmod_600(tmp)
    os.replace(tmp, path)


def load_master(data_dir: Path, passphrase: str = "") -> bytes:
    """The 64-byte master secret: from the passphrase when one is configured, else from (or into) `master.key`."""
    passphrase = (passphrase or "").strip()
    if passphrase:
        salt_path = data_dir / SALT_FILE
        if salt_path.exists():
            salt = salt_path.read_bytes()
        else:
            salt = secrets.token_bytes(16)
            _write_secret_file(salt_path, salt)
        return _scrypt(passphrase, salt)
    path = data_dir / MASTER_FILE
    if path.exists():
        raw = path.read_text().strip()
        if not raw.startswith(_KEY_PREFIX):
            raise DecryptError(f"{path} is not a Debrid Hub key file")
        master = base64.urlsafe_b64decode(raw[len(_KEY_PREFIX):])
        if len(master) != MASTER_LEN:
            raise DecryptError(f"{path} is damaged (wrong key length)")
        return master
    master = secrets.token_bytes(MASTER_LEN)
    _write_secret_file(path, (_KEY_PREFIX + base64.urlsafe_b64encode(master).decode() + "\n").encode())
    return master


def open_vault(data_dir: Path, passphrase: str = "") -> Vault:
    return Vault(load_master(data_dir, passphrase))


def is_legacy(blob: bytes) -> bool:
    """Fernet tokens are urlsafe-base64 and always start with version byte 0x80 -> "gAAAA"."""
    return blob[:4] != MAGIC and blob[:5] == b"gAAAA"


# --------------------------------------------------------------------------- migration from Fernet


def _legacy_fernets(data_dir: Path, passphrase: str) -> list[Fernet]:
    """Every key the old version could have used: the passphrase (verbatim Fernet key, or SHA-256 of it) and the
    generated `secret.key`."""
    out: list[Fernet] = []
    passphrase = (passphrase or "").strip()
    if passphrase:
        raw = passphrase.encode()
        try:
            out.append(Fernet(raw))
        except (ValueError, TypeError):
            out.append(Fernet(base64.urlsafe_b64encode(hashlib.sha256(raw).digest())))
    key_path = data_dir / LEGACY_KEY_FILE
    if key_path.exists():
        try:
            out.append(Fernet(key_path.read_bytes().strip()))
        except (ValueError, TypeError):
            pass
    return out


def legacy_present(data_dir: Path) -> bool:
    data_dir = Path(data_dir)
    if (data_dir / LEGACY_KEY_FILE).exists():
        return True
    return any((data_dir / n).exists() and is_legacy((data_dir / n).read_bytes()) for n in STORE_FILES)


def _backup_path(backup: Path, name: str) -> Path:
    """Where to back `name` up without overwriting the backup of an earlier migration (an older version may have run
    in between and written new Fernet files)."""
    target, n = backup / name, 1
    while target.exists():
        target, n = backup / f"{name}.{n}", n + 1
    return target


def migrate_legacy(data_dir: Path | str, passphrase: str = "") -> list[str]:
    """Re-encrypt old Fernet stores as post-quantum ones. Idempotent, nothing is lost on failure: a file is replaced
    only after the new version has been written *and* read back. Returns the names of the files migrated."""
    data_dir = Path(data_dir).expanduser()
    if not data_dir.exists() or not legacy_present(data_dir):
        return []
    todo = [n for n in STORE_FILES if (data_dir / n).exists() and is_legacy((data_dir / n).read_bytes())]
    migrated: list[str] = []
    plain: dict[str, bytes] = {}
    if todo:
        fernets = _legacy_fernets(data_dir, passphrase)
        for name in todo:
            token = (data_dir / name).read_bytes()
            for f in fernets:
                try:
                    plain[name] = f.decrypt(token)
                    break
                except InvalidToken:
                    continue
            else:
                if name in _OPTIONAL_FILES:
                    log.warning("%s was written with another key and cannot be migrated; left as is.", name)
                    continue
                raise DecryptError(
                    f"Cannot migrate {name} to post-quantum encryption: the old key was not found. Set "
                    f"DEBRID_HUB_SECRET_KEY to the passphrase used before, or delete {data_dir / name} to start over."
                )
    if plain:
        backup = data_dir / LEGACY_DIR
        backup.mkdir(parents=True, exist_ok=True)
        os.chmod(backup, 0o700)
        vault = open_vault(data_dir, passphrase)
        for name in plain:
            saved = _backup_path(backup, name)
            shutil.copy2(data_dir / name, saved)
            _chmod_600(saved)
            blob = vault.seal(plain[name])
            if vault.open(blob) != plain[name]:  # read-back check before touching the original
                raise DecryptError(f"Migration check failed for {name}; nothing was changed.")
            _write_secret_file(data_dir / name, blob)
            migrated.append(name)
    # The old key is no longer needed once every file is migrated; keep a copy with the backup.
    key_path = data_dir / LEGACY_KEY_FILE
    if key_path.exists():
        backup = data_dir / LEGACY_DIR
        backup.mkdir(parents=True, exist_ok=True)
        os.chmod(backup, 0o700)
        shutil.move(str(key_path), str(_backup_path(backup, LEGACY_KEY_FILE)))
    if migrated:
        log.warning(
            "Credential store migrated to post-quantum encryption (ML-KEM-1024 + X25519, ChaCha20-Poly1305): %s. "
            "Old files kept in %s; once everything works, run `debrid-hub config purge-legacy`.",
            ", ".join(migrated), data_dir / LEGACY_DIR,
        )
    return migrated


def purge_legacy(data_dir: Path | str) -> bool:
    """Delete the pre-migration backup (old Fernet files and key). True if something was removed."""
    path = Path(data_dir).expanduser() / LEGACY_DIR
    if not path.exists():
        return False
    for f in path.iterdir():
        if f.is_file():  # overwrite first: best effort on a plain filesystem
            try:
                f.write_bytes(os.urandom(f.stat().st_size))
            except OSError:
                pass
    shutil.rmtree(path)
    return True


def status(data_dir: Path | str, passphrase: str = "") -> dict:
    data_dir = Path(data_dir).expanduser()
    files = {}
    for n in STORE_FILES:
        p = data_dir / n
        if p.exists():
            b = p.read_bytes()
            files[n] = "legacy-fernet" if is_legacy(b) else ("post-quantum" if b[:4] == MAGIC else "unknown")
    return {
        "files": files,
        "key_source": "passphrase (DEBRID_HUB_SECRET_KEY)" if (passphrase or "").strip() else MASTER_FILE,
        "legacy_backup": (data_dir / LEGACY_DIR).exists(),
    }
