"""Safe upgrades: preflight → backup → pin new tag → pull → up → verify → (rollback on failure).

Flagsmith migrations only go forward, so the only real rollback is
"old image + database from before the upgrade". Smithy keeps both: a copy of
the compose file/.env and a pre-upgrade database backup.
"""
from __future__ import annotations

import re
import subprocess
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from . import flagsmith_api as fapi
from .backup import Log, _noop, create_backup, restore_backup, running_version, wait_healthy
from .compose import ComposeError, Stack

IMAGE_LINE = re.compile(r"(?P<pre>image:\s*['\"]?(?:[\w.\-]+(?::\d+)?/)?flagsmith/flagsmith)(?::(?P<tag>[^\s'\"@]+))?(?P<post>['\"]?)")
ENV_VERSION = re.compile(r"^(FLAGSMITH_VERSION\s*=\s*)(.*)$", re.M)


class UpgradeError(RuntimeError):
    pass


def uses_env_version(stack: Stack) -> bool:
    return "${FLAGSMITH_VERSION" in stack.file.read_text(encoding="utf-8")


def set_version(stack: Stack, tag: str) -> list[Path]:
    """Point every flagsmith/flagsmith image in the stack at `tag`. Returns files changed."""
    changed = []
    if uses_env_version(stack):
        env_file = stack.dir / ".env"
        text = env_file.read_text(encoding="utf-8") if env_file.exists() else ""
        new = ENV_VERSION.sub(lambda m: m.group(1) + tag, text) if ENV_VERSION.search(text) else text + f"\nFLAGSMITH_VERSION={tag}\n"
        env_file.write_text(new, encoding="utf-8")
        changed.append(env_file)
    else:
        text = stack.file.read_text(encoding="utf-8")
        new, n = IMAGE_LINE.subn(lambda m: f"{m.group('pre')}:{tag}{m.group('post')}", text)
        if n == 0:
            raise UpgradeError(f"No flagsmith/flagsmith image lines found in {stack.file.name}.")
        stack.file.write_text(new, encoding="utf-8")
        changed.append(stack.file)
    stack.reload()
    return changed


def snapshot_config(stack: Stack, dest: Path) -> list[tuple[Path, Path]]:
    dest.mkdir(parents=True, exist_ok=True)
    saved = []
    for f in (stack.file, stack.dir / ".env"):
        if f.exists():
            copy = dest / f.name
            shutil.copy2(f, copy)
            saved.append((f, copy))
    return saved


def restore_config(saved: list[tuple[Path, Path]], stack: Stack) -> None:
    for original, copy in saved:
        shutil.copy2(copy, original)
    stack.reload()


def plan(stack: Stack, target: Optional[str]) -> dict:
    current = running_version(stack)
    latest = fapi.latest_release()
    target = target or latest
    info = {"current": current, "configured_tag": stack.flagsmith_tag, "latest": latest, "target": target}
    if not target:
        raise UpgradeError("Could not find the latest release (offline?). Pass --to <version>.")
    if not fapi.parse_version(target):
        raise UpgradeError(f"'{target}' is not an exact version like 2.295.2 — Smithy only pins exact versions.")
    exists = fapi.tag_exists(target)
    if exists is False:
        raise UpgradeError(f"flagsmith/flagsmith:{target} does not exist on Docker Hub.")
    cv, tv = fapi.parse_version(current), fapi.parse_version(target)
    if cv and tv and tv < cv:
        raise UpgradeError(f"{target} is older than the running {current}. Database migrations can't be reversed; "
                           "to go back, restore a backup taken on that version with `smithy restore`.")
    info["needed"] = not (cv and tv and cv == tv and stack.flagsmith_tag == target)
    return info


def upgrade(stack: Stack, target: Optional[str] = None, backup_dir: Optional[Path] = None, take_backup: bool = True,
            log: Log = _noop, simulate_failure: bool = False) -> dict:
    from .checks import FAIL, Context, run_all

    p = plan(stack, target)
    target = p["target"]
    if not p["needed"]:
        log(f"Already running {target} with the version pinned — nothing to do.")
        return {**p, "status": "noop"}
    log(f"Upgrade plan: {p['current']} (tag '{p['configured_tag']}') → {target}")

    log("1/6 Preflight: checking the stack is healthy before touching it…")
    ctx = Context(stack=stack, api_url=stack.api_url(), offline=True)
    blockers = [r for r in run_all(ctx, only={"containers", "api", "database"}) if r.status == FAIL]
    if blockers:
        raise UpgradeError("Preflight failed — fix these first (`smithy doctor`):\n  - "
                           + "\n  - ".join(f"{r.title}: {r.detail}" for r in blockers))

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    snap_dir = Path(backup_dir or stack.dir / "backups") / f"config-{stamp}"
    saved = snapshot_config(stack, snap_dir)
    backup = None
    if take_backup:
        log("2/6 Backing up the database…")
        backup = create_backup(stack, backup_dir, label=f"pre-upgrade-to-{target}", log=log)
        log(f"    saved {backup.path.name}")
    else:
        log("2/6 Skipping backup (--no-backup). Rollback will only restore the old image.")

    try:
        log(f"3/6 Pinning flagsmith/flagsmith:{target}…")
        for f in set_version(stack, target):
            log(f"    updated {f.name}")
        log("4/6 Pulling the new image…")
        pull = stack.run("pull", *[s.name for s in stack.flagsmith_services()], timeout=1800)
        if pull.returncode != 0:
            err = (pull.stderr or b"").decode(errors="replace").strip()
            images = {s.image for s in stack.flagsmith_services()}
            local = all(subprocess.run(["docker", "image", "inspect", i], capture_output=True).returncode == 0 for i in images)
            if local:
                hint = " (Docker Hub rate limit)" if "429" in err or "Too Many Requests" in err else ""
                log(f"    ! pull failed{hint}, but {', '.join(images)} is already on this machine — continuing with it.")
            else:
                if "429" in err or "Too Many Requests" in err:
                    raise UpgradeError("Docker Hub rate limit reached (HTTP 429) and the new image isn't downloaded yet. "
                                       "Run `docker login` (raises the limit) or wait, then try again. Nothing was changed "
                                       "except the version pin, which has been reverted.")
                raise UpgradeError("docker compose pull failed: " + err[-400:])
        log("5/6 Restarting with the new version (migrations run first)…")
        up = stack.run("up", "-d", timeout=1800)
        if up.returncode != 0:
            raise UpgradeError("docker compose up failed: " + (up.stderr or b"").decode(errors="replace").strip()[-600:])
        if simulate_failure:
            raise UpgradeError("Simulated failure after migrations (--simulate-failure).")
        log("6/6 Verifying…")
        if not wait_healthy(stack, timeout=300, expect_version=target, log=log):
            raise UpgradeError(f"API did not report healthy on {target} within 5 minutes.")
        post = [r for r in run_all(Context(stack=stack, api_url=stack.api_url(), offline=True),
                                   only={"containers", "api", "task processor"}) if r.status == FAIL]
        if post:
            raise UpgradeError("Post-upgrade checks failed: " + "; ".join(f"{r.title}: {r.detail}" for r in post))
    except Exception as e:
        log(f"✗ Upgrade failed: {e}")
        log("↺ Rolling back: restoring the previous compose config…")
        restore_config(saved, stack)
        if backup:
            log("↺ Restoring the pre-upgrade database (new migrations may have run)…")
            restore_backup(stack, backup, safety_backup=False, log=log, backup_dir=backup_dir, start=False)
        stack.run("up", "-d", timeout=1800)
        healthy = wait_healthy(stack, timeout=300, log=log)
        return {**p, "status": "rolled_back", "error": str(e), "healthy_after_rollback": healthy,
                "backup": backup.path.name if backup else None, "config_snapshot": str(snap_dir)}
    log(f"✓ Upgraded to {target}.")
    return {**p, "status": "upgraded", "backup": backup.path.name if backup else None, "config_snapshot": str(snap_dir)}


def pin(stack: Stack, version: Optional[str] = None, log: Log = _noop) -> str:
    """Replace a floating tag (e.g. latest) with the exact version that is running right now. No restart."""
    version = version or running_version(stack)
    if not fapi.parse_version(version or ""):
        raise UpgradeError("Could not detect the running version; pass it explicitly: `smithy upgrade --pin 2.295.2`.")
    for f in set_version(stack, version):
        log(f"Pinned flagsmith/flagsmith:{version} in {f.name} (no restart needed — it's the version already running).")
    return version
