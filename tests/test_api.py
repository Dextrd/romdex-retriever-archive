import hashlib
import json
import time
import zlib
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote

import httpx
import pytest
from fastapi.testclient import TestClient

from romdex_retriever import Jobs
from romdex_retriever_qbit import fetch as fetching, qbittorrent, torrent

from app import archive, index as index_module, main, retrieve
from app.index import Index, Schedule, parse_identifiers


def entry(name: str, data: bytes, checksums: bool = True, source: str = "original") -> dict:
    body = {"name": name, "size": str(len(data)), "source": source, "format": "Data"}
    if checksums:
        body |= {"md5": hashlib.md5(data).hexdigest(), "sha1": hashlib.sha1(data).hexdigest(),
                 "crc32": f"{zlib.crc32(data):08x}"}
    return body


# Made-up games, as Romdex's fixtures are.
POND = b"pixel pond usa " * 100
POND_JP = b"pixel pond japan " * 100
POND_BAD = b"a bad dump of pixel pond " * 50
DISC_CUE, DISC_T1, DISC_T2 = b"FILE track1", b"t1" * 2000, b"t2" * 500


def sums(data: bytes) -> dict:
    return {"size": len(data), "crc32": f"{zlib.crc32(data):08x}", "sha1": hashlib.sha1(data).hexdigest()}


POND_GAME = {"system": "Made-up - Handheld", "title": "Pixel Pond", "dumps": [
    {"name": "Pixel Pond (USA)", "regions": ["USA"], "files": [{"name": "Pixel Pond (USA).gb", **sums(POND)}]},
    {"name": "Pixel Pond (Japan)", "regions": ["Japan"], "files": [{"name": "Pixel Pond (Japan).gb", **sums(POND_JP)}]},
]}
LEAP_GAME = {"system": "Made-up - Disc", "title": "Lily Leap", "dumps": [
    {"name": "Lily Leap (Europe)", "regions": ["Europe"], "files": [
        {"name": "Lily Leap (Europe).cue", "size": len(DISC_CUE)},
        {"name": "Lily Leap (Europe) (Track 1).bin", "size": len(DISC_T1)},
        {"name": "Lily Leap (Europe) (Track 2).bin", "size": len(DISC_T2)}]},
]}


class FakeArchive:
    """archive.org: metadata, login, and downloads redirected to a storage server, as the real one does."""

    def __init__(self):
        self.items: dict[str, dict] = {}
        self.contents: dict[tuple[str, str], bytes] = {}
        self.restricted: set[str] = set()
        self.updated: dict[str, int] = {}
        self.calls: list[str] = []
        self.auth_seen: list[tuple[str, str | None]] = []
        self.break_after: dict[str, int] = {}  # a file whose first download breaks off after this many bytes
        self.corrupt: set[str] = set()  # files that arrive with other bytes
        self.accounts = {"player@example.invalid": "right"}

    def add(self, identifier: str, files: dict[str, bytes], checksums: bool = True, restricted: bool = False, title: str = ""):
        self.items[identifier] = {"files": [entry(n, d, checksums) for n, d in files.items()]
                                  + [entry(f"{identifier}_meta.xml", b"<x/>"), entry("thumb.jpg", b"jpg", source="derivative")],
                                  "metadata": {"identifier": identifier, "title": title or identifier,
                                               **({"access-restricted-item": "true"} if restricted else {})}}
        self.updated[identifier] = self.updated.get(identifier, 1000) + 1
        for name, data in files.items():
            self.contents[(identifier, name)] = data
        if restricted:
            self.restricted.add(identifier)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = unquote(request.url.path)
        self.calls.append(f"{request.method} {request.url.host}{path}")
        if path == "/services/xauthn/":
            form = parse_qs(request.content.decode())
            email, password = form.get("email", [""])[0], form.get("password", [""])[0]
            if email not in self.accounts:
                return httpx.Response(200, json={"success": False, "values": {"reason": "account_not_found"}})
            if self.accounts[email] != password:
                return httpx.Response(200, json={"success": False, "values": {"reason": "account_bad_password"}})
            return httpx.Response(200, json={"success": True, "values": {
                "s3": {"access": "ACCESS", "secret": "SECRET"}, "cookies": {"logged-in-user": email, "logged-in-sig": "sig"}}})
        if path.startswith("/metadata/"):
            parts = path.split("/")
            identifier = parts[2]
            if identifier not in self.items:
                return httpx.Response(200, json={} if len(parts) == 3 else {})
            if len(parts) == 4 and parts[3] == "item_last_updated":
                return httpx.Response(200, json={"result": self.updated[identifier]})
            return httpx.Response(200, json={**self.items[identifier], "item_last_updated": self.updated[identifier]})
        if request.url.host == "archive.org" and path.startswith("/download/"):
            _, _, identifier, name = path.split("/", 3)
            return httpx.Response(302, headers={"location": f"https://ia800.us.archive.org/1/items/{identifier}/{name}"})
        if request.url.host == "ia800.us.archive.org":
            _, _, _, identifier, name = path.split("/", 4)
            self.auth_seen.append((name, request.headers.get("authorization")))
            if identifier in self.restricted and request.headers.get("authorization") != "LOW ACCESS:SECRET":
                return httpx.Response(403)
            if (identifier, name) not in self.contents:
                return httpx.Response(404)
            data = self.contents[(identifier, name)]
            if name in self.corrupt:
                data = b"x" * len(data)
            start = 0
            if r := request.headers.get("range"):
                start = int(r.split("=")[1].rstrip("-"))
            if name in self.break_after:
                cut = self.break_after.pop(name)

                def broken():
                    yield data[start:cut]
                    raise httpx.ReadError("connection reset")
                return httpx.Response(206 if start else 200, content=broken(), headers={"content-length": str(len(data) - start)})
            return httpx.Response(206 if start else 200, content=data[start:])
        return httpx.Response(404)


@pytest.fixture
def fake(monkeypatch, tmp_path):
    fake = FakeArchive()
    monkeypatch.setattr(archive, "http", lambda: httpx.Client(transport=httpx.MockTransport(fake), timeout=10))
    monkeypatch.setattr(archive, "_logins", {})
    monkeypatch.setattr(main.retriever, "staging_root", tmp_path / "staging")
    monkeypatch.setattr(main, "index", Index(tmp_path / "cache"))
    monkeypatch.setattr(main, "schedule", Schedule(main.index))
    monkeypatch.setattr(main.retriever, "jobs", Jobs(2))
    monkeypatch.setattr(retrieve, "time", SimpleNamespace(sleep=lambda s: None))  # no waiting between tries
    (tmp_path / "staging").mkdir()
    return fake


@pytest.fixture
def client():
    return TestClient(main.app)


def settings(*identifiers, **more):
    return {"identifiers": ", ".join(identifiers), **more}


def search(client, s, game=POND_GAME, **more):
    response = client.post("/v1/search", json={"settings": s, "target": {**game, **more}, "limit": 10})
    assert response.status_code == 200, response.text
    return response.json()["candidates"]


def fetch(client, s, candidate, job="job-1", timeout=5.0):
    response = client.post("/v1/fetch", json={"settings": s, "jobId": job, "candidate": candidate, "stagingDirectory": job})
    assert response.status_code == 202, response.text
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        status = client.get(f"/v1/fetch/{job}").json()
        if status["state"] not in ("queued", "running"):
            return status
        time.sleep(0.01)
    raise AssertionError("the fetch didn't finish")


# ---- Settings and the manifest ----

def test_manifest_offers_search_cancel_and_the_checks(client):
    body = client.get("/v1/manifest").json()
    assert body["contractVersion"] == "1.0"
    assert body["capabilities"] == ["search", "cancel"]
    assert [c["id"] for c in body["checks"]] == ["reflinks", "refresh", "login"]
    assert body["settingsSchema"]["properties"]["password"]["writeOnly"] is True
    assert body["settingsSchema"]["properties"]["identifiers"]["default"] == ""


def test_identifiers_are_read_from_text_or_addresses():
    assert parse_identifiers("one, two\nthree two") == (["one", "two", "three"], [])
    assert parse_identifiers("https://archive.org/details/some-item?tab=x archive.org/download/other_item/file.zip") == \
        (["some-item", "other_item"], [])
    assert parse_identifiers(["a.b", "bad/one"]) == (["a.b"], ["bad/one"])


def test_health_wants_items_and_starts_indexing_them(fake, client):
    assert client.post("/v1/health", json={"settings": {}}).json()["status"] == "unhealthy"
    assert "Not archive.org identifiers" in client.post("/v1/health", json={"settings": {"identifiers": "a/b"}}).json()["message"]
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    client.post("/v1/health", json={"settings": settings("pond-set")})
    end = time.monotonic() + 5
    while main.index.get("pond-set") is None and time.monotonic() < end:
        time.sleep(0.01)
    body = client.post("/v1/health", json={"settings": settings("pond-set")}).json()
    assert body == {"status": "healthy", "message": "1 file indexed in 1 item."}


def test_health_names_items_that_dont_exist(fake, client):
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    search(client, settings("pond-set", "no-such-item"))
    body = client.post("/v1/health", json={"settings": settings("pond-set", "no-such-item")}).json()
    assert body["status"] == "degraded"
    assert "couldn't index no-such-item (archive.org has no item called no-such-item)" in body["message"]


# ---- Search ----

def test_a_dump_is_found_by_its_checksums_whatever_its_name(fake, client):
    fake.add("renamed", {"roms/pond.bin": POND, "readme.txt": b"hi"}, title="Some homebrew")
    [found] = search(client, settings("renamed"))
    assert found["verified"] is True and found["score"] == 1
    assert found["dumpName"] == "Pixel Pond (USA)"
    assert found["name"] == "pond.bin" and found["source"] == "Internet Archive: renamed"
    assert found["url"] == "https://archive.org/details/renamed"
    assert found["size"] == len(POND)
    assert "checksums" in found["notes"] and "Some homebrew" in found["notes"]
    assert json.loads(found["candidateId"]) == {"i": "renamed", "d": "Pixel Pond (USA)", "f": ["roms/pond.bin"]}


def test_a_file_named_as_the_dat_names_it_but_with_other_checksums_is_offered_lower(fake, client):
    # Another header than the DAT's, or a bad dump: Romdex checks what arrives, so it's offered, after the rest.
    fake.add("bad-set", {"Pixel Pond (USA).gb": POND_BAD})
    fake.add("no-sums", {"Pixel Pond (USA).gb": POND_BAD}, checksums=False)
    found = search(client, settings("bad-set", "no-sums"))
    assert [(f["source"].split(": ")[1], f["score"]) for f in found] == [("no-sums", 0.85), ("bad-set", 0.7)]
    assert "aren't the DAT's" in found[1]["notes"] and found[1]["verified"] is False


def test_an_archive_named_after_the_dump_is_offered_for_romdex_to_look_inside(fake, client):
    fake.add("zips", {"Pixel Pond (Japan).zip": b"PK zip", "Other Game (USA).zip": b"PK"})
    [found] = search(client, settings("zips"))
    assert found["dumpName"] == "Pixel Pond (Japan)" and found["format"] == "zip" and found["score"] == 0.9


def test_failing_all_else_the_file_named_most_like_the_dump(fake, client):
    fake.add("loose", {"pixel_pond_usa.gb": b"?", "pixel pond usa.jpg": b"img", "Frog Racer (USA).gb": b"?"}, checksums=False)
    found = search(client, settings("loose"))
    assert [f["name"] for f in found] == ["pixel_pond_usa.gb"]
    assert found[0]["score"] <= 0.9 and found[0]["verified"] is False
    assert search(client, settings("loose", minScore=0.95)) == []


def test_a_disc_comes_with_every_track(fake, client):
    fake.add("discs", {"Lily Leap (Europe)/Lily Leap (Europe).cue": DISC_CUE,
                       "Lily Leap (Europe)/Lily Leap (Europe) (Track 1).bin": DISC_T1,
                       "Lily Leap (Europe)/Lily Leap (Europe) (Track 2).bin": DISC_T2,
                       "Lily Leap (Europe)/scan.jpg": b"jpg"})
    [found] = search(client, settings("discs"), LEAP_GAME)
    assert found["name"] == "Lily Leap (Europe)" and found["score"] == 0.95
    assert [p.rsplit("/", 1)[1] for p in json.loads(found["candidateId"])["f"]] == [
        "Lily Leap (Europe).cue", "Lily Leap (Europe) (Track 1).bin", "Lily Leap (Europe) (Track 2).bin"]


def test_every_item_with_the_dump_is_offered_so_romdex_can_try_the_next(fake, client):
    fake.add("first", {"Pixel Pond (USA).gb": POND_BAD}, checksums=False)
    fake.add("second", {"Pixel Pond (USA).gb": POND})
    fake.add("third", {"Pixel Pond (USA).gb": POND})
    fake.add("japan", {"Pixel Pond (Japan).gb": POND_JP})
    found = search(client, settings("first", "second", "third", "japan"))
    # The preferred dump first, verified before not, then the items in your order.
    assert [(f["source"].split(": ")[1], f["dumpName"]) for f in found] == [
        ("second", "Pixel Pond (USA)"), ("third", "Pixel Pond (USA)"), ("first", "Pixel Pond (USA)"), ("japan", "Pixel Pond (Japan)")]
    assert [f["source"].split(": ")[1] for f in search(client, settings("first", "second", "third", "japan"),
                                                       dumpName="Pixel Pond (Japan)")] == ["japan"]


def test_an_item_that_needs_a_login_is_offered_only_with_one(fake, client):
    fake.add("locked", {"Pixel Pond (USA).gb": POND}, restricted=True)
    assert search(client, settings("locked")) == []
    body = client.post("/v1/health", json={"settings": settings("locked")}).json()
    assert body["status"] == "degraded" and "locked needs an archive.org login" in body["message"]
    [found] = search(client, settings("locked", email="player@example.invalid", password="right"))
    assert "Needs your login" in found["notes"]


def test_a_search_with_a_wrong_login_says_so(fake, client):
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    response = client.post("/v1/search", json={"settings": settings("pond-set", email="player@example.invalid", password="wrong"),
                                               "target": POND_GAME})
    assert response.status_code == 502 and response.json()["error"] == "archive.org turned down that password."


# ---- The index ----

def test_the_index_is_kept_on_disk_and_read_again_only_when_the_item_changed(fake, client, tmp_path):
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    s = settings("pond-set", refreshHours=1)
    search(client, s)
    assert fake.calls.count("GET archive.org/metadata/pond-set") == 1
    assert [p.name for p in (tmp_path / "cache").iterdir()] == ["pond-set.json"]

    # A new index, as after a restart, reads what's on disk.
    fresh = Index(tmp_path / "cache")
    assert [f.path for f in fresh.get("pond-set").files] == ["Pixel Pond (USA).gb"]

    # Due, but unchanged: only asked whether it changed.
    item = main.index.get("pond-set")
    item.checked_at -= 7200
    search(client, s)
    assert fake.calls.count("GET archive.org/metadata/pond-set/item_last_updated") == 1
    assert fake.calls.count("GET archive.org/metadata/pond-set") == 1
    assert time.time() - main.index.get("pond-set").checked_at < 60

    # Due and changed: read again.
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND, "Pixel Pond (Japan).gb": POND_JP})
    main.index.get("pond-set").checked_at -= 7200
    assert len(search(client, s)) == 2


def test_with_no_interval_items_are_read_only_when_refreshed(fake, client):
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    s = settings("pond-set", refreshHours=0)
    search(client, s)
    main.index.get("pond-set").checked_at -= 10 ** 7
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND, "Pixel Pond (Japan).gb": POND_JP})
    assert len(search(client, s)) == 1
    body = client.post("/v1/checks/refresh", json={"settings": s}).json()
    assert body == {"passed": True, "message": "Indexed 2 files in 1 item."}
    assert len(search(client, s)) == 2


def test_refresh_reads_every_item_again_and_forgets_ones_taken_off_the_list(fake, client, tmp_path):
    fake.add("one", {"Pixel Pond (USA).gb": POND})
    fake.add("two", {"Pixel Pond (Japan).gb": POND_JP})
    search(client, settings("one", "two"))
    body = client.post("/v1/checks/refresh", json={"settings": settings("one", "missing")}).json()
    assert body["passed"] is False
    assert body["message"] == "Indexed 1 file in 1 item. Couldn't read missing: archive.org has no item called missing."
    assert fake.calls.count("GET archive.org/metadata/one") == 2
    assert sorted(p.name for p in (tmp_path / "cache").iterdir()) == ["one.json"]


def test_the_schedule_uses_the_settings_romdex_sent_last(fake, client):
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    main.schedule.tick()  # nothing sent yet: nothing to go on
    assert fake.calls == []
    client.post("/v1/health", json={"settings": settings("pond-set", refreshHours=2)})
    end = time.monotonic() + 5
    while main.index.get("pond-set") is None and time.monotonic() < end:
        time.sleep(0.01)
    main.index.get("pond-set").checked_at -= 3 * 3600
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND, "Pixel Pond (Japan).gb": POND_JP})
    main.schedule.tick()
    end = time.monotonic() + 5
    while len(main.index.get("pond-set").files) == 1 and time.monotonic() < end:
        time.sleep(0.01)
    assert len(main.index.get("pond-set").files) == 2


def test_the_schedule_waits_before_trying_a_failing_item_again(fake, client):
    client.post("/v1/health", json={"settings": settings("missing")})
    end = time.monotonic() + 5
    while main.index.error("missing") is None and time.monotonic() < end:
        time.sleep(0.01)
    asked = len(fake.calls)
    main.schedule.tick()
    time.sleep(0.05)
    assert len(fake.calls) == asked


# ---- Logging in ----

def test_the_login_check(fake, client):
    assert client.post("/v1/checks/login", json={"settings": {}}).json()["passed"] is False
    body = client.post("/v1/checks/login", json={"settings": {"email": "nobody@example.invalid", "password": "x"}}).json()
    assert body == {"passed": False, "message": "archive.org has no account with that email."}
    body = client.post("/v1/checks/login", json={"settings": {"email": "player@example.invalid", "password": "right"}}).json()
    assert body == {"passed": True, "message": "Logged in to archive.org."}


def test_an_email_without_a_password_isnt_usable(fake, client):
    body = client.post("/v1/health", json={"settings": settings("x", email="player@example.invalid")}).json()
    assert body["status"] == "unhealthy" and "password" in body["message"]


# ---- Fetch ----

def test_a_fetch_downloads_the_file_through_the_redirect(fake, client, tmp_path):
    fake.add("pond-set", {"roms/Pixel Pond (USA).gb": POND})
    s = settings("pond-set")
    [found] = search(client, s)
    status = fetch(client, s, found)
    assert status == {"jobId": "job-1", "state": "completed", "progress": 1,
                      "files": [{"path": "Pixel Pond (USA).gb", "size": len(POND)}]}
    assert (tmp_path / "staging" / "job-1" / "Pixel Pond (USA).gb").read_bytes() == POND
    assert "GET archive.org/download/pond-set/roms/Pixel Pond (USA).gb" in fake.calls


def test_a_disc_is_fetched_into_a_folder_of_its_own(fake, client, tmp_path):
    fake.add("discs", {"Lily Leap (Europe).cue": DISC_CUE, "Lily Leap (Europe) (Track 1).bin": DISC_T1,
                       "Lily Leap (Europe) (Track 2).bin": DISC_T2})
    s = settings("discs")
    [found] = search(client, s, LEAP_GAME)
    status = fetch(client, s, found)
    assert [f["path"] for f in status["files"]] == ["Lily Leap (Europe)/Lily Leap (Europe).cue",
                                                    "Lily Leap (Europe)/Lily Leap (Europe) (Track 1).bin",
                                                    "Lily Leap (Europe)/Lily Leap (Europe) (Track 2).bin"]


def test_a_download_that_breaks_off_carries_on_where_it_stopped(fake, client, tmp_path):
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    fake.break_after["Pixel Pond (USA).gb"] = 300
    s = settings("pond-set")
    [found] = search(client, s)
    assert fetch(client, s, found)["state"] == "completed"
    assert (tmp_path / "staging" / "job-1" / "Pixel Pond (USA).gb").read_bytes() == POND


def test_a_file_that_isnt_what_archive_org_lists_fails_so_the_next_offer_is_tried(fake, client, tmp_path):
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    fake.corrupt.add("Pixel Pond (USA).gb")
    s = settings("pond-set")
    [found] = search(client, s)
    status = fetch(client, s, found)
    assert status["state"] == "failed" and "MD5" in status["error"]
    assert list((tmp_path / "staging" / "job-1").iterdir()) == []


def test_a_locked_file_says_a_login_is_needed_and_the_login_goes_only_to_archive_org(fake, client):
    fake.add("locked", {"Pixel Pond (USA).gb": POND}, restricted=True)
    s = settings("locked", email="player@example.invalid", password="right")
    [found] = search(client, s)
    status = fetch(client, settings("locked"), found)
    assert status["state"] == "failed" and "fill in an archive.org login" in status["error"]
    assert fetch(client, s, found, job="job-2")["state"] == "completed"
    assert fake.auth_seen[-1] == ("Pixel Pond (USA).gb", "LOW ACCESS:SECRET")


def test_the_login_isnt_sent_to_servers_that_arent_archive_orgs():
    assert archive._ours("https://ia800.us.archive.org/x") and archive._ours("https://archive.org/x")
    assert not archive._ours("https://archive.org.example.com/x") and not archive._ours("https://example.com/archive.org")


def test_a_candidate_that_isnt_this_plugins_is_refused(fake, client):
    for candidate_id in ["nope", json.dumps({"i": "x", "f": ["../../etc/passwd"]}), json.dumps({"i": "a/b", "f": ["x"]})]:
        response = client.post("/v1/fetch", json={"settings": settings("x"), "jobId": "j", "stagingDirectory": "j",
                                                  "candidate": {"candidateId": candidate_id, "name": "x", "source": "x"}})
        assert response.status_code == 400 and response.json()["code"] == "invalid-candidate"


def test_a_staging_directory_outside_staging_is_refused(fake, client):
    response = client.post("/v1/fetch", json={"settings": settings("x"), "jobId": "j", "stagingDirectory": "../elsewhere",
                                              "candidate": {"candidateId": json.dumps({"i": "x", "f": ["y"]}), "name": "x", "source": "x"}})
    assert response.status_code == 400


def test_a_cancelled_fetch_stops_and_leaves_nothing(fake, client, tmp_path, monkeypatch):
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    s = settings("pond-set")
    [found] = search(client, s)
    real = archive.download

    def slow(*args, **kwargs):
        for total, chunks in real(*args, **kwargs):
            def dribble():
                for chunk in chunks:
                    for i in range(0, len(chunk), 10):
                        time.sleep(0.01)
                        yield chunk[i:i + 10]
            yield total, dribble()
    monkeypatch.setattr(archive, "download", slow)
    client.post("/v1/fetch", json={"settings": s, "jobId": "c", "candidate": found, "stagingDirectory": "c"})
    time.sleep(0.05)
    assert client.delete("/v1/fetch/c").status_code == 204
    end = time.monotonic() + 5
    while client.get("/v1/fetch/c").json()["state"] in ("queued", "running") and time.monotonic() < end:
        time.sleep(0.01)
    assert client.get("/v1/fetch/c").json()["state"] == "cancelled"
    assert list((tmp_path / "staging" / "c").iterdir()) == []


def test_unknown_jobs_and_checks(client):
    assert client.get("/v1/fetch/nope").json()["code"] == "unknown-job"
    assert client.post("/v1/checks/nope", json={"settings": {}}).json()["code"] == "unknown-check"


# ---- Names and headers as collections have them ----

ZELDA = b"\x00" * 4096  # the game, as the DAT has it
ZELDA_HEADERED = b"NES\x1a" + b"\x00" * 12 + ZELDA


def zelda_game(*names):
    return {"system": "Nintendo - Nintendo Entertainment System", "title": "Legend of Zelda, The", "dumps": [
        {"name": n, "regions": ["USA"], "files": [{"name": f"{n}.nes", **sums(ZELDA if "Rev 1" in n else b"other")}]}
        for n in names]}


def test_a_revision_named_by_its_letter_is_the_one_numbered_so(fake, client):
    fake.add("nes-set", {"Games/Legend of Zelda, The (USA) (Rev-A).nes": ZELDA, "Games/Other (USA) (Rev B).nes": b"?"},
             checksums=False)
    [found] = search(client, settings("nes-set"), zelda_game("Legend of Zelda, The (USA) (Rev 1)"))
    assert found["name"] == "Legend of Zelda, The (USA) (Rev-A).nes" and found["score"] == 0.95
    assert json.loads(found["candidateId"])["f"] == ["Games/Legend of Zelda, The (USA) (Rev-A).nes"]


def test_a_rom_with_a_copier_header_isnt_taken_for_another_dump(fake, client):
    # archive.org's checksums count the header, so they aren't the DAT's; the size, with the header, is.
    fake.add("nes-set", {"Games/Legend of Zelda, The (USA) (Rev-A).nes": ZELDA_HEADERED})
    [found] = search(client, settings("nes-set"), zelda_game("Legend of Zelda, The (USA) (Rev 1)"))
    assert found["verified"] is False and found["score"] == 0.95
    assert "copier header" in found["notes"]
    # A header's worth bigger isn't a header on a system without them.
    fake.add("gb-set", {"Pixel Pond (USA).gb": POND + b"\x00" * 16})
    [found] = search(client, settings("gb-set"))
    assert found["score"] == 0.7 and "copier header" not in found["notes"]


def test_a_rom_with_another_header_than_a_headered_dats_is_offered(fake, client):
    # A headered DAT's NES 2.0 header and a collection's iNES one: the same size, other checksums.
    dat_file = b"NES\x1a\x08" + b"\x00" * 11 + ZELDA
    game = {"system": "Nintendo - Nintendo Entertainment System", "title": "Legend of Zelda, The", "dumps": [
        {"name": "Legend of Zelda, The (USA) (Rev 1)", "regions": ["USA"],
         "files": [{"name": "Legend of Zelda, The (USA) (Rev 1).nes", **sums(dat_file)}]}]}
    fake.add("nes-set", {"Games/Legend of Zelda, The (USA) (Rev-A).nes": ZELDA_HEADERED})
    [found] = search(client, settings("nes-set"), game)
    assert found["name"] == "Legend of Zelda, The (USA) (Rev-A).nes" and found["score"] == 0.7


def test_a_search_logs_what_it_compared(fake, client, caplog):
    fake.add("nes-set", {"Games/Legend of Zelda, The (USA) (Rev-A).nes": ZELDA_HEADERED, "Games/Zelda II (USA).nes": b"?"})
    fake.add("gb-set", {"Frog Racer (USA).gb": b"?"})
    with caplog.at_level("INFO", logger="romdex.archive"):
        search(client, settings("nes-set", "gb-set"), zelda_game("Legend of Zelda, The (USA) (Rev 1)"))
    text = caplog.text
    assert "Search for Legend of Zelda, The (Nintendo - Nintendo Entertainment System)" in text
    assert "Legend of Zelda, The (USA) (Rev 1).nes (4096 bytes" in text
    assert "nes-set: offers Legend of Zelda, The (USA) (Rev-A).nes" in text
    assert "gb-set: nothing (1 files); closest names: none" in text


def test_a_file_named_as_another_of_the_games_dumps_isnt_offered_as_the_closest_name(fake, client):
    fake.add("nes-set", {"Games/Legend of Zelda, The (USA) (Rev-A).nes": ZELDA_HEADERED})
    game = zelda_game("Legend of Zelda, The (USA) (Rev 1)", "Legend of Zelda, The (USA)")
    assert [f["dumpName"] for f in search(client, settings("nes-set"), game)] == ["Legend of Zelda, The (USA) (Rev 1)"]
    assert search(client, settings("nes-set"), game, dumpName="Legend of Zelda, The (USA)") == []


# ---- Torrents ----

def bencode(value) -> bytes:
    if isinstance(value, int):
        return b"i%de" % value
    if isinstance(value, str):
        value = value.encode()
    if isinstance(value, bytes):
        return b"%d:%s" % (len(value), value)
    if isinstance(value, list):
        return b"l" + b"".join(bencode(v) for v in value) + b"e"
    return b"d" + b"".join(bencode(k) + bencode(value[k]) for k in sorted(value)) + b"e"


def make_torrent(name: str, files: dict[str, bytes]) -> bytes:
    info = {"name": name, "piece length": 16384, "pieces": b"\0" * 20,
            "files": [{"path": path.split("/"), "length": len(data)} for path, data in files.items()]}
    return bencode({"announce": "udp://tracker.invalid/announce", "info": info})


class FakeQBittorrent:
    """qBittorrent with torrents that finish as soon as they're started, writing the files' real bytes."""

    def __init__(self, folder: Path):
        self.folder, self.data, self.added, self.priorities = folder, {}, {}, {}

    def knows(self, name: str, files: dict[str, bytes]) -> bytes:
        self.data |= {f"{name}/{path}": data for path, data in files.items()}
        return make_torrent(name, files)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v2")
        multipart = b"Content-Disposition" in request.content
        form = parse_qs(request.content.decode(errors="replace")) if request.method == "POST" and not multipart else {}
        if path == "/app/version":
            return httpx.Response(200, text="v5.1.4")
        if path == "/app/defaultSavePath":
            return httpx.Response(200, text="/downloads")
        if path == "/torrents/add":
            start = request.content.index(b"d8:announce")
            end = request.content.index(b"\r\n--", start)
            info_hash, files = torrent.read(request.content[start:end])
            self.added[info_hash] = {"files": files, "started": False}
            return httpx.Response(200, text="Ok.")
        if path in ("/torrents/addTags", "/torrents/removeTags", "/torrents/deleteTags", "/torrents/delete"):
            return httpx.Response(200)
        if path == "/torrents/tags":
            return httpx.Response(200, json=["romdex"])
        if path == "/torrents/info" and "hashes" not in request.url.params:
            return httpx.Response(200, json=[{"hash": h, "tags": "romdex"} for h in self.added])
        if path == "/torrents/info":
            h = request.url.params["hashes"]
            t = self.added.get(h)
            return httpx.Response(200, json=[{"hash": h, "state": "uploading" if t["started"] else "stoppedDL",
                                              "save_path": "/downloads/romdex", "tags": "romdex"}] if t else [])
        if path == "/torrents/files":
            h = request.url.params["hash"]
            t, prio = self.added[h], self.priorities.get(h, {})
            return httpx.Response(200, json=[{"index": f.index, "name": f.path, "size": f.size, "priority": prio.get(f.index, 1),
                                              "progress": 1 if t["started"] and prio.get(f.index, 1) else 0} for f in t["files"]])
        if path == "/torrents/filePrio":
            for i in form["id"][0].split("|"):
                self.priorities.setdefault(form["hash"][0], {})[int(i)] = int(form["priority"][0])
            return httpx.Response(200)
        if path == "/torrents/start":
            h = form["hashes"][0]
            self.added[h]["started"] = True
            for f in self.added[h]["files"]:
                if self.priorities.get(h, {}).get(f.index, 1):
                    (self.folder / f.path).parent.mkdir(parents=True, exist_ok=True)
                    (self.folder / f.path).write_bytes(self.data[f.path])
            return httpx.Response(200)
        return httpx.Response(404)


@pytest.fixture
def qb(monkeypatch, tmp_path):
    qb = FakeQBittorrent(tmp_path / "downloads")
    monkeypatch.setattr(qbittorrent, "http", lambda base_url, headers: httpx.Client(
        base_url=base_url, headers=headers, transport=httpx.MockTransport(qb)))
    monkeypatch.setattr(fetching, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(fetching, "_tidied", set())
    return qb


def with_torrents(tmp_path, *identifiers, mode="uploaded"):
    return settings(*identifiers, torrents=mode, qbittorrentUrl="http://qbittorrent:8080",
                    downloadsFolder=str(tmp_path / "downloads"))


def own_torrent(fake: FakeArchive, qb: FakeQBittorrent, identifier: str, files: dict[str, bytes]) -> None:
    """The item's own torrent, as archive.org makes it: its files under a folder named after it."""
    name = f"{identifier}_archive.torrent"
    fake.items[identifier]["files"].append({"name": name, "source": "metadata", "format": "Archive BitTorrent"})
    fake.contents[(identifier, name)] = qb.knows(identifier, files)


def downloads(fake: FakeArchive, name: str) -> int:
    return sum(c.startswith("GET archive.org/download/") and c.endswith(f"/{name}") for c in fake.calls)


PACK = {"Handheld/Pixel Pond (USA).gb": POND, "Handheld/Pixel Pond (Japan).gb": POND_JP,
        "Disc/Lily Leap (Europe).cue": DISC_CUE, "Disc/Lily Leap (Europe) (Track 1).bin": DISC_T1,
        "Disc/Lily Leap (Europe) (Track 2).bin": DISC_T2}


def test_whats_only_in_an_uploaded_torrent_is_offered_only_with_torrents_on(fake, qb, client, tmp_path):
    fake.add("packs", {"Made-up Pack.torrent": qb.knows("Made-up Pack", PACK)})
    assert search(client, settings("packs")) == []
    assert not any(c.endswith(".torrent") for c in fake.calls)

    s = with_torrents(tmp_path, "packs")
    found = search(client, s)
    assert [(f["name"], f["dumpName"], f["score"], f["verified"]) for f in found] == [
        ("Pixel Pond (USA).gb", "Pixel Pond (USA)", 0.95, False), ("Pixel Pond (Japan).gb", "Pixel Pond (Japan)", 0.95, False)]
    assert "In the torrent Made-up Pack.torrent" in found[0]["notes"]
    chosen = json.loads(found[0]["candidateId"])
    assert chosen["t"] == "Made-up Pack.torrent" and chosen["x"] == [0]
    # Read once, and kept for the next search.
    search(client, s)
    assert downloads(fake, "Made-up Pack.torrent") == 1


def test_a_dump_in_an_uploaded_torrent_is_fetched_alone_with_qbittorrent(fake, qb, client, tmp_path):
    fake.add("packs", {"Made-up Pack.torrent": qb.knows("Made-up Pack", PACK)})
    s = with_torrents(tmp_path, "packs")
    [found] = search(client, s, LEAP_GAME)
    status = fetch(client, s, found)
    assert status["state"] == "completed", status
    assert [f["path"] for f in status["files"]] == ["Lily Leap (Europe)/Lily Leap (Europe).cue",
                                                    "Lily Leap (Europe)/Lily Leap (Europe) (Track 1).bin",
                                                    "Lily Leap (Europe)/Lily Leap (Europe) (Track 2).bin"]
    assert (tmp_path / "staging" / "job-1" / "Lily Leap (Europe)" / "Lily Leap (Europe) (Track 1).bin").read_bytes() == DISC_T1
    [(info_hash, added)] = qb.added.items()
    assert sorted(i for i, p in qb.priorities[info_hash].items() if p == 0) == [0, 1]  # only the disc downloads
    # The torrent kept from the search was added; it isn't downloaded from archive.org again.
    assert downloads(fake, "Made-up Pack.torrent") == 1


def test_a_direct_download_comes_before_the_same_in_a_torrent(fake, qb, client, tmp_path):
    fake.add("packs", {"Made-up Pack.torrent": qb.knows("Made-up Pack", PACK)})
    fake.add("loose", {"Pixel Pond (USA).gb": POND}, checksums=False)
    found = search(client, with_torrents(tmp_path, "packs", "loose"), dumpName="Pixel Pond (USA)")
    assert [f["source"] for f in found] == ["Internet Archive: loose", "Internet Archive: packs"]


def test_with_torrents_always_on_archive_orgs_files_come_through_its_torrent(fake, qb, client, tmp_path):
    fake.add("pond-set", {"roms/Pixel Pond (USA).gb": POND, "roms/Pixel Pond (Japan).gb": POND_JP})
    own_torrent(fake, qb, "pond-set", {"roms/Pixel Pond (USA).gb": POND})  # without the Japanese one, as if kept out
    s = with_torrents(tmp_path, "pond-set", mode="always")
    usa, japan = search(client, s)
    status = fetch(client, s, usa)
    assert status["state"] == "completed", status
    assert (tmp_path / "staging" / "job-1" / "Pixel Pond (USA).gb").read_bytes() == POND
    assert downloads(fake, "roms/Pixel Pond (USA).gb") == 0
    # What the torrent doesn't have is downloaded directly.
    assert fetch(client, s, japan, job="job-2")["state"] == "completed"
    assert downloads(fake, "roms/Pixel Pond (Japan).gb") == 1


def test_a_file_through_archive_orgs_torrent_is_checked_as_a_download_is(fake, qb, client, tmp_path):
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    own_torrent(fake, qb, "pond-set", {"Pixel Pond (USA).gb": b"x" * len(POND)})
    s = with_torrents(tmp_path, "pond-set", mode="always")
    [found] = search(client, s, dumpName="Pixel Pond (USA)")
    status = fetch(client, s, found)
    assert status["state"] == "failed" and "MD5" in status["error"]
    assert list((tmp_path / "staging" / "job-1").iterdir()) == []


def test_torrent_settings_are_checked_and_health_says_how_qbittorrent_is(fake, qb, client, tmp_path):
    fake.add("pond-set", {"Pixel Pond (USA).gb": POND})
    bad = client.post("/v1/health", json={"settings": settings("pond-set", torrents="sometimes")}).json()
    assert bad["status"] == "unhealthy" and "torrents must be one of" in bad["message"]
    s = with_torrents(tmp_path, "pond-set")
    search(client, s)
    assert "qBittorrent v5.1.4" in client.post("/v1/health", json={"settings": s}).json()["message"]


def test_items_indexed_without_torrents_are_read_again_once_theyre_on(fake, qb, client, tmp_path):
    fake.add("packs", {"Made-up Pack.torrent": qb.knows("Made-up Pack", PACK)})
    search(client, settings("packs"))
    assert not main.index.get("packs").torrents_read
    assert len(search(client, with_torrents(tmp_path, "packs"))) == 2
    assert main.index.get("packs").torrents_read


def test_a_torrent_candidate_thats_not_this_plugins_is_refused(fake, client):
    for extra in [{"t": "../x.torrent", "h": "a" * 40, "x": [0]}, {"t": "x.torrent", "h": "nothex", "x": [0]},
                  {"t": "x.torrent", "h": "a" * 40, "x": [-1]}, {"t": "x.torrent", "h": "a" * 40, "x": [0, 1]}]:
        candidate_id = json.dumps({"i": "x", "f": ["x.torrent/a.gb"], **extra})
        response = client.post("/v1/fetch", json={"settings": settings("x"), "jobId": "j", "stagingDirectory": "j",
                                                  "candidate": {"candidateId": candidate_id, "name": "x", "source": "x"}})
        assert response.status_code == 400 and response.json()["code"] == "invalid-candidate", extra
