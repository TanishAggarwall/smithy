"""Thin wrapper around `docker compose` for a self-hosted Flagsmith stack.

Everything Smithy knows about the stack comes from `docker compose config`
(the fully resolved config, with .env and anchors expanded) and
`docker compose ps`, so it works with the official docker-compose.yml, the
template from `smithy init`, or a customised file.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

COMPOSE_NAMES = ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
FLAGSMITH_IMAGE_RE = re.compile(r"(?:^|/)flagsmith/flagsmith(?::(?P<tag>[^@\s]+))?")


class ComposeError(RuntimeError):
    pass


def find_compose_file(path: Optional[str] = None) -> Path:
    """Return the compose file to use: an explicit file, or the first known name in a directory."""
    p = Path(path or os.getcwd()).expanduser().resolve()
    if p.is_file():
        return p
    for name in COMPOSE_NAMES:
        if (p / name).is_file():
            return p / name
    raise ComposeError(
        f"No docker-compose file found in {p}. Run Smithy from the folder that holds your "
        f"Flagsmith docker-compose.yml, pass -f <file>, or create one with `smithy init`."
    )


def docker_available() -> tuple[bool, str]:
    """(ok, message). Checks the CLI exists and the daemon answers."""
    if not shutil.which("docker"):
        return False, "The `docker` command was not found on PATH."
    try:
        r = subprocess.run(["docker", "info", "--format", "{{.ServerVersion}}"],
                           capture_output=True, text=True, timeout=20)
    except subprocess.TimeoutExpired:
        return False, "`docker info` timed out — the Docker daemon is not responding."
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        return False, msg[-1] if msg else "Docker daemon is not running."
    return True, r.stdout.strip()


@dataclass
class Service:
    name: str
    image: str = ""
    command: list = field(default_factory=list)
    environment: dict = field(default_factory=dict)
    ports: list = field(default_factory=list)

    @property
    def flagsmith_tag(self) -> Optional[str]:
        m = FLAGSMITH_IMAGE_RE.search(self.image or "")
        if not m:
            return None
        return m.group("tag") or "latest"

    @property
    def is_flagsmith(self) -> bool:
        return self.flagsmith_tag is not None

    @property
    def role(self) -> str:
        """api | processor | migrate | postgres | other"""
        if self.is_flagsmith:
            cmd = " ".join(self.command or [])
            if "run-task-processor" in cmd:
                return "processor"
            if "migrate" in cmd:
                return "migrate"
            return "api"
        if "postgres" in (self.image or "").split("/")[-1]:
            return "postgres"
        return "other"

    def published_port(self, target: int = 8000) -> Optional[tuple[str, int]]:
        """(host_ip, port) published for a container port, if any."""
        for p in self.ports or []:
            if int(p.get("target", 0)) == target and p.get("published"):
                return p.get("host_ip") or "0.0.0.0", int(p["published"])
        return None


class Stack:
    """A docker compose project that runs Flagsmith."""

    def __init__(self, compose_file: Path):
        self.file = Path(compose_file)
        self.dir = self.file.parent
        self._config: Optional[dict] = None

    # ---- low level -------------------------------------------------------
    def run(self, *args, input: Optional[bytes] = None, timeout: int = 600, check: bool = False,
            capture: bool = True, stdout=None) -> subprocess.CompletedProcess:
        cmd = ["docker", "compose", "-f", str(self.file), *args]
        r = subprocess.run(cmd, input=input, cwd=self.dir, timeout=timeout,
                           stdout=stdout if stdout is not None else (subprocess.PIPE if capture else None),
                           stderr=subprocess.PIPE if capture else None)
        if check and r.returncode != 0:
            err = (r.stderr or b"").decode(errors="replace").strip()
            raise ComposeError(f"`docker compose {' '.join(args)}` failed: {err[-800:]}")
        return r

    def reload(self) -> None:
        self._config = None

    @property
    def config(self) -> dict:
        if self._config is None:
            r = self.run("config", "--format", "json", timeout=60)
            if r.returncode != 0:
                raise ComposeError("Could not parse the compose file: "
                                   + (r.stderr or b"").decode(errors="replace").strip()[-600:])
            self._config = json.loads(r.stdout)
        return self._config

    @property
    def project(self) -> str:
        return self.config.get("name", self.dir.name)

    @property
    def services(self) -> dict[str, Service]:
        out = {}
        for name, s in (self.config.get("services") or {}).items():
            cmd = s.get("command") or []
            if isinstance(cmd, str):
                cmd = cmd.split()
            env = s.get("environment") or {}
            if isinstance(env, list):
                env = dict(e.split("=", 1) if "=" in e else (e, "") for e in env)
            out[name] = Service(name=name, image=s.get("image", ""), command=cmd,
                                environment={k: ("" if v is None else str(v)) for k, v in env.items()},
                                ports=s.get("ports") or [])
        return out

    def by_role(self, role: str) -> Optional[Service]:
        for s in self.services.values():
            if s.role == role:
                return s
        return None

    def flagsmith_services(self) -> list[Service]:
        return [s for s in self.services.values() if s.is_flagsmith]

    @property
    def flagsmith_env(self) -> dict:
        api = self.by_role("api") or (self.flagsmith_services() or [None])[0]
        return api.environment if api else {}

    @property
    def flagsmith_tag(self) -> Optional[str]:
        api = self.by_role("api") or (self.flagsmith_services() or [None])[0]
        return api.flagsmith_tag if api else None

    def api_url(self) -> str:
        api = self.by_role("api")
        pub = api.published_port(8000) if api else None
        port = pub[1] if pub else 8000
        return f"http://localhost:{port}"

    def ps(self) -> list[dict]:
        r = self.run("ps", "-a", "--format", "json", timeout=60)
        if r.returncode != 0:
            raise ComposeError((r.stderr or b"").decode(errors="replace").strip())
        text = (r.stdout or b"").decode().strip()
        if not text:
            return []
        if text.startswith("["):  # older compose versions print one JSON array
            return json.loads(text)
        return [json.loads(line) for line in text.splitlines() if line.strip()]

    # ---- database --------------------------------------------------------
    def db_params(self) -> dict:
        """Connection details for the bundled Postgres, taken from DATABASE_URL."""
        env = self.flagsmith_env
        url = env.get("DATABASE_URL")
        if url:
            u = urlparse(url)
            return {"host": u.hostname, "port": u.port or 5432, "user": u.username or "postgres",
                    "password": u.password or "", "db": (u.path or "/flagsmith").lstrip("/") or "flagsmith"}
        return {"host": env.get("DJANGO_DB_HOST", "postgres"), "port": int(env.get("DJANGO_DB_PORT", 5432) or 5432),
                "user": env.get("DJANGO_DB_USER", "postgres"), "password": env.get("DJANGO_DB_PASSWORD", ""),
                "db": env.get("DJANGO_DB_NAME", "flagsmith")}

    def db_service(self) -> Optional[Service]:
        """The compose service that runs the database Flagsmith points at, if it is in this stack."""
        host = self.db_params().get("host")
        s = self.services.get(host or "")
        if s:
            return s
        return self.by_role("postgres") if host in (None, "", "postgres", "db") else None

    def psql(self, sql: str, db: Optional[str] = None, timeout: int = 60) -> str:
        """Run SQL in the bundled postgres container and return tab-separated rows."""
        svc = self.db_service()
        if not svc:
            raise ComposeError("Flagsmith's database is not a service in this compose file "
                               "(external database) — database checks need psql access.")
        p = self.db_params()
        r = self.run("exec", "-T", svc.name, "psql", "-U", p["user"], "-d", db or p["db"],
                     "-At", "-F", "\t", "-v", "ON_ERROR_STOP=1", "-c", sql, timeout=timeout)
        if r.returncode != 0:
            raise ComposeError((r.stderr or b"").decode(errors="replace").strip())
        return (r.stdout or b"").decode().strip()
