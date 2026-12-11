"""The Internet Archive retrieval plugin's HTTP API (Romdex retrieval contract v1.0)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import romdex_retriever_qbit as qbit
from fastapi import FastAPI
from romdex_retriever import Candidate, FetchRequest, Retriever, SearchRequest, Work, env, error

from . import archive, retrieve
from .index import TORRENT_MODES, Index, Schedule, parse_identifiers, torrent_mode

VERSION = "0.1.0"
CACHE = env("CACHE_ROOT", "/cache")
REFRESH_BUDGET_SECONDS = 90.0  # Refresh index answers within Romdex's two minutes; the rest carries on

SETTINGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "identifiers": {"type": "string", "default": "", "title": "Items",
                        "description": "The archive.org items to look in, by their identifiers, separated by commas or "
                                       "spaces: the part after /details/ in an item's address, such as my-homebrew-games "
                                       "for archive.org/details/my-homebrew-games. Whole addresses work too. Items found "
                                       "first win a tie."},
        "email": {"type": "string", "default": "", "title": "archive.org email",
                  "description": "Only needed for items that ask you to log in. Leave empty to download without logging in."},
        "password": {"type": "string", "default": "", "title": "archive.org password", "writeOnly": True},
        "refreshHours": {"type": "integer", "minimum": 0, "default": 24, "title": "Refresh the index every (hours)",
                         "description": "How often each item's file list is checked for changes. 0 checks only when "
                                        "you press Refresh index. An item that's new to the list is indexed either way."},
        "minScore": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.6, "title": "Lowest match score",
                     "description": "Files that match the game less well than this aren't offered. A file whose "
                                    "checksums or name are the DAT's always is."},
        "torrents": {"type": "string", "enum": TORRENT_MODES, "default": "never", "title": "Torrents",
                     "description": "never downloads only from archive.org directly. uploaded also looks inside the "
                                    "torrents uploaded to your items, as many collections are, and downloads what's "
                                    "only in them with your qBittorrent. always does that, and downloads everything "
                                    "else through each item's own torrent too, which archive.org seeds: often faster "
                                    "for big files. Both need the qBittorrent settings below."},
        **qbit.SETTINGS,
    },
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
index = Index(Path(CACHE))
schedule = Schedule(index)


@asynccontextmanager
async def lifespan(_: FastAPI):
    schedule.start()
    yield


retriever = Retriever({
    "id": "romdex.retrieval.archive",
    "name": "Internet Archive",
    "version": VERSION,
    "contractVersion": "1.0",
    "description": "Looks for a game's dumps in the archive.org items you list, by the checksums and names in their "
                   "file lists, and downloads them.",
    "homepage": "https://github.com/Dextrd/romdex-retriever-archive",
    "settingsSchema": SETTINGS_SCHEMA,
    "access": {"network": ["archive.org", "archive.org's download servers", "your qBittorrent, with torrents on"],
               "files": ["staging (write)", "its index cache", "qBittorrent's downloads (read), with torrents on"]},
}, lifespan=lifespan)
qbit.add_reflink_check(retriever)
app = retriever.app


def identifiers_in(settings: dict[str, Any]) -> list[str]:
    """The identifiers, once the settings are usable; remembered for the schedule."""
    identifiers, bad = parse_identifiers(settings.get("identifiers"))
    if bad:
        raise error(400, f"Not archive.org identifiers: {', '.join(bad)}.", "invalid-settings")
    if not identifiers:
        raise error(400, "Add at least one archive.org item under Items.", "invalid-settings")
    if settings.get("email") and not settings.get("password"):
        raise error(400, "Fill in the archive.org password too, or leave the email empty.", "invalid-settings")
    if settings.get("torrents", "never") not in TORRENT_MODES:
        raise error(400, f"torrents must be one of {', '.join(TORRENT_MODES)}.", "invalid-settings")
    if _torrents(settings):
        qbit.validate(settings)
    schedule.remember(settings)
    return identifiers


@retriever.validate_settings
def check_settings(settings: dict[str, Any]) -> None:
    identifiers_in(settings)


def _torrents(settings: dict[str, Any]) -> bool:
    return torrent_mode(settings) != "never"


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


@retriever.check("refresh", "Refresh index", "Reads every item's file list from archive.org again now, whether or not it's due.")
def refresh(settings: dict[str, Any]) -> tuple[bool, str]:
    identifiers = identifiers_in(settings)
    try:
        account = archive.login(settings)
    except archive.LoginFailed as e:
        return False, str(e)
    index.forget_others(identifiers)
    items, problems = index.ensure(identifiers, account, None, budget=REFRESH_BUDGET_SECONDS, force=True,
                                   torrents=_torrents(settings))
    still = [i for i in identifiers if index.building(i)]
    message = f"Indexed {_plural(sum(len(i.files) for i in items), 'file')} in {_plural(len(items), 'item')}"
    if still:
        message += f"; {_plural(len(still), 'item')} still being read, which carries on in the background"
    failed = [p for p in problems if not p.endswith("still being indexed")]
    if failed:
        message += f". Couldn't read {'; '.join(p.rstrip('.') for p in failed)}"
    return not failed, message + "."


@retriever.check("login", "Test login", "Logs in to archive.org with the email and password.")
def test_login(settings: dict[str, Any]) -> tuple[bool, str]:
    if not settings.get("email"):
        return False, "Fill in the archive.org email and password first."
    try:
        archive.login(settings, fresh=True)
    except archive.LoginFailed as e:
        return False, str(e)
    except Exception as e:
        return False, f"Couldn't reach archive.org: {e}"
    return True, "Logged in to archive.org."


@retriever.on_health
def health(settings: dict[str, Any]) -> dict[str, Any]:
    identifiers = identifiers_in(settings)
    try:
        account = archive.login(settings)
    except archive.LoginFailed as e:
        return {"status": "unhealthy", "message": str(e)}
    except Exception as e:
        return {"status": "unhealthy", "message": f"Couldn't reach archive.org: {e}"}
    torrents = _torrents(settings)
    # Items not indexed yet start now, rather than at the first search.
    for identifier in identifiers:
        if (index.due(identifier, None, torrents) and not index.building(identifier)
                and not index.failed_lately(identifier, 60)):
            index.start(identifier, account, False, torrents)
    items = [i for i in (index.get(identifier) for identifier in identifiers) if i is not None]
    message = f"{_plural(sum(len(i.files) for i in items), 'file')} indexed in {_plural(len(items), 'item')}"
    problems = []
    if building := [i for i in identifiers if index.building(i) and index.get(i) is None]:
        problems.append(f"still indexing {', '.join(building)}")
    if failed := [f"{i} ({(index.error(i) or '').rstrip('.')})" for i in identifiers if index.error(i) and index.get(i) is None and i not in building]:
        problems.append(f"couldn't index {'; '.join(failed)}")
    if locked := [i.identifier for i in items if i.restricted and account is None]:
        problems.append(f"{', '.join(locked)} need{'s' if len(locked) == 1 else ''} an archive.org login")
    if torrents:
        try:
            found = qbit.status(settings)
        except Exception as e:
            problems.append(f"couldn't reach qBittorrent: {e}")
        else:
            message += f", qBittorrent {found.version}"
            problems += found.problems
            qbit.tidy(settings, retriever.jobs.running())
    if not items and not building:
        return {"status": "unhealthy", "message": f"Nothing indexed: {'; '.join(problems) or 'no items'}."}
    if problems:
        return {"status": "degraded", "message": f"{message}, but {'; and '.join(problems)}."}
    return {"status": "healthy", "message": message + (", logged in" if account else "") + "."}


@retriever.on_search
def search(request: SearchRequest) -> list[Candidate]:
    try:
        candidates, _ = retrieve.search(index, request.target, max(1, min(request.limit, 25)), request.settings)
    except archive.LoginFailed as e:
        raise error(502, str(e), "source-unavailable")
    except Exception as e:
        raise error(502, f"Couldn't search archive.org's items: {e}", "source-unavailable")
    return candidates


@retriever.on_fetch
def fetch(request: FetchRequest, directory: Path) -> Work:
    try:
        retrieve.chosen(request.candidate.candidate_id)
    except ValueError as e:
        raise error(400, str(e), "invalid-candidate")
    if _torrents(request.settings):
        # Clears up marks a restart left on qBittorrent's torrents, once after starting.
        qbit.tidy(request.settings, retriever.jobs.running() | {request.job_id})
    return lambda job: retrieve.fetch(index, job, request.candidate.candidate_id, directory, request.settings)
