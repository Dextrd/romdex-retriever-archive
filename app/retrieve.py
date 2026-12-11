"""Finding a game's dumps in the items' indexes, and downloading the files of the one chosen.

Each item that has one of the game's dumps is offered on its own, so when one doesn't work out, Romdex tries the next
offer: another item, or another plugin's. An item is offered for a dump by, in order of how sure that is:

- its files' checksums, which archive.org lists, matching the DAT's: `verified`, and a score of 1;
- files named as the DAT names the dump's, unless both list checksums and they differ, which makes it another dump;
- an archive or a CHD named after the dump, which Romdex reads inside;
- failing those, the file named most like the dump, if it's at least as alike as the lowest match score.

With torrents on, the files in torrents uploaded to an item are looked through too, by name and size, as they come
with no checksums, and downloaded with qBittorrent. With them always on, what's in an item's own torrent, which
archive.org seeds, is downloaded through that rather than directly.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import httpx
import romdex_retriever_qbit as qbit
from romdex_retriever import Candidate, Job, Target, TargetDump, dump_folder, fetched, safe_name, share

from . import archive
from .index import IDENTIFIER, TORRENT_LIMIT, File, Index, Item, parse_identifiers, torrent_mode
from .matching import key, similarity, words

# What a dump may come as besides its own files, which Romdex reads inside.
CONTAINERS = {".zip", ".7z", ".chd", ".rvz", ".rar"}
# Never a game: what items bring along.
EXTRAS = {".txt", ".nfo", ".jpg", ".jpeg", ".png", ".gif", ".url", ".sfv", ".md5", ".sha1", ".dat", ".xml", ".htm",
          ".html", ".pdf", ".exe", ".torrent", ".json", ".sqlite", ".log", ".csv"}
# Copier headers some cartridge images keep in front of the game, which the DATs leave out, by extension: the file
# is that much bigger and its checksums aren't the DAT's. Romdex reads past them, as these are the ones it knows.
HEADERS = {".nes": 16, ".lnx": 64, ".a78": 128, ".smc": 512, ".sfc": 512, ".swc": 512, ".fig": 512}
# Words that don't say which game a file is, so a name is looked up by the others.
_TAGS = {"usa", "europe", "japan", "world", "en", "fr", "de", "es", "it", "ja", "rev", "v1", "beta", "proto", "demo",
         "the", "a", "of", "and", "disc", "track"}
log = logging.getLogger("romdex.archive")
SEARCH_BUDGET_SECONDS = 75.0  # Romdex gives a search two minutes; what's slower is indexed in the background
DOWNLOAD_TRIES = 4


def dumps(target: Target) -> list[TargetDump]:
    """The dumps wanted: the one asked for, or any, the preferred first."""
    return [d for d in target.dumps if not target.dump_name or d.name == target.dump_name]


# ---- Matching ----

def _by_checksums(item: Item, dump: TargetDump) -> list[File] | None:
    """The item's files whose checksums are the dump's, one for each of its files; None unless every one is there."""
    found = []
    for want in dump.files:
        hits = ((item.by_sha1.get(want.sha1.lower()) if want.sha1 else None)
                or (item.by_md5.get(want.md5.lower()) if want.md5 else None)
                or (item.by_crc.get((want.crc32.lower(), want.size)) if want.crc32 else None))
        if not hits:
            return None
        found.append(item.files[hits[0]])
    return found or None


def headered(have: File, want: Any) -> bool:
    """Whether the file is the dump with a copier header in front, by its size."""
    extra = HEADERS.get(have.suffix)
    return bool(extra and have.size is not None and want.size is not None and have.size == want.size + extra)


def _same_size(have: File, want: Any) -> bool:
    return have.size == want.size or headered(have, want)


def _differs(have: File, want: Any) -> bool:
    """Whether both list a checksum and they aren't the same: another dump with the same name, such as a bad one. A
    file with a copier header can't be told apart this way, as archive.org's checksums count the header."""
    if headered(have, want):
        return False
    for kind in ("sha1", "md5", "crc32"):
        a, b = getattr(have, kind), getattr(want, kind)
        if a and b:
            return a != b.lower()
    return False


# How sure a file named as the DAT names it is: as the DAT has it, or another size, or with other checksums.
NAMED, NAMED_OTHER_SIZE, NAMED_OTHER_CHECKSUMS = 0.95, 0.85, 0.7


def _by_names(item: Item, dump: TargetDump) -> tuple[list[File], float, bool] | None:
    """The dump's files by the names the DAT gives them, all in one folder, how sure that is, and whether their
    checksums aren't the DAT's. Those are still offered, lower: the same game with another header than the DAT's,
    as headered DATs and collections often differ, looks just like a bad dump, and Romdex checks what arrives."""
    if not dump.files:
        return None
    folders: dict[str, dict[str, File]] = {}
    for want in dump.files:
        for i in item.by_base.get(key(want.name), []):
            f = item.files[i]
            folders.setdefault(str(PurePosixPath(f.path).parent), {}).setdefault(key(want.name), f)
    best = None
    for names in folders.values():
        if not all(key(w.name) in names for w in dump.files):
            continue
        chosen = [names[key(w.name)] for w in dump.files]
        differs = any(_differs(f, w) for f, w in zip(chosen, dump.files))
        score = (NAMED_OTHER_CHECKSUMS if differs else NAMED if all(_same_size(f, w) for f, w in zip(chosen, dump.files))
                 else NAMED_OTHER_SIZE)
        if best is None or score > best[1]:
            best = (chosen, score, differs)
    return best


def _packed(item: Item, dump: TargetDump) -> list[File] | None:
    packed = [item.files[i] for i in item.by_stem.get(key(dump.name), []) if item.files[i].suffix in CONTAINERS]
    return [packed[0]] if packed else None


def _alike(item: Item, dump: TargetDump, min_score: float, others: frozenset[str]) -> tuple[list[File], float] | None:
    """The file named most like the dump, looked for among the files that share its rarest words; but for files named
    as another of the game's dumps (`others`), such as another revision, which are that one."""
    keys = [w for w in words(dump.name) if w not in _TAGS] or list(words(dump.name))
    lists = sorted((item.by_word.get(w, []) for w in keys), key=len)
    if not lists or not lists[0]:
        return None
    pool = {i for posting in lists[:2] for i in posting}
    games = [item.files[i] for i in pool if item.files[i].suffix not in EXTRAS and key(item.files[i].stem) not in others]

    def score(f: File) -> float:
        # A loose file of a one-file dump with other checksums than the DAT's is likelier another dump, so lower.
        lower = 0.8 if len(dump.files) == 1 and f.suffix not in CONTAINERS and _differs(f, dump.files[0]) else 1.0
        return similarity(dump.name, f.stem) * 0.9 * lower
    best = max(games, key=lambda f: (score(f), f.path), default=None)
    if best is None or (best_score := score(best)) < min_score:
        return None
    score_ = best_score
    # A cue sheet or gdi comes with its tracks, named after it in its folder.
    if best.suffix in (".cue", ".gdi"):
        folder, stem = PurePosixPath(best.path).parent, best.stem.lower()
        tracks = [f for f in item.files if PurePosixPath(f.path).parent == folder and f.stem.lower().startswith(stem)
                  and f.suffix not in EXTRAS]
        return sorted(tracks, key=lambda f: (f.suffix not in (".cue", ".gdi"), f.path)), score_
    return [best], score_


def match(item: Item, dump: TargetDump, min_score: float, others: frozenset[str] = frozenset()) -> tuple[list[File], float, bool, str] | None:
    """The item's files for the dump, how sure that is, whether their checksums are the DAT's, and how they were found."""
    if found := _by_checksums(item, dump):
        return found, 1.0, True, "Its checksums are the DAT's."
    if named := _by_names(item, dump):
        files, score, differs = named
        header = any(headered(f, w) for f, w in zip(files, dump.files))
        how = ("Named as the DAT names it, but archive.org's checksums for it aren't the DAT's: another header than "
               "the DAT's, or a bad dump; Romdex checks it." if differs
               else "Named as the DAT names it" + (", with a copier header Romdex reads past." if header else "."))
        return files, score, False, how
    if packed := _packed(item, dump):
        return packed, 0.9, False, "An archive named after the dump; Romdex checks what's inside."
    if alike := _alike(item, dump, min_score, others):
        return alike[0], alike[1], False, "The file named most like the dump."
    return None


# ---- Search ----

def search(index: Index, target: Target, limit: int, settings: dict[str, Any]) -> tuple[list[Candidate], list[str]]:
    """The items that have one of the game's dumps, best first, and what couldn't be searched."""
    identifiers, _ = parse_identifiers(settings.get("identifiers"))
    min_score = float(settings.get("minScore", 0.6))
    hours = float(settings.get("refreshHours", 24) or 0)
    account = archive.login(settings)
    torrents = torrent_mode(settings) != "never"
    items, problems = index.ensure(identifiers, account, hours * 3600 if hours > 0 else None, budget=SEARCH_BUDGET_SECONDS,
                                   torrents=torrents)
    if not torrents:
        items = [i.direct() for i in items]
    if not items and problems:
        raise RuntimeError("; ".join(problems))
    wanted = dumps(target)
    names = {key(d.name) for d in target.dumps}
    found: list[tuple[tuple[Any, ...], Candidate]] = []
    for place, item in enumerate(items):
        if item.restricted and account is None:
            continue
        for d, dump in enumerate(wanted):
            if (matched := match(item, dump, min_score, frozenset(names - {key(dump.name)}))) is None:
                continue
            files, score, verified, how = matched
            # At the same score, a direct download before a torrent, which needs peers.
            found.append(((d, not verified, -score, bool(files[0].torrent), place),
                          _candidate(item, dump, files, score, verified, how)))
    found.sort(key=lambda f: f[0])
    _log_search(target, wanted, items, account, found, problems)
    return [c for _, c in found[:limit]], problems


def _file_text(name: str, size: int | None, crc32: str | None) -> str:
    return f"{name} ({size if size is not None else '?'} bytes, CRC32 {crc32 or '?'})"


def _log_search(target: Target, wanted: list[TargetDump], items: list[Item], account: archive.Login | None,
                found: list[tuple[tuple[Any, ...], Candidate]], problems: list[str]) -> None:
    """What a search compared, for working out why something wasn't offered: in the container's log."""
    log.info("Search for %s (%s): %s", target.title, target.system,
             "; ".join(f"{d.name} [{', '.join(_file_text(f.name, f.size, f.crc32) for f in d.files) or 'no files'}]"
                       for d in wanted) or "no dumps wanted")
    for item in items:
        offered = [c for _, c in found if c.source.endswith(f": {item.identifier}")]
        if item.restricted and account is None:
            log.info("  %s: skipped, it needs an archive.org login", item.identifier)
        elif offered:
            for c in offered:
                log.info("  %s: offers %s for %s, score %s: %s", item.identifier, c.name, c.dump_name, c.score, c.notes)
        else:
            near = sorted(((max(similarity(d.name, f.stem) for d in wanted), f) for f in _near(item, wanted)),
                          key=lambda p: -p[0])[:3]
            log.info("  %s: nothing (%d files); closest names: %s", item.identifier, len(item.files),
                     "; ".join(f"{_file_text(f.path, f.size, f.crc32)} at {s:.2f}" for s, f in near) or "none")
    for problem in problems:
        log.info("  %s", problem)


def _near(item: Item, wanted: list[TargetDump]) -> set[File]:
    """Files sharing a word that names the game, other than tags."""
    found: set[int] = set()
    for dump in wanted:
        for w in words(dump.name) - _TAGS:
            found.update(item.by_word.get(w, [])[:200])
    return {item.files[i] for i in found}


def _candidate(item: Item, dump: TargetDump, files: list[File], score: float, verified: bool, how: str) -> Candidate:
    sizes = [f.size for f in files]
    formats = sorted({f.suffix.lstrip(".") for f in files if f.suffix})
    notes = how + (f" From {item.title}." if item.title else "") + (" Needs your login." if item.restricted else "")
    chosen = {"i": item.identifier, "d": dump.name, "f": [f.path for f in files]}
    if torrent := files[0].torrent:
        notes += f" In the torrent {torrent}, downloaded with qBittorrent."
        chosen |= {"t": torrent, "h": item.torrents[torrent], "x": [f.index for f in files]}
    return Candidate(
        candidate_id=json.dumps(chosen, separators=(",", ":")),
        name=files[0].base if len(files) == 1 else dump.name,
        source=f"Internet Archive: {item.identifier}",
        dump_name=dump.name,
        url=f"https://archive.org/details/{item.identifier}",
        format=",".join(formats) or None,
        size=sum(sizes) if all(s is not None for s in sizes) else None,  # type: ignore[misc]
        verified=verified,
        score=round(score, 3),
        notes=notes,
    )


# ---- Fetch ----

@dataclass(frozen=True)
class Chosen:
    """What a candidate is for: the item, the dump and its files; and for files in a torrent uploaded to the item, the
    torrent, its info hash and the files' numbers in it."""
    identifier: str
    dump_name: str | None
    paths: list[str]
    torrent: str | None = None
    info_hash: str | None = None
    indexes: list[int] | None = None


def _bad() -> ValueError:
    return ValueError("That isn't one of this plugin's candidates.")


def _relative(path: Any) -> bool:
    return isinstance(path, str) and bool(path) and not path.startswith("/") and ".." not in PurePosixPath(path).parts


def chosen(candidate_id: str) -> Chosen:
    """What a candidate is for; refuses anything that isn't one of this plugin's."""
    try:
        body = json.loads(candidate_id)
        identifier, dump_name, paths = body["i"], body.get("d"), body["f"]
    except (ValueError, KeyError, TypeError):
        raise _bad()
    if not isinstance(identifier, str) or not IDENTIFIER.match(identifier) or not isinstance(paths, list) or not paths:
        raise _bad()
    if not all(_relative(path) for path in paths):
        raise _bad()
    dump_name = dump_name if isinstance(dump_name, str) else None
    if "t" not in body:
        return Chosen(identifier, dump_name, paths)
    torrent, info_hash, indexes = body.get("t"), body.get("h"), body.get("x")
    if (not _relative(torrent) or not isinstance(info_hash, str) or not re.fullmatch(r"[0-9a-fA-F]{40}", info_hash)
            or not isinstance(indexes, list) or len(indexes) != len(paths)
            or not all(isinstance(i, int) and i >= 0 for i in indexes)):
        raise _bad()
    return Chosen(identifier, dump_name, paths, torrent, info_hash.lower(), indexes)


def fetch(index: Index, job: Job, candidate_id: str, directory: Path, settings: dict[str, Any]) -> list[dict[str, Any]]:
    want = chosen(candidate_id)
    try:
        account = archive.login(settings)
    except archive.LoginFailed as e:
        raise RuntimeError(str(e))
    item = index.get(want.identifier)
    if want.torrent:
        return _from_uploaded(index, job, want, account, directory, settings)
    if torrent_mode(settings) == "always" and item is not None and item.own_torrent:
        if (written := _from_own(job, want, item, account, directory, settings)) is not None:
            return written
    return _directly(job, want, item, account, directory)


def _from_uploaded(index: Index, job: Job, want: Chosen, account: archive.Login | None, directory: Path,
                   settings: dict[str, Any]) -> list[dict[str, Any]]:
    """The files from the torrent uploaded to the item, with qBittorrent."""
    assert want.torrent and want.info_hash and want.indexes is not None

    def source() -> bytes:
        kept = index.torrent_path(want.info_hash)
        if kept.is_file():
            return kept.read_bytes()
        return archive.read(want.identifier, want.torrent, account, TORRENT_LIMIT)

    inner = [path.removeprefix(f"{want.torrent}/") for path in want.paths]

    def pick(files: list[qbit.TorrentFile]) -> tuple[str | None, list[int]]:
        by_index = {f.index: f.path for f in files}
        by_path = {f.path: f.index for f in files}
        indexes = []
        for number, path in zip(want.indexes, inner):
            if by_index.get(number) == path:
                indexes.append(number)
            elif path in by_path:
                indexes.append(by_path[path])
            else:
                raise RuntimeError(f"The torrent {want.torrent} in {want.identifier} doesn't have {path} any more.")
        return want.dump_name, indexes
    return qbit.fetch_torrent(job, want.info_hash, source, pick, directory, settings)


def _from_own(job: Job, want: Chosen, item: Item, account: archive.Login | None, directory: Path,
              settings: dict[str, Any]) -> list[dict[str, Any]] | None:
    """The files through the item's own torrent, which archive.org seeds; None when it doesn't have them all, such as
    files archive.org keeps out of it, so they're downloaded directly."""
    assert item.own_torrent
    data = archive.read(want.identifier, item.own_torrent, account, TORRENT_LIMIT)
    info_hash, files = qbit.read(data)
    numbers = {f.path: f.index for f in files}
    wanted = [numbers.get(f"{want.identifier}/{path}") for path in want.paths]
    if any(n is None for n in wanted):
        return None
    written = qbit.fetch_torrent(job, info_hash, data, lambda _: (want.dump_name, wanted), directory, settings)  # type: ignore[arg-type,return-value]
    # Checked as a direct download is, though the torrent's pieces already were.
    try:
        for entry, path in zip(written, want.paths):
            _check(want.identifier, path, directory / entry["path"], entry["size"], item.file(path))
    except BaseException:
        for entry in written:
            (directory / entry["path"]).unlink(missing_ok=True)
        raise
    return written


def _directly(job: Job, want: Chosen, item: Item | None, account: archive.Login | None,
              directory: Path) -> list[dict[str, Any]]:
    identifier, paths = want.identifier, want.paths
    listed = {path: item.file(path) if item else None for path in paths}
    total = sum(f.size or 0 for f in listed.values() if f) or None
    # A dump of several files, such as a disc's cue sheet and tracks, stays together in a folder of its own.
    into = directory
    if len(paths) > 1:
        into = dump_folder(directory, want.dump_name or PurePosixPath(paths[0]).stem)
    written: list[Path] = []
    done = 0
    try:
        for path in paths:
            target = into / safe_name(PurePosixPath(path).name)
            written.append(target)

            def progress(n: int) -> None:
                if total:
                    job.progress = min(0.99, (done + n) / total)
            size = _download(job, identifier, path, account, target, progress)
            _check(identifier, path, target, size, listed[path])
            share(target)
            done += size
    except BaseException:
        for f in written:
            f.unlink(missing_ok=True)
        raise
    return [fetched(f, directory) for f in written]


def _download(job: Job, identifier: str, path: str, account: archive.Login | None, target: Path, progress) -> int:
    """Downloads a file, resuming where it broke off a few times over before giving up. Returns its size."""
    have = 0
    target.write_bytes(b"")
    for attempt in range(DOWNLOAD_TRIES):
        job.check()
        try:
            with open(target, "ab") as out:
                for _, chunks in archive.download(identifier, path, account, start=have):
                    for chunk in chunks:
                        job.check()
                        out.write(chunk)
                        have += len(chunk)
                        progress(have)
            return have
        except (httpx.TransportError, httpx.HTTPStatusError) as e:
            if isinstance(e, httpx.HTTPStatusError) and e.response.status_code < 500 and e.response.status_code != 429:
                raise RuntimeError(f"archive.org wouldn't give {path}: {e.response.status_code} {e.response.reason_phrase}.")
            if attempt == DOWNLOAD_TRIES - 1:
                raise RuntimeError(f"Downloading {path} from {identifier} kept breaking off: {e}")
            time.sleep(min(30, 2 ** attempt))
        except archive.Unavailable as e:
            raise RuntimeError(str(e))
        except RuntimeError:
            # A server that won't resume: start the file again.
            have = 0
            target.write_bytes(b"")
    raise RuntimeError(f"Downloading {path} from {identifier} kept breaking off.")


def _check(identifier: str, path: str, target: Path, size: int, listed: File | None) -> None:
    """Whether the file arrived as archive.org lists it, so one that didn't is the next offer's turn."""
    if listed is None:
        return
    if listed.size is not None and size != listed.size:
        raise RuntimeError(f"{path} from {identifier} arrived as {size} bytes, not the {listed.size} archive.org lists.")
    if listed.md5:
        digest = hashlib.md5()
        with open(target, "rb") as f:
            for block in iter(lambda: f.read(1 << 20), b""):
                digest.update(block)
        if digest.hexdigest() != listed.md5:
            raise RuntimeError(f"{path} from {identifier} didn't arrive whole: its MD5 isn't the one archive.org lists.")
