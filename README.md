# Internet Archive retrieval plugin

A Romdex retrieval plugin (contract v1.0) that looks for a game's dumps in the [Internet Archive](https://archive.org)
items you list, and downloads them. It comes with no items: what you can find is what's in the ones you add, and it's
up to you to add ones whose games you're allowed to download, such as homebrew and games their makers have released
for free.

It runs beside [Romdex](https://github.com/Dextrd/Romdex) as a container of its own, which Romdex reaches over the
[retriever contract](https://github.com/Dextrd/Romdex/blob/main/docs/guide/writing-a-retriever-plugin.md).

## What it does

- **Index.** Reads each item's file list from archive.org's metadata (`archive.org/metadata/<identifier>`): every
  file's name, size, CRC32, MD5 and SHA-1. The lists are kept in the cache volume, so a restart doesn't read them
  again. They're checked for changes on the interval in the settings, which costs one small request per item when
  nothing changed; **Refresh index** reads every one again now. A new item in the list is indexed the next time
  Romdex calls the plugin, and the health check says how far along that is.
- **Search.** Looks for the game's dumps, as the DAT names them, in every item's index:
  - files whose checksums are the DAT's, whatever they're called: `verified`, with a score of 1;
  - files named as the DAT names them, such as `Pixel Pond (USA).gb`, or a disc's cue sheet and every track, in
    whichever folder of the item they're in. A revision named by its letter, as older sets do (`Rev-A`, `Rev B`),
    counts as the one numbered so (`Rev 1`, `Rev 2`). A file with a copier header, as NES, Lynx, Atari 7800 and some
    SNES ROMs come, can be bigger than the DAT says by the header, or have other checksums than a headered DAT's when
    its header isn't the same; Romdex reads past headers, so it's offered all the same. Any other file with that
    name but other checksums than the DAT's, such as a bad dump, is offered too, but after everything else, as
    Romdex checks what arrives and goes on to the next offer when it isn't the dump;
  - an archive or a CHD named after the dump, such as `Pixel Pond (USA).zip`, which Romdex reads inside;
  - failing those, the file named most like the dump, if it's at least as alike as **Lowest match score**, but for
    one named as another of the game's dumps, such as another revision.

  Each item that has the dump is offered separately, the dump you'd want most first, then verified before not, then
  your items in the order you listed them. When one doesn't work out, Romdex tries the next.
- **Fetch.** Downloads the chosen files from `archive.org/download/<identifier>/<file>` into the staging directory
  Romdex gives it: a dump of several files, such as a disc, in a folder of its own. A download that breaks off picks
  up where it stopped, a few times over. A file that doesn't arrive at the size and MD5 archive.org lists fails the
  fetch, so Romdex goes on to the next offer. Romdex then works out what arrived from its checksums and files only
  what it can verify.
- **Cancel.** Stops a download between chunks and deletes what it wrote.
- **Torrents**, when you turn them on. Many collections on archive.org are torrents uploaded to an item rather than
  its files. With `torrents` set to `uploaded`, the plugin reads each of those torrents once when it indexes the item,
  and looks through the files in them by name and size, as a torrent lists no checksums; a dump found there is
  downloaded with your [qBittorrent](https://www.qbittorrent.org), only its own files, and copied into staging, as
  the [Prowlarr plugin](https://github.com/Dextrd/romdex-retriever-prowlarr) does. At the same score, a file archive.org
  has itself is offered before one only in a torrent. With `always`, the item's own files are downloaded through the
  torrent archive.org makes of every item, which it seeds, rather than directly: often faster for big files. A file
  archive.org leaves out of that torrent is downloaded directly all the same, and either way it's checked against the
  size and MD5 archive.org lists.

Each search writes what it compared to the container's log (`docker logs romdex-retriever-archive`): the dumps Romdex
asked for with their sizes and CRC32s, and for each item what it offered, or the files named closest when nothing.

## Settings

| Setting | Default | Meaning |
| --- | --- | --- |
| `identifiers` | | The items to look in, separated by commas or spaces: the part after `/details/` in an item's address. Whole addresses work too. Needed. |
| `email`, `password` | | An archive.org login, for items that ask you to log in. Leave empty otherwise. |
| `refreshHours` | `24` | How often each item is checked for changes. `0` checks only when you press **Refresh index**. |
| `minScore` | `0.6` | Files that match less well than this aren't offered. A file whose checksums or name are the DAT's always is. |
| `torrents` | `never` | `never`, `uploaded` or `always`: see **Torrents** above. Both need the qBittorrent settings. |
| `qbittorrentUrl`, `qbittorrentUsername`, `qbittorrentPassword` | `http://qbittorrent:8080` | qBittorrent's Web UI, with torrents on. |
| `category`, `savePath`, `downloadsFolder` | `romdex`, `/downloads/romdex` | qBittorrent's category and save folder for torrents added for Romdex, and where this plugin sees that folder, when it's somewhere else. |
| `afterwards` | `keep` | `keep` leaves a torrent seeding; `remove` takes it out of qBittorrent once its files are copied. |
| `reflinks` | on | Copies files from qBittorrent's downloads as reflinks where the filesystem can, so seeding games aren't stored twice. |

Items that ask you to log in aren't offered until you've filled in a login; the health check names them. The login
is exchanged for your account's keys, which go along with downloads to archive.org's own servers only.

### Checks

- **Refresh index** reads every item's file list again now, and forgets the indexes of items you've taken off the
  list. It answers within a minute and a half; very large items carry on in the background.
- **Test login** logs in with the email and password.
- **Check reflinks** says whether files can share their disk space from qBittorrent's downloads to staging.

## Adding it to Romdex

Add this under `services:` in the compose file you run Romdex with, beside `core` and `igir-worker`, so it shares
their `staging` volume:

```yaml
  retriever-archive:
    image: ghcr.io/dextrd/romdex-retriever-archive:latest
    container_name: romdex-retriever-archive
    user: "${PUID:-1000}:${PGID:-1000}"
    restart: unless-stopped
    volumes:
      - staging:/staging
      - archive-index:/cache
      # Only with torrents on: qBittorrent's downloads folder, as qBittorrent has it.
      # - ${DOWNLOADS_PATH:-./downloads}:/downloads:ro
```

and `archive-index:` under `volumes:` at the end of the file. Then start it with `docker compose up -d`. `latest`
follows each release; to choose when it changes, use a version such as `0.1` or `0.1.0` instead. On SELinux hosts with
podman, give it the same `security_opt` as Romdex's own containers.

Then add `http://retriever-archive:8080` under Settings → Plugins in Romdex and list your items in its settings.

It contacts `archive.org` and the `*.archive.org` servers downloads are redirected to, and with torrents on, your
qBittorrent. Environment variables:
`STAGING_ROOT` (default `/staging`), `CACHE_ROOT` (default `/cache`) and `PARALLEL_FETCHES` (default `2`).

Romdex sends the plugin its settings with each call, so the scheduled refresh starts with the first call after the
plugin starts, such as Romdex's health check, and uses the settings that call brought.

## Tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest
```

The tests answer for archive.org and qBittorrent with fakes, so they don't need the network.
