from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field

from . import addons as addons_client
from . import vault, watchfolder
from .downloader import (
    DownloadManager,
    FolderError,
    is_persistent,
    list_folders,
    load_saved_folder,
    make_folder,
    rel_of,
    safe_filename,
    safe_subpath,
    load_prefs,
    save_prefs,
)
from .aggregator import Aggregator, filter_sort
from .config import Settings, get_settings
from .discover import DiscoverHub

_WEB = Path(__file__).parent / "web" / "index.html"
_CONFIG_FIELDS = ("realdebrid", "alldebrid", "torbox")


class ResolveRequest(BaseModel):
    """Link ids to turn into direct download URLs."""

    ids: list[str] | None = Field(default=None, description="Opaque link ids to resolve.")
    id: str | None = Field(default=None, description="A single link id (shorthand for ids=[id]).")


class DeleteRequest(BaseModel):
    """Link ids to delete from their provider accounts."""

    ids: list[str] | None = Field(default=None, description="Opaque link ids to delete.")
    id: str | None = Field(default=None, description="A single link id (shorthand for ids=[id]).")


class WatchFolderDropRequest(BaseModel):
    """Link ids to resolve and drop into the watch folder as a JD2 link file."""

    ids: list[str] | None = Field(default=None, description="Opaque link ids to resolve.")
    id: str | None = Field(default=None, description="A single link id (shorthand for ids=[id]).")
    name: str | None = Field(
        default=None,
        description="Label for the dropped file, e.g. the item's display name. Sanitized and timestamped server-side.",
    )


class DownloadRequest(BaseModel):
    """Link ids to resolve and download, server-side, into a folder under
    DEBRID_HUB_DOWNLOAD_DIR."""

    ids: list[str] | None = Field(default=None, description="Opaque link ids to download.")
    id: str | None = Field(default=None, description="A single link id (shorthand for ids=[id]).")
    folder: str | None = Field(
        default=None,
        description="Destination, relative to the browse root ('' = the root). Omit to use the folder saved via PUT /api/download-folder.",
    )


class SetFolderRequest(BaseModel):
    """Direct-download settings. Omit a field to leave it unchanged."""

    folder: str | None = Field(default=None, description="Folder path relative to the browse root ('' = the root).")
    organize: bool | None = Field(
        default=None,
        description="Sort downloads into <movies_dir>/<Title (Year)>/ and <series_dir>/<Show>/ subfolders.",
    )
    movies_dir: str | None = Field(default=None, description="Name of the movies subfolder (default 'Films').")
    series_dir: str | None = Field(default=None, description="Name of the series subfolder (default 'Series').")
    movies_folder: str | None = Field(
        default=None,
        description="Dedicated folder for films (relative to the browse root), e.g. a mounted volume. Send null to clear it.",
    )
    series_folder: str | None = Field(
        default=None,
        description="Dedicated folder for series (relative to the browse root). Send null to clear it.",
    )


class CreateFolderRequest(BaseModel):
    """A new folder to create inside `path` (relative to the download root)."""

    path: str = Field(default="", description="Parent folder, relative to the download root.")
    name: str = Field(description="Name of the folder to create.")


class ConfigRequest(BaseModel):
    """Provider API keys to store, encrypted. Omit a field to leave it unchanged;
    send an empty string to clear it."""

    realdebrid: str | None = None
    alldebrid: str | None = None
    torbox: str | None = None


class AddAddonRequest(BaseModel):
    """A Stremio-protocol addon manifest URL to add, encrypted at rest. May
    embed a personal config token in the path -- never returned by any
    endpoint once stored."""

    url: str = Field(description="The addon's manifest.json URL.")


class TriggerRequest(BaseModel):
    """An opaque stream token from GET /api/discover/streams."""

    token: str


class FavoriteRequest(BaseModel):
    """A catalog item to favorite -- just enough to render its poster card
    again later without re-querying any addon."""

    type: str
    id: str
    name: str | None = None
    poster: str | None = None
    year: str | None = None


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    try:  # re-encrypt a store written by an older (non post-quantum) version, once, before anything reads it
        vault.migrate_legacy(settings.data_dir, settings.secret_key)
    except Exception as exc:  # noqa: BLE001 -- surfaced again by the store itself ("Cannot decrypt ...")
        logging.getLogger("debrid_hub").error("Store migration failed: %s", exc)
    agg = Aggregator(settings)
    discover = DiscoverHub(settings)
    cleaner = watchfolder.WatchFolderCleaner(settings)
    # DEBRID_HUB_DOWNLOAD_DIR, when set, locks direct downloads inside it.
    # Unset, the folder is picked in the UI from anywhere on the server.
    browse_root = settings.download_dir or "/"
    locked = bool(settings.download_dir)
    downloads = DownloadManager(browse_root, settings.download_concurrency)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        cleaner.start()
        yield
        await cleaner.stop()
        await downloads.aclose()
        await agg.aclose()
        await discover.aclose()

    app = FastAPI(title="Debrid Hub", version="1.0.0", lifespan=lifespan)
    # Exposed for tests (e.g. injecting a mock transport into discover._client)
    # and introspection -- standard FastAPI pattern, not used by any route.
    app.state.agg = agg
    app.state.discover = discover
    app.state.downloads = downloads

    async def auth(authorization: str | None = Header(default=None)) -> None:
        if settings.api_key and authorization != f"Bearer {settings.api_key}":
            raise HTTPException(status_code=401, detail="Missing or invalid API key.")

    @app.get("/api/providers", dependencies=[Depends(auth)])
    async def providers():
        health = await agg.health()
        caps = agg.provider_caps()
        return {
            "auth_required": bool(settings.api_key),
            "providers": [
                {
                    "name": n,
                    "healthy": health.get(n, False),
                    "capabilities": caps.get(n, []),
                }
                for n in agg.provider_names
            ],
        }

    @app.get("/api/config", dependencies=[Depends(auth)])
    async def get_config():
        """Which provider credentials are set, and from where. Never returns keys."""
        return {
            "providers": agg.credential_status(),
            "encrypted": True,
            "store_error": agg.store_error or None,
        }

    @app.put("/api/config", dependencies=[Depends(auth)])
    async def set_config(body: ConfigRequest):
        """Store provider keys (encrypted). Body: any of realdebrid/alldebrid/torbox.
        An empty value clears that key. Keys not present in the body are unchanged."""
        sent = body.model_dump(exclude_unset=True)
        updates = {k: sent[k] for k in _CONFIG_FIELDS if k in sent}
        if not updates:
            raise HTTPException(
                status_code=400,
                detail=f"Provide at least one of: {', '.join(_CONFIG_FIELDS)}.",
            )
        try:
            agg.set_credentials(updates)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": True, "providers": agg.credential_status()}

    @app.delete("/api/config/{provider}", dependencies=[Depends(auth)])
    async def delete_config(provider: str):
        if provider not in _CONFIG_FIELDS:
            raise HTTPException(status_code=404, detail=f"Unknown provider '{provider}'.")
        try:
            agg.delete_credential(provider)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": True, "providers": agg.credential_status()}

    @app.post("/api/config/reload", dependencies=[Depends(auth)])
    async def reload_config():
        """Re-read the encrypted credential store from disk and rebuild providers
        from it, without changing any key. `GET /api/config` already always
        reflects the file's current contents, but the live providers used for
        listing/resolving/deleting only pick up a change on reload. Use this
        after updating the store out-of-band -- e.g. `debrid-hub config set`
        run via `docker compose exec`, or a pre-encrypted `secrets.enc` dropped
        into the mounted data directory while the server is already running."""
        try:
            agg.reload()
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": True, "providers": agg.credential_status()}

    @app.get("/api/links", dependencies=[Depends(auth)])
    async def links(
        search: str | None = None,
        provider: str | None = None,
        kind: str | None = None,
        sort: str = "name",
        order: str = "asc",
        refresh: bool = False,
        debug: bool = False,
    ):
        """`debug=true` forces a live refresh and includes, per provider, every
        outbound HTTP call made while listing (method, url, redacted params,
        status, response body) -- for diagnosing a provider API change."""
        all_links = await agg.list_links(force=refresh, debug=debug)
        items = filter_sort(all_links, search, provider, kind, sort, order)
        resp = {
            "count": len(items),
            "total": len(all_links),
            "errors": agg.errors,
            "links": [l.to_dict() for l in items],
        }
        if debug:
            resp["debug"] = agg.debug_logs
        return resp

    @app.post("/api/resolve", dependencies=[Depends(auth)])
    async def resolve(body: ResolveRequest):
        ids = body.ids or ([body.id] if body.id else None)
        if not ids:
            raise HTTPException(status_code=400, detail="Provide 'id' or 'ids'.")
        out: dict[str, dict] = {}
        for link_id in ids:
            try:
                out[link_id] = {"url": await agg.resolve(link_id)}
            except Exception as exc:  # noqa: BLE001
                out[link_id] = {"error": f"{type(exc).__name__}: {exc}"}
        return {"resolved": out}

    @app.post("/api/delete", dependencies=[Depends(auth)])
    async def delete_links(body: DeleteRequest):
        """Delete one or more links from their provider accounts. Per-id result is
        {"ok": true} or {"error": "..."}. Note some providers can only delete a
        whole torrent/magnet, which removes every file inside it."""
        ids = body.ids or ([body.id] if body.id else None)
        if not ids:
            raise HTTPException(status_code=400, detail="Provide 'id' or 'ids'.")
        out: dict[str, dict] = {}
        for link_id in ids:
            try:
                await agg.delete(link_id)
                out[link_id] = {"ok": True}
            except Exception as exc:  # noqa: BLE001
                out[link_id] = {"error": f"{type(exc).__name__}: {exc}"}
        return {"deleted": out}

    # -- Watch folder: drop resolved URLs as a text file for JD2 FolderWatch -
    # Alternative to the clipboard-based "Copy for JD2" flow: instead of
    # copying URLs, write them into a file inside a mounted folder that
    # JDownloader2's FolderWatch extension is watching. See README.

    @app.get("/api/watchfolder", dependencies=[Depends(auth)])
    async def watchfolder_status():
        return {
            "enabled": bool(settings.watch_dir),
            "cleanup_minutes": settings.watch_cleanup_minutes,
        }

    @app.post("/api/watchfolder/drop", dependencies=[Depends(auth)])
    async def watchfolder_drop(body: WatchFolderDropRequest):
        if not settings.watch_dir:
            raise HTTPException(status_code=400, detail="No watch folder configured (set DEBRID_HUB_WATCH_DIR).")
        ids = body.ids or ([body.id] if body.id else None)
        if not ids:
            raise HTTPException(status_code=400, detail="Provide 'id' or 'ids'.")
        urls: list[str] = []
        errors: dict[str, str] = {}
        for link_id in ids:
            try:
                urls.append(await agg.resolve(link_id))
            except Exception as exc:  # noqa: BLE001
                errors[link_id] = f"{type(exc).__name__}: {exc}"
        if not urls:
            return {"ok": False, "written": 0, "errors": errors}
        label = body.name or (f"{len(urls)}_links" if len(urls) > 1 else "download")
        try:
            path = watchfolder.write_drop(settings.watch_dir, label, urls)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": True, "written": len(urls), "file": path.name, "errors": errors or None}

    # -- Direct downloads: the server fetches files into a folder itself ---
    # No JDownloader2 involved. The destination is picked in the UI and saved
    # in the data dir. Paths in this API are relative to the browse root:
    # DEBRID_HUB_DOWNLOAD_DIR if set (and confined to it), else the server's
    # filesystem root. See downloader.py.

    def _current_folder() -> str | None:
        saved = load_saved_folder(settings.data_dir)
        if saved is not None:
            try:
                target = safe_subpath(browse_root, saved)
                if target.is_dir():
                    return saved
            except FolderError:
                pass
        return "" if locked else None

    def _kind_folder(kind: str) -> str | None:
        """The dedicated folder for "movies" / "series": the one chosen in the UI, else the DEBRID_HUB_*_FOLDER
        default. Only if it exists (a volume that failed to mount must not be silently recreated in the container)."""
        saved = load_prefs(settings.data_dir)[f"{kind}_folder"]
        for candidate in (saved, getattr(settings, f"{kind}_folder") or None):
            if candidate is None:
                continue
            try:
                target = safe_subpath(browse_root, candidate)
            except FolderError:
                continue
            if target.is_dir():
                return rel_of(browse_root, target)
        return None

    def _organize_prefs() -> dict | None:
        prefs = load_prefs(settings.data_dir)
        if not prefs["organize"]:
            return None
        return {**prefs, "movies_folder": _kind_folder("movies"), "series_folder": _kind_folder("series")}

    def _download_settings() -> dict:
        prefs = load_prefs(settings.data_dir)
        folder = _current_folder()
        persistent = is_persistent(safe_subpath(browse_root, folder)) if folder is not None else None
        kinds = {}
        for kind in ("movies", "series"):
            rel = _kind_folder(kind)
            kinds[f"{kind}_folder"] = rel
            kinds[f"{kind}_persistent"] = is_persistent(safe_subpath(browse_root, rel)) if rel is not None else None
        return {
            **kinds,
            "enabled": True,
            "locked": locked,
            "folder": folder,
            "persistent": persistent,
            "organize": prefs["organize"],
            "movies_dir": prefs["movies_dir"],
            "series_dir": prefs["series_dir"],
        }

    @app.get("/api/download-folder", dependencies=[Depends(auth)])
    async def get_download_folder():
        """Direct-download settings: the destination folder (`null` if none
        chosen yet), whether it's locked under DEBRID_HUB_DOWNLOAD_DIR,
        whether -- inside a container -- it's on a mounted volume
        (`persistent`), and the auto-sorting options."""
        return _download_settings()

    @app.put("/api/download-folder", dependencies=[Depends(auth)])
    async def set_download_folder(body: SetFolderRequest):
        """Update any of the direct-download settings (saved in the data dir)."""
        updates: dict = {}
        if body.folder is not None:
            try:
                target = safe_subpath(browse_root, body.folder)
            except FolderError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            if not target.is_dir():
                raise HTTPException(status_code=400, detail="Folder does not exist.")
            updates["folder"] = rel_of(browse_root, target)
        if body.organize is not None:
            updates["organize"] = body.organize
        for key in ("movies_dir", "series_dir"):
            value = getattr(body, key)
            if value is not None:
                clean = safe_filename(value)
                if not clean:
                    raise HTTPException(status_code=400, detail=f"Invalid folder name for {key}.")
                updates[key] = clean
        for key in ("movies_folder", "series_folder"):
            if key not in body.model_fields_set:
                continue
            value = getattr(body, key)
            if value is None:  # explicit null: back to <folder>/<Films|Series>
                updates[key] = None
                continue
            try:
                target = safe_subpath(browse_root, value)
            except FolderError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            if not target.is_dir():
                raise HTTPException(status_code=400, detail="Folder does not exist.")
            updates[key] = rel_of(browse_root, target)
        if not updates:
            raise HTTPException(status_code=400, detail="Nothing to update.")
        try:
            save_prefs(settings.data_dir, **updates)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": True, **_download_settings()}

    @app.get("/api/download-folders", dependencies=[Depends(auth)])
    async def download_folders(path: str = ""):
        """Subfolders of `path` (relative to the browse root), for the picker."""
        try:
            return {"enabled": True, "locked": locked, **list_folders(browse_root, path)}
        except FolderError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"Can't read this folder: {exc.strerror or exc}")

    @app.post("/api/download-folders", dependencies=[Depends(auth)])
    async def create_download_folder(body: CreateFolderRequest):
        try:
            return {"ok": True, "path": make_folder(browse_root, body.path, body.name)}
        except FolderError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"Can't create folder: {exc.strerror or exc}")

    @app.get("/api/downloads", dependencies=[Depends(auth)])
    async def list_downloads():
        return {"enabled": downloads.enabled, "jobs": downloads.jobs()}

    @app.post("/api/downloads", dependencies=[Depends(auth)])
    async def start_downloads(body: DownloadRequest):
        """Resolve each id and queue a server-side download into `folder`.
        Per-id failures (resolve errors) are reported in `errors`."""
        ids = body.ids or ([body.id] if body.id else None)
        if not ids:
            raise HTTPException(status_code=400, detail="Provide 'id' or 'ids'.")
        organize = _organize_prefs()
        folder = body.folder if body.folder is not None else _current_folder()
        if folder is None and organize:  # no general folder: files that aren't a film/episode follow the films/series ones
            folder = organize["movies_folder"] if organize["movies_folder"] is not None else organize["series_folder"]
        if folder is None:
            raise HTTPException(status_code=400, detail="Choose a download folder first.")
        try:
            target = safe_subpath(browse_root, folder)
        except FolderError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(status_code=400, detail=f"Can't use this folder: {exc.strerror or exc}")
        try:
            names = {l.id: l.name for l in await agg.list_links()}
        except Exception:  # noqa: BLE001 -- names are only a nicety
            names = {}
        jobs: list[dict] = []
        errors: dict[str, str] = {}
        for link_id in ids:
            try:
                url = await agg.resolve(link_id)
                jobs.append(downloads.enqueue(url, folder, names.get(link_id), organize).to_dict())
            except Exception as exc:  # noqa: BLE001
                errors[link_id] = f"{type(exc).__name__}: {exc}"
        return {"ok": bool(jobs), "queued": len(jobs), "jobs": jobs, "errors": errors or None}

    @app.post("/api/downloads/{job_id}/cancel", dependencies=[Depends(auth)])
    async def cancel_download(job_id: str):
        if not await downloads.cancel(job_id):
            raise HTTPException(status_code=404, detail="Unknown download.")
        return {"ok": True, "job": downloads.get(job_id).to_dict()}

    @app.delete("/api/downloads/{job_id}", dependencies=[Depends(auth)])
    async def remove_download(job_id: str, delete_file: bool = False):
        """Forget a finished/failed/cancelled job. The file on disk is kept,
        unless `delete_file=true` (then the downloaded file is deleted too).
        Cancelling a running download always deletes its partial file."""
        job = downloads.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="Unknown download.")
        try:
            removed = downloads.remove(job_id, delete_file=delete_file)
        except OSError as exc:
            raise HTTPException(status_code=500, detail=f"Can't delete file: {exc.strerror or exc}")
        if not removed:
            raise HTTPException(status_code=409, detail="Download still running -- cancel it first.")
        return {"ok": True, "file_deleted": bool(delete_file and job.path is not None)}

    @app.post("/api/downloads/clear", dependencies=[Depends(auth)])
    async def clear_downloads():
        """Forget every finished/failed/cancelled job (files on disk are kept)."""
        return {"ok": True, "removed": downloads.clear_finished()}

    # -- Discover: search/browse content via Stremio-protocol addons --------
    # Addon manifest URLs (which commonly embed a personal config token) are
    # encrypted at rest exactly like provider keys and never returned by any
    # endpoint below -- only safe summaries and opaque stream tokens leave
    # this server. See discover.py.

    @app.get("/api/addons", dependencies=[Depends(auth)])
    async def list_addons():
        """Configured content-discovery addons. Never includes the manifest URL."""
        return {"addons": discover.list_addons(), "store_error": discover.store_error or None}

    @app.post("/api/addons", dependencies=[Depends(auth)])
    async def add_addon(body: AddAddonRequest):
        try:
            result = await discover.add_addon(body.url)
        except addons_client.AddonError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=400, detail=f"Could not reach that URL: {exc}")
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"{type(exc).__name__}: {exc}")
        return {"ok": True, "addon": result}

    @app.delete("/api/addons/{addon_id}", dependencies=[Depends(auth)])
    async def remove_addon(addon_id: str):
        discover.remove_addon(addon_id)
        return {"ok": True}

    @app.get("/api/discover/catalogs", dependencies=[Depends(auth)])
    async def discover_catalogs():
        """Every (addon, catalog) pair -- what the Discover view renders as a
        browsable section, e.g. one per streaming service."""
        return {"sections": discover.catalog_sections()}

    @app.get("/api/discover/catalog", dependencies=[Depends(auth)])
    async def discover_catalog(addon: str, type: str, catalog: str, genre: str | None = None, skip: int = 0):
        try:
            items = await discover.browse(addon, type, catalog, genre=genre, skip=skip)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc))
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Addon request failed: {exc}")
        return {"items": items}

    @app.get("/api/discover/search", dependencies=[Depends(auth)])
    async def discover_search(q: str, type: str | None = None):
        if not q.strip():
            raise HTTPException(status_code=400, detail="Provide 'q'.")
        return {"items": await discover.search(q, type_=type)}

    @app.get("/api/discover/meta", dependencies=[Depends(auth)])
    async def discover_meta(type: str, id: str):
        m = await discover.meta(type, id)
        if m is None:
            raise HTTPException(status_code=404, detail="No addon returned metadata for this id.")
        return {"meta": m}

    @app.get("/api/discover/streams", dependencies=[Depends(auth)])
    async def discover_streams(type: str, id: str):
        return {"streams": await discover.streams(type, id)}

    @app.get("/api/favorites", dependencies=[Depends(auth)])
    async def list_favorites():
        return {"favorites": discover.list_favorites()}

    @app.post("/api/favorites", dependencies=[Depends(auth)])
    async def add_favorite(body: FavoriteRequest):
        entry = discover.add_favorite(body.type, body.id, body.model_dump())
        return {"favorite": entry}

    @app.delete("/api/favorites", dependencies=[Depends(auth)])
    async def remove_favorite(type: str, id: str):
        discover.remove_favorite(type, id)
        return {"ok": True}

    @app.post("/api/discover/add", dependencies=[Depends(auth)])
    async def discover_add(body: TriggerRequest):
        """Resolve a chosen stream -- for a debrid-integrated addon, this is
        the step that actually adds the release to the user's debrid account."""
        try:
            status, detail = await discover.trigger(body.token)
        except (KeyError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        except httpx.HTTPError as exc:
            raise HTTPException(status_code=502, detail=f"Addon request failed: {exc}")
        ok = 200 <= status < 400
        return {"ok": ok, "status": status, "detail": detail}

    @app.get("/health")
    async def health():
        return {"status": "ok", "providers": agg.provider_names}

    @app.get("/", response_class=HTMLResponse)
    async def index():
        return _WEB.read_text(encoding="utf-8")

    return app


app = create_app()
