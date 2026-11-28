"""Small, dependency-light client for the parts of the Flagsmith API Smithy needs."""
from __future__ import annotations

import html
import re
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

import requests

DEFAULT_TIMEOUT = 8
SAAS_API = "https://edge.api.flagsmith.com/api/v1"
DOCKER_HUB_TAGS = "https://hub.docker.com/v2/repositories/flagsmith/flagsmith/tags"
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def normalise_base(url: str) -> str:
    """Accept http://host:8000, http://host:8000/ or http://host:8000/api/v1/ — return the bare origin."""
    url = (url or "").strip().rstrip("/")
    url = re.sub(r"/api/v1$", "", url)
    return url


def parse_version(tag: Optional[str]) -> Optional[tuple]:
    m = SEMVER_RE.match((tag or "").lstrip("v"))
    return tuple(int(x) for x in m.groups()) if m else None


@dataclass
class HttpResult:
    status: int
    json: Optional[object]
    text: str
    elapsed: float
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None and 200 <= self.status < 300

    @property
    def is_html(self) -> bool:
        return self.text.lstrip().lower().startswith(("<!doctype html", "<html"))


def _ipv4_localhost(url: str, headers: dict) -> tuple[str, dict]:
    """On Windows `localhost` tries IPv6 (::1) first and waits ~2 s before falling back to IPv4,
    while Docker Desktop publishes ports on 127.0.0.1. Connect to 127.0.0.1 directly but keep
    `Host: localhost[:port]` so DJANGO_ALLOWED_HOSTS still matches."""
    u = urlsplit(url)
    if u.hostname != "localhost":
        return url, headers
    netloc = "127.0.0.1" + (f":{u.port}" if u.port else "")
    return urlunsplit(u._replace(netloc=netloc)), {"Host": u.netloc, **headers}


def http(method: str, url: str, headers: Optional[dict] = None, json_body=None,
         timeout: float = DEFAULT_TIMEOUT) -> HttpResult:
    t = time.monotonic()
    headers = headers or {}
    fast_url, fast_headers = _ipv4_localhost(url, headers)
    try:
        try:
            r = requests.request(method, fast_url, headers=fast_headers, json=json_body, timeout=timeout)
        except requests.exceptions.ConnectionError:
            if fast_url == url:
                raise
            r = requests.request(method, url, headers=headers, json=json_body, timeout=timeout)  # IPv6-only binding
    except requests.exceptions.ConnectionError as e:
        return HttpResult(0, None, "", time.monotonic() - t, f"connection refused or host unreachable ({e.__class__.__name__})")
    except requests.exceptions.Timeout:
        return HttpResult(0, None, "", time.monotonic() - t, f"timed out after {timeout}s")
    except requests.exceptions.RequestException as e:
        return HttpResult(0, None, "", time.monotonic() - t, str(e))
    try:
        body = r.json()
    except ValueError:
        body = None
    return HttpResult(r.status_code, body, r.text, time.monotonic() - t)


def parse_readiness(page: str) -> dict[str, str]:
    """Parse Flagsmith's /health/readiness/ HTML table into {check_name: status_text}."""
    out = {}
    for row in re.findall(r"<tr>(.*?)</tr>", page or "", flags=re.S):
        cells = [html.unescape(re.sub(r"<[^>]+>", "", c)).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", row, flags=re.S)]
        cells = [c for c in cells if c]
        # cells: [icon, name, status, time] -> icon cell is an emoji
        names = [c for c in cells if not c.endswith("seconds") and len(c) > 2]
        if len(names) >= 2:
            out[names[0]] = names[1]
    return out


def classify_key(key: str) -> str:
    """'server' for server-side keys (ser.*), 'client' for client-side environment keys, 'admin' for org API keys."""
    key = (key or "").strip()
    if key.startswith("ser."):
        return "server"
    if re.fullmatch(r"[A-Za-z0-9]{8}\.[A-Za-z0-9]{20,}", key):
        return "admin"  # organisation API keys look like prefix.secret
    if re.fullmatch(r"[0-9a-f]{40}", key):
        return "token"  # a user's personal auth token
    return "client"


def admin_headers(token: str) -> dict:
    """Org API keys use `Api-Key`, user tokens use `Token`."""
    kind = classify_key(token)
    scheme = "Api-Key" if kind == "admin" else "Token"
    return {"Authorization": f"{scheme} {token}", "Content-Type": "application/json"}


def latest_release(timeout: float = DEFAULT_TIMEOUT) -> Optional[str]:
    """Newest x.y.z tag of flagsmith/flagsmith on Docker Hub, or None if offline."""
    try:
        r = requests.get(DOCKER_HUB_TAGS, params={"page_size": 50, "ordering": "last_updated"}, timeout=timeout)
        r.raise_for_status()
        tags = [t["name"] for t in r.json().get("results", [])]
    except Exception:
        return None
    versions = sorted((parse_version(t), t) for t in tags if parse_version(t))
    return versions[-1][1] if versions else None


def tag_exists(tag: str, timeout: float = DEFAULT_TIMEOUT) -> Optional[bool]:
    try:
        r = requests.get(f"{DOCKER_HUB_TAGS}/{tag}", timeout=timeout)
    except Exception:
        return None
    if r.status_code == 200:
        return True
    if r.status_code == 404:
        return False
    return None
