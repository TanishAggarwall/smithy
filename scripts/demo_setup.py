"""One-shot demo setup: a hardened self-hosted Flagsmith with an admin, a project, keys and the demo-shop flags.

    python scripts/demo_setup.py                    # creates ./demo-stack on Flagsmith 2.294.0, port 8000
    python scripts/demo_setup.py --version 2.295.2 --port 8100 --dir other-stack

Starts on an older version on purpose, so `smithy upgrade` has something real to do in a demo.
Writes everything you need (login, keys, URLs) to <dir>/demo-credentials.txt (git-ignored).
"""
import argparse
import secrets
import subprocess
import sys
import time
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from smithy.init_cmd import init  # noqa: E402

FLAGS = [
    {"name": "holiday_banner", "default_enabled": True, "initial_value": "Diwali sale: 20% off every blend"},
    {"name": "new_checkout", "default_enabled": False},
    {"name": "dark_mode", "default_enabled": False},
    {"name": "free_shipping_threshold", "default_enabled": True, "initial_value": "999"},
]


def step(msg):
    print(f"\n==> {msg}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default="demo-stack")
    ap.add_argument("--version", default="2.294.0")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--email", default="admin@example.com")
    a = ap.parse_args()
    d = Path(a.dir).resolve()

    step(f"Creating a hardened Flagsmith {a.version} stack in {d}")
    if (d / "docker-compose.yml").exists():
        print("   (already exists, reusing it)")
    else:
        init(d, version=a.version, port=a.port)

    step("Starting it with docker compose (first start takes ~1 minute)")
    r = subprocess.run(["docker", "compose", "up", "-d"], cwd=d)
    if r.returncode:
        sys.exit("docker compose up failed. Is Docker Desktop running?")
    base = f"http://localhost:{a.port}"          # shown to the user
    fast = f"http://127.0.0.1:{a.port}"          # used for requests: avoids Windows' slow IPv6-first localhost
    for i in range(120):
        try:
            if requests.get(fast + "/health/liveness/", timeout=3).status_code == 200:
                break
        except requests.RequestException:
            pass
        time.sleep(2)
    else:
        sys.exit("Flagsmith did not come up in 4 minutes — run `smithy doctor` in the stack folder.")
    api = fast + "/api/v1"
    shown_api = base + "/api/v1"
    J = {"Content-Type": "application/json"}

    creds = d / "demo-credentials.txt"
    if creds.exists():
        print(creds.read_text(encoding="utf-8"))
        return

    step("Creating the admin user")
    password = "Demo-" + secrets.token_urlsafe(9)
    r = requests.post(api + "/auth/users/", headers=J, json={
        "email": a.email, "password": password, "re_password": password, "first_name": "Demo", "last_name": "Admin"})
    if r.status_code not in (200, 201):
        sys.exit(f"Could not create the admin user: {r.status_code} {r.text[:300]}")
    H = {**J, "Authorization": f"Token {r.json()['key']}"}

    step("Creating organisation, project, environments and an admin API key")
    org = requests.post(api + "/organisations/", headers=H, json={"name": "Kettle & Leaf"}).json()["id"]
    proj = requests.post(api + "/projects/", headers=H, json={"name": "Demo Shop", "organisation": org}).json()["id"]
    prod = requests.post(api + "/environments/", headers=H, json={"name": "Production", "project": proj}).json()
    requests.post(api + "/environments/", headers=H, json={"name": "Development", "project": proj})
    server_key = requests.post(api + f"/environments/{prod['api_key']}/api-keys/", headers=H,
                               json={"name": "backend"}).json()["key"]
    admin_key = requests.post(api + f"/organisations/{org}/master-api-keys/", headers=H,
                              json={"name": "smithy", "is_admin": True}).json()["key"]

    step("Adding the demo shop's flags")
    for f in FLAGS:
        requests.post(api + f"/projects/{proj}/features/", headers=H, json=f).raise_for_status()
        print("   +", f["name"])

    text = f"""Flagsmith demo stack ({a.version}) - keep this file private
Dashboard:              {base}
Login:                  {a.email}
Password:               {password}
Client-side env key:    {prod['api_key']}      (Production — for the shop / browsers)
Server-side env key:    {server_key}
Organisation API key:   {admin_key}      (for smithy doctor --deep and seed scripts)
SDK api URL:            {shown_api}/

Try:
  cd {d}
  smithy doctor -k {prod['api_key']}
  smithy doctor --deep --token {admin_key}
  smithy backup
  smithy upgrade --check
  smithy dashboard
Demo shop (from the smithy folder):
  cd examples/demo-shop && python -m http.server 5500
  open http://localhost:5500/index.html?key={prod['api_key']}&api={shown_api}/
"""
    creds.write_text(text, encoding="utf-8")
    gi = d / ".gitignore"
    gi.write_text(gi.read_text(encoding="utf-8") + "demo-credentials.txt\n")
    step(f"Done. Saved to {creds}")
    print(text)


if __name__ == "__main__":
    main()
