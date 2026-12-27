from __future__ import annotations

import asyncio
import base64
import json
import re
import time
from urllib.parse import urlparse

import httpx

from . import addons
from .config import Settings
from .models import decode_id
from .store import AddonStore, FavoritesStore


# How often an addon that has not answered yet is asked again (while the app is in use).
_RETRY_SECONDS = 60

# Stream addons say which debrid account a source goes through in its name, e.g. "[TB+] Torrentio".
_SERVICE_RX = {
    "realdebrid": re.compile(r"\[RD\b[^\]]*\]|real-?\s?debrid", re.I),
    "alldebrid": re.compile(r"\[AD\b[^\]]*\]|all-?\s?debrid", re.I),
    "torbox": re.compile(r"\[TB\b[^\]]*\]|torbox", re.I),
}


def from_hidden_service(name: str, hidden: set[str]) -> bool:
    """True if the source names only hidden services. A source that names none is kept."""
    named = {s for s, rx in _SERVICE_RX.items() if rx.search(name or "")}
    return bool(named) and named <= hidden


def _encode_token(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class DiscoverHub:
    """Search/browse/stream across configured Stremio-protocol addons, and
    trigger a chosen stream (which is how a debrid-integrated addon actually
    adds the release to the user's account -- see addons.trigger_stream).

    Addon manifest URLs are encrypted at rest (AddonStore) and never leave the
    server: every API surface here returns either safe summaries or opaque
    tokens standing in for a stream's real url, which trigger() decodes and
    validates server-side (the host must match the addon it claims to be from,
    so a forged/tampered token can't be used to make the server fetch an
    arbitrary attacker-chosen host)."""

    def __init__(
        self,
        settings: Settings,
        store: AddonStore | None = None,
        favorites: FavoritesStore | None = None,
    ) -> None:
        self.settings = settings
        self._store = store or AddonStore(settings.data_dir, settings.secret_key)
        self._favorites = favorites or FavoritesStore(settings.data_dir)
        self._client = httpx.AsyncClient(timeout=settings.request_timeout)
        self.store_error: str = ""
        self._retry_task: asyncio.Task | None = None
        self._retry_at = 0.0

    # -- favorites ------------------------------------------------------
    def list_favorites(self) -> list[dict]:
        return self._favorites.list()

    def add_favorite(self, type_: str, item_id: str, meta: dict) -> dict:
        return self._favorites.add(type_, item_id, meta)

    def remove_favorite(self, type_: str, item_id: str) -> None:
        self._favorites.remove(type_, item_id)

    # -- addon management ---------------------------------------------------
    def list_addons(self) -> list[dict]:
        """Safe summaries only -- the url itself is never included."""
        try:
            data = self._store.load()
            self.store_error = ""
        except Exception as exc:  # noqa: BLE001
            self.store_error = str(exc)
            return []
        return [
            {k: v for k, v in entry.items() if k != "url"}
            for entry in sorted(data.values(), key=lambda e: e.get("name", ""))
        ]

    async def add_addon(self, manifest_url: str) -> dict:
        """Store an addon. If it is only down for now (HTTP 500, timeout, ...) its URL
        is kept anyway, marked `pending`, and asked again later."""
        manifest_url = manifest_url.strip()
        if urlparse(manifest_url).scheme not in ("http", "https") or not urlparse(manifest_url).hostname:
            raise addons.AddonError("The URL must start with https:// or http://")
        try:
            manifest = await addons.fetch_manifest(self._client, manifest_url)
        except httpx.HTTPError as exc:
            if not addons.is_temporary(exc):
                raise
            aid = self._store.make_id(manifest_url)
            known = self._store.load().get(aid)
            if known:  # already in the list: keep what we know about it
                summary = {k: v for k, v in known.items() if k not in ("id", "url")}
            else:
                summary = {"name": urlparse(manifest_url).hostname, "description": "", "resources": [], "types": [],
                           "catalogs": [], "pending": True}
            summary["error"] = addons.short_reason(exc)
        else:
            summary = addons.summarize_manifest(manifest)
        aid = self._store.upsert(manifest_url, summary)
        return {"id": aid, **summary}

    async def refresh_addon(self, addon_id: str) -> dict:
        """Ask an addon for its manifest again. Whatever it answers, it stays in the list."""
        url = self._store.get_url(addon_id)
        if not url:
            raise KeyError(f"unknown addon '{addon_id}'")
        try:
            summary = addons.summarize_manifest(await addons.fetch_manifest(self._client, url))
        except (httpx.HTTPError, addons.AddonError) as exc:
            entry = self._store.load().get(addon_id)
            if entry is None:  # removed while we were asking
                raise KeyError(f"unknown addon '{addon_id}'") from exc
            summary = {k: v for k, v in entry.items() if k not in ("id", "url")}
            summary["error"] = addons.short_reason(exc)
        if self._store.get_url(addon_id) is None:
            raise KeyError(f"unknown addon '{addon_id}'")
        self._store.upsert(url, summary)
        return {"id": addon_id, **summary}

    def retry_pending(self) -> None:
        """Ask the addons that never answered again, in the background."""
        now = time.monotonic()
        if (self._retry_task and not self._retry_task.done()) or now < self._retry_at:
            return
        try:
            ids = [i for i, e in self._addons().items() if e.get("pending")]
        except Exception:  # noqa: BLE001 -- unreadable store: reported by list_addons
            return
        if not ids:
            return
        self._retry_at = now + _RETRY_SECONDS

        async def run() -> None:
            await asyncio.gather(*(self.refresh_addon(i) for i in ids), return_exceptions=True)

        self._retry_task = asyncio.create_task(run())

    def remove_addon(self, addon_id: str) -> None:
        self._store.delete(addon_id)

    def _addons(self) -> dict[str, dict]:
        return self._store.load()

    # -- discover -------------------------------------------------------
    def catalog_sections(self) -> list[dict]:
        """One entry per (addon, catalog) -- what the Discover view renders as
        a browsable section, e.g. "Streaming Catalogs / Netflix"."""
        out = []
        for entry in self._addons().values():
            for cat in entry.get("catalogs", []):
                out.append(
                    {
                        "addon_id": entry["id"],
                        "addon_name": entry.get("name", ""),
                        "type": cat.get("type"),
                        "catalog_id": cat.get("id"),
                        "name": cat.get("name"),
                    }
                )
        return out

    async def browse(self, addon_id: str, type_: str, catalog_id: str, *, genre: str | None = None, skip: int = 0) -> list[dict]:
        url = self._store.get_url(addon_id)
        if not url:
            raise KeyError(f"unknown addon '{addon_id}'")
        base = addons.base_url(url)
        metas = await addons.fetch_catalog(self._client, base, type_, catalog_id, genre=genre, skip=skip)
        return [_slim_meta(m) for m in metas]

    async def search(self, query: str, type_: str | None = None) -> list[dict]:
        """Fan out to every configured catalog that declares search support,
        across every addon, in parallel. One addon failing doesn't break the
        rest. Results are deduped by id, first hit wins."""
        jobs = []
        for entry in self._addons().values():
            base = addons.base_url(entry["url"])
            for cat in entry.get("catalogs", []):
                if not cat.get("searchable"):
                    continue
                if type_ and cat.get("type") != type_:
                    continue
                jobs.append(addons.fetch_catalog(self._client, base, cat["type"], cat["id"], search=query))
        if not jobs:
            return []
        results = await asyncio.gather(*jobs, return_exceptions=True)
        seen: dict[str, dict] = {}
        for res in results:
            if isinstance(res, Exception):
                continue
            for m in res:
                mid = m.get("id")
                if mid and mid not in seen:
                    seen[mid] = _slim_meta(m)
        return list(seen.values())

    async def meta(self, type_: str, item_id: str) -> dict | None:
        """Query every addon with a `meta` resource in parallel, then merge:
        first addon to report a field wins it, later addons only fill gaps.
        Combines e.g. Cinemeta's trailer with AIOMetadata's cast photos."""
        jobs = [
            addons.fetch_meta(self._client, addons.base_url(entry["url"]), type_, item_id)
            for entry in self._addons().values()
            if "meta" in entry.get("resources", [])
        ]
        if not jobs:
            return None
        results = await asyncio.gather(*jobs, return_exceptions=True)
        merged: dict = {}
        for res in results:
            if isinstance(res, Exception) or not res:
                continue
            for k, v in res.items():
                if k not in merged or merged[k] in (None, "", [], {}):
                    merged[k] = v
        return merged or None

    async def streams(self, type_: str, item_id: str, hidden: set[str] | None = None) -> list[dict]:
        """Query every addon with a `stream` resource in parallel. Each
        returned stream's real url is replaced with an opaque token (see
        trigger()) before this ever reaches the API/browser."""
        entries = [e for e in self._addons().values() if "stream" in e.get("resources", [])]
        jobs = [
            addons.fetch_streams(self._client, addons.base_url(e["url"]), type_, item_id) for e in entries
        ]
        if not jobs:
            return []
        results = await asyncio.gather(*jobs, return_exceptions=True)
        out: list[dict] = []
        for entry, res in zip(entries, results):
            if isinstance(res, Exception):
                continue
            for s in res:
                url = s.get("url")
                if not url:
                    continue  # some streams are magnet/infoHash-only, not a fetchable url -- skip for now
                if hidden and from_hidden_service(s.get("name", ""), hidden):
                    continue
                bh = s.get("behaviorHints", {}) or {}
                out.append(
                    {
                        "addon_id": entry["id"],
                        "addon_name": entry.get("name", ""),
                        "name": s.get("name", ""),
                        "description": s.get("description") or s.get("title") or "",
                        "size": bh.get("videoSize"),
                        "filename": bh.get("filename"),
                        "token": _encode_token({"a": entry["id"], "u": url}),
                    }
                )
        return out

    async def trigger(self, token: str) -> tuple[int, str | None]:
        """Fetch a stream's real url -- the step that actually resolves/adds
        it to the user's debrid account for addons that work that way. Host
        of the embedded url must match the addon it claims to come from.
        Returns (status_code, detail) -- detail is the addon's own reason on
        failure, when it gives one (e.g. an upstream hoster/debrid resolution
        error), so a failure is diagnosable without re-running this by hand."""
        info = decode_id(token)
        addon_id, url = info["a"], info["u"]
        addon_url = self._store.get_url(addon_id)
        if not addon_url:
            raise KeyError(f"unknown addon '{addon_id}'")
        if urlparse(url).hostname != urlparse(addon_url).hostname:
            raise ValueError("stream url host does not match its addon")
        return await addons.trigger_stream(self._client, url)

    async def aclose(self) -> None:
        if self._retry_task and not self._retry_task.done():
            self._retry_task.cancel()
            await asyncio.gather(self._retry_task, return_exceptions=True)
        await self._client.aclose()


def _slim_meta(m: dict) -> dict:
    """A catalog entry's fields worth showing in a poster grid -- catalog
    responses can carry a lot more than this, trimmed here."""
    return {
        "id": m.get("id"),
        "type": m.get("type"),
        "name": m.get("name"),
        "poster": m.get("poster"),
        "year": m.get("releaseInfo") or m.get("year"),
        "description": m.get("description"),
        "imdbRating": m.get("imdbRating"),
    }
