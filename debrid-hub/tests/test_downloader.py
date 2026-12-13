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
    classify,
    filename_from_response,
    resolve_child,
    is_persistent,
    load_saved_folder,
    mount_points,
    save_folder,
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
        assert list_folders(root) == {"path": "", "parent": None, "folders": [], "persistent": None}
        assert make_folder(root, "", "Movies") == "Movies"
        assert make_folder(root, "Movies", "2026") == "Movies/2026"
        (tmp_path / "dl" / ".hidden").mkdir()
        assert list_folders(root)["folders"] == ["Movies"]
        assert list_folders(root, "Movies")["folders"] == ["2026"]
        assert list_folders(root, "Movies")["parent"] == ""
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


MOUNTINFO = (
    "22 1 0:21 / / rw - overlay overlay rw\n"
    "23 22 0:22 / /proc rw - proc proc rw\n"
    "30 22 8:1 /volume1/media /media rw - ext4 /dev/sda1 rw\n"
    "31 22 8:1 /volume1/x /mnt/My\\040Disk rw - ext4 /dev/sda1 rw\n"
)


class TestPersistence:
    def test_mount_points_unescape(self):
        assert "/mnt/My Disk" in mount_points(MOUNTINFO)

    def test_outside_container_is_unknown(self, tmp_path):
        assert is_persistent(tmp_path, in_container=False) is None

    def test_on_volume_vs_container_layer(self):
        from pathlib import Path

        assert is_persistent(Path("/media/films"), True, MOUNTINFO) is True
        assert is_persistent(Path("/media"), True, MOUNTINFO) is True
        assert is_persistent(Path("/mnt/My Disk/a"), True, MOUNTINFO) is True
        assert is_persistent(Path("/mediaX"), True, MOUNTINFO) is False
        assert is_persistent(Path("/app/downloads"), True, MOUNTINFO) is False
        assert is_persistent(Path("/proc/1"), True, MOUNTINFO) is False

    def test_saved_folder_roundtrip(self, tmp_path):
        assert load_saved_folder(str(tmp_path)) is None
        save_folder(str(tmp_path / "new"), "Movies/2026")
        assert load_saved_folder(str(tmp_path / "new")) == "Movies/2026"


class TestDownloadApi:
    def test_no_env_var_browses_whole_filesystem(self, data_dir, tmp_path):
        with app_client(data_dir=data_dir) as client:
            assert client.get("/api/download-folder").json()["folder"] is None
            assert client.get("/api/download-folder").json()["locked"] is False
            body = client.get("/api/download-folders").json()
            assert body["enabled"] is True and body["path"] == "" and body["parent"] is None
            rel = str(tmp_path).lstrip("/")
            assert client.get("/api/download-folders", params={"path": rel}).json()["path"] == rel
            # no folder chosen yet -> asks for one
            r = client.post("/api/downloads", json={"id": "x"})
            assert r.status_code == 400 and "Choose" in r.json()["detail"]
            # choose one in the app; it's saved server-side
            r = client.put("/api/download-folder", json={"folder": rel}).json()
            assert r["ok"] is True and r["folder"] == rel
            assert client.get("/api/download-folder").json()["folder"] == rel
            assert client.put("/api/download-folder", json={"folder": rel + "/missing"}).status_code == 400

    def test_downloads_use_saved_folder(self, data_dir, tmp_path):
        dest = tmp_path / "anywhere"
        dest.mkdir()
        rel = str(dest).lstrip("/")
        with app_client(data_dir=data_dir, enable_mock=True) as client:
            client.app.state.downloads._client = httpx.AsyncClient(transport=_transport())
            client.put("/api/download-folder", json={"organize": False})
            client.put("/api/download-folder", json={"folder": rel})
            link = client.get("/api/links").json()["links"][0]
            r = client.post("/api/downloads", json={"id": link["id"]}).json()
            assert r["queued"] == 1 and r["jobs"][0]["folder"] == rel
            for _ in range(200):
                job = client.get("/api/downloads").json()["jobs"][0]
                if job["status"] == "done":
                    break
                time.sleep(0.01)
            assert (dest / job["name"]).read_bytes() == PAYLOAD

    def test_locked_root_defaults_to_root(self, data_dir, tmp_path):
        with app_client(data_dir=data_dir, download_dir=str(tmp_path / "dl")) as client:
            body = client.get("/api/download-folder").json()
            assert body["locked"] is True and body["folder"] == ""

    def test_folder_browsing_and_creation(self, data_dir, tmp_path):
        root = tmp_path / "dl"
        with app_client(data_dir=data_dir, download_dir=str(root)) as client:
            body = client.get("/api/download-folders").json()
            assert body["enabled"] is True and body["locked"] is True
            assert (body["path"], body["parent"], body["folders"]) == ("", None, [])
            r = client.post("/api/download-folders", json={"path": "", "name": "Séries"})
            assert r.json() == {"ok": True, "path": "Séries"}
            assert client.get("/api/download-folders").json()["folders"] == ["Séries"]
            assert client.get("/api/download-folders", params={"path": "../.."}).status_code == 400
            assert client.post("/api/download-folders", json={"path": "", "name": ".."}).status_code == 400

    def test_download_end_to_end(self, data_dir, tmp_path):
        root = tmp_path / "dl"
        with app_client(data_dir=data_dir, enable_mock=True, download_dir=str(root)) as client:
            client.app.state.downloads._client = httpx.AsyncClient(transport=_transport())
            client.put("/api/download-folder", json={"organize": False})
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
            assert client.delete(f"/api/downloads/{job_id}").json() == {"ok": True, "file_deleted": False}
            assert client.get("/api/downloads").json()["jobs"] == []
            assert (root / "Movies" / jobs[0]["name"]).exists()

    def test_delete_file_with_finished_job(self, data_dir, tmp_path):
        root = tmp_path / "dl"
        with app_client(data_dir=data_dir, enable_mock=True, download_dir=str(root)) as client:
            client.app.state.downloads._client = httpx.AsyncClient(transport=_transport())
            client.put("/api/download-folder", json={"organize": False})
            (root / "Movies").mkdir(parents=True)
            (root / "Movies" / "keep.txt").write_text("other file")
            link = client.get("/api/links").json()["links"][0]
            job_id = client.post("/api/downloads", json={"id": link["id"], "folder": "Movies"}).json()["jobs"][0]["id"]
            for _ in range(200):
                job = client.get("/api/downloads").json()["jobs"][0]
                if job["status"] == "done":
                    break
                time.sleep(0.01)
            assert (root / "Movies" / job["name"]).exists()
            r = client.delete(f"/api/downloads/{job_id}", params={"delete_file": "true"}).json()
            assert r == {"ok": True, "file_deleted": True}
            assert not (root / "Movies" / job["name"]).exists()
            assert (root / "Movies" / "keep.txt").exists()  # nothing else touched
            assert client.get("/api/downloads").json()["jobs"] == []

    def test_download_rejects_folder_escape(self, data_dir, tmp_path):
        with app_client(data_dir=data_dir, enable_mock=True, download_dir=str(tmp_path / "dl")) as client:
            r = client.post("/api/downloads", json={"id": "x", "folder": "../../etc"})
            assert r.status_code == 400

    def test_bad_id_reported_per_link(self, data_dir, tmp_path):
        with app_client(data_dir=data_dir, enable_mock=True, download_dir=str(tmp_path / "dl")) as client:
            r = client.post("/api/downloads", json={"ids": ["nope"], "folder": ""}).json()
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


class TestClassify:
    @pytest.mark.parametrize(
        "name,expected",
        [
            ("Pioneer.One.S01E01.1080p.WEB-DL.mkv", ["Series", "Pioneer One"]),
            ("Show.1x05.avi", ["Series", "Show"]),
            ("Show Name Season 2 Episode 3.mp4", ["Series", "Show Name"]),
            ("Show.Name.2019.S01E01.mkv", ["Series", "Show Name"]),
            ("from.s02e03.mkv", ["Series", "From"]),
            ("Breaking.Bad.S03.COMPLETE.1080p.mkv", ["Series", "Breaking Bad"]),
            ("Show.S01E01.FRENCH.srt", ["Series", "Show"]),
            ("Big.Buck.Bunny.2160p.HDR.mkv", ["Films", "Big Buck Bunny"]),
            ("Blade.Runner.2049.2017.1080p.BluRay.x264.mkv", ["Films", "Blade Runner 2049 (2017)"]),
            ("2001.A.Space.Odyssey.1968.REMUX.mkv", ["Films", "2001 A Space Odyssey (1968)"]),
            ("The Matrix (1999) [1080p].mp4", ["Films", "The Matrix (1999)"]),
            ("Dune.Part.Two.2024.MULTI.TRUEFRENCH.2160p.WEB-DL.mkv", ["Films", "Dune Part Two (2024)"]),
            ("Inception.mkv", ["Films", "Inception"]),
            ("ubuntu-24.04.2-desktop-amd64.iso", []),
            ("photos-backup-2025.tar", []),
            ("Some.Show.S01E01.nfo", []),
        ],
    )
    def test_classify(self, name, expected):
        assert classify(name) == expected

    def test_custom_folder_names(self):
        assert classify("Inception.mkv", "Movies", "TV")[0] == "Movies"
        assert classify("A.S01E01.mkv", "Movies", "TV")[0] == "TV"

    def test_resolve_child_reuses_other_case(self, tmp_path):
        (tmp_path / "FROM").mkdir()
        assert resolve_child(tmp_path, "From") == tmp_path / "FROM"
        assert resolve_child(tmp_path, "Other") == tmp_path / "Other"


class TestOrganizeApi:
    def test_settings_roundtrip(self, data_dir, tmp_path):
        with app_client(data_dir=data_dir, download_dir=str(tmp_path)) as client:
            body = client.get("/api/download-folder").json()
            assert (body["organize"], body["movies_dir"], body["series_dir"]) == (True, "Films", "Series")
            body = client.put("/api/download-folder", json={"movies_dir": "Movies", "series_dir": "TV/Shows"}).json()
            assert body["movies_dir"] == "Movies" and body["series_dir"] == "TV_Shows"
            assert client.put("/api/download-folder", json={"organize": False}).json()["organize"] is False
            assert client.get("/api/download-folder").json()["movies_dir"] == "Movies"
            assert client.put("/api/download-folder", json={"series_dir": ".."}).status_code == 400
            assert client.put("/api/download-folder", json={}).status_code == 400

    def test_downloads_sorted_into_title_folders(self, data_dir, tmp_path):
        root = tmp_path / "dl"
        with app_client(data_dir=data_dir, enable_mock=True, download_dir=str(root)) as client:
            client.app.state.downloads._client = httpx.AsyncClient(transport=_transport())
            (root / "Series" / "PIONEER ONE").mkdir(parents=True)  # existing folder, other case
            links = {l["name"]: l["id"] for l in client.get("/api/links").json()["links"]}
            ids = [
                links["Big.Buck.Bunny.2160p.HDR.mkv"],
                links["Pioneer.One.S01E01.1080p.WEB-DL.mkv"],
                links["Pioneer.One.S02E01.1080p.WEB-DL.mkv"],
                links["ubuntu-24.04.2-desktop-amd64.iso"],
            ]
            jobs = client.post("/api/downloads", json={"ids": ids, "folder": ""}).json()["jobs"]
            assert [j["folder"] for j in jobs] == ["Films/Big Buck Bunny", "Series/PIONEER ONE", "Series/PIONEER ONE", ""]
            for _ in range(300):
                if all(j["status"] == "done" for j in client.get("/api/downloads").json()["jobs"]):
                    break
                time.sleep(0.01)
        assert (root / "Films" / "Big Buck Bunny" / "Big.Buck.Bunny.2160p.HDR.mkv").exists()
        assert (root / "Series" / "PIONEER ONE" / "Pioneer.One.S01E01.1080p.WEB-DL.mkv").exists()
        assert (root / "Series" / "PIONEER ONE" / "Pioneer.One.S02E01.1080p.WEB-DL.mkv").exists()
        assert (root / "ubuntu-24.04.2-desktop-amd64.iso").exists()


class TestSeparateFolders:
    """Films and series in two different folders (e.g. two volumes mounted in the compose file)."""

    def _run(self, client, ids):
        jobs = client.post("/api/downloads", json={"ids": ids}).json()["jobs"]
        for _ in range(300):
            if all(j["status"] == "done" for j in client.get("/api/downloads").json()["jobs"]):
                break
            time.sleep(0.01)
        return jobs

    def _ids(self, client):
        links = {l["name"]: l["id"] for l in client.get("/api/links").json()["links"]}
        return [links["Big.Buck.Bunny.2160p.HDR.mkv"], links["Pioneer.One.S01E01.1080p.WEB-DL.mkv"],
                links["ubuntu-24.04.2-desktop-amd64.iso"]]

    def test_chosen_in_the_app(self, data_dir, tmp_path):
        movies, series, other = tmp_path / "movies", tmp_path / "series", tmp_path / "dl"
        for d in (movies, series, other):
            d.mkdir()
        rel = lambda p: str(p).lstrip("/")  # noqa: E731
        with app_client(data_dir=data_dir, enable_mock=True) as client:
            client.app.state.downloads._client = httpx.AsyncClient(transport=_transport())
            assert client.get("/api/download-folder").json()["movies_folder"] is None
            body = client.put("/api/download-folder", json={"movies_folder": rel(movies), "series_folder": rel(series),
                                                              "folder": rel(other)}).json()
            assert (body["movies_folder"], body["series_folder"]) == (rel(movies), rel(series))
            self._run(client, self._ids(client))
        assert (movies / "Big Buck Bunny" / "Big.Buck.Bunny.2160p.HDR.mkv").exists()
        assert (series / "Pioneer One" / "Pioneer.One.S01E01.1080p.WEB-DL.mkv").exists()
        assert (other / "ubuntu-24.04.2-desktop-amd64.iso").exists()
        assert not (other / "Films").exists() and not (other / "Series").exists()

    def test_only_films_has_its_own_folder(self, data_dir, tmp_path):
        movies, other = tmp_path / "movies", tmp_path / "dl"
        movies.mkdir(); other.mkdir()
        with app_client(data_dir=data_dir, enable_mock=True) as client:
            client.app.state.downloads._client = httpx.AsyncClient(transport=_transport())
            client.put("/api/download-folder", json={"movies_folder": str(movies).lstrip("/"), "folder": str(other).lstrip("/")})
            self._run(client, self._ids(client))
        assert (movies / "Big Buck Bunny").is_dir()
        assert (other / "Series" / "Pioneer One").is_dir()  # old behaviour for the kind without its own folder

    def test_without_a_general_folder_other_files_follow_the_films(self, data_dir, tmp_path):
        movies, series = tmp_path / "movies", tmp_path / "series"
        movies.mkdir(); series.mkdir()
        with app_client(data_dir=data_dir, enable_mock=True) as client:
            client.app.state.downloads._client = httpx.AsyncClient(transport=_transport())
            client.put("/api/download-folder", json={"movies_folder": str(movies).lstrip("/"), "series_folder": str(series).lstrip("/")})
            self._run(client, self._ids(client))
        assert (movies / "ubuntu-24.04.2-desktop-amd64.iso").exists()
        assert (series / "Pioneer One").is_dir()

    def test_env_defaults_and_ui_override(self, data_dir, tmp_path):
        movies, series, alt = tmp_path / "movies", tmp_path / "series", tmp_path / "alt"
        for d in (movies, series, alt):
            d.mkdir()
        with app_client(data_dir=data_dir, movies_folder=str(movies), series_folder=str(series)) as client:
            body = client.get("/api/download-folder").json()
            assert (body["movies_folder"], body["series_folder"]) == (str(movies).lstrip("/"), str(series).lstrip("/"))
            body = client.put("/api/download-folder", json={"movies_folder": str(alt).lstrip("/")}).json()
            assert body["movies_folder"] == str(alt).lstrip("/")
            # null clears the choice -> back to the env default
            body = client.put("/api/download-folder", json={"movies_folder": None}).json()
            assert body["movies_folder"] == str(movies).lstrip("/")

    def test_missing_folder_is_rejected_and_ignored(self, data_dir, tmp_path):
        with app_client(data_dir=data_dir, movies_folder=str(tmp_path / "not-mounted")) as client:
            assert client.get("/api/download-folder").json()["movies_folder"] is None  # never recreated silently
            r = client.put("/api/download-folder", json={"series_folder": str(tmp_path / "nope").lstrip("/")})
            assert r.status_code == 400

    def test_locked_root_keeps_them_inside(self, data_dir, tmp_path):
        root = tmp_path / "dl"
        (root / "Films").mkdir(parents=True)
        with app_client(data_dir=data_dir, download_dir=str(root)) as client:
            assert client.put("/api/download-folder", json={"movies_folder": "Films"}).json()["movies_folder"] == "Films"
            assert client.put("/api/download-folder", json={"movies_folder": "../outside"}).status_code == 400
