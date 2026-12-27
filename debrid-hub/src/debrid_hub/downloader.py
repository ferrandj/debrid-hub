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
# States a job can be restarted from (retry) / that survive in the list
# until cleared. `paused` is neither active nor finished: its .part file
# and byte count are kept so it can resume where it stopped.
FINISHED_STATES = ("done", "error", "cancelled")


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
DEFAULT_PREFS = {
    "folder": None,
    "organize": True,
    "movies_dir": "Films",
    "series_dir": "Series",
    # Per-content-type destination folders (relative to the browse root,
    # like `folder`). None = not chosen -> fall back to `folder` + organize.
    "films_folder": None,
    "series_folder": None,
    "music_folder": None,
    # Simultaneous downloads; None = use Settings.download_concurrency.
    "concurrency": None,
}

_FOLDER_PREF_KEYS = ("folder", "films_folder", "series_folder", "music_folder")


def load_prefs(data_dir: str) -> dict:
    """Saved download settings, with defaults for anything unset/invalid."""
    prefs = dict(DEFAULT_PREFS)
    try:
        data = json.loads((Path(data_dir) / _PREFS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return prefs
    if not isinstance(data, dict):
        return prefs
    if "films_folder" not in data and isinstance(data.get("movies_folder"), str):
        data["films_folder"] = data["movies_folder"]  # name used by the 2026-12-13 image
    for key in _FOLDER_PREF_KEYS:
        if isinstance(data.get(key), str):
            prefs[key] = data[key]
    if isinstance(data.get("organize"), bool):
        prefs["organize"] = data["organize"]
    for key in ("movies_dir", "series_dir"):
        if isinstance(data.get(key), str) and safe_filename(data[key]):
            prefs[key] = safe_filename(data[key])
    conc = data.get("concurrency")
    if isinstance(conc, int) and not isinstance(conc, bool) and 1 <= conc <= 16:
        prefs["concurrency"] = conc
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
    info = episode_info(name)
    return info[0] if info else None


def episode_info(name: str) -> tuple[str, int | None] | None:
    """(show title, season number) if `name` looks like an episode or a
    season pack, else None. The season is None only if a pattern matched
    without one (defensive -- every current pattern captures it)."""
    base, _ = _split_ext(name)
    for rx in _EP_RX + _SEASON_PACK_RX:
        m = rx.match(base)
        if m:
            title = _clean_title(m.group("s"))
            if title:
                try:
                    season = int(m.group("se"))
                except (IndexError, ValueError):
                    season = None
                return title, season
    return None


def season_folder(season: int | None) -> str:
    """'Season 01' -- the layout Plex expects under a show folder."""
    return f"Season {season:02d}" if season is not None else "Season 01"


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


def classify(name: str, movies_dir: str = "Films", series_dir: str = "Series") -> list[str]:
    """Subfolders (relative to the destination) a file should go in: e.g.
    ['Series', 'Pioneer One', 'Season 01'] or ['Films', 'Big Buck Bunny
    (2008)']. Anything that isn't a video/subtitle file stays at the top: []."""
    info = episode_info(name)
    if info and _split_ext(name)[1] in _MEDIA_EXT:
        parts = [series_dir, info[0], season_folder(info[1])]
    else:
        movie = movie_title(name)
        if not movie:
            return []
        parts = [movies_dir, movie]
    return [p for p in (safe_filename(x) for x in parts) if p]


_AUDIO_EXT = {"mp3", "flac", "ogg", "wav", "m4a", "aac", "opus"}


def classify_type(name: str) -> tuple[str, list[str]]:
    """Content kind + title subfolders (relative to that kind's own root
    folder) for per-type routing: ('series', ['Pioneer One', 'Season 01']),
    ('movie', ['Big Buck Bunny (2008)']), ('music', []) for audio files
    (kept flat for now), ('other', []) for anything unclassifiable.

    Anime and documentaries are indistinguishable from series by filename
    alone, so they deliberately follow the 'series' route."""
    ext = _split_ext(name)[1]
    if ext in _AUDIO_EXT:
        return "music", []
    info = episode_info(name)
    if info and ext in _MEDIA_EXT:
        return "series", [p for p in (safe_filename(info[0]), season_folder(info[1])) if p]
    movie = movie_title(name)
    if movie:
        return "movie", [safe_filename(movie)]
    return "other", []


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
    status: str = "queued"      # queued | downloading | paused | done | error | cancelled
    size: int | None = None
    downloaded: int = 0
    speed: float = 0.0          # bytes/s, smoothed
    error: str | None = None
    created: float = field(default_factory=time.time)
    finished: float | None = None
    task: asyncio.Task | None = field(default=None, repr=False)
    path: Path | None = field(default=None, repr=False)   # the completed file, once written
    final_name: str | None = field(default=None, repr=False)  # on-disk name once known (resume target)
    resumable: bool = True      # False for jobs restored without a stored URL
    _pause_requested: bool = field(default=False, repr=False)
    _cancel_requested: bool = field(default=False, repr=False)

    @property
    def eta_seconds(self) -> int | None:
        """Seconds left at the current smoothed speed, when calculable."""
        if self.status == "downloading" and self.size and self.speed > 0 and self.size > self.downloaded:
            return int((self.size - self.downloaded) / self.speed)
        return None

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
            "eta_seconds": self.eta_seconds,
            "resumable": self.resumable,
            "error": self.error,
            "created": self.created,
            "finished": self.finished,
        }

    def to_persisted(self) -> dict:
        """Full record for the encrypted job store -- includes `url`, so
        this must only ever go into DownloadStore, never to a client."""
        return {
            "id": self.id,
            "url": self.url,
            "folder": self.folder,
            "name": self.name,
            "final_name": self.final_name,
            "status": self.status,
            "size": self.size,
            "downloaded": self.downloaded,
            "error": self.error,
            "created": self.created,
            "finished": self.finished,
        }


class DownloadManager:
    """Download queue with a tiny scheduler: jobs start in queue order, up
    to `concurrency` at once (adjustable live). Jobs can be paused (the
    .part file and byte count are kept, resume continues with an HTTP
    Range request), resumed, retried and reordered.

    When `data_dir` is given, jobs are persisted -- URLs encrypted, see
    store.DownloadStore -- and restored on startup: finished jobs whose
    file is still there come back `done`, everything else resumable comes
    back `paused` with `downloaded` taken from the .part file on disk.
    Nothing resumes automatically after a restart."""

    def __init__(
        self,
        root: str,
        concurrency: int = 2,
        client: httpx.AsyncClient | None = None,
        data_dir: str | None = None,
        secret_key: str = "",
    ):
        self.root = root
        self.concurrency = max(1, concurrency or 1)
        self._client = client or httpx.AsyncClient(
            follow_redirects=True,
            timeout=httpx.Timeout(connect=30.0, read=120.0, write=30.0, pool=None),
        )
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []          # job ids, in queue order
        self._ids = itertools.count(1)
        self._store = None
        self.persistence_error: str | None = None
        if data_dir:
            try:
                from .store import DownloadStore

                self._store = DownloadStore(data_dir, secret_key)
                self._restore()
            except Exception as exc:  # noqa: BLE001 -- persistence must never block downloads
                self._store = None
                self.persistence_error = f"{type(exc).__name__}: {exc}"

    @property
    def enabled(self) -> bool:
        return bool(self.root)

    # -- persistence -------------------------------------------------------

    def _persist(self) -> None:
        if self._store is None:
            return
        try:
            self._store.save([self._jobs[jid].to_persisted() for jid in self._order])
        except Exception as exc:  # noqa: BLE001
            self.persistence_error = f"{type(exc).__name__}: {exc}"

    def _restore(self) -> None:
        for rec in self._store.load():
            try:
                job = Job(
                    id=str(rec["id"]),
                    url=rec.get("url") or "",
                    folder=rec.get("folder") or "",
                    name=rec.get("name") or "",
                    size=rec.get("size"),
                    error=rec.get("error"),
                    created=float(rec.get("created") or time.time()),
                    finished=rec.get("finished"),
                )
                job.final_name = rec.get("final_name") or None
            except (KeyError, TypeError, ValueError):
                continue
            job.resumable = bool(job.url)
            dest = Path(self.root) / job.folder if self.root else Path(job.folder)
            fname = job.final_name or job.name
            final = dest / fname if fname else None
            part = dest / (fname + ".part") if fname else None
            if final is not None and final.is_file():
                job.status = "done"
                job.path = final
                job.downloaded = final.stat().st_size
                job.size = job.size or job.downloaded
            elif rec.get("status") in FINISHED_STATES and rec.get("status") != "done":
                job.status = rec["status"]           # error / cancelled stay as they were
                job.downloaded = part.stat().st_size if part is not None and part.exists() else int(rec.get("downloaded") or 0)
            else:
                job.status = "paused"
                job.downloaded = part.stat().st_size if part is not None and part.exists() else 0
            self._jobs[job.id] = job
            self._order.append(job.id)
            m = re.search(r"(\d+)$", job.id)
            if m:  # keep future ids unique/colliding-free
                self._ids = itertools.count(max(next(self._ids), int(m.group(1)) + 1))

    # -- listing -----------------------------------------------------------

    def jobs(self) -> list[dict]:
        """Jobs in queue order (oldest first), each with its position."""
        out = []
        for pos, jid in enumerate(self._order):
            d = self._jobs[jid].to_dict()
            d["position"] = pos
            out.append(d)
        return out

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    # -- scheduler -----------------------------------------------------------

    def _running_count(self) -> int:
        return sum(1 for j in self._jobs.values() if j.status == "downloading")

    def _pump(self) -> None:
        """Start queued jobs, in queue order, while a slot is free."""
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        for jid in list(self._order):
            if self._running_count() >= self.concurrency:
                break
            job = self._jobs[jid]
            if job.status != "queued" or not job.resumable:
                continue
            job.status = "downloading"
            job.task = asyncio.create_task(self._run(job))

    def set_concurrency(self, value: int) -> int:
        self.concurrency = max(1, min(16, int(value)))
        self._pump()
        return self.concurrency

    # -- enqueue / routing ---------------------------------------------------

    def enqueue(self, url: str, folder: str | None, name: str | None, organize: dict | None = None,
                route: dict | None = None) -> Job:
        """Queue a download. Destination resolution, in order:
        - `route` (per-type folders): the file's kind (see classify_type)
          picks its root -- films_folder / series_folder / music_folder --
          and the kind's title subfolders go under it. A kind whose folder
          is unset falls through to the legacy behaviour below.
        - legacy: `folder`, plus per-title subfolders when `organize`
          ({"movies_dir", "series_dir"}) is given (see classify)."""
        dest = None
        if route and name:
            kind, parts = classify_type(name)
            root_for_kind = {
                "movie": route.get("films_folder"),
                "series": route.get("series_folder"),
                "music": route.get("music_folder"),
            }.get(kind)
            if kind == "other":
                # Unclassifiable: flat at the historic folder's root, or at
                # the films root when only per-type folders are configured.
                other_root = route.get("fallback_folder") or route.get("films_folder")
                if other_root is not None:
                    dest = safe_subpath(self.root, other_root)
            elif root_for_kind is not None:
                dest = safe_subpath(self.root, root_for_kind)
                for part in parts:
                    dest = resolve_child(dest, part)
                dest = safe_subpath(self.root, rel_of(self.root, dest))
        if dest is None:
            dest = safe_subpath(self.root, folder)
            if organize and name:
                for part in classify(name, organize.get("movies_dir", "Films"), organize.get("series_dir", "Series")):
                    dest = resolve_child(dest, part)
                dest = safe_subpath(self.root, rel_of(self.root, dest))
        dest.mkdir(parents=True, exist_ok=True)
        job = Job(
            id=f"dl{next(self._ids)}",
            url=url,
            folder=rel_of(self.root, dest),
            name=safe_filename(name or ""),
        )
        self._jobs[job.id] = job
        self._order.append(job.id)
        self._persist()
        self._pump()
        if job.status == "queued":   # no slot free yet (or no running loop)
            job.task = None
        return job

    # -- controls ------------------------------------------------------------

    async def pause(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if job.status == "queued":
            job.status = "paused"
            self._persist()
            return True
        if job.status == "downloading" and job.task is not None:
            job._pause_requested = True
            job.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job.task
            if job.status == "downloading":
                # The task was cancelled before _run's own handler got to
                # run (pause pressed just after enqueue): settle it here.
                job.status = "paused"
                part = Path(self.root) / job.folder / ((job.final_name or job.name) + ".part")
                if job.name and part.exists():
                    job.downloaded = part.stat().st_size
            self._persist()
            self._pump()
            return True
        return job.status == "paused"

    def resume(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None or job.status != "paused" or not job.resumable:
            return False
        job.status = "queued"
        job._pause_requested = False
        job.error = None
        job.finished = None
        self._persist()
        self._pump()
        return True

    def retry(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None or job.status not in ("error", "cancelled") or not job.resumable:
            return False
        job.status = "queued"
        job.downloaded = 0
        job.speed = 0.0
        job.error = None
        job.finished = None
        job._cancel_requested = False
        self._persist()
        self._pump()
        return True

    def move(self, job_id: str, direction) -> bool:
        """Move a job one step in the queue. `direction` is 'up'/'down'
        (towards/away from the front) or -1/+1."""
        if job_id not in self._order:
            return False
        step = -1 if direction in ("up", -1, "-1") else 1 if direction in ("down", 1, "1") else 0
        if not step:
            return False
        i = self._order.index(job_id)
        j = i + step
        if not (0 <= j < len(self._order)):
            return False
        self._order[i], self._order[j] = self._order[j], self._order[i]
        self._persist()
        self._pump()
        return True

    async def pause_all(self) -> int:
        n = 0
        for jid in list(self._order):
            if self._jobs[jid].status in ACTIVE_STATES and await self.pause(jid):
                n += 1
        return n

    def resume_all(self) -> int:
        n = 0
        for jid in list(self._order):
            if self.resume(jid):
                n += 1
        self._pump()
        return n

    async def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if job is None:
            return False
        if job.status == "paused":
            job.status = "cancelled"
            job.finished = time.time()
            self._delete_part(job)
            self._persist()
            return True
        if job.status in ACTIVE_STATES and job.task is not None:
            job._cancel_requested = True
            job.task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await job.task
            if job.status in ACTIVE_STATES:
                # Cancelled before _run's handler ran: settle it here.
                job.status = "cancelled"
                job.finished = time.time()
                self._delete_part(job)
                self._persist()
                self._pump()
        elif job.status == "queued":
            job.status = "cancelled"
            job.finished = time.time()
            self._persist()
        return True

    def _delete_part(self, job: Job) -> None:
        fname = job.final_name or job.name
        if not fname:
            return
        part = Path(self.root) / job.folder / (fname + ".part")
        with contextlib.suppress(OSError):
            part.unlink()

    def remove(self, job_id: str, delete_file: bool = False) -> bool:
        """Forget a finished/paused job. With `delete_file`, also delete the
        file it downloaded (only that exact file -- never anything else)."""
        job = self._jobs.get(job_id)
        if job is None or job.status in ACTIVE_STATES:
            return False
        if delete_file and job.path is not None:
            with contextlib.suppress(FileNotFoundError):
                job.path.unlink()
        if job.status == "paused":
            self._delete_part(job)
        del self._jobs[job_id]
        self._order.remove(job_id)
        self._persist()
        return True

    def clear_finished(self) -> int:
        done = [k for k in self._order if self._jobs[k].status in FINISHED_STATES]
        for k in done:
            del self._jobs[k]
            self._order.remove(k)
        if done:
            self._persist()
        return len(done)

    # -- the download itself ---------------------------------------------------

    async def _run(self, job: Job) -> None:
        dest = Path(self.root) / job.folder if self.root else Path(job.folder)
        part: Path | None = None
        try:
            job.status = "downloading"
            job._pause_requested = False
            job._cancel_requested = False
            resume_from = 0
            if job.final_name:
                existing = dest / (job.final_name + ".part")
                if existing.exists():
                    resume_from = existing.stat().st_size
            headers = {"Range": f"bytes={resume_from}-"} if resume_from else {}
            async with self._client.stream("GET", job.url, headers=headers) as resp:
                resp.raise_for_status()
                if resume_from and resp.status_code == 200:
                    resume_from = 0          # server ignored Range: restart cleanly
                elif resume_from and resp.status_code not in (200, 206):
                    resume_from = 0
                if not job.name:
                    job.name = filename_from_response(resp) or f"download_{job.id}"
                length = resp.headers.get("content-length")
                length = int(length) if length and length.isdigit() else None
                if resume_from and resp.status_code == 206:
                    job.size = resume_from + length if length is not None else job.size
                    final = dest / job.final_name
                else:
                    job.size = length
                    if job.final_name:      # resume refused by the server / retry: reuse the same target, truncated below
                        final = dest / job.final_name
                    else:
                        final = unique_path(dest, job.name)
                        job.name = final.name
                        job.final_name = final.name
                job.downloaded = resume_from
                part = final.with_name(final.name + ".part")
                last_t, last_n = time.monotonic(), job.downloaded
                with part.open("ab" if resume_from else "wb") as fh:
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
            if job._pause_requested:
                job.status = "paused"
                if part is not None and part.exists():
                    job.downloaded = part.stat().st_size
                part = None          # keep the .part file for resume
            else:
                job._cancel_requested = True
                job.status = "cancelled"
            raise
        except Exception as exc:  # noqa: BLE001
            job.status = "error"
            job.error = f"{type(exc).__name__}: {exc}"
        finally:
            job.finished = time.time() if job.status != "paused" else None
            job.speed = 0.0
            if part is not None and job.status != "paused":
                with contextlib.suppress(OSError):
                    part.unlink()
            self._persist()
            self._pump()

    async def aclose(self) -> None:
        for job in list(self._jobs.values()):
            if job.task is not None and not job.task.done():
                job._pause_requested = True     # keep .part files; jobs restore as paused
                job.task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await job.task
        await self._client.aclose()
