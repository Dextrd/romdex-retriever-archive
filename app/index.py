"""The index of what's in each item: its files' names, sizes and checksums, read from archive.org's metadata.

Each item's list is kept on disk under the cache volume, so a restart doesn't read every item again, and in memory with
lookups by checksum and by name. An item is read again when it's older than the refresh interval and archive.org says
it changed since; or every one, whatever their age, when Refresh index is pressed.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from . import archive
from .matching import key, words

# archive.org identifiers: letters, digits, dots, dashes and underscores.
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
# archive.org's own files in every item, which are never a game.
_OWN = re.compile(r"(_meta\.xml|_files\.xml|_meta\.sqlite|_reviews\.xml|_archive\.torrent|__ia_thumb\.jpg)$", re.I)
_FORMAT = 2  # what's on disk; another one is read again


def parse_identifiers(value: Any) -> tuple[list[str], list[str]]:
    """The identifiers in the setting, in order and once each, and anything in it that isn't one. Takes a list, or
    text separated by commas, spaces or new lines; a whole archive.org address is taken for its identifier."""
    items = value if isinstance(value, list) else re.split(r"[,\s;]+", str(value or ""))
    found, bad = [], []
    for item in (str(i).strip() for i in items):
        if not item:
            continue
        if m := re.match(r"^(?:https?://)?(?:www\.)?archive\.org/(?:details|download|metadata)/([^/?#]+)", item):
            item = m.group(1)
        if not IDENTIFIER.match(item):
            bad.append(item)
        elif item not in found:
            found.append(item)
    return found, bad


@dataclass(eq=False)
class File:
    path: str
    size: int | None
    crc32: str | None
    md5: str | None
    sha1: str | None

    @property
    def base(self) -> str:
        return PurePosixPath(self.path).name

    @property
    def stem(self) -> str:
        return PurePosixPath(self.path).stem

    @property
    def suffix(self) -> str:
        return PurePosixPath(self.path).suffix.lower()


@dataclass
class Item:
    identifier: str
    last_updated: int | None
    checked_at: float
    restricted: bool
    title: str
    files: list[File]
    by_sha1: dict[str, list[int]] = field(default_factory=dict, repr=False)
    by_md5: dict[str, list[int]] = field(default_factory=dict, repr=False)
    by_crc: dict[tuple[str, int | None], list[int]] = field(default_factory=dict, repr=False)
    by_base: dict[str, list[int]] = field(default_factory=dict, repr=False)
    by_stem: dict[str, list[int]] = field(default_factory=dict, repr=False)
    by_word: dict[str, list[int]] = field(default_factory=dict, repr=False)

    def __post_init__(self) -> None:
        for i, f in enumerate(self.files):
            if f.sha1:
                self.by_sha1.setdefault(f.sha1, []).append(i)
            if f.md5:
                self.by_md5.setdefault(f.md5, []).append(i)
            if f.crc32:
                self.by_crc.setdefault((f.crc32, f.size), []).append(i)
            self.by_base.setdefault(key(f.base), []).append(i)
            self.by_stem.setdefault(key(f.stem), []).append(i)
            for w in words(f.stem):
                self.by_word.setdefault(w, []).append(i)

    def file(self, path: str) -> File | None:
        return next((f for f in self.files if f.path == path), None)

    def to_json(self) -> dict[str, Any]:
        return {"format": _FORMAT, "identifier": self.identifier, "lastUpdated": self.last_updated, "checkedAt": self.checked_at,
                "restricted": self.restricted, "title": self.title,
                "files": [[f.path, f.size, f.crc32, f.md5, f.sha1] for f in self.files]}

    @staticmethod
    def from_json(body: dict[str, Any]) -> Item:
        return Item(body["identifier"], body.get("lastUpdated"), float(body.get("checkedAt") or 0), bool(body.get("restricted")),
                    str(body.get("title") or ""), [File(*f) for f in body.get("files") or []])

    @staticmethod
    def from_metadata(identifier: str, body: dict[str, Any]) -> Item:
        meta = body.get("metadata") or {}
        restricted = str(meta.get("access-restricted-item") or "").lower() == "true"
        title = meta.get("title")
        files = []
        for f in body.get("files") or []:
            name = str(f.get("name") or "")
            if not name or f.get("source") not in (None, "original") or _OWN.search(name) or name.lower().endswith(".torrent"):
                continue
            size = f.get("size")
            files.append(File(name, int(size) if str(size or "").isdigit() else None,
                              _hex(f.get("crc32")), _hex(f.get("md5")), _hex(f.get("sha1"))))
        return Item(identifier, body.get("item_last_updated"), time.time(), restricted,
                    str(title[0] if isinstance(title, list) and title else title or ""), files)


def _hex(value: Any) -> str | None:
    return str(value).lower() if value else None


class NotFound(Exception):
    pass


class Index:
    """Every item's index, read once and shared by searches, fetches and the schedule."""

    WORKERS = 4

    def __init__(self, root: Path):
        self.root = root
        self._items: dict[str, Item] = {}
        self._errors: dict[str, str] = {}
        self._failed_at: dict[str, float] = {}
        self._running: dict[str, Future[Item]] = {}
        self._lock = threading.Lock()
        self._pool = ThreadPoolExecutor(max_workers=self.WORKERS, thread_name_prefix="index")

    # ---- Reading what's kept ----

    def _path(self, identifier: str) -> Path:
        return self.root / f"{identifier}.json"

    def get(self, identifier: str) -> Item | None:
        with self._lock:
            if identifier in self._items:
                return self._items[identifier]
        try:
            body = json.loads(self._path(identifier).read_text())
            item = Item.from_json(body) if body.get("format") == _FORMAT and body.get("identifier") == identifier else None
        except (OSError, ValueError, TypeError, KeyError):
            item = None
        if item is not None:
            with self._lock:
                item = self._items.setdefault(identifier, item)
        return item

    def error(self, identifier: str) -> str | None:
        with self._lock:
            return self._errors.get(identifier)

    def building(self, identifier: str) -> bool:
        with self._lock:
            return identifier in self._running

    def _keep(self, item: Item) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self._path(item.identifier)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(item.to_json(), separators=(",", ":")))
        os.replace(temporary, path)
        with self._lock:
            self._items[item.identifier] = item
            self._errors.pop(item.identifier, None)

    def forget_others(self, identifiers: Iterable[str]) -> None:
        """Drops the indexes of items no longer in the list."""
        keep = set(identifiers)
        with self._lock:
            for identifier in [i for i in self._items if i not in keep]:
                del self._items[identifier]
            for identifier in [i for i in self._errors if i not in keep]:
                del self._errors[identifier]
        if self.root.is_dir():
            for path in self.root.glob("*.json"):
                if path.stem not in keep:
                    path.unlink(missing_ok=True)

    # ---- Reading items from archive.org ----

    def refresh(self, identifier: str, account: archive.Login | None, force: bool) -> Item:
        """Reads the item again: its whole file list when forced, when there's none yet, or when archive.org says it
        changed since; otherwise only notes when it was checked."""
        old = self.get(identifier)
        try:
            if old is not None and not force:
                changed = archive.last_updated(identifier, account)
                if changed is not None and changed == old.last_updated:
                    old.checked_at = time.time()
                    self._keep(old)
                    return old
            body = archive.metadata(identifier, account)
            if not body or "files" not in body:
                raise NotFound(f"archive.org has no item called {identifier}"
                               + (", or it's hidden." if body.get("is_dark") else "."))
            item = Item.from_metadata(identifier, body)
            self._keep(item)
            return item
        except Exception as e:
            with self._lock:
                self._errors[identifier] = str(e) or type(e).__name__
                self._failed_at[identifier] = time.monotonic()
            raise

    def start(self, identifier: str, account: archive.Login | None, force: bool) -> Future[Item]:
        """Refreshes the item in the background, or joins the refresh already under way."""
        with self._lock:
            if (running := self._running.get(identifier)) is not None:
                return running
            future = self._running[identifier] = self._pool.submit(self.refresh, identifier, account, force)

        def done(_: Future[Item]) -> None:
            with self._lock:
                if self._running.get(identifier) is future:
                    del self._running[identifier]
        future.add_done_callback(done)
        return future

    def failed_lately(self, identifier: str, seconds: float) -> bool:
        with self._lock:
            return identifier in self._errors and time.monotonic() - self._failed_at.get(identifier, 0) < seconds

    def due(self, identifier: str, max_age: float | None) -> bool:
        item = self.get(identifier)
        return item is None or (max_age is not None and time.time() - item.checked_at >= max_age)

    def ensure(self, identifiers: list[str], account: archive.Login | None, max_age: float | None,
               budget: float | None = None, force: bool = False) -> tuple[list[Item], list[str]]:
        """Every item's index, read again first when it's missing, older than max_age or forced. Waits up to `budget`
        seconds; what isn't ready by then carries on in the background, and an older index of it is used meanwhile.
        Returns the indexes there are, and what's wrong with the others."""
        futures = {i: self.start(i, account, force) for i in identifiers if force or self.due(i, max_age)}
        if futures:
            wait(futures.values(), timeout=budget)
        items, problems = [], []
        for identifier in identifiers:
            future = futures.get(identifier)
            if future is not None and future.done() and future.exception() is not None:
                problems.append(f"{identifier}: {future.exception()}")
            if (item := self.get(identifier)) is not None:
                items.append(item)
            elif future is not None and not future.done():
                problems.append(f"{identifier}: still being indexed")
        return items, problems


class Schedule:
    """Refreshes every item on the interval in the settings Romdex sent last, since Romdex only sends them with its
    calls. Until the first call after starting, there's nothing to go on."""

    TICK_SECONDS = 60.0
    RETRY_SECONDS = 15 * 60.0

    def __init__(self, index: Index):
        self.index = index
        self._settings: dict[str, Any] | None = None
        self._lock = threading.Lock()
        self._started = False

    def remember(self, settings: dict[str, Any]) -> None:
        with self._lock:
            self._settings = dict(settings)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        threading.Thread(target=self._loop, name="index-schedule", daemon=True).start()

    def _loop(self) -> None:
        while True:
            time.sleep(self.TICK_SECONDS)
            try:
                self.tick()
            except Exception:
                pass  # tried again next tick; the health check says what's wrong

    def tick(self) -> None:
        with self._lock:
            settings = self._settings
        if settings is None:
            return
        hours = float(settings.get("refreshHours", 24) or 0)
        identifiers, _ = parse_identifiers(settings.get("identifiers"))
        self.index.forget_others(identifiers)
        try:
            account = archive.login(settings)
        except Exception:
            account = None
        # Missing ones are read whatever the interval; the rest when due.
        for identifier in identifiers:
            # One that failed waits a while before it's tried again, rather than every minute.
            if self.index.failed_lately(identifier, self.RETRY_SECONDS) or self.index.building(identifier):
                continue
            if self.index.due(identifier, hours * 3600 if hours > 0 else None):
                self.index.start(identifier, account, False)
