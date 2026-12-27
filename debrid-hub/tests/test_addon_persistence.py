"""The addon list must survive: an addon that is down, a damaged file, a power cut."""
from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from debrid_hub import addons
from debrid_hub.api import create_app
from debrid_hub.discover import DiscoverHub, from_hidden_service
from debrid_hub.store import AddonStore, UiPrefsStore

URL = "https://addon.example/TOKEN/manifest.json"
MANIFEST = {"id": "x", "name": "Lumio", "resources": ["stream"], "catalogs": []}


class Server:
    """An addon whose answer can change between two requests."""

    def __init__(self, status: int = 200, body=None, exc: Exception | None = None):
        self.status, self.body, self.exc, self.calls = status, MANIFEST if body is None else body, exc, 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.exc:
            raise self.exc
        return httpx.Response(self.status, json=self.body)


def hub_with(settings, server) -> DiscoverHub:
    hub = DiscoverHub(settings)
    hub._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return hub


class TestAddonThatIsDown:
    @pytest.mark.parametrize("server", [
        Server(500), Server(503), Server(429), Server(exc=httpx.ReadTimeout("slow")), Server(exc=httpx.ConnectError("down")),
    ])
    async def test_url_is_kept_and_completed_later(self, settings, server):
        hub = hub_with(settings, server)
        added = await hub.add_addon(URL)
        assert added["pending"] and added["error"]
        assert "TOKEN" not in str(added)
        again = hub_with(settings, server)  # a restart
        assert [a["name"] for a in again.list_addons()] == ["addon.example"]
        server.status, server.exc = 200, None
        again.retry_pending()
        await again._retry_task
        listed = again.list_addons()
        assert [a["name"] for a in listed] == ["Lumio"]
        assert "pending" not in listed[0] and "error" not in listed[0]
        assert again._store.get_url(added["id"]) == URL

    @pytest.mark.parametrize("status", [401, 403, 404])
    async def test_a_wrong_url_is_still_refused(self, settings, status):
        hub = hub_with(settings, Server(status))
        with pytest.raises(httpx.HTTPStatusError):
            await hub.add_addon(URL)
        assert hub.list_addons() == []

    @pytest.mark.parametrize("url", ["not a url", "ftp://addon.example/manifest.json", "https://"])
    async def test_not_an_http_url_is_refused(self, settings, url):
        hub = hub_with(settings, Server(500))
        with pytest.raises(addons.AddonError):
            await hub.add_addon(url)
        assert hub.list_addons() == []

    async def test_adding_again_while_down_keeps_what_is_known(self, settings):
        server = Server()
        hub = hub_with(settings, server)
        await hub.add_addon(URL)
        server.status = 500
        await hub.add_addon(URL)
        listed = hub.list_addons()
        assert len(listed) == 1 and listed[0]["name"] == "Lumio"
        assert listed[0]["resources"] == ["stream"] and listed[0]["error"] == "HTTP 500"

    async def test_refresh_never_removes(self, settings):
        server = Server()
        hub = hub_with(settings, server)
        aid = (await hub.add_addon(URL))["id"]
        for status, body in ((500, {}), (404, {}), (200, {"nothing": 1})):
            server.status, server.body = status, body
            assert (await hub.refresh_addon(aid))["error"]
            assert hub._store.get_url(aid) == URL
            assert hub.list_addons()[0]["name"] == "Lumio"

    async def test_removed_while_being_asked_does_not_come_back(self, settings):
        hub = DiscoverHub(settings)
        aid = hub._store.upsert(URL, {"name": "Lumio", "pending": True})

        def handler(request):
            hub.remove_addon(aid)
            return httpx.Response(200, json=MANIFEST)

        hub._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(KeyError):
            await hub.refresh_addon(aid)
        assert hub.list_addons() == []

    async def test_retry_is_not_a_storm(self, settings):
        server = Server(500)
        hub = hub_with(settings, server)
        await hub.add_addon(URL)
        for _ in range(5):
            hub.retry_pending()
            await asyncio.sleep(0)
        await hub._retry_task
        assert server.calls == 2  # the add, then one retry


class TestDamagedFile:
    def _store(self, data_dir) -> AddonStore:
        store = AddonStore(data_dir)
        store.upsert(URL, {"name": "Lumio"})
        return store

    @pytest.mark.parametrize("damage", [b"", b"garbage", None])
    def test_list_is_restored_from_the_copy(self, data_dir, damage):
        self._store(data_dir)
        path = Path(data_dir) / "addons.enc"
        blob = path.read_bytes()
        path.write_bytes(blob[: len(blob) // 2] if damage is None else damage)
        assert [e["url"] for e in AddonStore(data_dir).load().values()] == [URL]
        (Path(data_dir) / "addons.enc.bak").unlink()
        assert [e["url"] for e in AddonStore(data_dir).load().values()] == [URL]  # main file repaired

    def test_copy_is_encrypted_and_made_for_older_lists(self, data_dir):
        self._store(data_dir)
        bak = Path(data_dir) / "addons.enc.bak"
        bak.unlink()
        AddonStore(data_dir).load()
        assert bak.exists() and b"TOKEN" not in bak.read_bytes()

    def test_removed_addon_leaves_the_copy_too(self, data_dir):
        store = self._store(data_dir)
        store.delete(store.make_id(URL))
        (Path(data_dir) / "addons.enc").write_bytes(b"garbage")
        assert AddonStore(data_dir).load() == {}

    def test_wrong_key_is_an_error_not_an_empty_list(self, data_dir):
        AddonStore(data_dir, "right").upsert(URL, {"name": "Lumio"})
        before = (Path(data_dir) / "addons.enc").read_bytes()
        with pytest.raises(RuntimeError):
            AddonStore(data_dir, "wrong").load()
        with pytest.raises(RuntimeError):
            AddonStore(data_dir, "wrong").upsert("https://b.example/manifest.json", {"name": "B"})
        assert (Path(data_dir) / "addons.enc").read_bytes() == before
        assert len(AddonStore(data_dir, "right").load()) == 1


class TestUiPrefs:
    def test_everything_shown_by_default_and_changes_persist(self, data_dir):
        prefs = UiPrefsStore(data_dir)
        assert prefs.load() == {"services": {"realdebrid": True, "alldebrid": True, "torbox": True}, "jd2": True}
        prefs.update(services={"realdebrid": False}, jd2=False)
        again = UiPrefsStore(data_dir)
        assert again.hidden() == {"realdebrid"} and again.load()["jd2"] is False

    def test_hidden_service_is_not_queried_but_keeps_its_key(self, settings):
        settings.enable_mock = False
        app = create_app(settings)
        seen = []

        def handler(request):
            seen.append(request.url.host)
            return httpx.Response(500, json={})

        with TestClient(app) as client:
            client.put("/api/config", json={"realdebrid": "a", "alldebrid": "b", "torbox": "c"})
            app.state.agg._client._transport = httpx.MockTransport(handler)
            app.state.agg._client._mounts = {}
            r = client.put("/api/ui-prefs", json={"services": {"realdebrid": False, "alldebrid": False}})
            assert r.json()["services"] == {"realdebrid": False, "alldebrid": False, "torbox": True}
            assert [p["name"] for p in client.get("/api/providers").json()["providers"]] == ["torbox"]
            assert set(client.get("/api/links?refresh=true").json()["errors"]) == {"torbox"}
            assert seen and all("torbox" in h for h in seen)
            assert all(p["configured"] for p in client.get("/api/config").json()["providers"])
            assert "realdebrid" in app.state.agg._providers  # a running download can still finish
            client.put("/api/ui-prefs", json={"services": {"realdebrid": True}})
            assert len(client.get("/api/providers").json()["providers"]) == 2
            assert client.put("/api/ui-prefs", json={"services": {"nope": True}}).status_code == 400

    def test_hidden_at_startup(self, settings):
        UiPrefsStore(settings.data_dir).update(services={"torbox": False})
        assert create_app(settings).state.agg.hidden == {"torbox"}

    @pytest.mark.parametrize("name,hidden,expected", [
        ("[RD+] Torrentio", {"realdebrid"}, True), ("[TB+] Torrentio", {"realdebrid", "alldebrid"}, False),
        ("AllDebrid 4K", {"alldebrid"}, True), ("Comet 1080p", {"realdebrid", "alldebrid"}, False),
        ("[RD⚡] [TB⚡]", {"realdebrid"}, False), ("[TB download] X", {"torbox"}, True), ("[RD+] X", set(), False),
    ])
    def test_sources_of_hidden_services(self, name, hidden, expected):
        assert from_hidden_service(name, hidden) is expected


def test_api_keeps_an_addon_that_answers_500(settings):
    app = create_app(settings)
    server = Server(500)
    app.state.discover._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    with TestClient(app) as client:
        r = client.post("/api/addons", json={"url": URL})
        assert r.status_code == 200 and r.json()["addon"]["pending"] and "TOKEN" not in r.text
        aid = r.json()["addon"]["id"]
        server.status = 200
        assert client.post(f"/api/addons/{aid}/refresh").json()["addon"]["name"] == "Lumio"
        assert client.post("/api/addons/unknown/refresh").status_code == 404
        server.status = 404
        r = client.post("/api/addons", json={"url": URL + "?x"})
        assert r.status_code == 400 and "TOKEN" not in r.text
