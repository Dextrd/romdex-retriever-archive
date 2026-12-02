"""Finding a game's dumps in the items' indexes, and downloading the files of the one chosen.

Each item that has one of the game's dumps is offered on its own, so when one doesn't work out, Romdex tries the next
offer: another item, or another plugin's. An item is offered for a dump by, in order of how sure that is:

- its files' checksums, which archive.org lists, matching the DAT's: `verified`, and a score of 1;
- files named as the DAT names the dump's, unless both list checksums and they differ, which makes it another dump;
- an archive or a CHD named after the dump, which Romdex reads inside;
- failing those, the file named most like the dump, if it's at least as alike as the lowest match score.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path, PurePosixPath
from typing import Any

import httpx

from . import archive
from .contract import Candidate, Job, Target, TargetDump
from .index import IDENTIFIER, File, Index, Item, parse_identifiers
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


def _by_names(item: Item, dump: TargetDump) -> tuple[list[File], float] | None:
    """The dump's files by the names the DAT gives them, all in one folder."""
    if not dump.files:
        return None
    folders: dict[str, list[File]] = {}
    for want in dump.files:
        for i in item.by_base.get(key(want.name), []):
            f = item.files[i]
            if not _differs(f, want):
                folders.setdefault(str(PurePosixPath(f.path).parent), []).append(f)
    for picked in folders.values():
        names = {key(f.base): f for f in picked}
        if all(key(w.name) in names for w in dump.files):
            chosen = [names[key(w.name)] for w in dump.files]
            same = all(_same_size(f, w) for f, w in zip(chosen, dump.files))
            return chosen, 0.95 if same else 0.85
    return None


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
    # A loose file of a one-file dump with other checksums than the DAT's is another dump, whatever it's called.
    if len(dump.files) == 1:
        games = [f for f in games if f.suffix in CONTAINERS or not _differs(f, dump.files[0])]
    best = max(games, key=lambda f: (similarity(dump.name, f.stem), f.path), default=None)
    if best is None or (score := similarity(dump.name, best.stem) * 0.9) < min_score:
        return None
    # A cue sheet or gdi comes with its tracks, named after it in its folder.
    if best.suffix in (".cue", ".gdi"):
        folder, stem = PurePosixPath(best.path).parent, best.stem.lower()
        tracks = [f for f in item.files if PurePosixPath(f.path).parent == folder and f.stem.lower().startswith(stem)
                  and f.suffix not in EXTRAS]
        return sorted(tracks, key=lambda f: (f.suffix not in (".cue", ".gdi"), f.path)), score
    return [best], score


def match(item: Item, dump: TargetDump, min_score: float, others: frozenset[str] = frozenset()) -> tuple[list[File], float, bool, str] | None:
    """The item's files for the dump, how sure that is, whether their checksums are the DAT's, and how they were found."""
    if found := _by_checksums(item, dump):
        return found, 1.0, True, "Its checksums are the DAT's."
    if named := _by_names(item, dump):
        header = any(headered(f, w) for f, w in zip(named[0], dump.files))
        return named[0], named[1], False, "Named as the DAT names it" + (", with a copier header Romdex reads past." if header else ".")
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
    items, problems = index.ensure(identifiers, account, hours * 3600 if hours > 0 else None, budget=SEARCH_BUDGET_SECONDS)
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
            found.append(((d, not verified, -score, place), _candidate(item, dump, files, score, verified, how)))
    found.sort(key=lambda f: f[0])
    return [c for _, c in found[:limit]], problems


def _candidate(item: Item, dump: TargetDump, files: list[File], score: float, verified: bool, how: str) -> Candidate:
    sizes = [f.size for f in files]
    formats = sorted({f.suffix.lstrip(".") for f in files if f.suffix})
    notes = how + (f" From {item.title}." if item.title else "") + (" Needs your login." if item.restricted else "")
    return Candidate(
        candidate_id=json.dumps({"i": item.identifier, "d": dump.name, "f": [f.path for f in files]}, separators=(",", ":")),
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

def _safe(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", name).strip() or "file"


def chosen(candidate_id: str) -> tuple[str, str | None, list[str]]:
    """The item, dump and files a candidate is for; refuses anything that isn't one of this plugin's."""
    try:
        body = json.loads(candidate_id)
        identifier, dump_name, paths = body["i"], body.get("d"), body["f"]
    except (ValueError, KeyError, TypeError):
        raise ValueError("That isn't one of this plugin's candidates.")
    if not isinstance(identifier, str) or not IDENTIFIER.match(identifier) or not isinstance(paths, list) or not paths:
        raise ValueError("That isn't one of this plugin's candidates.")
    for path in paths:
        if not isinstance(path, str) or not path or path.startswith("/") or ".." in PurePosixPath(path).parts:
            raise ValueError("That isn't one of this plugin's candidates.")
    return identifier, dump_name if isinstance(dump_name, str) else None, paths


def fetch(index: Index, job: Job, candidate_id: str, directory: Path, settings: dict[str, Any]) -> list[dict[str, Any]]:
    identifier, dump_name, paths = chosen(candidate_id)
    try:
        account = archive.login(settings)
    except archive.LoginFailed as e:
        raise RuntimeError(str(e))
    item = index.get(identifier)
    listed = {path: item.file(path) if item else None for path in paths}
    total = sum(f.size or 0 for f in listed.values() if f) or None
    # A dump of several files, such as a disc's cue sheet and tracks, stays together in a folder of its own.
    into = directory
    if len(paths) > 1:
        into = directory / _safe(dump_name or PurePosixPath(paths[0]).stem)
        into.mkdir(exist_ok=True)
        os.chmod(into, 0o777)
    written: list[Path] = []
    done = 0
    try:
        for path in paths:
            target = into / _safe(PurePosixPath(path).name)
            written.append(target)

            def progress(n: int) -> None:
                if total:
                    job.progress = min(0.99, (done + n) / total)
            size = _download(job, identifier, path, account, target, progress)
            _check(identifier, path, target, size, listed[path])
            os.chmod(target, 0o666)  # the core and the igir worker run as other users, and need to read and move it
            done += size
    except BaseException:
        for f in written:
            f.unlink(missing_ok=True)
        raise
    return [{"path": f.relative_to(directory).as_posix(), "size": f.stat().st_size} for f in written]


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
