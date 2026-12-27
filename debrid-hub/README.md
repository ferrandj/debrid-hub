<p align="center"><img src="docs/assets/banner.png" alt="Debrid Hub — all your downloads, one powerful hub" width="720"/></p>

# Debrid Hub

One place to see every link across your debrid accounts — **Real-Debrid, AllDebrid, TorBox** — search and sort them, and copy direct URLs straight into **JDownloader2**. Ships a **CLI**, a **REST API**, and a **web UI** from a single container.

## What it does

- Aggregates links from every configured provider into one normalized list.
- Cross-debrid: you don't pick a service, it just shows everything.
- Search by filename/host, sort by name/size/date/host/provider/kind.
- **Series grouping**: TV episodes are folded into collapsible **Series › Seasons › Episodes** trees (parsed from filenames — `S01E02`, `1x02`, `Season 1 Episode 2`), so a show with 40 episodes is one row you can expand. Toggle it off for a flat list. Series names are matched case-insensitively (`From` and `FROM` merge). A leftover whole-season file (season-level `.nfo`, or a "complete season" single release) alongside real per-episode files gets tucked into a greyed-out **To ignore** group instead of cluttering the top level.
- **Quality / language badges**: resolution (4K/2160p, 1080p, 720p, …), HDR/DV/REMUX, and language tags (Multi, VFF, VOSTFR, TrueFrench, …) are parsed from the filename and shown under each row.
- **Cross-provider dedup**: the same release cached by more than one debrid service shows up once — ties broken in favor of **TorBox**, then Real-Debrid, then AllDebrid.
- **Manage downloads in place**: delete a single file, a whole season, or an entire series — or multi-select and delete in bulk — straight from the UI/CLI/API. Deletions hit each provider's own API.
- Resolves the actual direct download URL on demand (links are metered/locked on some services, so this happens when you copy, not when you browse).
- **JD2 tray**: tick several links, hit *Copy for JD2*, and every direct URL lands on your clipboard newline-separated. JDownloader2 monitors the clipboard by default, so it auto-catches them into the LinkGrabber — or just paste.
- **Direct download to a folder**: set a folder on the server in ⚙ Settings, and **Download** makes the server download the files straight into it, auto-sorted into `Films/<Title (Year)>/` and `Series/<Show>/Season 01/` — or into separate per-type folders (movies / series / music) if you pick those — no JD2, no env var needed, with a dedicated Downloads tab (pause/resume, queue order, restart-safe). See [Direct download to a folder](#direct-download-to-a-folder-no-jd2).
- **JD2 watch folder (alongside the clipboard, not instead of it)**: set `DEBRID_HUB_WATCH_DIR` to a folder mounted into the container and a second tray button, **Start Download**, appears next to Copy for JD2 — it writes a `.crawljob` file (JDownloader2's native link-container format, named after what you're downloading + a timestamp) straight into that folder, for JDownloader2's own **FolderWatch** extension to pick up. Optionally set `DEBRID_HUB_WATCH_CLEANUP_MINUTES` to auto-purge files from that folder once they're older than N minutes. See [JD2: clipboard or watch folder](#jd2-clipboard-or-watch-folder) below.
- **Debug mode**: `?debug=true` on `/api/links`, `debrid-hub list --debug`, or the **🐛 Debug** button in the UI show the exact outbound request/response for every provider call that last listing made (secrets redacted) — for when a provider changes their API out from under you.
- **Discover**: a separate tab that browses/searches content through **Stremio-protocol addons** you configure — metadata (posters, cast, descriptions) and, for debrid-integrated addons, sources you can push straight into a debrid account with one click. No Stremio app needed. See [Discover](#discover-content-via-stremio-addons) below.

## Quick start (Docker, e.g. on your NAS)

`docker-compose.yml` pulls the published image (`ghcr.io/ferrandj/debrid-hub`,
built for amd64+arm64 by CI on every push to master) — no build step needed on
the NAS itself:

```bash
cp .env.example .env      # fill in the keys you have
docker login ghcr.io -u <github-username>   # one-time: package is private, see below
docker compose pull
docker compose up -d
# open http://<nas-ip>:8080
```

**Updating later is just:**
```bash
docker compose pull && docker compose up -d
```

The GHCR package inherits this repo's (private) visibility, so pulling it
needs a one-time login with a GitHub personal access token that has the
`read:packages` scope: `echo <token> | docker login ghcr.io -u <github-username>
--password-stdin`. Generate one at github.com/settings/tokens.

Prefer to build on the NAS instead of pulling? In `docker-compose.yml`, comment
out `image:` and uncomment `build: .`, then `docker compose up -d --build`.

Try it with no keys first:

```bash
DEBRID_HUB_MOCK=1 docker compose up -d
```

## Quick start (local)

```bash
pip install -e .
export DEBRID_REALDEBRID_TOKEN=...   # and/or the others
debrid-hub serve                     # http://localhost:8080
```

## Getting your keys

| Provider | Where |
|---|---|
| Real-Debrid | https://real-debrid.com/apitoken |
| AllDebrid | https://alldebrid.com/apikeys/ |
| TorBox | https://torbox.app/settings → Developer / API |

Set only the ones you use; empty vars disable that provider. You don't have to use
env vars at all — you can add keys later from the **UI, CLI, or API** (see below).

## Configuring keys (UI / CLI / API)

Keys can come from env vars **or** be saved at runtime, **encrypted at rest**
(post-quantum: ML-KEM-1024 + X25519 hybrid, ChaCha20-Poly1305) under `DEBRID_HUB_DATA_DIR`. A key saved this way overrides the
matching env var; removing it falls back to the env var. Providers rebuild live —
no restart needed.

- **UI**: click **⚙ Keys**, paste a key per provider, Save.
- **CLI**: `debrid-hub config set realdebrid <key>` (omit the key to be prompted
  hidden), `debrid-hub config list`, `debrid-hub config remove <provider>`.
- **API**: `PUT /api/config` with `{"realdebrid":"…"}` (see REST table).

The store is encrypted with a master key from `DEBRID_HUB_SECRET_KEY` (any
passphrase, stretched with scrypt; **recommended**, so the key does not sit next to
the data), or an auto-generated `master.key` kept alongside the store. In Docker, mount a volume at
`DEBRID_HUB_DATA_DIR` (the compose file does this) so keys survive a recreate.
Endpoints and CLI never echo a stored key back — only whether one is set.

**Never want a key in cleartext anywhere (compose file, shell history, env)?**
Skip env vars and the `PUT /api/config` route entirely — write straight into the
encrypted store instead, then tell the running server to pick it up:

```bash
docker compose exec debrid-hub debrid-hub config set torbox <key>   # writes to the encrypted store only
curl -X POST localhost:8080/api/config/reload                       # or the ⟳ Load button in ⚙ Keys
```

`GET /api/config` always reflects the store's current contents, but the live
providers used for listing/resolving/deleting only pick up a change on reload —
that's what `POST /api/config/reload` (and the UI's **⟳ Load** button) is for.
This is also how you move the store between hosts: copy `secrets.enc`,
`addons.enc`, `addons.enc.bak`, `downloads.enc` and `master.key` (or `kdf.salt` when you use `DEBRID_HUB_SECRET_KEY`) from one
`DEBRID_HUB_DATA_DIR` into another (same `DEBRID_HUB_SECRET_KEY`), then Load.

### Upgrading from an older version (automatic migration)

Versions before the post-quantum store kept keys in Fernet (AES-128). The first
start of the new version re-encrypts `secrets.enc` / `addons.enc` / `downloads.enc` by itself — nothing
to type, same passphrase if you had one — and logs a line saying so. The old files
and the old `secret.key` are kept in `DEBRID_HUB_DATA_DIR/legacy-backup/` as a safety
net. Check that your keys still show up in ⚙ Keys, then:

```bash
docker compose exec debrid-hub debrid-hub config status        # every file should say "post-quantum"
docker compose exec debrid-hub debrid-hub config purge-legacy  # delete the old AES-128 backup
```

Optional, one line, worth doing once: put a passphrase in `DEBRID_HUB_SECRET_KEY`
(compose/.env) so the master key is not stored beside the data. Do it **before** the
first start of the new version and the migration uses it right away. Adding or
changing it *after* the migration makes the existing store unreadable (the key
changes): re-enter your provider keys in ⚙ Keys afterwards, or delete `secrets.enc`
and `addons.enc` (with its copy `addons.enc.bak`) first.

## JD2: clipboard or watch folder

By default, the tray's **Copy for JD2** button resolves selected links and
copies them to your clipboard, newline-separated; JDownloader2 monitors the
clipboard by default and auto-catches them into the LinkGrabber.

If you'd rather not rely on the clipboard (headless server, JD2 on a
different machine, browser clipboard permissions, etc.), mount a folder into
the container and point `DEBRID_HUB_WATCH_DIR` at it:

```yaml
volumes:
  - /path/on/host/jd2-watch:/watch
environment:
  DEBRID_HUB_WATCH_DIR: "/watch"
  DEBRID_HUB_WATCH_CLEANUP_MINUTES: "60"   # optional, see below
```

Point JDownloader2's **FolderWatch** extension at that same folder — this
needs two separate steps in JD2 itself, not just the volume mount above:

1. Make sure the **FolderWatch extension is enabled** (Settings → Extensions).
2. Add the exact watched path to FolderWatch's own **Watch Folders** list
   (Settings → Advanced Settings → search "folderwatch"). Setting
   `DEBRID_HUB_WATCH_DIR` only controls where *Debrid Hub* writes — JD2 has
   its own, separate list of folders it actually scans, and won't look at a
   path just because Debrid Hub is writing to it. If JD2 and Debrid Hub run
   in different containers/hosts, the same host folder needs to be mounted
   into both, and the path you register in JD2 is JD2's own view of it (can
   be a different string than `DEBRID_HUB_WATCH_DIR`'s value).

Once `DEBRID_HUB_WATCH_DIR` is set, the tray gets a second button —
**Start Download** next to the existing **Copy for JD2** — so both options
stay available. Start Download resolves the selected links and writes a
**`.crawljob`** file (JDownloader2's own native link-container format, one
`deepAnalyseEnabled=true` + `text=<url>` + `autoStart=TRUE` block per URL,
blank-line separated) named after what you're downloading plus a
timestamp (e.g. `Ubuntu_22.04_20260724-153012.crawljob`) straight into the
watched folder. JD2's FolderWatch picks it up on its next scan and, thanks to
`autoStart=TRUE`, starts downloading right away instead of just sitting in
LinkGrabber. It moves the file into
an `added/` subfolder once it does. If a dropped file just sits there
untouched, JD2 never scanned it — that's a folder-registration/path problem
(see above), not a Debrid Hub problem.

Set `DEBRID_HUB_WATCH_CLEANUP_MINUTES` (minutes; unset or `0` disables) to
have Debrid Hub periodically delete files from that folder once they're older
than that many minutes — handy so leftover/ignored drop files don't pile up.
This only prunes by file age; JD2's own FolderWatch settings control whether
*it* deletes/moves a file after successfully importing it.

## Interface

The default look is "liquid glass": Discover, Library and Downloads tabs, one
search box, and a bottom bar on phones. The Library is split into **Series**,
**Movies** and **Other files**, sorted by title; series unfold into seasons then
episodes, and a movie present several times unfolds into its versions. The
**Legacy UI** button (header, or ⚙ Settings on a phone) gives the previous
interface back; the choice is kept in the browser.

⚙ Settings also holds, saved on the server (`ui.json`):

- **one switch per service** (Real-Debrid, AllDebrid, TorBox): a hidden service
  disappears from the library, the filters, the sources and the key fields, and
  is no longer called. Its key is kept, a download already running finishes;
- **Send to JDownloader 2**: off leaves only the **Download** button.

## Direct download to a folder (no JD2)

Want the files themselves, without JDownloader2 at all? Select links, then
hit **⬇ Download** in the tray: *the server* (the machine running Debrid
Hub) streams each file straight into your download folder.

Everything is set in **⚙ Settings → Direct download** (saved server-side in
the data dir, so every browser uses it):

- **Download folder** — **Change…** opens a folder picker on the server:
  browse, create folders, **Use this folder**. If none is set yet, Download
  opens the picker first and starts right after.
- **Sort automatically** (on by default) — each file goes into a folder per
  title, based on its name:
  ```
  <folder>/Films/Big Buck Bunny (2008)/Big.Buck.Bunny.2008.2160p.mkv
  <folder>/Series/Pioneer One/Season 01/Pioneer.One.S01E01.1080p.mkv
  <folder>/ubuntu-24.04.iso                                    (non-video files: not sorted)
  ```
  Episodes are recognised the same way as the Library's series grouping
  (`S01E02`, `1x02`, `Season 1 Episode 2`, whole-season packs); any other
  video/subtitle file is a movie, titled from the name up to its year
  (`Title (Year)`) or its first release tag (`1080p`, `WEB-DL`, `MULTI`…).
  An existing title folder that differs only by case is reused. The
  **Films** / **Series** folder names can be renamed there too.
- **One folder per content type** (optional) — pick a **Movies**, **Series**
  and **Music** folder and downloads route themselves: movies into
  `<movies folder>/<Title (Year)>/`, episodes (series, anime and
  documentaries alike — they're indistinguishable by filename) into
  `<series folder>/<Show>/Season NN/`, audio files flat into the music
  folder. A type left unset keeps the sort above.

The **Downloads** tab (also reached from the **⬇ Downloads** header button,
which badges while anything is running) is a full page: progress, speed,
ETA and destination per job, **Pause** / **Resume** (a pause keeps the
partial file and resume continues from it with an HTTP `Range` request),
**Retry**, queue reordering (↑/↓), pause-all / resume-all, and a live
**simultaneous downloads** setting. **Cancel** stops a download and deletes
its partial file; on a finished one, **Delete file** removes it from disk,
**Remove** just clears it from the list. Downloads run server-side, so they
keep going if you close the page. Files are written as `<name>.part` and
renamed only once complete; an existing file is never overwritten
(`name (1).ext` instead). Jobs are persisted (URLs encrypted, like the
provider keys) and restored on restart as `paused`, ready to resume —
nothing restarts on its own.

**In Docker, mount the folder you want the files in**, otherwise they land
inside the container and are lost the next time it's recreated (e.g. on
`docker compose pull && up -d`). The picker warns (⚠) when the selected
folder isn't on a mounted volume:

```yaml
volumes:
  - /path/on/host/downloads:/downloads   # then pick /downloads in the app
```

**Films and series on two volumes** — mount one for each, then pick them in
⚙ Settings (✕ goes back to the general folder) or preset them:

```yaml
volumes:
  - /volume1/medias/movies:/movies
  - /volume1/medias/series:/series
environment:
  DEBRID_HUB_MOVIES_FOLDER: "/movies"   # default; the app's choice overrides it
  DEBRID_HUB_SERIES_FOLDER: "/series"
```

A folder that doesn't exist (volume not mounted) is ignored, never created
inside the container.

Optional settings:

```yaml
environment:
  DEBRID_HUB_DOWNLOAD_DIR: "/downloads"     # lock the picker to this folder (can't browse outside it)
  DEBRID_HUB_DOWNLOAD_CONCURRENCY: "2"      # parallel downloads (default 2)
```

Without `DEBRID_HUB_DOWNLOAD_DIR`, the picker can browse and write anywhere
the server process can — set `DEBRID_HUB_API_KEY` if the UI is reachable by
anyone but you. With it, every path is confined to that folder (`..` and
symlinks pointing outside are rejected).

## CLI

```bash
debrid-hub providers                 # credential health per service
debrid-hub config set torbox <key>   # save a key (encrypted); omit key to prompt
debrid-hub config list               # which providers are set + source
debrid-hub config remove torbox      # drop a stored key
debrid-hub list                      # table of everything
debrid-hub list -s ubuntu --sort size --order desc
debrid-hub list -p torbox -k torrent
debrid-hub list --urls               # direct URLs only, one per line
debrid-hub list -s 1080p --urls | xclip -selection clipboard   # → paste into JD2
debrid-hub list --json               # machine-readable
debrid-hub resolve <link-id>         # id comes from `list --json`
debrid-hub rm <link-id> [<id>…]      # delete link(s); -y to skip the prompt
debrid-hub list --debug              # force refresh + print raw provider requests/responses
debrid-hub serve --port 8080
```

> **Deleting is irreversible.** Real-Debrid and AllDebrid saved links delete just
> that link; AllDebrid magnets and every TorBox item delete the **whole
> torrent/magnet**, i.e. every file inside it. The UI/CLI warn before doing so.

## REST API

Base URL `http://host:8080`. If `DEBRID_HUB_API_KEY` is set, send `Authorization: Bearer <key>`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/providers` | configured providers + health + each one's `capabilities` (e.g. `["delete"]`) |
| GET | `/api/config` | which provider keys are set + source (never the value) |
| PUT | `/api/config` | body `{"realdebrid":"…"}` → save key(s), encrypted; `""` clears |
| DELETE | `/api/config/{provider}` | remove a stored key |
| POST | `/api/config/reload` | re-read the encrypted store from disk and rebuild providers, without changing any key |
| GET | `/api/links` | aggregated list; query: `search, provider, kind, sort, order, refresh, debug` |
| POST | `/api/resolve` | body `{"ids":["…"]}` (or `{"id":"…"}`) → direct URLs |
| POST | `/api/delete` | body `{"ids":["…"]}` (or `{"id":"…"}`) → delete from provider; per-id `{"ok":true}`/`{"error":…}` |
| GET | `/api/watchfolder` | whether a JD2 watch folder is configured + its cleanup interval |
| POST | `/api/watchfolder/drop` | body `{"ids":["…"], "name":"…"}` → resolve and write a `.crawljob` file into the watch folder |
| GET / PUT | `/api/download-folder` | direct-download settings: destination folder (+ whether it's on a mounted volume), auto-sort on/off, Films/Series folder names, per-type folders (movies/series/music), simultaneous-downloads count |
| POST | `/api/downloads/{id}/pause` · `/resume` · `/retry` · `/move` | pause (keeps the partial file) · resume (HTTP Range) · retry a failed/cancelled job · move in the queue (`{"direction":"up"\|"down"}`) |
| POST | `/api/downloads/pause-all` · `/resume-all` | pause / resume every job |
| GET | `/api/download-folders?path=…` | subfolders of `path` (relative to `/`, or to `DEBRID_HUB_DOWNLOAD_DIR` when set), for the folder picker |
| POST | `/api/download-folders` | body `{"path":"Movies","name":"2026"}` → create a folder |
| GET | `/api/downloads` | server-side download jobs with progress |
| POST | `/api/downloads` | body `{"ids":["…"]}` (optional `"folder"`, else the saved one) → resolve and download server-side |
| POST | `/api/downloads/{id}/cancel` | cancel a running download (its partial file is deleted) |
| DELETE | `/api/downloads/{id}` | forget a finished job (the file is kept) · `POST /api/downloads/clear` forgets all finished |
| GET / POST / DELETE | `/api/addons` | list / add / remove content-discovery addons (encrypted, URL never returned) |
| POST | `/api/translate` | a summary in English or French, translated on the server |
| POST | `/api/addons/{id}/refresh` | ask an addon for its manifest again (e.g. after an error) |
| GET / PUT | `/api/ui-prefs` | services shown and JDownloader 2 buttons |
| GET | `/api/discover/catalogs` \| `/catalog` \| `/search` \| `/meta` \| `/streams` | browse, search, and fetch metadata/sources across configured addons |
| POST | `/api/discover/add` | resolve a chosen stream — for a debrid-integrated addon, adds it to the debrid account |
| GET | `/health` | liveness |

```bash
curl -s localhost:8080/api/links?search=ubuntu | jq '.links[0]'
curl -s -X POST localhost:8080/api/resolve \
  -H 'content-type: application/json' -d '{"ids":["<id>"]}'
curl -s -X POST localhost:8080/api/delete \
  -H 'content-type: application/json' -d '{"ids":["<id>"]}'
```

Interactive docs at `/docs` (Swagger UI) and the machine-readable schema at
`/openapi.json`, so you can wire this into other tools.

## Documentation

- [`docs/PRODUCT.md`](docs/PRODUCT.md) — product & architecture overview, written to be parsable by both people and AI agents.
- [`docs/API.md`](docs/API.md) — full REST reference with request/response shapes and examples.
- [`docs/openapi.json`](docs/openapi.json) — OpenAPI 3.1 spec (also served live at `/openapi.json`; Swagger UI at `/docs`).
- [`llms.txt`](llms.txt) — a compact index for LLMs/agents, following the [llms.txt](https://llmstxt.org) convention.

## Exposing it safely

Behind Cloudflare Tunnel or Tailscale, no extra auth is strictly needed. If it's reachable from the internet, set `DEBRID_HUB_API_KEY`; the UI will prompt for it once and remember it in your browser.

## Discover: content via Stremio addons

Stremio addons are just HTTP servers implementing an open, documented protocol
(catalog/search/metadata/streams as plain JSON) — Debrid Hub talks to them
directly, generically, with no Stremio app and no addon-specific code. Add any
addon's `manifest.json` URL and it works: metadata addons populate the browse
sections and search; addons wired to a debrid account give you sources you can
push to that account with one click.

- **Add an extension**: **🧩 Extensions** → paste a `manifest.json` URL → Add.
  The URL is fetched to check it's really an addon, then stored **encrypted**,
  the same way as provider keys — it's never shown again.
- **An addon that is down is never lost**: on a server error (5xx), a rate limit
  or a timeout the URL is kept, marked as not answering, and asked again later
  (or with **Retry**). A second encrypted copy of the list (`addons.enc.bak`)
  is used if the first one gets damaged. Only you can remove an extension.
- **Browse**: the **Discover** tab renders one row per (addon, catalog) —
  e.g. a per-streaming-service catalog addon gives you a Netflix row, a Hulu
  row, and so on, automatically, with no per-service code here.
- **Summaries in your language**: a summary that is not in the language of the
  interface (English or French) is translated **on your server**, with no key and
  nothing sent outside. Genres too; titles stay as they are. The models (OPUS-MT,
  Helsinki-NLP, CC-BY 4.0) are in the Docker image, about 470 MB, and use about
  400 MB of memory while in use, freed after 10 minutes. Outside Docker:
  `pip install ".[translate]"` and point `DEBRID_HUB_MODELS_DIR` at the models
  (`en-fr/` and `fr-en/`, see the `Dockerfile`); without them the original is shown.
- **Search**: searches every configured addon+catalog that supports it, in
  parallel, deduped.
- **Sources → your debrid account**: click a result to see cast/description/
  poster plus every source your stream-capable addons found; **Add** on one
  resolves it — for a debrid-integrated addon, that's the same action as
  hitting Play in Stremio, and it lands the release in your debrid account.
  This can take a little while for a magnet/torrent-backed source (it's
  resolving live, not instant); a hoster-link-backed one is instant-or-fail.

**Nothing here is Stremio-specific beyond the protocol itself** — no addon URL,
name, or behavior is hardcoded, so any addon you add (today's four, or any
future one) works without touching the app. See
[`docs/PRODUCT.md`](docs/PRODUCT.md#discover-browsesearch-content-via-stremio-protocol-addons)
for exactly how requests are made, how urls stay server-side (opaque tokens,
never sent to the browser), and the host-validation that stops a tampered
token from making the server fetch an arbitrary URL.

## Adding another debrid service

Subclass `Provider` in `src/debrid_hub/providers/`, implement `list_links()` and `resolve()`, and register it in `Aggregator._build()`. The UI and CLI pick it up automatically. Provider-specific data for resolving a link travels inside each link's opaque id, so the server stays stateless. To support deletion, set `capabilities = ("delete",)` and implement `delete(hint)`; carry whatever identifier the delete endpoint needs inside the link's `resolve_hint["del"]`.

## Notes

- The listing is cached for `DEBRID_HUB_CACHE_TTL` seconds (default 60); **Refresh** forces a re-fetch (and bypasses TorBox's own server-side listing cache too, so a just-deleted item doesn't reappear).
- Real-Debrid links come from your `/downloads` history (already direct). AllDebrid saved links + ready magnets and TorBox torrents/web/usenet are resolved when you copy them.
- AllDebrid only exposes file links for magnets whose status is **Ready**.
- Series grouping, quality/language badges, and cross-provider dedup are inferred client-side from filenames/size; they're display conveniences, not metadata from the providers. Files that don't match stay as-is.
- If a provider's listing comes back empty or wrong after they change their API, check `debrid-hub list --debug` (or `?debug=true` / the UI's Debug button) before assuming it's a credentials problem — it shows the exact request and response.
- Discover is independent of the provider/link machinery above — it never touches `secrets.enc` or the debrid provider clients directly. Adding a source there only affects the debrid account the addon itself is configured for; Debrid Hub doesn't choose or override that.
