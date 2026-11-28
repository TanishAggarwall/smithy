# Smithy

**Doctor, backups and safe upgrades for self-hosted Flagsmith.**

Running [Flagsmith](https://github.com/Flagsmith/flagsmith) yourself takes one `docker compose up`. Keeping it healthy is where people get stuck: keys that return 403, flag changes that "don't update", a task processor that silently stopped, the default secret key still in production, no backups, and upgrades you can't undo.

Smithy is a small, open-source CLI and local dashboard that finds those problems, explains each one in plain English with the exact fix, and makes backups and upgrades safe.

```
pip install git+https://github.com/TanishAggarwall/smithy
cd folder-with-your-flagsmith-docker-compose
smithy doctor
```

![smithy doctor output](docs/img/doctor.png)

---

## What it does

| Command | What happens |
|---|---|
| `smithy doctor` | 25+ checks across containers, API, SDK keys, task processor, database, security, version and backups. Every problem comes with a fix. Exit code 1 on failures, `--json` for CI. |
| `smithy doctor -k <key>` | Tells you what kind of key it is (client, server `ser.…`, org API key, Flagsmith Cloud key) and whether it works against **this** instance, including whether local evaluation will work. |
| `smithy doctor --deep --token <org key>` | End-to-end proof: creates a temporary flag, toggles it, measures how long until the SDK endpoint sees the change, then deletes it. |
| `smithy backup` | Verified `pg_dump` with a metadata file (Flagsmith version, row counts, sha256). `--keep N` rotates old ones. |
| `smithy restore [file\|latest]` | Checks the checksum and the archive first, takes a **safety backup**, restores, compares row counts, restarts, and waits for healthy. If anything fails halfway, it reloads the safety backup automatically. |
| `smithy upgrade` | Preflight checks → backup → pin exact version → pull → migrate → verify. If anything fails, it **rolls back the image *and* the database** (Flagsmith migrations only go forward). Refuses downgrades. |
| `smithy upgrade --pin` | Replaces `:latest` with the exact version you're running, so a stray `docker compose pull` can't upgrade you by surprise. |
| `smithy init` | Generates a hardened `docker-compose.yml` + `.env`: random secrets, pinned version, database not exposed, healthchecks, separate task processor. |
| `smithy schedule` | Prints the cron / Windows Task Scheduler line for daily backups. |
| `smithy dashboard` | Everything above in a local web page (127.0.0.1 only, per-session token). |

![Smithy dashboard](docs/img/dashboard.png)

## Why this exists

These are real, recurring problems that people self-hosting Flagsmith run into. Sources are in [docs/PROBLEMS.md](docs/PROBLEMS.md).

- Flagsmith's own issue tracker lists recurring support questions: *"502 errors"*, *"My API key returns 403"*, *"SDK initialization times out"*, *"Flag values aren't updating"* ([#7205](https://github.com/Flagsmith/flagsmith/issues/7205)). Smithy diagnoses every one of them.
- A long-time user reviewing Flagsmith: *"I haven't found official guides on how to backup flagsmith data"*. Smithy makes backup and restore one command each.
- The upstream quick-start compose file ships with `DJANGO_SECRET_KEY: secret`, password `password` and the `:latest` tag. That's fine for trying it out, risky if it quietly becomes production. Smithy flags each one, and `smithy init` generates safe values.
- Upgrades run database migrations that can't be reversed, and there is no self-hosted upgrade runbook. `smithy upgrade` is that runbook, automated, with a tested rollback.

## How Smithy uses Flagsmith

Smithy is built entirely on top of open-source, self-hosted Flagsmith. It doesn't patch it or copy its features.

- **Health & version endpoints:** `/health/liveness/`, `/health/readiness/` (parsed per check), `/version/` (running version, admin bootstrap state, email provider).
- **SDK endpoints, called exactly as an SDK would:** `/api/v1/flags/` and `/api/v1/environment-document/` with `X-Environment-Key`, to classify keys and catch the client-vs-server-key mistake behind local-evaluation 403s.
- **Admin API (with your org API key):** creates a probe feature, toggles its feature state, times propagation, deletes it (`--deep`).
- **Flagsmith's own database and task processor:** queue backlog, abandoned tasks and processor heartbeat (`task_processor_*` tables), connection headroom, plus live row counts of organisations, projects, environments, features, segments and identities for backup verification.
- **Flagsmith's Docker deployment:** reads the resolved `docker compose config` to find the API, task processor, migrate and Postgres services, pins `flagsmith/flagsmith` image tags, and drives the migrate → serve startup order during restores and upgrades.
- **The demo shop** ([examples/demo-shop](examples/demo-shop)) uses the official Flagsmith JavaScript SDK against the self-hosted instance (live polling, default flags as a fallback). It shows what an outage looks like from the app side, and points to `smithy doctor`.

![Demo shop: live flags vs. Flagsmith down](docs/img/demo-shop.png)

## Install

Needs Python 3.9+ and Docker with Compose v2, on Windows, macOS or Linux.

```bash
pip install git+https://github.com/TanishAggarwall/smithy
# or, from a clone:
pip install -e .
```

## Quick start

**Already running Flagsmith with docker compose?**

```bash
cd path/to/your/flagsmith          # the folder with docker-compose.yml
smithy doctor                      # what's wrong, and how to fix it
smithy backup                      # take your first backup
smithy upgrade --pin               # stop :latest from surprising you
smithy upgrade --check             # is there a newer version?
smithy dashboard                   # the same, in your browser
```

**Starting fresh?**

```bash
smithy init my-flagsmith           # hardened compose + .env with random secrets
cd my-flagsmith
docker compose up -d
# open http://localhost:8000, create your admin user, then:
smithy doctor
```

**Debugging an app that gets 403s or stale flags?**

```bash
smithy doctor -k <the key your app uses> --deep --token <organisation API key>
```

**In CI / monitoring:**

```bash
smithy doctor --json --offline --strict > health.json   # exit code 1 on any problem
```

## The checks

| Category | Check | Catches |
|---|---|---|
| Containers | Docker running, compose file valid, each service running/healthy, migrations exited 0 | crashed or restarting containers, failed migrations |
| API | reachable, `/api/v1/` serves JSON (not the dashboard HTML), readiness checks, version | wrong SDK URL / proxy path, DB or migration problems |
| Keys | key type, valid on this instance, local evaluation possible, Flagsmith Cloud key | the 403 family of SDK problems |
| Task processor | overdue tasks, abandoned tasks, heartbeat, processor service present | "flag values aren't updating", webhooks/audit log delays |
| Database | reachable, connection headroom, PostgreSQL version | 502/503s from exhausted connections |
| Security | secret key, warehouse secret, DB password (and if exposed), allowed hosts, public sign-up, admin created | upstream defaults left in production, unclaimed instance |
| Configuration | email provider | invites/password resets silently not sent |
| Version | pinned tag, behind latest release | surprise upgrades, falling behind |
| Backups | recent verified backup | no way back after a mistake |
| End-to-end (`--deep`) | flag toggle reaches the SDK endpoint, timed | proof that changes propagate |

## Testing

38 automated tests (32 unit + 6 end-to-end against a real Flagsmith in Docker), plus 17 "break it on purpose" scenarios, including a real 2.294.0 → 2.295.2 upgrade and a forced failure after migrations that Smithy rolled back, and a run on a fresh Windows laptop. Full matrix and results: [docs/TESTING.md](docs/TESTING.md).

```bash
pip install -e '.[test]'
pytest tests/test_unit.py                                  # no Docker needed
SMITHY_E2E_DIR=/path/to/flagsmith SMITHY_E2E_ADMIN=<org key> SMITHY_E2E_ENV_KEY=<client key> pytest tests/
```

## Safety notes

- `restore` and `upgrade` ask for confirmation (or `--yes`) and always take a backup first. Safety backups are never pruned by `--keep`.
- Backups contain your whole Flagsmith database (including identities and traits). Keep the `backups/` folder private. `smithy init` adds it to `.gitignore`.
- The dashboard binds to `127.0.0.1`, rejects other `Host` headers, and needs a per-session token for every API call.
- Smithy only works on Postgres that runs inside the same compose stack. For managed databases (RDS, Cloud SQL) the API, key and security checks still work, while backups should use your provider's snapshots.

## License

BSD-3-Clause, the same license as Flagsmith. Built for *Toggle Wars: The Flagsmith Experimentation Hackathon* (WeMakeDevs, Nov 2026), Track 3: Build on Open Source Flagsmith.
