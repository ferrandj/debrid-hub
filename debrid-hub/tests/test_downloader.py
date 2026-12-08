from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from debrid_hub.api import create_app
from debrid_hub.config import Settings
from debrid_hub.downloader import (
    DownloadManager,
    FolderError,
    filename_from_response,
    list_folders,
    make_folder,
    safe_filename,
    safe_subpath,
    unique_path,
)

PAYLOAD = b"x" * (1024 * 600)


def _transport(status: int = 200, headers: dict | None = None, body: bytes = PAYLOAD):
    def handler(request: httpx.Request) -> httpx.Response:
        h = {"content-length": str(len(body))}
        h.update(headers or {})
        return httpx.Response(status, headers=h, content=body)

    return httpx.MockTransport(handler)


class TestPaths:
    def test_safe_filename_keeps_readable_names(self):
        assert safe_filename("My Show S01E02 [1080p].mkv") == "My Show S01E02 [1080p].mkv"

    def test_safe_filename_strips_separators(self):
        assert "/" not in safe_filename("../../etc/passwd")
        assert safe_filename("..") == ""

    def test_safe_subpath_rejects_escape(self, tmp_path):
        with pytest.raises(FolderError):
            safe_subpath(str(tmp_path), "../outside")
        with pytest.raises(FolderError):
            safe_subpath(str(tmp_path / "root"), "/../../x")

    def test_safe_subpath_rejects_symlink_escape(self, tmp_path):
        root = tmp_path / "root"
        root.mkdir()
        (root / "link").symlink_to(tmp_path)
        with pytest.raises(FolderError):
            safe_subpath(str(root), "link")

    def test_safe_subpath_requires_root(self):
        with pytest.raises(FolderError):
            safe_subpath("", "x")

    def test_list_and_make_folders(self, tmp_path):
        root = str(tmp_path / "dl")
        assert list_folders(root) == {"path": "", "parent": None, "folders": []}
        assert make_folder(root, "", "Movies") == "Movies"
        assert make_folder(root, "Movies", "2026") == "Movies/2026"
        (tmp_path / "dl" / ".hidden").mkdir()
        assert list_folders(root)["folders"] == ["Movies"]
        assert list_folders(root, "Movies") == {"path": "Movies", "parent": "", "folders": ["2026"]}
        assert list_folders(root, "Movies/2026")["parent"] == "Movies"

    def test_make_folder_rejects_bad_names(self, tmp_path):
        with pytest.raises(FolderError):
            make_folder(str(tmp_path), "", "..")
        with pytest.raises(FolderError):
            make_folder(str(tmp_path), "", "   ")
        assert make_folder(str(tmp_path), "", ".hidden") == "hidden"  # never creates a hidden dir

    def test_unique_path(self, tmp_path):
        (tmp_path / "a.mkv").write_text("")
        assert unique_path(tmp_path, "a.mkv").name == "a (1).mkv"
        assert unique_path(tmp_path, "b.mkv").name == "b.mkv"

    def test_filename_from_response(self):
        req = httpx.Request("GET", "https://cdn.example/path/Some%20File.mkv?token=1")
        assert filename_from_response(httpx.Response(200, request=req)) == "Some File.mkv"
        r = httpx.Response(200, request=req, headers={"content-disposition": 'attachment; filename="Real.mkv"'})
        assert filename_from_response(r) == "Real.mkv"
        r = httpx.Response(200, request=req, headers={"content-disposition": "attachment; filename*=UTF-8''%C3%89t%C3%A9.mkv"})
        assert filename_from_response(r) == "Été.mkv"


async def _wait(mgr: DownloadManager, job_id: str):
    for _ in range(200):
        if mgr.get(job_id).status not in ("queued", "downloading"):
            return
        await asyncio.sleep(0.01)
    raise AssertionError("download did not finish")


class TestManager:
    async def test_downloads_into_folder(self, tmp_path):
        mgr = DownloadManager(str(tmp_path), client=httpx.AsyncClient(transport=_transport()))
        job = mgr.enqueue("https://cdn.example/f.mkv", "Movies", "Film.mkv")
        await _wait(mgr, job.id)
        d = mgr.get(job.id).to_dict()
        assert d["status"] == "done", d
        assert d["downloaded"] == d["size"] == len(PAYLOAD)
        assert "url" not in d
        assert (tmp_path / "Movies" / "Film.mkv").read_bytes() == PAYLOAD
        assert not list((tmp_path / "Movies").glob("*.part"))
        await mgr.aclose()

    async def test_never_overwrites(self, tmp_path):
        (tmp_path / "Film.mkv").write_text("old")
        mgr = DownloadManager(str(tmp_path), client=httpx.AsyncClient(transport=_transport()))
        job = mgr.enqueue("https://cdn.example/f.mkv", "", "Film.mkv")
        await _wait(mgr, job.id)
        assert (tmp_path / "Film.mkv").read_text() == "old"
        assert (tmp_path / "Film (1).mkv").read_bytes() == PAYLOAD
        assert mgr.get(job.id).name == "Film (1).mkv"
        await mgr.aclose()

    async def test_http_error_marks_job_failed_and_cleans_up(self, tmp_path):
        mgr = DownloadManager(str(tmp_path), client=httpx.AsyncClient(transport=_transport(status=403)))
        job = mgr.enqueue("https://cdn.example/f.mkv", "", "Film.mkv")
        await _wait(mgr, job.id)
        assert mgr.get(job.id).status == "error"
        assert "403" in mgr.get(job.id).error
        assert list(tmp_path.iterdir()) == []
        await mgr.aclose()

    async def test_cancel_removes_partial_file(self, tmp_path):
        gate = asyncio.Event()

        class Slow(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"a" * 1024
                await gate.wait()
                yield b"b"

        def handler(request):
            return httpx.Response(200, headers={"content-length": "999999"}, stream=Slow())

        mgr = DownloadManager(str(tmp_path), client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
        job = mgr.enqueue("https://cdn.example/f.mkv", "", "Film.mkv")
        for _ in range(200):
            if mgr.get(job.id).downloaded:
                break
            await asyncio.sleep(0.01)
        assert await mgr.cancel(job.id)
        assert mgr.get(job.id).status == "cancelled"
        assert list(tmp_path.iterdir()) == []
        assert mgr.remove(job.id)
        assert mgr.jobs() == []
        await mgr.aclose()

    async def test_name_falls_back_to_response(self, tmp_path):
        mgr = DownloadManager(
            str(tmp_path),
            client=httpx.AsyncClient(transport=_transport(headers={"content-disposition": 'attachment; filename="X.zip"'})),
        )
        job = mgr.enqueue("https://cdn.example/dl?id=1", "", None)
        await _wait(mgr, job.id)
        assert (tmp_path / "X.zip").exists()
        await mgr.aclose()

    def test_enqueue_rejects_escape(self, tmp_path):
        mgr = DownloadManager(str(tmp_path / "root"))
        with pytest.raises(FolderError):
            mgr.enqueue("https://x", "../evil", "f")


def app_client(**kw):
    return TestClient(app=create_app(Settings(**kw)))


class TestDownloadApi:
    def test_disabled_by_default(self, data_dir):
        with app_client(data_dir=data_dir) as client:
            assert client.get("/api/download-folders").json()["enabled"] is False
            assert client.get("/api/downloads").json() == {"enabled": False, "jobs": []}
            assert client.post("/api/downloads", json={"id": "x"}).status_code == 400

    def test_folder_browsing_and_creation(self, data_dir, tmp_path):
        root = tmp_path / "dl"
        with app_client(data_dir=data_dir, download_dir=str(root)) as client:
            body = client.get("/api/download-folders").json()
            assert body == {"enabled": True, "path": "", "parent": None, "folders": []}
            r = client.post("/api/download-folders", json={"path": "", "name": "Séries"})
            assert r.json() == {"ok": True, "path": "Séries"}
            assert client.get("/api/download-folders").json()["folders"] == ["Séries"]
            assert client.get("/api/download-folders", params={"path": "../.."}).status_code == 400
            assert client.post("/api/download-folders", json={"path": "", "name": ".."}).status_code == 400

    def test_download_end_to_end(self, data_dir, tmp_path):
        root = tmp_path / "dl"
        with app_client(data_dir=data_dir, enable_mock=True, download_dir=str(root)) as client:
            client.app.state.downloads._client = httpx.AsyncClient(transport=_transport())
            link = client.get("/api/links").json()["links"][0]
            r = client.post("/api/downloads", json={"ids": [link["id"]], "folder": "Movies"}).json()
            assert r["ok"] is True and r["queued"] == 1
            job_id = r["jobs"][0]["id"]
            for _ in range(200):
                jobs = client.get("/api/downloads").json()["jobs"]
                if jobs[0]["status"] == "done":
                    break
                time.sleep(0.01)
            assert jobs[0]["status"] == "done", jobs
            assert jobs[0]["folder"] == "Movies"
            assert (root / "Movies" / jobs[0]["name"]).read_bytes() == PAYLOAD
            assert jobs[0]["name"] == safe_filename(link["name"])
            assert client.delete(f"/api/downloads/{job_id}").json() == {"ok": True}
            assert client.get("/api/downloads").json()["jobs"] == []
            assert (root / "Movies" / jobs[0]["name"]).exists()

    def test_download_rejects_folder_escape(self, data_dir, tmp_path):
        with app_client(data_dir=data_dir, enable_mock=True, download_dir=str(tmp_path / "dl")) as client:
            r = client.post("/api/downloads", json={"id": "x", "folder": "../../etc"})
            assert r.status_code == 400

    def test_bad_id_reported_per_link(self, data_dir, tmp_path):
        with app_client(data_dir=data_dir, enable_mock=True, download_dir=str(tmp_path / "dl")) as client:
            r = client.post("/api/downloads", json={"ids": ["nope"]}).json()
            assert r["ok"] is False and "nope" in r["errors"]

    def test_unknown_job_is_404(self, data_dir, tmp_path):
        with app_client(data_dir=data_dir, download_dir=str(tmp_path)) as client:
            assert client.post("/api/downloads/dl999/cancel").status_code == 404
            assert client.delete("/api/downloads/dl999").status_code == 404

    def test_requires_auth(self, data_dir, tmp_path):
        with app_client(data_dir=data_dir, api_key="k", download_dir=str(tmp_path)) as client:
            assert client.get("/api/downloads").status_code == 401
            assert client.get("/api/download-folders").status_code == 401
            assert client.post("/api/downloads", json={"id": "x"}).status_code == 401
