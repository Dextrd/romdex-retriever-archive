"""archive.org's APIs, as far as this plugin uses them: logging in, an item's metadata, and downloading its files."""

from __future__ import annotations

import hashlib
import threading
from dataclasses import dataclass
from typing import Any, Iterator
from urllib.parse import quote, urljoin, urlparse

import httpx

BASE = "https://archive.org"
USER_AGENT = "Romdex-retriever-archive/1 (+https://github.com/Dextrd/romdex-retriever-archive)"


def http() -> httpx.Client:
    """The HTTP client every call goes through; tests swap in a fake one."""
    return httpx.Client(headers={"User-Agent": USER_AGENT}, timeout=httpx.Timeout(60, connect=20))


class LoginFailed(Exception):
    pass


@dataclass(frozen=True)
class Login:
    """What logging in gives: the account's S3 keys, and the cookies the website uses."""
    access: str
    secret: str
    cookies: tuple[tuple[str, str], ...] = ()

    def headers(self) -> dict[str, str]:
        headers = {"Authorization": f"LOW {self.access}:{self.secret}"} if self.access else {}
        if self.cookies:
            headers["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies)
        return headers


_logins: dict[str, Login] = {}
_logins_lock = threading.Lock()


def _key(email: str, password: str) -> str:
    return hashlib.sha256(f"{email}\0{password}".encode()).hexdigest()


def login(settings: dict[str, Any], fresh: bool = False) -> Login | None:
    """The account's login, when an email is set; kept in memory, by a hash of the email and password, until either
    changes. Raises LoginFailed when archive.org turns them down."""
    email, password = str(settings.get("email") or "").strip(), str(settings.get("password") or "")
    if not email:
        return None
    if not password:
        raise LoginFailed("Fill in the archive.org password too, or leave the email empty.")
    key = _key(email, password)
    with _logins_lock:
        if not fresh and key in _logins:
            return _logins[key]
    with http() as client:
        response = client.post(f"{BASE}/services/xauthn/", params={"op": "login"}, data={"email": email, "password": password})
    try:
        body = response.json()
    except ValueError:
        response.raise_for_status()
        raise LoginFailed(f"archive.org answered the login with something unexpected ({response.status_code}).")
    if not body.get("success"):
        reason = str((body.get("values") or {}).get("reason") or body.get("error") or "unknown reason")
        raise LoginFailed({"account_not_found": "archive.org has no account with that email.",
                           "account_bad_password": "archive.org turned down that password."}
                          .get(reason, f"archive.org turned down the login: {reason.replace('_', ' ')}."))
    values = body.get("values") or {}
    s3 = values.get("s3") or {}
    cookies = values.get("cookies") or {}
    found = Login(str(s3.get("access") or ""), str(s3.get("secret") or ""),
                  tuple(sorted((str(k), str(v)) for k, v in cookies.items() if k.startswith("logged-in"))))
    if not found.access and not found.cookies:
        raise LoginFailed("archive.org accepted the login but gave no keys to download with.")
    with _logins_lock:
        _logins[key] = found
    return found


def _auth(account: Login | None) -> dict[str, str]:
    return account.headers() if account else {}


def last_updated(identifier: str, account: Login | None) -> int | None:
    """When the item last changed, without reading its whole file list; None for no such item."""
    with http() as client:
        response = client.get(f"{BASE}/metadata/{quote(identifier, safe='')}/item_last_updated", headers=_auth(account))
    response.raise_for_status()
    result = response.json().get("result")
    return int(result) if result is not None else None


def metadata(identifier: str, account: Login | None) -> dict[str, Any]:
    """The item's metadata with its file list; empty for no such item. Large items' lists take a while."""
    with http() as client:
        response = client.get(f"{BASE}/metadata/{quote(identifier, safe='')}", headers=_auth(account),
                              timeout=httpx.Timeout(300, connect=20))
    response.raise_for_status()
    return response.json()


def download_url(identifier: str, path: str) -> str:
    return f"{BASE}/download/{quote(identifier, safe='')}/{quote(path, safe='/')}"


def _ours(url: str) -> bool:
    host = urlparse(url).hostname or ""
    return host == "archive.org" or host.endswith(".archive.org")


class Unavailable(Exception):
    """archive.org won't give the file: it needs a login, or a different one."""


def download(identifier: str, path: str, account: Login | None, start: int = 0) -> Iterator[tuple[int | None, Iterator[bytes]]]:
    """Streams a file, from `start` when resuming: yields once, the total size if known and the chunks.
    Redirects to archive.org's storage servers are followed by hand, so the login goes along to them only."""
    url = download_url(identifier, path)
    with http() as client:
        for _ in range(8):
            headers = _auth(account) if _ours(url) else {}
            if start:
                headers["Range"] = f"bytes={start}-"
            with client.stream("GET", url, headers=headers, follow_redirects=False, timeout=httpx.Timeout(120, connect=20)) as response:
                if response.is_redirect:
                    url = urljoin(url, response.headers["location"])
                    continue
                if response.status_code in (401, 403):
                    raise Unavailable(f"archive.org won't give {path} from {identifier} without a login"
                                      + (" that may see it." if account else "; fill in an archive.org login in the plugin's settings."))
                if response.status_code == 404:
                    raise Unavailable(f"{identifier} has no {path} any more.")
                if start and response.status_code == 200:
                    raise RuntimeError("archive.org didn't resume the download.")
                response.raise_for_status()
                length = response.headers.get("content-length")
                yield (start + int(length) if length else None), response.iter_bytes(1 << 20)
                return
    raise RuntimeError(f"archive.org redirected {path} too many times.")


def read(identifier: str, path: str, account: Login | None, limit: int) -> bytes:
    """A small file of the item, such as a torrent, whole; refuses one bigger than `limit` bytes."""
    data = bytearray()
    for _, chunks in download(identifier, path, account):
        for chunk in chunks:
            data += chunk
            if len(data) > limit:
                raise RuntimeError(f"{path} in {identifier} is bigger than a torrent should be.")
    return bytes(data)
