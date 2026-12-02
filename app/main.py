"""The Internet Archive retrieval plugin's HTTP API (Romdex retrieval contract v1.0)."""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import HTTPException
from fastapi.responses import JSONResponse

from . import archive, retrieve
from .contract import CONTRACT_VERSION, FetchRequest, HealthRequest, Jobs, SearchRequest, dump, env, error, staging_directory
from .index import Index, Schedule, parse_identifiers

VERSION = "0.1.0"
STAGING = env("STAGING_ROOT", "/staging")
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
    },
}

MANIFEST: dict[str, Any] = {
    "id": "romdex.retrieval.archive",
    "name": "Internet Archive",
    "version": VERSION,
    "type": "retrieval",
    "contractVersion": CONTRACT_VERSION,
    "description": "Looks for a game's dumps in the archive.org items you list, by the checksums and names in their "
                   "file lists, and downloads them.",
    "homepage": "https://github.com/Dextrd/romdex-retriever-archive",
    "capabilities": ["search", "cancel"],
    "settingsSchema": SETTINGS_SCHEMA,
    "access": {"network": ["archive.org", "archive.org's download servers"], "files": ["staging (write)", "its index cache"]},
    "checks": [
        {"id": "refresh", "title": "Refresh index",
         "description": "Reads every item's file list from archive.org again now, whether or not it's due."},
        {"id": "login", "title": "Test login", "description": "Logs in to archive.org with the email and password."},
    ],
}

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
index = Index(Path(CACHE))
schedule = Schedule(index)


@asynccontextmanager
async def lifespan(_: FastAPI):
    schedule.start()
    yield


app = FastAPI(title="Romdex Internet Archive retriever", version=VERSION, lifespan=lifespan)
jobs = Jobs(int(env("PARALLEL_FETCHES", "2")))


@app.exception_handler(HTTPException)
async def contract_error(_: Request, e: HTTPException) -> JSONResponse:
    body = e.detail if isinstance(e.detail, dict) else {"error": str(e.detail)}
    return JSONResponse(body, status_code=e.status_code)


def check_settings(settings: dict[str, Any]) -> list[str]:
    """The identifiers, once the settings are usable; remembered for the schedule."""
    identifiers, bad = parse_identifiers(settings.get("identifiers"))
    if bad:
        raise error(400, f"Not archive.org identifiers: {', '.join(bad)}.", "invalid-settings")
    if not identifiers:
        raise error(400, "Add at least one archive.org item under Items.", "invalid-settings")
    if settings.get("email") and not settings.get("password"):
        raise error(400, "Fill in the archive.org password too, or leave the email empty.", "invalid-settings")
    schedule.remember(settings)
    return identifiers


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


@app.get("/v1/manifest")
def manifest() -> dict[str, Any]:
    return MANIFEST


@app.post("/v1/checks/{check}")
def run_check(check: str, body: HealthRequest) -> dict[str, Any]:
    if check not in ("refresh", "login"):
        raise error(404, f"This plugin has no check called {check}.", "unknown-check")
    settings = body.settings
    if check == "login":
        if not settings.get("email"):
            return {"passed": False, "message": "Fill in the archive.org email and password first."}
        try:
            archive.login(settings, fresh=True)
        except archive.LoginFailed as e:
            return {"passed": False, "message": str(e)}
        except Exception as e:
            return {"passed": False, "message": f"Couldn't reach archive.org: {e}"}
        return {"passed": True, "message": "Logged in to archive.org."}

    try:
        identifiers = check_settings(settings)
        account = archive.login(settings)
    except HTTPException as e:
        return {"passed": False, "message": e.detail["error"]}
    except archive.LoginFailed as e:
        return {"passed": False, "message": str(e)}
    index.forget_others(identifiers)
    items, problems = index.ensure(identifiers, account, None, budget=REFRESH_BUDGET_SECONDS, force=True)
    still = [i for i in identifiers if index.building(i)]
    message = f"Indexed {_plural(sum(len(i.files) for i in items), 'file')} in {_plural(len(items), 'item')}"
    if still:
        message += f"; {_plural(len(still), 'item')} still being read, which carries on in the background"
    failed = [p for p in problems if not p.endswith("still being indexed")]
    if failed:
        message += f". Couldn't read {'; '.join(p.rstrip('.') for p in failed)}"
    return {"passed": not failed, "message": message + "."}


@app.post("/v1/health")
def health(body: HealthRequest) -> dict[str, Any]:
    settings = body.settings
    try:
        identifiers = check_settings(settings)
    except HTTPException as e:
        return {"status": "unhealthy", "message": e.detail["error"]}
    try:
        account = archive.login(settings)
    except archive.LoginFailed as e:
        return {"status": "unhealthy", "message": str(e)}
    except Exception as e:
        return {"status": "unhealthy", "message": f"Couldn't reach archive.org: {e}"}
    # Items not indexed yet start now, rather than at the first search.
    for identifier in identifiers:
        if index.get(identifier) is None and not index.building(identifier) and not index.failed_lately(identifier, 60):
            index.start(identifier, account, False)
    items = [i for i in (index.get(identifier) for identifier in identifiers) if i is not None]
    message = f"{_plural(sum(len(i.files) for i in items), 'file')} indexed in {_plural(len(items), 'item')}"
    problems = []
    if building := [i for i in identifiers if index.building(i) and index.get(i) is None]:
        problems.append(f"still indexing {', '.join(building)}")
    if failed := [f"{i} ({(index.error(i) or '').rstrip('.')})" for i in identifiers if index.error(i) and index.get(i) is None and i not in building]:
        problems.append(f"couldn't index {'; '.join(failed)}")
    if locked := [i.identifier for i in items if i.restricted and account is None]:
        problems.append(f"{', '.join(locked)} need{'s' if len(locked) == 1 else ''} an archive.org login")
    if not items and not building:
        return {"status": "unhealthy", "message": f"Nothing indexed: {'; '.join(problems) or 'no items'}."}
    if problems:
        return {"status": "degraded", "message": f"{message}, but {'; and '.join(problems)}."}
    return {"status": "healthy", "message": message + (", logged in" if account else "") + "."}


@app.post("/v1/search")
def search(body: SearchRequest) -> dict[str, Any]:
    check_settings(body.settings)
    try:
        candidates, _ = retrieve.search(index, body.target, max(1, min(body.limit, 25)), body.settings)
    except archive.LoginFailed as e:
        raise error(502, str(e), "source-unavailable")
    except Exception as e:
        raise error(502, f"Couldn't search archive.org's items: {e}", "source-unavailable")
    return {"candidates": dump(candidates)}


@app.post("/v1/fetch", status_code=202)
def fetch(body: FetchRequest) -> dict[str, Any]:
    check_settings(body.settings)
    try:
        retrieve.chosen(body.candidate.candidate_id)
    except ValueError as e:
        raise error(400, str(e), "invalid-candidate")
    directory = staging_directory(STAGING, body.staging_directory)
    job = jobs.start(body.job_id, lambda j: retrieve.fetch(index, j, body.candidate.candidate_id, directory, body.settings))
    return job.status()


@app.get("/v1/fetch/{job_id}")
def status(job_id: str) -> dict[str, Any]:
    if (job := jobs.get(job_id)) is None:
        raise error(404, "No such job; the plugin may have restarted.", "unknown-job")
    return job.status()


@app.delete("/v1/fetch/{job_id}", status_code=204)
def cancel(job_id: str) -> None:
    if (job := jobs.get(job_id)) is None:
        raise error(404, "No such job; the plugin may have restarted.", "unknown-job")
    job.cancelled.set()
