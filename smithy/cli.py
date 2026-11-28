"""Smithy command line: `smithy doctor | backup | backups | restore | upgrade | init | schedule | dashboard`."""
from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from pathlib import Path
from typing import Optional

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from . import __version__
from . import flagsmith_api as fapi
from .backup import NothingChanged, create_backup, list_backups, resolve_backup, restore_backup
from .checks import FAIL, INFO, PASS, SKIP, WARN, Context, run_all, summary
from .compose import ComposeError, Stack, find_compose_file

console = Console(highlight=False)
err_console = Console(highlight=False, stderr=True)
ICON = {PASS: ("✔", "green"), WARN: ("!", "yellow"), FAIL: ("✘", "red"), SKIP: ("–", "dim"), INFO: ("i", "cyan")}


def log(msg: str) -> None:
    console.print(msg)


def err_log(msg: str) -> None:
    err_console.print(msg)


def load_stack(args) -> tuple[Optional[Stack], Optional[str]]:
    try:
        return Stack(find_compose_file(args.file)), None
    except ComposeError as e:
        return None, str(e)


def need_stack(args) -> Stack:
    stack, err = load_stack(args)
    if err:
        console.print(f"[red]✘[/] {err}")
        sys.exit(2)
    return stack


def backup_dir(args, stack: Stack) -> Path:
    return Path(args.backup_dir).expanduser() if getattr(args, "backup_dir", None) else stack.dir / "backups"


# ------------------------------------------------------------------ doctor
def build_context(args) -> Context:
    stack, err = load_stack(args)
    api_url = args.api_url or os.environ.get("FLAGSMITH_API_URL")
    if not api_url:
        try:
            api_url = stack.api_url() if stack else "http://localhost:8000"
        except ComposeError:
            api_url = "http://localhost:8000"
    keys = list(args.key or [])
    if os.environ.get("FLAGSMITH_ENVIRONMENT_KEY"):
        keys.append(os.environ["FLAGSMITH_ENVIRONMENT_KEY"])
    return Context(stack=stack, stack_error=err, api_url=fapi.normalise_base(api_url), keys=keys,
                   admin_token=args.token or os.environ.get("FLAGSMITH_ADMIN_TOKEN"), deep=args.deep,
                   backup_dir=Path(args.backup_dir).expanduser() if args.backup_dir else None, offline=args.offline)


def render_results(results, ctx: Context) -> None:
    cats = []
    for r in results:
        if r.category not in cats:
            cats.append(r.category)
    for cat in cats:
        t = Table(show_header=False, box=None, padding=(0, 1), expand=False)
        t.add_column(width=2)
        t.add_column(min_width=30, max_width=38)
        t.add_column(overflow="fold")
        for r in (x for x in results if x.category == cat):
            icon, colour = ICON[r.status]
            detail = Text(r.detail)
            if r.fix and r.status in (FAIL, WARN):
                detail.append("\n→ " + r.fix, style="bold")
            t.add_row(Text(icon, style=colour), Text(r.title, style=colour if r.status in (FAIL, WARN) else ""), detail)
        console.print(f"\n[bold underline]{cat}[/]")
        console.print(t)
    s = summary(results)
    colour = "green" if s["healthy"] and not s[WARN] else ("yellow" if s["healthy"] else "red")
    verdict = "Healthy" if s["healthy"] and not s[WARN] else ("Healthy, with warnings" if s["healthy"] else "Problems found")
    if not s[FAIL] and not s["healthy"]:
        verdict, colour = "Nothing could be checked", "yellow"
    console.print()
    console.print(Panel(f"[bold {colour}]{verdict}[/]   {s[PASS]} passed · {s[WARN]} warning{'' if s[WARN] == 1 else 's'} · "
                        f"{s[FAIL]} failed · {s[SKIP]} skipped",
                        border_style=colour, expand=False))


def cmd_doctor(args) -> int:
    ctx = build_context(args)
    if not args.json:
        console.print(f"[bold]🩺 Smithy doctor[/]  checking Flagsmith at [cyan]{ctx.api_url}[/]"
                      + (f"  (compose: {ctx.stack.file})" if ctx.stack else ""))
    only = {c.strip().lower() for c in args.only.split(",")} if args.only else None
    results = run_all(ctx, only)
    s = summary(results)
    if args.json:
        print(json.dumps({"api_url": ctx.api_url, "summary": s, "results": [r.to_dict() for r in results]}, indent=2))
    else:
        render_results(results, ctx)
    if s[FAIL]:
        return 1
    if args.strict and s[WARN]:
        return 1
    return 0


# ------------------------------------------------------------------ backups
def cmd_backup(args) -> int:
    stack = need_stack(args)
    try:
        info = create_backup(stack, backup_dir(args, stack), label=args.label or "", keep=args.keep,
                             log=err_log if args.json else log)
    except ComposeError as e:
        console.print(f"[red]✘ Backup failed:[/] {e}")
        return 1
    m = info.meta
    if args.json:
        print(json.dumps(info.to_dict(), indent=2))
        return 0
    counts = ", ".join(f"{v} {k}" for k, v in m["counts"].items())
    console.print(f"[green]✔ Backup saved:[/] {info.path}\n  Flagsmith {m['flagsmith_version']} · "
                  f"{m['size_bytes'] / 1024:.0f} KB · {m['tables']} tables · {counts}\n  sha256 {m['sha256'][:16]}… · "
                  f"verified readable with pg_restore")
    return 0


def cmd_backups(args) -> int:
    stack = need_stack(args)
    items = list_backups(backup_dir(args, stack))
    if args.json:
        print(json.dumps([b.to_dict() for b in items], indent=2, default=str))
        return 0
    if not items:
        console.print(f"No backups in {backup_dir(args, stack)} yet. Create one with [bold]smithy backup[/].")
        return 0
    t = Table(title=f"Backups in {backup_dir(args, stack)}")
    for col in ("File", "Created (UTC)", "Flagsmith", "Size", "Projects", "Features", "Identities"):
        t.add_column(col)
    for b in items:
        c = b.meta.get("counts", {})
        t.add_row(b.path.name, b.meta["created_at"].replace("+00:00", ""), b.meta.get("flagsmith_version", "?"),
                  f"{b.path.stat().st_size / 1024:.0f} KB", str(c.get("projects", "?")), str(c.get("features", "?")),
                  str(c.get("identities", "?")))
    console.print(t)
    return 0


def confirm(prompt: str, yes: bool) -> bool:
    if yes:
        return True
    if not sys.stdin.isatty():
        console.print("[red]Refusing to continue without confirmation. Re-run with --yes.[/]")
        return False
    return console.input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")


def cmd_restore(args) -> int:
    stack = need_stack(args)
    try:
        info = resolve_backup(stack, args.backup, backup_dir(args, stack))
    except ComposeError as e:
        console.print(f"[red]✘[/] {e}")
        return 1
    m = info.meta
    running = None
    try:
        from .backup import running_version
        running = running_version(stack)
    except Exception:
        pass
    console.print(Panel(f"Restore [bold]{info.path.name}[/]\n  taken {m.get('created_at')} on Flagsmith {m.get('flagsmith_version')}\n"
                        f"  contents: {m.get('counts', '?')}\n\n[yellow]This replaces ALL current Flagsmith data.[/] "
                        f"A safety backup is taken first{' (disabled)' if args.no_safety_backup else ''}.",
                        title="Restore", border_style="yellow", expand=False))
    bv, rv = fapi.parse_version(m.get("flagsmith_version")), fapi.parse_version(running)
    if bv and rv and bv > rv and not args.force:
        console.print(f"[red]✘ This backup was taken on Flagsmith {m['flagsmith_version']}, newer than the running {running}.[/] "
                      f"Its schema won't work on the older version. Upgrade first (`smithy upgrade --to {m['flagsmith_version']}`) "
                      "or pass --force.")
        return 1
    if not confirm("Continue?", args.yes):
        return 1
    try:
        res = restore_backup(stack, info, safety_backup=not args.no_safety_backup, log=log, backup_dir=backup_dir(args, stack))
    except NothingChanged as e:
        console.print(f"[red]✘ Restore refused:[/] {e}\n[green]Nothing was changed — your current data is untouched.[/]")
        return 1
    except ComposeError as e:
        console.print(f"[red]✘ Restore failed:[/] {e}")
        console.print("Smithy reloaded your data from the safety backup (see above). List backups with `smithy backups`.")
        return 1
    console.print(f"[green]✔ Restored {res['restored']}.[/]" + (f" Safety backup: {res['safety_backup']}" if res.get("safety_backup") else ""))
    return 0


# ------------------------------------------------------------------ upgrade
def cmd_upgrade(args) -> int:
    from .upgrade import UpgradeError, pin, plan, upgrade
    stack = need_stack(args)
    try:
        if args.pin is not None:
            v = pin(stack, args.pin or None, log=log)
            console.print(f"[green]✔ Pinned to {v}.[/]")
            return 0
        p = plan(stack, args.to)
        if args.check or args.json and not args.yes:
            if args.json:
                print(json.dumps(p, indent=2))
            else:
                console.print(f"Running [bold]{p['current']}[/] (compose tag '{p['configured_tag']}'), latest release "
                              f"[bold]{p['latest']}[/]." + ("" if p["needed"] else " [green]Nothing to do.[/]"))
                if p["needed"]:
                    console.print(f"Upgrade with: [bold]smithy upgrade --to {p['target']}[/]")
            return 0
        if not p["needed"]:
            console.print(f"[green]✔ Already on {p['target']} and pinned.[/]")
            return 0
        if not confirm(f"Upgrade Flagsmith {p['current']} → {p['target']}? (backup + automatic rollback)", args.yes):
            return 1
        res = upgrade(stack, args.to, backup_dir=backup_dir(args, stack), take_backup=not args.no_backup,
                      log=err_log if args.json else log,
                      simulate_failure=args.simulate_failure)
    except (UpgradeError, ComposeError) as e:
        console.print(f"[red]✘[/] {e}")
        return 1
    if args.json:
        print(json.dumps(res, indent=2))
    if res["status"] == "rolled_back":
        state = "[green]healthy again[/]" if res["healthy_after_rollback"] else "[red]NOT healthy — run smithy doctor[/]"
        console.print(f"[yellow]↺ Rolled back to {res['current']} — {state}.[/] Reason: {res['error']}")
        return 1
    return 0


# ------------------------------------------------------------------ init / schedule / dashboard
def cmd_init(args) -> int:
    from .init_cmd import init
    try:
        res = init(Path(args.directory), version=args.version, port=args.port, domain=args.domain,
                   bind=args.bind, force=args.force)
    except (FileExistsError, ValueError) as e:
        console.print(f"[red]✘[/] {e}")
        return 1
    console.print(Panel(
        f"[green]✔ Hardened Flagsmith {res['version']} stack created in[/] {res['directory']}\n\n"
        "  • docker-compose.yml  pinned version, no exposed database, healthchecks, task processor\n"
        "  • .env                random DJANGO_SECRET_KEY, DB password, warehouse secret (keep private)\n"
        "  • .gitignore          keeps .env and backups/ out of git\n\n"
        "[bold]Next:[/]\n"
        f"  cd {shlex.quote(res['directory'])}\n"
        "  docker compose up -d\n"
        f"  open http://localhost:{res['port']} and create your admin user\n"
        "  set PREVENT_SIGNUP=true in .env, then docker compose up -d\n"
        "  smithy doctor",
        title="smithy init", border_style="green", expand=False))
    return 0


def cmd_schedule(args) -> int:
    stack = need_stack(args)
    exe = shlex.quote(sys.executable)
    folder = stack.dir
    keep = args.keep
    console.print("[bold]Daily backup at 03:00, keeping the newest "
                  f"{keep}.[/] Add ONE of these to your machine:\n")
    console.print("[bold]Linux / macOS (crontab -e):[/]")
    console.print(f"0 3 * * * cd {shlex.quote(str(folder))} && {exe} -m smithy backup --keep {keep} >> backups/smithy.log 2>&1\n")
    console.print("[bold]Windows (PowerShell, run once):[/]")
    console.print(f'schtasks /Create /SC DAILY /ST 03:00 /TN "Smithy Flagsmith backup" /TR '
                  f'"cmd /c cd /d \\"{folder}\\" && \\"{sys.executable}\\" -m smithy backup --keep {keep}"')
    return 0


def cmd_dashboard(args) -> int:
    from .dashboard.server import serve
    stack, err = load_stack(args)
    serve(stack, err, host=args.host, port=args.port, api_url=args.api_url, open_browser=not args.no_browser,
          backup_dir=Path(args.backup_dir).expanduser() if args.backup_dir else None)
    return 0


# ------------------------------------------------------------------ parser
def parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-f", "--file", help="docker-compose file or the folder that contains it (default: current folder)")
    common.add_argument("--backup-dir", help="where backups live (default: <compose folder>/backups)")

    p = argparse.ArgumentParser(prog="smithy", description="Smithy — doctor, backups and safe upgrades for self-hosted Flagsmith.")
    p.add_argument("--version", action="version", version=f"smithy {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("doctor", parents=[common], help="diagnose a self-hosted Flagsmith instance")
    d.add_argument("--api-url", help="Flagsmith URL (default: from compose ports, e.g. http://localhost:8000)")
    d.add_argument("-k", "--key", action="append", help="environment key to test (client or ser.…); repeatable")
    d.add_argument("--token", help="organisation API key or user token, for --deep")
    d.add_argument("--deep", action="store_true", help="end-to-end test: create a temp flag, toggle it, time how fast SDKs see it, delete it")
    d.add_argument("--only", help="comma-separated categories, e.g. 'api,keys,security'")
    d.add_argument("--json", action="store_true", help="machine-readable output (for CI)")
    d.add_argument("--strict", action="store_true", help="exit 1 on warnings too")
    d.add_argument("--offline", action="store_true", help="don't contact Docker Hub or Flagsmith Cloud")
    d.set_defaults(func=cmd_doctor)

    b = sub.add_parser("backup", parents=[common], help="back up the Flagsmith database (verified, with metadata)")
    b.add_argument("--label", help="tag the backup file name, e.g. before-migration")
    b.add_argument("--keep", type=int, help="keep only the newest N backups (safety backups are never pruned)")
    b.add_argument("--json", action="store_true")
    b.set_defaults(func=cmd_backup)

    bl = sub.add_parser("backups", parents=[common], help="list backups")
    bl.add_argument("--json", action="store_true")
    bl.set_defaults(func=cmd_backups)

    r = sub.add_parser("restore", parents=[common], help="restore a backup (takes a safety backup first)")
    r.add_argument("backup", nargs="?", default="latest", help="backup file, file name, or 'latest' (default)")
    r.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    r.add_argument("--no-safety-backup", action="store_true")
    r.add_argument("--force", action="store_true", help="restore even if the backup is from a newer Flagsmith version")
    r.set_defaults(func=cmd_restore)

    u = sub.add_parser("upgrade", parents=[common], help="upgrade Flagsmith safely, with automatic rollback")
    u.add_argument("--to", help="exact target version (default: latest release)")
    u.add_argument("--check", action="store_true", help="only show what would happen")
    u.add_argument("--pin", nargs="?", const="", help="pin the image to the running (or given) version, no restart")
    u.add_argument("--no-backup", action="store_true")
    u.add_argument("-y", "--yes", action="store_true")
    u.add_argument("--json", action="store_true")
    u.add_argument("--simulate-failure", action="store_true", help=argparse.SUPPRESS)
    u.set_defaults(func=cmd_upgrade)

    i = sub.add_parser("init", help="create a hardened docker-compose.yml + .env")
    i.add_argument("directory", nargs="?", default=".")
    i.add_argument("--version", help="Flagsmith version (default: latest release)")
    i.add_argument("--port", type=int, default=8000)
    i.add_argument("--domain", help="public domain, e.g. flags.example.com")
    i.add_argument("--bind", default="127.0.0.1", help="host IP to publish the API on (0.0.0.0 for all interfaces)")
    i.add_argument("--force", action="store_true")
    i.set_defaults(func=cmd_init)

    s = sub.add_parser("schedule", parents=[common], help="print the command to schedule daily backups")
    s.add_argument("--keep", type=int, default=14)
    s.set_defaults(func=cmd_schedule)

    w = sub.add_parser("dashboard", parents=[common], help="open the Smithy web dashboard")
    w.add_argument("--host", default="127.0.0.1")
    w.add_argument("--port", type=int, default=8787)
    w.add_argument("--api-url")
    w.add_argument("--no-browser", action="store_true")
    w.set_defaults(func=cmd_dashboard)
    return p


def main(argv=None) -> int:
    if os.name == "nt":  # make ✔/✘ print on older Windows consoles
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    args = parser().parse_args(argv)
    try:
        return args.func(args) or 0
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted.[/]")
        return 130


if __name__ == "__main__":
    sys.exit(main())
