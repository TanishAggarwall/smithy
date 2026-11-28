# The problems Smithy solves, and where they come from

Before writing code we looked for real, recurring pain from people running Flagsmith themselves. Each Smithy feature maps to one of these.

| # | Problem | Evidence | Smithy feature |
|---|---|---|---|
| 1 | SDK setup errors: 403s, 404s, 502s, timeouts, "flag values aren't updating" | Flagsmith issue [#7205](https://github.com/Flagsmith/flagsmith/issues/7205) lists these as common recurring questions, with causes like using the wrong key type for an endpoint, a wrong base URL, and (self-hosted) DB connection pool or task processor backlog. | `doctor` API, Keys, Task processor and Database checks; `--deep` propagation probe |
| 2 | No backup guidance | A two-year Flagsmith user on AWS Marketplace: "I haven't found official guides on how to backup flagsmith data". | `backup`, `backups`, `restore` with verification and auto-rollback; `schedule` |
| 3 | Upgrades are risky and undocumented | A competitor's review of self-hosting Flagsmith notes the Kubernetes/OpenShift docs have a single upgrade note and no fuller self-hosted upgrade runbook. Flagsmith migrations only go forward. | `upgrade` (preflight → backup → pin → migrate → verify → rollback), `upgrade --pin` |
| 4 | Unsafe quick-start defaults reach production | The upstream `docker-compose.yml` sets `DJANGO_SECRET_KEY: secret`, `POSTGRES_PASSWORD: password`, `DJANGO_ALLOWED_HOSTS: '*'` and uses `:latest`, with comments saying "Change this in production". | `doctor` Security and Version checks; `init` hardened template |
| 5 | Unclaimed instances | A fresh install shows "your installation is unsecure. Please create the admin user" at `/api/v1/users/config/init/`, and `/version/` reports `has_users: false`. | `doctor` "Admin account created" check |
| 6 | Silent email failures | `/version/` reports `has_email_provider: false`; invites and password resets then quietly never arrive. | `doctor` "Email is configured" check |

## What we deliberately did not build

Flagsmith's paid tiers include change requests, flag scheduling, RBAC, audit-log retention and stale-flag detection. Smithy doesn't recreate any of them. It covers *operating* the open-source server (health, backups, upgrades, configuration), which none of the tiers handles for self-hosters.
