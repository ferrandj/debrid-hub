from __future__ import annotations

import datetime
import hashlib
import json
import logging
import os
import shutil
from pathlib import Path

from . import vault

# Provider credentials we manage in the encrypted store. These map onto the
# matching env-var fields on Settings (see aggregator._build / credential_status).
MANAGED: tuple[str, ...] = ("realdebrid", "alldebrid", "torbox")

log = logging.getLogger("debrid_hub")

_SECRETS_FILE = "secrets.enc"
_ADDONS_FILE = "addons.enc"
_DOWNLOADS_FILE = "downloads.enc"


def _vault(data_dir: Path, master_key: str) -> vault.Vault:
    """One master secret for the whole store directory -- every file in it (secrets.enc, addons.enc, ...) is sealed
    with keys derived from it. Stores written by older versions (Fernet) are migrated on first use."""
    data_dir.mkdir(parents=True, exist_ok=True)
    vault.migrate_legacy(data_dir, master_key)
    return vault.open_vault(data_dir, master_key)


def _write_encrypted(path: Path, v: vault.Vault, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    _write_synced(tmp, v.seal(payload))
    _chmod_600(tmp)
    os.replace(tmp, path)  # atomic on the same filesystem


def _write_synced(path: Path, data: bytes) -> None:
    """Write and flush to disk, so a power cut right after the rename cannot leave an empty file behind."""
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _chmod_600(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass  # e.g. Windows / exotic filesystems — best effort


def _read_encrypted(path: Path, v: vault.Vault, what: str) -> bytes | None:
    if not path.exists():
        return None
    try:
        return v.open(path.read_bytes())
    except vault.DecryptError as exc:
        raise RuntimeError(
            f"Cannot decrypt {what} — the master key changed or the store is "
            f"corrupt. Fix DEBRID_HUB_SECRET_KEY or delete {path} to start over."
        ) from exc


class SecretStore:
    """Encrypted-at-rest storage for provider API keys.

    Keys live in `<data_dir>/secrets.enc`, encrypted with a post-quantum hybrid
    scheme (see vault.py: ML-KEM-1024 + X25519, ChaCha20-Poly1305). The master
    secret comes from `DEBRID_HUB_SECRET_KEY` if set (any passphrase, stretched
    with scrypt); otherwise a random one is generated once and kept in
    `<data_dir>/master.key` with 0600 perms. Files written by older versions
    (Fernet) are migrated automatically the first time the store is opened.

    Losing the master key (or the generated key file) makes the stored secrets
    unrecoverable — that is the point of encrypting them.
    """

    def __init__(self, data_dir: str, master_key: str = "") -> None:
        self.dir = Path(data_dir).expanduser()
        self._secrets_path = self.dir / _SECRETS_FILE
        self._master_key = (master_key or "").strip()
        self._vault: vault.Vault | None = None

    def _vault_obj(self) -> vault.Vault:
        if self._vault is None:
            self._vault = _vault(self.dir, self._master_key)
        return self._vault

    # -- read / write ------------------------------------------------------
    def load(self) -> dict[str, str]:
        """Return the decrypted, non-empty managed credentials (may be empty)."""
        raw = _read_encrypted(self._secrets_path, self._vault_obj(), "the credential store")
        if raw is None:
            return {}
        data = json.loads(raw)
        return {k: v for k, v in data.items() if k in MANAGED and v}

    def _save(self, data: dict[str, str]) -> None:
        payload = json.dumps(
            {k: v for k, v in data.items() if k in MANAGED and v},
            separators=(",", ":"),
        ).encode()
        _write_encrypted(self._secrets_path, self._vault_obj(), payload)

    def set(self, provider: str, value: str) -> None:
        if provider not in MANAGED:
            raise KeyError(f"unknown provider '{provider}'")
        data = self.load()
        value = (value or "").strip()
        if value:
            data[provider] = value
        else:
            data.pop(provider, None)
        self._save(data)

    def set_many(self, updates: dict[str, str]) -> None:
        data = self.load()
        for provider, value in updates.items():
            if provider not in MANAGED:
                continue
            value = (value or "").strip()
            if value:
                data[provider] = value
            else:
                data.pop(provider, None)
        self._save(data)

    def delete(self, provider: str) -> None:
        self.set(provider, "")


class AddonStore:
    """Encrypted-at-rest storage for Stremio-protocol addon manifest URLs.

    A manifest URL commonly embeds a personal config token (debrid keys,
    account id, ...) baked into the path -- handled exactly like a provider
    API key: encrypted in `<data_dir>/addons.enc` (shares the same master key
    as SecretStore, in its own file), never returned in plaintext by any API
    response once stored, never written anywhere outside this store.

    Entries are keyed by a stable id derived from the URL (sha256 prefix), so
    re-adding the same URL updates in place instead of duplicating, and so ids
    are safe to hand to the browser / put in a URL without leaking the addon URL.

    The list is written twice (`addons.enc` and `addons.enc.bak`, both encrypted):
    if the first one is ever damaged, the copy is used and put back in place.
    """

    def __init__(self, data_dir: str, master_key: str = "") -> None:
        self.dir = Path(data_dir).expanduser()
        self._path = self.dir / _ADDONS_FILE
        self._backup = self.dir / (_ADDONS_FILE + ".bak")
        self._master_key = (master_key or "").strip()
        self._vault: vault.Vault | None = None

    def _vault_obj(self) -> vault.Vault:
        if self._vault is None:
            self._vault = _vault(self.dir, self._master_key)
        return self._vault

    @staticmethod
    def make_id(url: str) -> str:
        return hashlib.sha256(url.strip().encode()).hexdigest()[:12]

    def load(self) -> dict[str, dict]:
        """id -> {url, name, resources, types, catalogs}, plus `pending` / `error`
        while an addon has not answered yet."""
        try:
            data = self._read(self._path)
        except (RuntimeError, ValueError):
            try:
                data = self._read(self._backup)
            except (RuntimeError, ValueError):
                data = None
            if data is None:
                raise
            log.warning("%s was damaged; the addon list was restored from its copy.", self._path)
            os.replace(self._path, self._path.with_suffix(".damaged"))
            self._save(data)
            return data
        if data is None:
            return {}
        if not self._backup.exists():  # list written by an older version
            try:
                shutil.copy2(self._path, self._backup)
            except OSError:
                pass  # best effort: the list itself is fine
        return data

    def _read(self, path: Path) -> dict[str, dict] | None:
        raw = _read_encrypted(path, self._vault_obj(), "the addon store")
        if raw is None:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("the addon store does not hold a list of addons")
        return data

    def _save(self, data: dict[str, dict]) -> None:
        payload = json.dumps(data, separators=(",", ":")).encode()
        _write_encrypted(self._path, self._vault_obj(), payload)
        _write_encrypted(self._backup, self._vault_obj(), payload)

    def upsert(self, url: str, meta: dict) -> str:
        """Store (or update) one addon entry. `meta` is whatever non-secret
        summary fields to cache alongside it (name, resources, types, catalogs).
        Returns the entry's id."""
        aid = self.make_id(url)
        data = self.load()
        data[aid] = {"id": aid, "url": url.strip(), **meta}
        self._save(data)
        return aid

    def get_url(self, addon_id: str) -> str | None:
        return self.load().get(addon_id, {}).get("url")

    def delete(self, addon_id: str) -> None:
        data = self.load()
        data.pop(addon_id, None)
        self._save(data)


class DownloadStore:
    """Encrypted-at-rest storage for server-side download jobs.

    A job's direct URL is a live, account-bound debrid link -- handled
    exactly like a provider API key: the whole job list lives in
    `<data_dir>/downloads.enc`, encrypted with the same master key as
    `secrets.enc` / `addons.enc`, and a job's URL is never returned by any
    API response (see downloader.Job.to_dict). Without this, downloads
    could not survive a server restart and be resumed.
    """

    def __init__(self, data_dir: str, master_key: str = "") -> None:
        self.dir = Path(data_dir).expanduser()
        self._path = self.dir / _DOWNLOADS_FILE
        self._master_key = (master_key or "").strip()
        self._vault: vault.Vault | None = None

    def _vault_obj(self) -> vault.Vault:
        if self._vault is None:
            self._vault = _vault(self.dir, self._master_key)
        return self._vault

    def load(self) -> list[dict]:
        raw = _read_encrypted(self._path, self._vault_obj(), "the download store")
        if raw is None:
            return []
        data = json.loads(raw)
        return data if isinstance(data, list) else []

    def save(self, jobs: list[dict]) -> None:
        payload = json.dumps(jobs, separators=(",", ":")).encode()
        _write_encrypted(self._path, self._vault_obj(), payload)


class FavoritesStore:
    """Plain (unencrypted) storage for favorited Discover catalog items --
    just a movie/series id + the display fields needed to render a poster
    card, nothing secret. Lives in `<data_dir>/favorites.json` next to the
    encrypted stores, but isn't sealed with the master key since there's
    nothing here worth encrypting.

    Entries are keyed by "{type}:{id}" (e.g. "movie:tt1234567") since a
    catalog id is only unique within its type.
    """

    def __init__(self, data_dir: str) -> None:
        self.dir = Path(data_dir).expanduser()
        self._path = self.dir / "favorites.json"

    @staticmethod
    def make_key(type_: str, item_id: str) -> str:
        return f"{type_}:{item_id}"

    def load(self) -> dict[str, dict]:
        """key -> {type, id, name, poster, year, added_at}"""
        if not self._path.exists():
            return {}
        try:
            return json.loads(self._path.read_text())
        except (ValueError, OSError):
            return {}

    def list(self) -> list[dict]:
        """Newest-first, for rendering a "Favorites" catalog section."""
        return sorted(self.load().values(), key=lambda e: e.get("added_at", ""), reverse=True)

    def _save(self, data: dict[str, dict]) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")))
        os.replace(tmp, self._path)

    def add(self, type_: str, item_id: str, meta: dict) -> dict:
        key = self.make_key(type_, item_id)
        data = self.load()
        entry = {
            "type": type_,
            "id": item_id,
            "name": meta.get("name") or "",
            "poster": meta.get("poster") or "",
            "year": meta.get("year") or "",
            "added_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }
        data[key] = entry
        self._save(data)
        return entry

    def remove(self, type_: str, item_id: str) -> None:
        data = self.load()
        data.pop(self.make_key(type_, item_id), None)
        self._save(data)


class UiPrefsStore:
    """Which debrid services are shown and whether JDownloader 2 is offered.
    Plain JSON in `<data_dir>/ui.json`: no secret in it. Hiding a service never
    touches its API key."""

    def __init__(self, data_dir: str) -> None:
        self._path = Path(data_dir).expanduser() / "ui.json"

    def load(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        saved = data.get("services") if isinstance(data.get("services"), dict) else {}
        return {
            "services": {n: saved.get(n) is not False for n in MANAGED},
            "jd2": data.get("jd2") is not False,
        }

    def update(self, services: dict[str, bool] | None = None, jd2: bool | None = None) -> dict:
        prefs = self.load()
        for name, shown in (services or {}).items():
            if name not in MANAGED:
                raise KeyError(f"unknown provider '{name}'")
            prefs["services"][name] = bool(shown)
        if jd2 is not None:
            prefs["jd2"] = jd2
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        _write_synced(tmp, json.dumps(prefs).encode())
        os.replace(tmp, self._path)
        return prefs

    def hidden(self) -> set[str]:
        return {n for n, shown in self.load()["services"].items() if not shown}


def credential_status(settings) -> list[dict]:
    """Report, per managed provider, whether a credential is configured and from
    where ("stored" = encrypted store, "env" = env var, "none"). Never leaks the
    key value itself."""
    store = SecretStore(settings.data_dir, settings.secret_key)
    stored = store.load()
    env = {
        "realdebrid": settings.realdebrid_token,
        "alldebrid": settings.alldebrid_apikey,
        "torbox": settings.torbox_apikey,
    }
    rows: list[dict] = []
    for name in MANAGED:
        if stored.get(name):
            source = "stored"
        elif env.get(name):
            source = "env"
        else:
            source = "none"
        rows.append(
            {"provider": name, "configured": source != "none", "source": source}
        )
    return rows
