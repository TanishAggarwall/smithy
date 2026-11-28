"""Backup and restore for a self-hosted Flagsmith Postgres database.

A backup is two files side by side:
  flagsmith-<UTC timestamp>-v<version>[-label].dump   pg_dump custom format (compressed)
  flagsmith-<...>.json                                 metadata: version, sizes, row counts, sha256

Restore always takes a safety backup first, stops the API and task processor,
recreates the database, restores, then starts the stack again (which re-runs
migrations) and waits for the API to be healthy.
"""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import flagsmith_api as fapi
from .compose import ComposeError, Stack

COUNT_TABLES = {
    "organisations": "organisations_organisation",
    "projects": "projects_project",
    "environments": "environments_environment",
    "features": "features_feature",
    "segments": "segments_segment",
    "identities": "environments_identity",
    "users": "users_ffadminuser",
}

Log = Callable[[str], None]


class NothingChanged(ComposeError):
    """Restore refused before touching the database."""
COUNTS_MODE = "live-v1"  # rows that are not soft-deleted


def _noop(msg: str) -> None:
    pass


@dataclass
class BackupInfo:
    path: Path
    meta: dict

    @property
    def created(self) -> datetime:
        return datetime.fromisoformat(self.meta["created_at"])

    def to_dict(self) -> dict:
        return {"file": self.path.name, "path": str(self.path), "size_bytes": self.path.stat().st_size if self.path.exists() else 0,
                **self.meta}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def row_counts(stack: Stack) -> dict:
    """Live (not soft-deleted) rows per key table."""
    try:
        soft = set(stack.psql("select table_name from information_schema.columns where column_name='deleted_at' "
                              "and table_schema='public';").split())
    except ComposeError:
        soft = set()
    parts = [f"(select count(*) from {t}{' where deleted_at is null' if t in soft else ''})" for t in COUNT_TABLES.values()]
    try:
        row = stack.psql("select " + ", ".join(parts) + ";")
        return dict(zip(COUNT_TABLES, (int(x) for x in row.split("\t"))))
    except (ComposeError, ValueError):
        # some tables may not exist on very old versions — count individually
        out = {}
        for k, t in COUNT_TABLES.items():
            try:
                out[k] = int(stack.psql(f"select count(*) from {t};"))
            except (ComposeError, ValueError):
                pass
        return out


def running_version(stack: Stack) -> Optional[str]:
    r = fapi.http("GET", stack.api_url() + "/version/", timeout=5)
    if isinstance(r.json, dict) and r.json.get("image_tag"):
        return r.json["image_tag"]
    return stack.flagsmith_tag


def list_backups(directory: Path) -> list[BackupInfo]:
    directory = Path(directory)
    if not directory.is_dir():
        return []
    out = []
    for meta_file in directory.glob("flagsmith-*.json"):
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            continue
        dump = meta_file.with_suffix(".dump")
        if dump.exists():
            out.append(BackupInfo(dump, meta))
    return sorted(out, key=lambda b: b.created, reverse=True)


def create_backup(stack: Stack, out_dir: Optional[Path] = None, label: str = "", keep: Optional[int] = None,
                  log: Log = _noop) -> BackupInfo:
    svc = stack.db_service()
    if not svc:
        raise ComposeError("The database is not part of this compose stack; back it up with your database provider's tools.")
    p = stack.db_params()
    out_dir = Path(out_dir or stack.dir / "backups")
    out_dir.mkdir(parents=True, exist_ok=True)
    version = running_version(stack) or "unknown"
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    label = re.sub(r"[^A-Za-z0-9_.-]+", "-", label).strip("-")
    name = f"flagsmith-{stamp}-v{version}" + (f"-{label}" if label else "")
    dump = out_dir / f"{name}.dump"
    tmp = dump.with_suffix(".dump.partial")
    log(f"Dumping database '{p['db']}' from service '{svc.name}' (Flagsmith {version})…")
    t0 = time.monotonic()
    with open(tmp, "wb") as f:
        r = stack.run("exec", "-T", svc.name, "pg_dump", "-U", p["user"], "-d", p["db"], "-Fc", "-Z", "6",
                      stdout=f, timeout=3600)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise ComposeError("pg_dump failed: " + (r.stderr or b"").decode(errors="replace").strip()[-600:])
    tmp.replace(dump)
    log("Verifying the dump can be read back…")
    toc = verify_dump(stack, dump)
    meta = {
        "smithy_format": 1,
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "flagsmith_version": version,
        "image_tag": stack.flagsmith_tag,
        "label": label,
        "database": p["db"],
        "compose_project": stack.project,
        "sha256": sha256(dump),
        "size_bytes": dump.stat().st_size,
        "tables": toc,
        "counts": row_counts(stack),
        "counts_mode": COUNTS_MODE,
        "duration_s": round(time.monotonic() - t0, 2),
    }
    dump.with_suffix(".json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    info = BackupInfo(dump, meta)
    if keep:
        prune(out_dir, keep, log=log)
    return info


def verify_dump(stack: Stack, dump: Path) -> int:
    """Stream the archive into `pg_restore --list` inside the container; returns the number of tables."""
    svc = stack.db_service()
    data = Path(dump).read_bytes()
    r = stack.run("exec", "-T", svc.name, "pg_restore", "--list", input=data, timeout=600)
    if r.returncode != 0:
        raise ComposeError(f"Backup {Path(dump).name} is unreadable: "
                           + (r.stderr or b"").decode(errors="replace").strip()[-400:])
    toc = (r.stdout or b"").decode(errors="replace")
    return sum(1 for line in toc.splitlines() if " TABLE public " in line)


def prune(out_dir: Path, keep: int, log: Log = _noop) -> list[Path]:
    removed = []
    for b in list_backups(out_dir)[keep:]:
        if b.meta.get("label", "").startswith(("pre-restore", "pre-upgrade")) and keep > 0:
            continue  # never auto-delete safety backups
        for f in (b.path, b.path.with_suffix(".json")):
            f.unlink(missing_ok=True)
        removed.append(b.path)
        log(f"Pruned old backup {b.path.name}")
    return removed


def resolve_backup(stack: Stack, ref: Optional[str], backup_dir: Optional[Path] = None) -> BackupInfo:
    """`ref` may be a path, a file name in the backup dir, or 'latest'."""
    d = Path(backup_dir or stack.dir / "backups")
    if not ref or ref == "latest":
        items = list_backups(d)
        if not items:
            raise ComposeError(f"No backups found in {d}.")
        return items[0]
    p = Path(ref)
    if not p.exists():
        p = d / ref
    if p.suffix == ".json":
        p = p.with_suffix(".dump")
    if not p.exists() and p.suffix != ".dump":
        p = p.parent / (p.name + ".dump")
    if not p.exists():
        raise ComposeError(f"Backup not found: {ref}")
    meta_file = p.with_suffix(".json")
    meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {
        "created_at": datetime.fromtimestamp(p.stat().st_mtime, timezone.utc).isoformat(), "flagsmith_version": "unknown"}
    return BackupInfo(p, meta)


def wait_healthy(stack: Stack, timeout: int = 240, expect_version: Optional[str] = None, log: Log = _noop) -> bool:
    url = stack.api_url()
    t0 = time.monotonic()
    last = ""
    while time.monotonic() - t0 < timeout:
        live = fapi.http("GET", url + "/health/liveness/", timeout=4)
        if live.status == 200:
            ready = fapi.http("GET", url + "/health/readiness/", timeout=6)
            checks = fapi.parse_readiness(ready.text)
            ok = ready.status == 200 and checks and all(v.lower() == "working" for v in checks.values())
            if ok and expect_version:
                v = fapi.http("GET", url + "/version/", timeout=4).json or {}
                ok = v.get("image_tag") == expect_version
                state = f"version {v.get('image_tag')}"
            else:
                state = "ready" if ok else "readiness pending"
            if ok:
                log(f"API healthy after {time.monotonic() - t0:.0f}s.")
                return True
        else:
            state = live.error or f"HTTP {live.status}"
        if state != last:
            log(f"  waiting for API… ({state})")
            last = state
        time.sleep(2)
    return False


def restore_backup(stack: Stack, info: BackupInfo, safety_backup: bool = True, log: Log = _noop,
                   backup_dir: Optional[Path] = None, start: bool = True) -> dict:
    svc = stack.db_service()
    if not svc:
        raise ComposeError("The database is not part of this compose stack.")
    p = stack.db_params()
    expected = info.meta.get("sha256")
    if expected:
        log("Checking backup integrity (sha256)…")
        if sha256(info.path) != expected:
            raise NothingChanged(f"{info.path.name} is corrupted: checksum does not match its metadata. Refusing to restore.")
    try:
        verify_dump(stack, info.path)
    except ComposeError as e:
        raise NothingChanged(str(e)) from e
    result = {"restored": info.path.name}
    safety = None
    if safety_backup:
        log("Taking a safety backup of the current database first…")
        safety = create_backup(stack, backup_dir, label="pre-restore", log=log)
        result["safety_backup"] = safety.path.name
    app_services = [s.name for s in stack.flagsmith_services() if s.role in ("api", "processor")]
    log(f"Stopping {', '.join(app_services)} so nothing writes during the restore…")
    stack.run("stop", *app_services, check=True, timeout=300)
    try:
        counts = _load_dump(stack, info, log)
        result["counts"] = counts
        want = info.meta.get("counts") or {}
        if info.meta.get("counts_mode") == COUNTS_MODE:
            mismatch = {k: (want[k], counts.get(k)) for k in want if counts.get(k) != want[k]}
            if mismatch:
                raise ComposeError(f"Row counts after restore don't match the backup: {mismatch}")
            log("Row counts match the backup: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
        else:
            log("Restored rows: " + ", ".join(f"{k}={v}" for k, v in counts.items()))
    except Exception as e:
        if safety:
            log(f"✗ Restore failed ({e}). Putting your data back from the safety backup {safety.path.name}…")
            try:
                _load_dump(stack, safety, log)
                result["rolled_back"] = True
            except Exception as e2:
                log(f"✗ Could not reload the safety backup either: {e2}")
        stack.run("up", "-d", timeout=900)
        wait_healthy(stack, log=log)
        raise
    if start:
        log("Starting Flagsmith again (migrations run first)…")
        stack.run("up", "-d", check=True, timeout=900)
        if not wait_healthy(stack, log=log):
            raise ComposeError("Restore finished but the API did not become healthy — run `smithy doctor`.")
    return result


def _load_dump(stack: Stack, info: "BackupInfo", log: Log) -> dict:
    """Drop + recreate the database and pg_restore a dump into it. Flagsmith must be stopped."""
    svc, p = stack.db_service(), stack.db_params()
    db = p["db"]
    log(f"Recreating database '{db}'…")
    stack.psql(f'drop database if exists "{db}" with (force);', db="postgres")
    stack.psql(f'create database "{db}" owner "{p["user"]}";', db="postgres")
    log(f"Restoring {info.path.name} ({info.path.stat().st_size / 1024:.0f} KB)…")
    r = stack.run("exec", "-T", svc.name, "pg_restore", "-U", p["user"], "-d", db, "--no-owner", "--exit-on-error",
                  input=info.path.read_bytes(), timeout=3600)
    if r.returncode != 0:
        raise ComposeError("pg_restore failed: " + (r.stderr or b"").decode(errors="replace").strip()[-600:])
    return row_counts(stack)
