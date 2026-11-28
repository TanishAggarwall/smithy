"""Create the demo shop's flags in your self-hosted Flagsmith.

    python seed.py --api http://localhost:8000 --token <Organisation API key>

Creates (if missing) an organisation/project/environment called "Demo Shop" and four flags,
then prints the client-side environment key to open the shop with.
"""
import argparse
import sys

import requests

FLAGS = [
    {"name": "holiday_banner", "default_enabled": True, "initial_value": "Diwali sale: 20% off every blend",
     "description": "Banner across the top of the shop"},
    {"name": "new_checkout", "default_enabled": False, "description": "1-click checkout button"},
    {"name": "dark_mode", "default_enabled": False, "description": "Dark theme"},
    {"name": "free_shipping_threshold", "default_enabled": True, "initial_value": "999",
     "description": "Order value (₹) above which shipping is free"},
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", default="http://localhost:8000")
    ap.add_argument("--token", required=True, help="Organisation API key (Organisation settings → API Keys)")
    a = ap.parse_args()
    base = a.api.rstrip("/").removesuffix("/api/v1") + "/api/v1"
    scheme = "Api-Key" if "." in a.token else "Token"
    s = requests.Session()
    s.headers.update({"Authorization": f"{scheme} {a.token}", "Content-Type": "application/json"})

    def get(path):
        r = s.get(base + path, timeout=15)
        r.raise_for_status()
        d = r.json()
        return d["results"] if isinstance(d, dict) and "results" in d else d

    orgs = get("/organisations/")
    if not orgs:
        sys.exit("No organisation found — create one in the dashboard first.")
    org = orgs[0]["id"]
    project = next((p for p in get("/projects/") if p["name"] == "Demo Shop"), None)
    if not project:
        project = s.post(base + "/projects/", json={"name": "Demo Shop", "organisation": org}).json()
        print(f"created project Demo Shop (#{project['id']})")
    envs = get(f"/environments/?project={project['id']}")
    env = next((e for e in envs if e["name"] == "Production"), None)
    if not env:
        env = s.post(base + "/environments/", json={"name": "Production", "project": project["id"]}).json()
        print("created environment Production")
    existing = {f["name"] for f in get(f"/projects/{project['id']}/features/")}
    for flag in FLAGS:
        if flag["name"] in existing:
            print(f"  = {flag['name']} (exists)")
            continue
        r = s.post(base + f"/projects/{project['id']}/features/", json=flag)
        r.raise_for_status()
        print(f"  + {flag['name']}")
    print(f"\nClient-side environment key: {env['api_key']}")
    print(f"Open the shop: index.html?key={env['api_key']}&api={base}/")


if __name__ == "__main__":
    main()
