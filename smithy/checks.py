"""`smithy doctor` — every check is a small function that returns one or more Results.

Each check maps to a problem self-hosters actually hit (see docs/PROBLEMS.md):
broken containers, wrong API URLs, wrong key types, a stuck task processor,
exhausted DB connections, unsafe default secrets, no admin user, no email,
unpinned or outdated images, and no recent backup.
"""
from __future__ import annotations

import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from . import flagsmith_api as fapi
from .compose import ComposeError, Stack, docker_available

PASS, WARN, FAIL, SKIP, INFO = "pass", "warn", "fail", "skip", "info"
DOCS = "https://docs.flagsmith.com"


@dataclass
class Result:
    id: str
    category: str
    title: str
    status: str
    detail: str = ""
    fix: str = ""
    docs: str = ""

    def to_dict(self):
        return asdict(self)


@dataclass
class Context:
    stack: Optional[Stack] = None
    stack_error: Optional[str] = None
    api_url: str = "http://localhost:8000"
    keys: list = field(default_factory=list)
    admin_token: Optional[str] = None
    deep: bool = False
    backup_dir: Optional[Path] = None
    offline: bool = False
    docker_ok: bool = False
    cache: dict = field(default_factory=dict)

    def get(self, path: str, headers: Optional[dict] = None) -> fapi.HttpResult:
        k = ("GET", path, tuple(sorted((headers or {}).items())))
        if k not in self.cache:
            self.cache[k] = fapi.http("GET", self.api_url + path, headers=headers)
        return self.cache[k]


CHECKS: list[tuple[str, Callable[[Context], list]]] = []


def check(category: str):
    def deco(fn):
        CHECKS.append((category, fn))
        return fn
    return deco


def R(id, cat, title, status, detail="", fix="", docs=""):
    return Result(id, cat, title, status, detail, fix, docs)


# --------------------------------------------------------------------------- docker
@check("Containers")
def check_docker(ctx: Context):
    ok, msg = docker_available()
    ctx.docker_ok = ok
    if not ok:
        return [R("docker.daemon", "Containers", "Docker is running", FAIL, msg,
                  "Start Docker Desktop (or `sudo systemctl start docker`) and run doctor again.")]
    out = [R("docker.daemon", "Containers", "Docker is running", PASS, f"Docker Engine {msg}")]
    if ctx.stack_error:
        out.append(R("compose.file", "Containers", "Compose file found", FAIL, ctx.stack_error,
                     "Run Smithy in the folder with your docker-compose.yml, pass `-f path/to/docker-compose.yml`, "
                     "or create a hardened one with `smithy init`."))
        return out
    try:
        services = ctx.stack.services
    except ComposeError as e:
        out.append(R("compose.file", "Containers", "Compose file is valid", FAIL, str(e),
                     "Fix the YAML error shown above — `docker compose config` reproduces it."))
        ctx.stack_error = str(e)
        return out
    roles = {s.role for s in services.values()}
    out.append(R("compose.file", "Containers", "Compose file found", PASS,
                 f"{ctx.stack.file} (project '{ctx.stack.project}', {len(services)} services)"))
    if "api" not in roles:
        out.append(R("compose.api", "Containers", "Flagsmith API service defined", FAIL,
                     "No service runs the flagsmith/flagsmith image with `serve`.",
                     "Is this the right compose file? `smithy init` generates a complete one."))
    return out


@check("Containers")
def check_containers(ctx: Context):
    if not ctx.docker_ok or ctx.stack_error:
        return []
    try:
        ps = {c.get("Service"): c for c in ctx.stack.ps()}
    except ComposeError as e:
        return [R("compose.ps", "Containers", "Containers status", FAIL, str(e))]
    out = []
    for name, svc in ctx.stack.services.items():
        c = ps.get(name)
        title = f"{name} ({svc.role})"
        if svc.role == "migrate":
            if not c:
                out.append(R(f"container.{name}", "Containers", title, WARN, "Migration container has not run yet.",
                             "Run `docker compose up -d` — the migrate service applies database migrations first."))
            elif c.get("State") == "exited" and int(c.get("ExitCode", 0)) == 0:
                out.append(R(f"container.{name}", "Containers", title, PASS, "Migrations completed (exit code 0)."))
            elif c.get("State") == "exited":
                out.append(R(f"container.{name}", "Containers", title, FAIL,
                             f"Migrations failed with exit code {c.get('ExitCode')}.",
                             f"Read the error with `docker compose logs {name}`. Common causes: database unreachable, "
                             "or downgrading to an older image than the database was migrated with "
                             "(restore a backup taken on that version: `smithy restore`)."))
            else:
                out.append(R(f"container.{name}", "Containers", title, INFO, f"State: {c.get('State')}"))
            continue
        if not c:
            out.append(R(f"container.{name}", "Containers", title, FAIL, "Container does not exist.",
                         "Start the stack with `docker compose up -d`."))
            continue
        state, health = c.get("State", ""), c.get("Health", "")
        if state != "running":
            out.append(R(f"container.{name}", "Containers", title, FAIL,
                         f"State is '{state}' (exit code {c.get('ExitCode')}).",
                         f"Check `docker compose logs --tail 50 {name}`, then `docker compose up -d {name}`."))
        elif health == "unhealthy":
            out.append(R(f"container.{name}", "Containers", title, FAIL, "Running but its healthcheck is failing.",
                         f"Check `docker compose logs --tail 50 {name}`."))
        elif health == "starting":
            out.append(R(f"container.{name}", "Containers", title, WARN, "Still starting up.",
                         "Wait a few seconds and run doctor again."))
        else:
            restarts = ""
            status = c.get("Status", "")
            if "Restarting" in status:
                out.append(R(f"container.{name}", "Containers", title, FAIL, f"Restart loop: {status}",
                             f"Check `docker compose logs --tail 50 {name}`."))
                continue
            out.append(R(f"container.{name}", "Containers", title, PASS, f"{status}{restarts}"))
    return out


# --------------------------------------------------------------------------- API
@check("API")
def check_api(ctx: Context):
    out = []
    live = ctx.get("/health/liveness/")
    if live.error or live.status != 200:
        detail = live.error or f"HTTP {live.status}"
        fix = (f"Nothing answered at {ctx.api_url}. Check the API container is running and the port is right "
               "(`docker compose ps`). If you set a custom URL, pass it with `--api-url`.")
        return [R("api.reachable", "API", "API is reachable", FAIL, f"{ctx.api_url}: {detail}", fix,
                  f"{DOCS}/deployment-self-hosting/hosting-guides/docker")]
    out.append(R("api.reachable", "API", "API is reachable", PASS, f"{ctx.api_url} answered in {live.elapsed*1000:.0f} ms"))

    # Is this really the API and not the dashboard/frontend or a proxy rewriting paths?
    flags = ctx.get("/api/v1/flags/")
    if flags.is_html or flags.status == 404:
        out.append(R("api.path", "API", "SDK endpoint /api/v1/ is served", FAIL,
                     f"/api/v1/flags/ returned {'an HTML page' if flags.is_html else 'HTTP 404'} instead of JSON.",
                     "Your reverse proxy or URL is pointing SDKs at the dashboard. SDK `api`/`apiUrl` must end in "
                     "`/api/v1/` and reach the API container.", f"{DOCS}/deployment-self-hosting"))
    else:
        out.append(R("api.path", "API", "SDK endpoint /api/v1/ is served", PASS,
                     f"{ctx.api_url}/api/v1/ — use this as the `api` URL in your SDKs."))

    ready = ctx.get("/health/readiness/")
    checks = fapi.parse_readiness(ready.text)
    bad = {k: v for k, v in checks.items() if v.lower() != "working"}
    if ready.status == 200 and checks and not bad:
        out.append(R("api.readiness", "API", "Readiness checks", PASS, ", ".join(f"{k}: {v}" for k, v in checks.items())))
    elif ready.status in (200, 500) and checks:
        out.append(R("api.readiness", "API", "Readiness checks", FAIL, ", ".join(f"{k}: {v}" for k, v in bad.items()),
                     "A failing DatabaseBackend means the API can't reach Postgres; failing MigrationsHealthCheck "
                     "means migrations are pending — run `docker compose up -d` so the migrate service runs."))
    else:
        out.append(R("api.readiness", "API", "Readiness checks", WARN, f"Unexpected readiness response (HTTP {ready.status})."))

    v = ctx.get("/version/")
    info = v.json if isinstance(v.json, dict) else {}
    ctx.cache["version"] = info
    if info:
        out.append(R("api.version", "API", "Running version", INFO,
                     f"Flagsmith {info.get('image_tag', '?')} (enterprise={info.get('is_enterprise')}, "
                     f"experimentation={info.get('experimentation_enabled')})"))
        sh = info.get("self_hosted_data") or {}
        if sh.get("has_users") is False:
            out.append(R("security.admin", "Security", "Admin account created", FAIL,
                         "No users exist yet — whoever opens the dashboard first can claim this instance.",
                         f"Create the admin now: open {ctx.api_url}/api/v1/users/config/init/ (or sign up in the dashboard) "
                         "and then set PREVENT_SIGNUP=true.", f"{DOCS}/deployment-self-hosting"))
        elif sh:
            out.append(R("security.admin", "Security", "Admin account created", PASS, "At least one user exists."))
        if info.get("has_email_provider") is False:
            out.append(R("config.email", "Configuration", "Email is configured", WARN,
                         "No email provider: invites and password resets will silently not be sent.",
                         "Set EMAIL_BACKEND, EMAIL_HOST, EMAIL_HOST_USER, EMAIL_HOST_PASSWORD and SENDER_EMAIL "
                         "on the API and task processor.",
                         f"{DOCS}/deployment-self-hosting/core-configuration/email"))
        else:
            out.append(R("config.email", "Configuration", "Email is configured", PASS, "An email provider is set."))
    return out


# --------------------------------------------------------------------------- keys
@check("Keys")
def check_keys(ctx: Context):
    out = []
    for key in ctx.keys:
        kind = fapi.classify_key(key)
        short = key[:4] + "…" + key[-4:] if len(key) > 10 else key
        if kind in ("admin", "token"):
            out.append(R(f"key.{short}", "Keys", f"Key {short}", FAIL,
                         f"This is an {'organisation API key' if kind == 'admin' else 'user auth token'}, not an environment key.",
                         "SDKs need an environment key: the client-side key (Environment settings → Keys) for "
                         "browsers/mobile, or a server-side key (ser.…) for local evaluation on servers."))
            continue
        h = {"X-Environment-Key": key}
        flags = ctx.get("/api/v1/flags/", h)
        doc = ctx.get("/api/v1/environment-document/", h)
        if flags.status == 200:
            n = len(flags.json) if isinstance(flags.json, list) else "?"
            if kind == "server":
                out.append(R(f"key.{short}", "Keys", f"Key {short}", PASS,
                             f"Server-side key — valid. Remote evaluation OK ({n} flags), "
                             f"local evaluation {'OK' if doc.status == 200 else f'FAILED (HTTP {doc.status})'}.",
                             "Keep server-side keys secret: never ship them in browser or mobile code."))
            else:
                out.append(R(f"key.{short}", "Keys", f"Key {short}", PASS if doc.status != 200 else WARN,
                             f"Client-side key — valid, returns {n} flags. Local evaluation will NOT work with it "
                             f"(environment-document → HTTP {doc.status}).",
                             "If a server SDK with enable_local_evaluation=True gets 403s, create a server-side key "
                             "(Environment settings → Keys) and use that instead."))
            continue
        # not valid here — was it made on Flagsmith Cloud instead?
        cloud = None if ctx.offline else fapi.http("GET", fapi.SAAS_API + "/flags/", headers=h, timeout=6)
        if cloud and cloud.status == 200:
            out.append(R(f"key.{short}", "Keys", f"Key {short}", FAIL,
                         "This key belongs to Flagsmith Cloud (edge.api.flagsmith.com), not to this self-hosted instance.",
                         f"Either point the SDK's api URL at Flagsmith Cloud, or copy the key from YOUR dashboard at "
                         f"{ctx.api_url}. Self-hosted SDKs need `api: '{ctx.api_url}/api/v1/'`."))
        else:
            out.append(R(f"key.{short}", "Keys", f"Key {short}", FAIL,
                         f"Rejected by this instance (HTTP {flags.status or flags.error}). "
                         f"{'Looks like a server-side key' if kind == 'server' else 'Looks like a client-side key'}, "
                         "but no environment here owns it.",
                         "Copy the key again from Environment settings → Keys. If you restored a backup or reset the "
                         "database, keys from before that no longer exist."))
    return out


# --------------------------------------------------------------------------- task processor
@check("Task processor")
def check_processor(ctx: Context):
    if not ctx.docker_ok or ctx.stack_error:
        return []
    stack = ctx.stack
    env = stack.flagsmith_env
    method = env.get("TASK_RUN_METHOD", "SEPARATE_THREAD")
    out = []
    has_proc = stack.by_role("processor") is not None
    if method == "TASK_PROCESSOR" and not has_proc:
        return [R("processor.defined", "Task processor", "Task processor service", FAIL,
                  "TASK_RUN_METHOD=TASK_PROCESSOR but no service runs `run-task-processor`. Tasks (audit logs, "
                  "webhooks, environment updates) will queue forever.",
                  "Add a flagsmith-task-processor service (see `smithy init`) or set TASK_RUN_METHOD=SEPARATE_THREAD.",
                  f"{DOCS}/deployment-self-hosting/core-configuration/task-processor")]
    if method != "TASK_PROCESSOR":
        out.append(R("processor.mode", "Task processor", "Task processing mode", INFO,
                     f"TASK_RUN_METHOD={method}: tasks run inside the API process.",
                     "For production, run a separate task processor (TASK_RUN_METHOD=TASK_PROCESSOR)."))
        return out
    try:
        rows = stack.psql(
            "select count(*) filter (where not completed and num_failures < 3 and (scheduled_for is null or scheduled_for < now() - interval '2 minutes')),"
            " count(*) filter (where not completed and num_failures >= 3),"
            " coalesce(extract(epoch from now() - min(scheduled_for) filter (where not completed and num_failures < 3)),0)::int,"
            " count(*) filter (where completed and created_at > now() - interval '1 hour')"
            " from task_processor_task;")
        backlog, failed, oldest, recent = (int(x) for x in rows.split("\t"))
    except (ComposeError, ValueError) as e:
        return [R("processor.backlog", "Task processor", "Task queue", SKIP, f"Could not read the task queue: {e}")]
    if backlog > 50 or (backlog and oldest > 600):
        out.append(R("processor.backlog", "Task processor", "Task queue is draining", FAIL,
                     f"{backlog} overdue tasks, oldest waiting {oldest // 60} min. Audit logs, webhooks and "
                     "environment updates (what SDKs read) are delayed — this is the classic 'flag values aren't updating'.",
                     "Check the processor: `docker compose logs --tail 100 flagsmith-task-processor`. Restart it, and if it "
                     "keeps falling behind, raise TASK_PROCESSOR_NUM_THREADS or run more processor replicas."))
    elif backlog:
        out.append(R("processor.backlog", "Task processor", "Task queue is draining", WARN,
                     f"{backlog} tasks overdue by >2 min (oldest {oldest}s)."))
    else:
        out.append(R("processor.backlog", "Task processor", "Task queue is draining", PASS,
                     f"No overdue tasks; {recent} completed in the last hour."))
    if failed:
        out.append(R("processor.failed", "Task processor", "Failed tasks", WARN,
                     f"{failed} tasks failed 3 times and were abandoned.",
                     "List them: `docker compose exec postgres psql -U postgres -d flagsmith -c \"select task_identifier, "
                     "count(*) from task_processor_task where num_failures>=3 group by 1\"`"))
    try:
        rec = stack.psql("select count(*) filter (where num_consecutive_failures > 0 and not is_disabled),"
                         " coalesce(extract(epoch from now() - max(last_picked_at))::int, -1)"
                         " from task_processor_recurringtask;")
        rec_fail, since_pick = (int(x) for x in rec.split("\t"))
        if since_pick > 900:
            out.append(R("processor.alive", "Task processor", "Processor heartbeat", FAIL,
                         f"No recurring task picked up for {since_pick // 60} min — the processor looks stalled.",
                         "Restart it: `docker compose restart flagsmith-task-processor`."))
        elif since_pick >= 0:
            out.append(R("processor.alive", "Task processor", "Processor heartbeat", PASS,
                         f"Last recurring task picked {since_pick}s ago."))
        if rec_fail:
            out.append(R("processor.recurring", "Task processor", "Recurring tasks", WARN,
                         f"{rec_fail} recurring tasks are currently failing."))
    except (ComposeError, ValueError):
        pass
    return out


# --------------------------------------------------------------------------- database
@check("Database")
def check_database(ctx: Context):
    if not ctx.docker_ok or ctx.stack_error:
        return []
    out = []
    try:
        row = ctx.stack.psql("select current_setting('server_version_num')::int, "
                             "(select count(*) from pg_stat_activity), current_setting('max_connections')::int, "
                             "pg_database_size(current_database());")
        ver, conns, maxc, size = (int(x) for x in row.split("\t"))
    except (ComposeError, ValueError) as e:
        return [R("db.reachable", "Database", "Database reachable", SKIP if "external" in str(e) else FAIL, str(e))]
    major = ver // 10000
    out.append(R("db.reachable", "Database", "Database reachable", PASS,
                 f"PostgreSQL {major}, {size / 1024 / 1024:.1f} MB"))
    pct = conns / maxc * 100
    if pct >= 80:
        out.append(R("db.connections", "Database", "Connection pool headroom", FAIL if pct >= 95 else WARN,
                     f"{conns}/{maxc} connections in use ({pct:.0f}%). Near the limit the API returns 502/503s.",
                     "Lower gunicorn workers / threads, add PgBouncer, or raise max_connections."))
    else:
        out.append(R("db.connections", "Database", "Connection pool headroom", PASS, f"{conns}/{maxc} connections ({pct:.0f}%)."))
    if major < 13:
        out.append(R("db.version", "Database", "PostgreSQL version supported", WARN,
                     f"PostgreSQL {major} is end-of-life.", "Back up with `smithy backup`, then move to PostgreSQL 15+."))
    return out


# --------------------------------------------------------------------------- security / config
DEFAULT_SECRETS = {"secret", "changeme", "change-me", "password", "", "django-insecure"}


@check("Security")
def check_security(ctx: Context):
    if not ctx.docker_ok or ctx.stack_error:
        return []
    env, out = ctx.stack.flagsmith_env, []
    sk = env.get("DJANGO_SECRET_KEY", "")
    if sk.lower() in DEFAULT_SECRETS or len(sk) < 32:
        out.append(R("security.secret_key", "Security", "DJANGO_SECRET_KEY is unique", FAIL,
                     f"DJANGO_SECRET_KEY is {'the default' if sk.lower() in DEFAULT_SECRETS else 'too short'} "
                     f"({len(sk)} chars). Anyone who knows it can forge sessions and password-reset links.",
                     "Set a random 50+ character value (`smithy init` generates one into .env)."))
    else:
        out.append(R("security.secret_key", "Security", "DJANGO_SECRET_KEY is unique", PASS, f"{len(sk)} random-looking characters."))
    wh = env.get("WAREHOUSE_CREDENTIALS_SECRET")
    if wh is not None and wh.lower() in DEFAULT_SECRETS:
        out.append(R("security.warehouse", "Security", "WAREHOUSE_CREDENTIALS_SECRET is unique", WARN,
                     "Still the default value — it encrypts stored warehouse credentials.", "Set a random value."))
    db = ctx.stack.db_params()
    pg = ctx.stack.db_service()
    weak_db = (db.get("password") or "").lower() in DEFAULT_SECRETS
    exposed = pg.published_port(5432) if pg else None
    if weak_db and exposed:
        out.append(R("security.db_password", "Security", "Database password", FAIL,
                     f"Default database password AND Postgres is published on port {exposed[1]} — anyone on the network can log in.",
                     "Remove the postgres `ports:` mapping and set a strong POSTGRES_PASSWORD."))
    elif weak_db:
        out.append(R("security.db_password", "Security", "Database password", WARN,
                     "Database password is a default value (Postgres is not published, so risk is limited).",
                     "Use a random POSTGRES_PASSWORD (`smithy init` does this)."))
    else:
        out.append(R("security.db_password", "Security", "Database password", PASS, "Not a default value."))
    hosts = env.get("DJANGO_ALLOWED_HOSTS", "")
    if hosts.strip() == "*":
        out.append(R("security.allowed_hosts", "Security", "DJANGO_ALLOWED_HOSTS restricted", WARN,
                     "Set to '*' (accepts any Host header).", "Set it to your domain, e.g. flags.example.com."))
    if env.get("PREVENT_SIGNUP", "").lower() not in ("true", "1", "yes"):
        out.append(R("security.signup", "Security", "Public sign-up disabled", WARN,
                     "PREVENT_SIGNUP is not true — anyone who can reach the dashboard can create an account.",
                     "After creating your users, set PREVENT_SIGNUP=true."))
    else:
        out.append(R("security.signup", "Security", "Public sign-up disabled", PASS, "PREVENT_SIGNUP=true"))
    return out


@check("Version")
def check_version(ctx: Context):
    if not ctx.docker_ok or ctx.stack_error:
        return []
    tag = ctx.stack.flagsmith_tag or "?"
    running = (ctx.cache.get("version") or {}).get("image_tag")
    out = []
    if tag == "latest" or not fapi.parse_version(tag):
        out.append(R("version.pinned", "Version", "Image version pinned", WARN,
                     f"Image tag is '{tag}'. A routine `docker compose pull` can jump versions and run migrations "
                     "you can't roll back.",
                     f"Pin it: `smithy upgrade --pin{(' ' + running) if running else ''}` writes the exact version into your compose file."))
    else:
        out.append(R("version.pinned", "Version", "Image version pinned", PASS, f"flagsmith/flagsmith:{tag}"))
    if ctx.offline:
        return out
    latest = fapi.latest_release()
    current = running or tag
    if not latest:
        out.append(R("version.latest", "Version", "Up to date", SKIP, "Could not reach Docker Hub."))
    elif fapi.parse_version(current) and fapi.parse_version(current) < fapi.parse_version(latest):
        cv, lv = fapi.parse_version(current), fapi.parse_version(latest)
        behind = lv[1] - cv[1] if lv[0] == cv[0] else None
        out.append(R("version.latest", "Version", "Up to date", WARN,
                     f"Running {current}, latest is {latest}" + (f" ({behind} minor release{'s' if behind != 1 else ''} behind)." if behind else "."),
                     f"`smithy upgrade --to {latest}` backs up, upgrades, verifies, and rolls back if anything fails."))
    else:
        out.append(R("version.latest", "Version", "Up to date", PASS, f"Running {current} (latest {latest})."))
    return out


@check("Backups")
def check_backups(ctx: Context):
    from .backup import list_backups  # local import: avoid cycle
    if ctx.stack_error or not ctx.stack:
        return []
    d = ctx.backup_dir or (ctx.stack.dir / "backups")
    items = list_backups(d)
    if not items:
        return [R("backup.recent", "Backups", "Recent backup exists", WARN,
                  f"No Smithy backups in {d}. If the database is lost or a change goes wrong, there is no way back.",
                  "Run `smithy backup` now, and schedule it daily (cron / Task Scheduler).")]
    newest = items[0]
    age_h = (datetime.now(timezone.utc) - newest.created).total_seconds() / 3600
    status = PASS if age_h <= 26 else WARN
    return [R("backup.recent", "Backups", "Recent backup exists", status,
              f"Newest: {newest.path.name} ({age_h:.1f} h old, Flagsmith {newest.meta.get('flagsmith_version')}, "
              f"{len(items)} total).",
              "" if status == PASS else "Run `smithy backup` and schedule it daily.")]


# --------------------------------------------------------------------------- deep: end-to-end flag propagation
@check("End-to-end")
def check_propagation(ctx: Context):
    if not ctx.deep:
        return []
    if not ctx.admin_token:
        return [R("e2e.propagation", "End-to-end", "Flag change reaches SDKs", SKIP,
                  "Needs an admin token: pass --token (Organisation settings → API Keys) for the deep check.")]
    h = fapi.admin_headers(ctx.admin_token)
    base = ctx.api_url + "/api/v1"
    projects = fapi.http("GET", base + "/projects/", headers=h)
    if projects.status in (401, 403):
        return [R("e2e.propagation", "End-to-end", "Flag change reaches SDKs", FAIL,
                  f"Admin token rejected (HTTP {projects.status}).",
                  "Create an Organisation API key with admin rights in Organisation settings → API Keys.")]
    plist = projects.json if isinstance(projects.json, list) else (projects.json or {}).get("results", [])
    if not plist:
        return [R("e2e.propagation", "End-to-end", "Flag change reaches SDKs", SKIP, "No projects exist yet.")]
    pid = plist[0]["id"]
    envs = fapi.http("GET", f"{base}/environments/?project={pid}", headers=h).json or {}
    envs = envs.get("results", envs) if isinstance(envs, dict) else envs
    if not envs:
        return [R("e2e.propagation", "End-to-end", "Flag change reaches SDKs", SKIP, "Project has no environments.")]
    env_key = envs[0]["api_key"]
    name = f"smithy_probe_{uuid.uuid4().hex[:6]}"
    feat = fapi.http("POST", f"{base}/projects/{pid}/features/", headers=h,
                     json_body={"name": name, "default_enabled": False,
                                "description": "Temporary flag created by `smithy doctor --deep`; deleted automatically."})
    if feat.status not in (200, 201):
        return [R("e2e.propagation", "End-to-end", "Flag change reaches SDKs", FAIL, f"Could not create probe flag: HTTP {feat.status} {feat.text[:200]}")]
    fid = feat.json["id"]
    try:
        fs = fapi.http("GET", f"{base}/environments/{env_key}/featurestates/?feature={fid}", headers=h).json["results"][0]["id"]
        t0 = time.monotonic()
        fapi.http("PATCH", f"{base}/environments/{env_key}/featurestates/{fs}/", headers=h, json_body={"enabled": True})
        seen = None
        while time.monotonic() - t0 < 30:
            r = fapi.http("GET", base + "/flags/", headers={"X-Environment-Key": env_key})
            if isinstance(r.json, list) and any(f["feature"]["name"] == name and f["enabled"] for f in r.json):
                seen = time.monotonic() - t0
                break
            time.sleep(0.3)
        if seen is None:
            res = R("e2e.propagation", "End-to-end", "Flag change reaches SDKs", FAIL,
                    f"Toggled '{name}' ON in '{envs[0]['name']}' but SDK requests still saw OFF after 30 s.",
                    "Changes are not reaching SDKs. Check the task processor queue (above) and any cache or "
                    "Edge Proxy in front of the API (CACHE_FLAGS_SECONDS, proxy caching).")
        else:
            res = R("e2e.propagation", "End-to-end", "Flag change reaches SDKs", PASS if seen < 5 else WARN,
                    f"Created a probe flag, toggled it ON in '{envs[0]['name']}', SDK endpoint saw the change in {seen:.2f} s. "
                    "If your app still shows old values, the delay is in the SDK (polling interval / cache), not the server.")
    finally:
        fapi.http("DELETE", f"{base}/projects/{pid}/features/{fid}/", headers=h)
    return [res]


# --------------------------------------------------------------------------- runner
def run_all(ctx: Context, only: Optional[set] = None) -> list[Result]:
    results: list[Result] = []
    needs_docker = {"task processor", "database", "security", "version", "backups"}
    if only and "containers" not in only and (only & needs_docker):
        # other categories depend on knowing whether Docker answers, even when its checks aren't shown
        ctx.docker_ok, _ = docker_available()
        if ctx.docker_ok and ctx.stack and not ctx.stack_error:
            try:
                ctx.stack.services
            except ComposeError as e:
                ctx.stack_error = str(e)
    if only and ({"security", "version"} & only) and "api" not in only:
        v = ctx.get("/version/")
        ctx.cache["version"] = v.json if isinstance(v.json, dict) else {}
    known = {c.lower() for c, _ in CHECKS}
    if only and not only & known:
        return [R("doctor.only", "Doctor", "Categories", FAIL, f"Unknown category: {', '.join(sorted(only))}.",
                  f"Choose from: {', '.join(sorted(known))}.")]
    for category, fn in CHECKS:
        if only and category.lower() not in only:
            continue
        try:
            results.extend(fn(ctx))
        except Exception as e:  # a broken check must never crash the report
            results.append(R(f"{fn.__name__}.error", category, fn.__name__, SKIP, f"Check crashed: {e!r}"))
    return results


def summary(results: list[Result]) -> dict:
    s = {k: 0 for k in (PASS, WARN, FAIL, SKIP, INFO)}
    for r in results:
        s[r.status] += 1
    s["healthy"] = s[FAIL] == 0 and (s[PASS] + s[WARN] + s[INFO]) > 0
    return s
