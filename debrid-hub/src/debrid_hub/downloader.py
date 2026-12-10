"""Server-side downloads: fetch a resolved direct URL straight into a folder
on the server (typically a mounted volume), as an alternative to handing the
URL to JDownloader2.

Every path a client sends is *relative to* `settings.download_dir` and is
confined to it -- see `safe_subpath`. Files are written to `<name>.part` and
renamed only once complete, so a half-written file never looks finished.
"""
from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx

_BAD_CHARS = re.compile(r'[\x00-\x1f<>:"/\\|?*]+')
_CD_FILENAME_STAR = re.compile(r"filename\*\s*=\s*[^']*'[^']*'([^;]+)", re.I)
_CD_FILENAME = re.compile(r'filename\s*=\s*"?([^";]+)"?', re.I)
_MAX_NAME_LEN = 200
_CHUNK = 1024 * 256

ACTIVE_STATES = ("queued", "downloading")


class FolderError(ValueError):
    """A client-supplied folder path is invalid or escapes the download root."""


def safe_filename(name: str) -> str:
    """Keep a human-readable filename (spaces, accents, brackets) but drop
    anything that could act as a path separator or is invalid on common
    filesystems."""
    cleaned = _BAD_CHARS.sub("_", (name or "").strip()).strip(" .")
    if cleaned in ("", ".", ".."):
        return ""
    if len(cleaned) > _MAX_NAME_LEN:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and 0 < len(ext) <= 10:
            cleaned = stem[: _MAX_NAME_LEN - len(ext) - 1] + "." + ext
        else:
            cleaned = cleaned[:_MAX_NAME_LEN]
    return cleaned


def _norm_rel(rel: str | None) -> str:
    parts = [p for p in (rel or "").replace("\\", "/").split("/") if p not in ("", ".")]
    return "/".join(parts)


def safe_subpath(root: str, rel: str | None) -> Path:
    """Resolve `rel` (a '/'-separated path relative to `root`) and make sure
    the result stays inside `root` -- no '..' or symlink escapes."""
    if not root:
        raise FolderError("No download folder configured (set DEBRID_HUB_DOWNLOAD_DIR).")
    base = Path(root).resolve()
    target = (base / _norm_rel(rel)).resolve()
    if target != base and base not in target.parents:
        raise FolderError("Folder is outside the download directory.")
    return target


def rel_of(root: str, path: Path) -> str:
    """`path` relative to `root`, '/'-separated; '' for the root itself."""
    base, target = Path(root).resolve(), path.resolve()
    return "" if target == base else target.relative_to(base).as_posix()


def list_folders(root: str, rel: str | None = None) -> dict:
    """Subfolders of `root/rel` (hidden ones skipped), for the folder picker."""
    base = Path(root).resolve() if root else None
    target = safe_subpath(root, rel)
    if base == target:
        base.mkdir(parents=True, exist_ok=True)
    if not target.is_dir():
        raise FolderError("Folder does not exist.")
    folders = sorted(
        (e.name for e in target.iterdir() if e.is_dir() and not e.name.startswith(".")),
        key=str.lower,
    )
    path = rel_of(root, target)
    parent = None if not path else (path.rsplit("/", 1)[0] if "/" in path else "")
    return {"path": path, "parent": parent, "folders": folders, "persistent": is_persistent(target)}


def make_folder(root: str, rel: str | None, name: str) -> str:
    """Create `name` inside `root/rel`; returns the new folder's relative path."""
    clean = safe_filename(name)
    if not clean or clean.startswith("."):
        raise FolderError("Invalid folder name.")
    parent = safe_subpath(root, rel)
    if not parent.is_dir():
        raise FolderError("Parent folder does not exist.")
    target = safe_subpath(root, (rel_of(root, parent) + "/" + clean).lstrip("/"))
    target.mkdir(exist_ok=True)
    return rel_of(root, target)


# -- Saved destination folder (chosen in the UI, persisted in the data dir) -

_PREFS_FILE = "download.json"


def load_saved_folder(data_dir: str) -> str | None:
    """The destination folder last chosen in the UI, or None if never set."""
    try:
        data = json.loads((Path(data_dir) / _PREFS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    folder = data.get("folder") if isinstance(data, dict) else None
    return folder if isinstance(folder, str) else None


def save_folder(data_dir: str, folder: str) -> None:
    path = Path(data_dir) / _PREFS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"folder": folder}), encoding="utf-8")


# -- "Will this survive a container recreate?" -----------------------------

def _unescape_mount(p: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), p)


def mount_points(mountinfo: str) -> list[str]:
    """Mount points listed in a /proc/self/mountinfo dump."""
    points = []
    for line in mountinfo.splitlines():
        fields = line.split()
        if len(fields) > 4:
            points.append(_unescape_mount(fields[4]))
    return points


def is_persistent(path: Path, in_container: bool | None = None, mountinfo: str | None = None) -> bool | None:
    """Inside a container, whether `path` lives on a mounted volume (True) or
    in the container's own writable layer, which is thrown away when the
    container is recreated (False). None outside a container / when unknown."""
    if in_container is None:
        in_container = Path("/.dockerenv").exists() or Path("/run/.containerenv").exists()
    if not in_container:
        return None
    if mountinfo is None:
        try:
            mountinfo = Path("/proc/self/mountinfo").read_text(encoding="utf-8")
        except OSError:
            return None
    target = path.as_posix().rstrip("/") or "/"
    best = "/"
    for mp in mount_points(mountinfo):
        mp_norm = mp.rstrip("/") or "/"
        if mp_norm == "/" or mp_norm.startswith(("/proc", "/sys", "/dev")):
            continue
        if (target == mp_norm or target.startswith(mp_norm + "/")) and len(mp_norm) > len(best):
            best = mp_norm
    return best != "/"


def filename_from_response(resp: httpx.Response) -> str:
    cd = resp.headers.get("content-disposition", "")
    m = _CD_FILENAME_STAR.search(cd)
    if m:
        return safe_filename(unquote(m.group(1).strip()))
    m = _CD_FILENAME.search(cd)
    if m:
        return safe_filename(m.group(1).strip())
    return safe_filename(unquote(Path(urlparse(str(resp.url)).path).name))


def unique_path(folder: Path, name: str) -> Path:
    """`folder/name`, or `folder/name (1).ext`, ... if it (or its .part) exists."""
    candidate = folder / name
    stem, ext = Path(name).stem, Path(name).suffix
    n = 1
    while candidate.exists() or candidate.with_name(candidate.name + ".part").exists():
        candidate = folder / f"{stem} ({n}){ext}"
        n += 1
    return candidate


@dataclass
class Job:
    id: str
    url: str
    folder: str                 # relative to the download root
    name: str                   # requested filename (may be refined from headers)
    status: str = "queued"      # queued | downloading | done | error | cancelled
    size: int | None = None
    downloaded: int = 0
    speed: float = 0.0          # bytes/s, smoothed
    error: str | None = None
    created: float = field(default_factory=time.time)
    finished: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    path: Path | None = field(default=None, repr=False)   # the completed file, once written

    def to_dict(self) -> dict:
        # Never return `url`: it's a live, often account-bound, direct link.
        return {
            "id": self.id,
            "name": self.name,
            "folder": self.folder,
            "status": self.status,
            "size": self.size,
            "downloaded": self.downloaded,
            "speed": round(self.speed),
            "error": self.error,
            "created": self.created,
            "finished": self.finished,
        }


class DownloadManager:
    """In-memory download queue. Jobs run concurrently up to `concurrency`;
    history lives until cleared or the server restarts."""

    def __init__(self, root: str, concurrency: int = 2, client: httpx.AsyncClient | None = None):
        self.root = root
        self._sem = asyncio.Semaphore(max(1, concurrency))
        self._client = client or httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=30.0, read=120.0, write=30.0, pool=None),
        )
        self._jobs: dict[str, Job] = {}
        self._ids = itertools.count(1)

    @property
    def enabled(self) -> bool:
        return bool(self.root)

    def jobs(self) -> list[dict]:
        return [j.to_dict() for j in sorted(self._jobs.values(), key=lambda j: j.created, reverse=True)]

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def enqueue(self, url: str, folder: str | None, name: str | None) -> Job:
        dest = safe_subpath(self.root, folder)
        dest.mkdir(parents=True, exist_ok=True)
        job = Job(
            id=f"dl{next(self._ids)}",
            url=url,
            folder=rel_of(self.root, dest),
            name=safe_filename(name or ""),
        )
        self._jobs[job.id] = job
        job.task = asyncio.create_task(self._run(job, dest))
        return job

    async def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if job.status in ACTIVE_STATES and job.task is not None:
            job.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job.task
        return True

    def remove(self, job_id: str, delete_file: bool = False) -> bool:
        """Forget a finished job. With `delete_file`, also delete the file it
        downloaded (only that exact file -- never anything else)."""
        job = self._jobs.get(job_id)
        if job is None or job.status in ACTIVE_STATES:
            return False
        if delete_file and job.path is not None:
            with contextlib.suppress(FileNotFoundError):
                job.path.unlink()
        del self._jobs[job_id]
        return True

    def clear_finished(self) -> int:
        done = [k for k, j in self._jobs.items() if j.status not in ACTIVE_STATES]
        for k in done:
            del self._jobs[k]
        return len(done)

    async def _run(self, job: Job, dest: Path) -> None:
        part: Path | None = None
        try:
            async with self._sem:
                job.status = "downloading"
                async with self._client.stream("GET", job.url) as resp:
                    resp.raise_for_status()
                    if not job.name:
                        job.name = filename_from_response(resp) or f"download_{job.id}"
                    length = resp.headers.get("content-length")
                    job.size = int(length) if length and length.isdigit() else None
                    final = unique_path(dest, job.name)
                    job.name = final.name
                    part = final.with_name(final.name + ".part")
                    last_t, last_n = time.monotonic(), 0
                    with part.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(_CHUNK):
                            fh.write(chunk)
                            job.downloaded += len(chunk)
                            now = time.monotonic()
                            if now - last_t >= 0.5:
                                inst = (job.downloaded - last_n) / (now - last_t)
                                job.speed = inst if not job.speed else job.speed * 0.6 + inst * 0.4
                                last_t, last_n = now, job.downloaded
                    part.replace(final)
                    job.path = final
                    part = None
                    job.status = "done"
                    job.speed = 0.0
        except asyncio.CancelledError:
            job.status = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001
            job.status = "error"
            job.error = f"{type(exc).__name__}: {exc}"
        finally:
            job.finished = time.time()
            job.speed = 0.0
            if part is not None:
                with contextlib.suppress(OSError):
                    part.unlink()

    async def aclose(self) -> None:
        for job in list(self._jobs.values()):
            if job.task is not None and not job.task.done():
                job.task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await job.task
        await self._client.aclose()
