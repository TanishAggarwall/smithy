"""End-to-end tests against a REAL self-hosted Flagsmith started with docker compose.

    SMITHY_E2E_DIR=/path/to/folder-with-compose  SMITHY_E2E_ADMIN=<org api key> \
    SMITHY_E2E_ENV_KEY=<client env key>  pytest tests/test_e2e.py -v

Skipped automatically when SMITHY_E2E_DIR is not set.
"""
import json
import os
import subprocess
import sys
import time
import uuid

import pytest
import requests

DIR = os.environ.get("SMITHY_E2E_DIR")
ADMIN = os.environ.get("SMITHY_E2E_ADMIN")
ENV_KEY = os.environ.get("SMITHY_E2E_ENV_KEY")
pytestmark = pytest.mark.skipif(not DIR, reason="set SMITHY_E2E_DIR to run end-to-end tests")


def smithy(*args, check=False):
    r = subprocess.run([sys.executable, "-m", "smithy", *args], cwd=DIR, capture_output=True, text=True, timeout=900)
    if check:
        assert r.returncode == 0, r.stdout + r.stderr
    return r


@pytest.fixture(scope="module")
def stack():
    from smithy.compose import Stack, find_compose_file
    return Stack(find_compose_file(DIR))


@pytest.fixture(autouse=True)
def healthy_before_each_test(stack):
    """Restores and container stops restart Flagsmith; never start a test mid-restart."""
    from smithy.backup import wait_healthy
    assert wait_healthy(stack, timeout=180), "Flagsmith is not healthy before the test"


def api(stack):
    return stack.api_url() + "/api/v1"


def flag_names(stack):
    r = requests.get(api(stack) + "/flags/", headers={"X-Environment-Key": ENV_KEY}, timeout=10)
    assert r.status_code == 200, (r.status_code, r.text[:300])
    return sorted(f["feature"]["name"] for f in r.json())


def test_doctor_json_is_valid_and_complete():
    r = smithy("doctor", "--json", "--offline")
    data = json.loads(r.stdout)
    cats = {x["category"] for x in data["results"]}
    assert {"Containers", "API", "Task processor", "Database", "Security", "Version", "Backups"} <= cats
    assert r.returncode == (1 if data["summary"]["fail"] else 0)


def test_doctor_deep_probe_cleans_up_after_itself(stack):
    if not ADMIN:
        pytest.skip("needs SMITHY_E2E_ADMIN")
    h = {"Authorization": f"Api-Key {ADMIN}"}
    before = requests.get(api(stack) + "/projects/1/features/", headers=h).json()["count"]
    r = smithy("doctor", "--json", "--offline", "--deep", "--token", ADMIN, "--only", "end-to-end")
    res = json.loads(r.stdout)["results"][0]
    assert res["status"] == "pass", res
    assert requests.get(api(stack) + "/projects/1/features/", headers=h).json()["count"] == before


def test_doctor_detects_stopped_task_processor(stack):
    proc = stack.by_role("processor").name
    stack.run("stop", proc, check=True)
    try:
        r = smithy("doctor", "--json", "--offline", "--only", "containers")
        res = {x["id"]: x for x in json.loads(r.stdout)["results"]}
        assert res[f"container.{proc}"]["status"] == "fail"
        assert r.returncode == 1
    finally:
        stack.run("start", proc, check=True)


def test_backup_then_restore_brings_deleted_flag_back(stack):
    if not (ADMIN and ENV_KEY):
        pytest.skip("needs SMITHY_E2E_ADMIN and SMITHY_E2E_ENV_KEY")
    h = {"Authorization": f"Api-Key {ADMIN}", "Content-Type": "application/json"}
    name = "e2e_" + uuid.uuid4().hex[:6]
    fid = requests.post(api(stack) + "/projects/1/features/", headers=h, json={"name": name}).json()["id"]
    assert name in flag_names(stack)
    out = json.loads(smithy("backup", "--json", "--label", "e2e", check=True).stdout)
    requests.delete(api(stack) + f"/projects/1/features/{fid}/", headers=h)
    assert name not in flag_names(stack)
    smithy("restore", out["file"], "--yes", check=True)
    assert name in flag_names(stack)
    requests.delete(api(stack) + f"/projects/1/features/{fid}/", headers=h)


def test_restore_refuses_corrupted_backup_and_changes_nothing(stack, tmp_path):
    out = json.loads(smithy("backup", "--json", "--label", "corrupt-src", check=True).stdout)
    before = flag_names(stack) if ENV_KEY else None
    dump = stack.dir / "backups" / out["file"]
    original = dump.read_bytes()
    dump.write_bytes(original[: len(original) // 2])
    try:
        r = smithy("restore", out["file"], "--yes")
        assert r.returncode == 1 and "Nothing was changed" in r.stdout
        if ENV_KEY:
            assert flag_names(stack) == before
    finally:
        dump.write_bytes(original)


def test_dashboard_requires_token_and_local_host():
    port = 18787
    p = subprocess.Popen([sys.executable, "-m", "smithy", "dashboard", "--no-browser", "--port", str(port)], cwd=DIR,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        page = None
        for _ in range(100):
            try:
                page = requests.get(f"http://127.0.0.1:{port}/", timeout=1)
                break
            except requests.ConnectionError:
                time.sleep(0.2)
        assert page is not None, "dashboard did not start"
        token = page.text.split('TOKEN = "')[1].split('"')[0]
        assert requests.get(f"http://127.0.0.1:{port}/api/backups").status_code == 403
        assert requests.get(f"http://127.0.0.1:{port}/", headers={"Host": "evil.example"}).status_code == 403
        assert requests.post(f"http://127.0.0.1:{port}/api/backup", headers={"Origin": "http://evil.example"}).status_code == 403
        ok = requests.get(f"http://127.0.0.1:{port}/api/backups", headers={"X-Smithy-Token": token})
        assert ok.status_code == 200 and isinstance(ok.json(), list)
    finally:
        p.terminate()
