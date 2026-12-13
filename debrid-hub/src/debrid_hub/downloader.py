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


# -- Download settings (chosen in the UI, persisted in the data dir) ------

_PREFS_FILE = "download.json"
# `movies_folder` / `series_folder`: dedicated destinations (relative to the browse root) -- typically two separate
# volumes mounted in the compose file. None = not chosen: that kind falls back to <folder>/<movies_dir|series_dir>.
DEFAULT_PREFS = {
    "folder": None, "organize": True, "movies_dir": "Films", "series_dir": "Series",
    "movies_folder": None, "series_folder": None,
}


def load_prefs(data_dir: str) -> dict:
    """Saved download settings, with defaults for anything unset/invalid."""
    prefs = dict(DEFAULT_PREFS)
    try:
        data = json.loads((Path(data_dir) / _PREFS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return prefs
    if not isinstance(data, dict):
        return prefs
    if isinstance(data.get("folder"), str):
        prefs["folder"] = data["folder"]
    if isinstance(data.get("organize"), bool):
        prefs["organize"] = data["organize"]
    for key in ("movies_dir", "series_dir"):
        if isinstance(data.get(key), str) and safe_filename(data[key]):
            prefs[key] = safe_filename(data[key])
    for key in ("movies_folder", "series_folder"):
        if isinstance(data.get(key), str):
            prefs[key] = data[key]
    return prefs


def save_prefs(data_dir: str, **updates) -> dict:
    prefs = load_prefs(data_dir)
    prefs.update(updates)
    path = Path(data_dir) / _PREFS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(prefs), encoding="utf-8")
    return prefs


def load_saved_folder(data_dir: str) -> str | None:
    """The destination folder last chosen in the UI, or None if never set."""
    return load_prefs(data_dir)["folder"]


def save_folder(data_dir: str, folder: str) -> None:
    save_prefs(data_dir, folder=folder)


# -- Auto-sorting: <folder>/<Films|Series>/<title>/<file> -----------------
# Same episode patterns as the web UI's series grouping (parseEp in
# index.html), so what's grouped as a series there lands in Series/ here.

_EP_RX = [
    re.compile(r"^(?P<s>.*?)[ ._-]+s(?P<se>\d{1,2})[ ._-]*e(?P<ep>\d{1,3})(?:[ ._-]*e\d{1,3})?\b", re.I),
    re.compile(r"^(?P<s>.*?)[ ._-]+(?P<se>\d{1,2})x(?P<ep>\d{1,3})\b", re.I),
    re.compile(r"^(?P<s>.*?)[ ._-]+season[ ._-]*(?P<se>\d{1,2})[ ._-]*episode[ ._-]*(?P<ep>\d{1,3})\b", re.I),
]
_SEASON_PACK_RX = [
    re.compile(r"^(?P<s>.*?)[ ._-]+s(?P<se>\d{1,2})\b", re.I),
    re.compile(r"^(?P<s>.*?)[ ._-]+season[ ._-]*(?P<se>\d{1,2})\b", re.I),
]
_EXT_RX = re.compile(r"\.([a-z0-9]{2,4})$", re.I)
_MEDIA_EXT = {
    "mkv", "mp4", "m4v", "avi", "mov", "wmv", "mpg", "mpeg", "ts", "m2ts", "webm", "flv", "vob", "ogm",
    "srt", "ass", "ssa", "sub", "idx", "vtt",
}
_YEAR_RX = re.compile(r"(?<!\d)[(\[]?((?:19|20)\d{2})[)\]]?(?!\d)")
_RELEASE_RX = re.compile(
    r"\b(2160p|1440p|1080p|1080i|720p|576p|480p|4k|uhd|hdr|hdr10|dv|dovi|bluray|blu-ray|bdrip|brrip|"
    r"web-?dl|webrip|web|hdtv|dvdrip|remux|x264|x265|h264|h265|hevc|avc|multi|truefrench|french|vff|vfq|"
    r"vfi|vostfr|subfrench|proper|repack|extended|unrated|imax|10bit|ac3|dts|aac|atmos)\b",
    re.I,
)


def _clean_title(s: str, strip_year: bool = True) -> str:
    s = re.sub(r"[._]+", " ", s or "")
    s = re.sub(r"\s+", " ", s).strip()
    if strip_year:
        s = re.sub(r"[\s-]*\((19|20)\d{2}\)$", "", s)
        s = re.sub(r"\s+(19|20)\d{2}$", "", s)
    s = re.sub(r"[\s._\-(\[]+$", "", s).strip()
    if s and s == s.lower() and any(c.isalpha() for c in s):
        s = " ".join(w[:1].upper() + w[1:] for w in s.split(" "))   # "from" -> "From"
    return s


def _split_ext(name: str) -> tuple[str, str]:
    m = _EXT_RX.search(name or "")
    return ((name[: m.start()], m.group(1).lower()) if m else (name or "", ""))


def series_title(name: str) -> str | None:
    """The show's title if `name` looks like an episode or a season pack."""
    base, _ = _split_ext(name)
    for rx in _EP_RX + _SEASON_PACK_RX:
        m = rx.match(base)
        if m:
            title = _clean_title(m.group("s"))
            if title:
                return title
    return None


def movie_title(name: str) -> str | None:
    """'Title (Year)' (or just 'Title') for a video file that isn't an episode."""
    base, ext = _split_ext(name)
    if ext not in _MEDIA_EXT:
        return None
    text = re.sub(r"[._]+", " ", base)
    rel = _RELEASE_RX.search(text)
    head = text[: rel.start()] if rel else text
    # The last year before any release tag ("Blade Runner 2049 2017 1080p"
    # -> 2017), never one at the very start ("2001 A Space Odyssey 1968").
    years = [m for m in _YEAR_RX.finditer(head) if m.start() > 0]
    if years:
        y = years[-1]
        title, year = _clean_title(head[: y.start()], strip_year=False), y.group(1)
        return f"{title} ({year})" if title else None
    title = _clean_title(head)
    return title or None


def media_kind(name: str) -> tuple[str, str] | None:
    """('series', 'Show') or ('movies', 'Title (Year)') for a video/subtitle file name; None for anything else."""
    show = series_title(name)
    if show and _split_ext(name)[1] in _MEDIA_EXT:
        return "series", show
    movie = movie_title(name)
    return ("movies", movie) if movie else None


def classify(name: str, movies_dir: str = "Films", series_dir: str = "Series") -> list[str]:
    """Subfolders (relative to the destination) a file should go in: e.g.
    ['Series', 'Pioneer One'] or ['Films', 'Big Buck Bunny (2008)']. Anything
    that isn't a video/subtitle file stays at the top: []."""
    kind = media_kind(name)
    if kind is None:
        return []
    parts = [series_dir if kind[0] == "series" else movies_dir, kind[1]]
    return [p for p in (safe_filename(x) for x in parts) if p]


def resolve_child(parent: Path, name: str) -> Path:
    """`parent/name`, reusing an existing folder whose name only differs by
    case (so 'FROM' and 'From' end up in the same series folder)."""
    exact = parent / name
    if exact.is_dir() or not parent.is_dir():
        return exact
    low = name.casefold()
    for entry in parent.iterdir():
        if entry.is_dir() and entry.name.casefold() == low:
            return entry
    return exact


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

    def enqueue(self, url: str, folder: str | None, name: str | None, organize: dict | None = None) -> Job:
        """Queue a download into `folder`. With `organize` ({"movies_dir", "series_dir", and optionally
        "movies_folder", "series_folder"}), a film/episode goes into a per-title subfolder based on `name`
        (see `media_kind`): of its dedicated folder when one is set, else of <folder>/<movies_dir|series_dir>."""
        dest = safe_subpath(self.root, folder) if folder is not None else None
        kind = media_kind(name) if (organize and name) else None
        if kind is not None:
            own = organize.get(f"{kind[0]}_folder")
            if own is not None:
                dest = resolve_child(safe_subpath(self.root, own), safe_filename(kind[1]))
            elif dest is not None:
                sub = organize.get("series_dir", "Series") if kind[0] == "series" else organize.get("movies_dir", "Films")
                for part in (safe_filename(sub), safe_filename(kind[1])):
                    if part:
                        dest = resolve_child(dest, part)
            if dest is not None:
                dest = safe_subpath(self.root, rel_of(self.root, dest))
        if dest is None:
            raise FolderError("No destination folder for this file.")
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
