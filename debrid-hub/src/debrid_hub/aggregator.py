from __future__ import annotations

import asyncio
import time

import httpx

from .config import Settings
from .models import DebridLink, decode_id
from .providers.alldebrid import AllDebrid
from .providers.base import Provider
from .providers.mock import Mock
from .providers.realdebrid import RealDebrid
from .providers.torbox import TorBox
from .store import SecretStore, UiPrefsStore, credential_status

_SORT_KEYS = {
    "name": lambda l: (l.name or "").lower(),
    "size": lambda l: l.size,
    "host": lambda l: (l.host or "").lower(),
    "provider": lambda l: l.provider,
    "added": lambda l: l.added or "",
    "kind": lambda l: l.kind,
}


def filter_sort(
    links: list[DebridLink],
    search: str | None = None,
    provider: str | None = None,
    kind: str | None = None,
    sort: str = "name",
    order: str = "asc",
) -> list[DebridLink]:
    items = links
    if provider:
        items = [l for l in items if l.provider == provider]
    if kind:
        items = [l for l in items if l.kind == kind]
    if search:
        q = search.lower()
        items = [l for l in items if q in (l.name or "").lower() or q in (l.host or "").lower()]
    key = _SORT_KEYS.get(sort, _SORT_KEYS["name"])
    return sorted(items, key=key, reverse=(order == "desc"))


class Aggregator:
    def __init__(self, settings: Settings, store: SecretStore | None = None) -> None:
        self.settings = settings
        self._store = store or SecretStore(settings.data_dir, settings.secret_key)
        self._client = httpx.AsyncClient(timeout=settings.request_timeout)
        self._providers: dict[str, Provider] = {}
        # Services hidden in the settings: never listed or queried. They stay in
        # _providers so that a download already started from one can still finish.
        self.hidden: set[str] = UiPrefsStore(settings.data_dir).hidden()
        self._cache: list[DebridLink] | None = None
        self._cache_at = 0.0
        self.errors: dict[str, str] = {}
        self.debug_logs: dict[str, list[dict]] = {}
        self.store_error: str = ""
        self._build()

    def _build(self) -> None:
        s = self.settings
        self._providers.clear()
        try:
            stored = self._store.load()
            self.store_error = ""
        except Exception as exc:  # noqa: BLE001 — surface, don't crash startup
            stored = {}
            self.store_error = str(exc)
        # A stored key overrides its env var; deleting it falls back to env.
        realdebrid = stored.get("realdebrid") or s.realdebrid_token
        alldebrid = stored.get("alldebrid") or s.alldebrid_apikey
        torbox = stored.get("torbox") or s.torbox_apikey
        if realdebrid:
            self._providers["realdebrid"] = RealDebrid(self._client, realdebrid)
        if alldebrid:
            self._providers["alldebrid"] = AllDebrid(self._client, alldebrid)
        if torbox:
            self._providers["torbox"] = TorBox(self._client, torbox)
        if s.enable_mock:
            self._providers["mock"] = Mock(self._client)

    def reload(self) -> None:
        """Rebuild providers from the current credentials and drop the cache."""
        self._build()
        self._cache = None
        self._cache_at = 0.0

    def set_hidden(self, hidden: set[str]) -> None:
        self.hidden = set(hidden)
        self._cache = None
        self._cache_at = 0.0

    def _shown(self) -> dict[str, Provider]:
        return {n: p for n, p in self._providers.items() if n not in self.hidden}

    def credential_status(self) -> list[dict]:
        """Per-provider config state (configured?, source), never the key value."""
        return credential_status(self.settings)

    def set_credentials(self, updates: dict[str, str]) -> None:
        """Store one or more provider keys (encrypted) and rebuild providers."""
        self._store.set_many(updates)
        self.reload()

    def delete_credential(self, provider: str) -> None:
        """Remove a stored provider key and rebuild providers."""
        self._store.delete(provider)
        self.reload()

    @property
    def provider_names(self) -> list[str]:
        return list(self._shown())

    def provider_caps(self) -> dict[str, list[str]]:
        """Per-provider extra operations (e.g. {'torbox': ['delete']})."""
        return {n: list(p.capabilities) for n, p in self._shown().items()}

    async def list_links(self, force: bool = False, debug: bool = False) -> list[DebridLink]:
        if debug:
            force = True  # a debug snapshot must reflect a live call, not the cache
        now = time.time()
        if not force and self._cache is not None and now - self._cache_at < self.settings.cache_ttl:
            return self._cache

        hidden = self.hidden
        shown = self._shown()
        names = list(shown)
        providers_list = list(shown.values())
        if debug:
            for p in providers_list:
                p.debug = True
        results = await asyncio.gather(
            *(p.list_links(force=force) for p in providers_list),
            return_exceptions=True,
        )
        links: list[DebridLink] = []
        errors: dict[str, str] = {}
        debug_logs: dict[str, list[dict]] = {}
        for name, provider, res in zip(names, providers_list, results):
            if debug:
                debug_logs[name] = list(provider.debug_log)
                provider.debug = False
            if isinstance(res, Exception):
                errors[name] = f"{type(res).__name__}: {res}"
                continue
            if provider.warnings:
                # Non-fatal: the provider still returned what it could, but part
                # of the listing failed silently otherwise -- surface it.
                errors[name] = "; ".join(provider.warnings)
            for l in res:
                l.id = l.compute_id()
                links.append(l)
        if hidden is not self.hidden:  # a service was shown or hidden meanwhile
            return await self.list_links(force=force, debug=debug)
        self._cache, self._cache_at, self.errors = links, now, errors
        self.debug_logs = debug_logs
        return links

    async def resolve(self, link_id: str) -> str:
        info = decode_id(link_id)
        provider = self._providers.get(info["p"])
        if provider is None:
            raise KeyError(f"provider '{info['p']}' is not configured")
        return await provider.resolve(info["h"])

    async def delete(self, link_id: str) -> None:
        """Delete a link from its provider account, then drop the cache so the
        next listing reflects the removal."""
        info = decode_id(link_id)
        provider = self._providers.get(info["p"])
        if provider is None:
            raise KeyError(f"provider '{info['p']}' is not configured")
        await provider.delete(info["h"])
        self._cache = None
        self._cache_at = 0.0

    async def health(self) -> dict[str, bool]:
        shown = self._shown()
        names = list(shown)
        results = await asyncio.gather(
            *(p.health() for p in shown.values()),
            return_exceptions=True,
        )
        return {n: (r is True) for n, r in zip(names, results)}

    async def aclose(self) -> None:
        await self._client.aclose()
