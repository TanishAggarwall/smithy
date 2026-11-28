"""Fast unit tests — no Docker or network needed."""
import json
from pathlib import Path

import pytest

from smithy import checks, flagsmith_api as fapi
from smithy.backup import BackupInfo, list_backups, prune, resolve_backup
from smithy.compose import Service, Stack
from smithy.init_cmd import init, rand
from smithy.upgrade import IMAGE_LINE, set_version

READINESS_HTML = """<table><tbody>
<tr><td class="icons"><span>&#9989;</span></td><td>DatabaseBackend</td><td><p>working</p></td><td class="align-right">0.0198 seconds</td></tr>
<tr><td class="icons"><span>&#10060;</span></td><td>MigrationsHealthCheck</td><td><p>unavailable: 3 unapplied</p></td><td class="align-right">0.08 seconds</td></tr>
</tbody></table>"""


# ---------------------------------------------------------------- flagsmith_api
@pytest.mark.parametrize("url,expected", [
    ("http://localhost:8000", "http://localhost:8000"),
    ("http://localhost:8000/", "http://localhost:8000"),
    ("http://localhost:8000/api/v1/", "http://localhost:8000"),
    ("https://flags.example.com/api/v1", "https://flags.example.com"),
    ("  http://x:1/  ", "http://x:1"),
])
def test_normalise_base(url, expected):
    assert fapi.normalise_base(url) == expected


@pytest.mark.parametrize("key,kind", [
    ("ser.7F5TQsQnxvxBAW9YmW2Y69", "server"),
    ("LDPY7wntbYXFzu2VPfX4om", "client"),
    ("5AzngPAy.guyrKLWYPgWjOafYkqu6j0MaVTD0eQeE", "admin"),
    ("45e5ac02527ad369a060541a1eff8772d3b5036c", "token"),
])
def test_classify_key(key, kind):
    assert fapi.classify_key(key) == kind


def test_admin_headers_scheme():
    assert fapi.admin_headers("5AzngPAy.guyrKLWYPgWjOafYkqu6j0MaVTD0eQeE")["Authorization"].startswith("Api-Key ")
    assert fapi.admin_headers("45e5ac02527ad369a060541a1eff8772d3b5036c")["Authorization"].startswith("Token ")


def test_parse_version():
    assert fapi.parse_version("2.295.2") == (2, 295, 2)
    assert fapi.parse_version("v2.10.0") == (2, 10, 0)
    assert fapi.parse_version("latest") is None
    assert fapi.parse_version("2.295") is None
    assert fapi.parse_version("2.9.0") < fapi.parse_version("2.10.0")  # numeric, not string, ordering


def test_parse_readiness():
    assert fapi.parse_readiness(READINESS_HTML) == {
        "DatabaseBackend": "working", "MigrationsHealthCheck": "unavailable: 3 unapplied"}
    assert fapi.parse_readiness("") == {}


# ---------------------------------------------------------------- compose model
def test_service_roles_and_tags():
    api = Service("flagsmith", "docker.flagsmith.com/flagsmith/flagsmith:2.295.2", ["serve"],
                  ports=[{"target": 8000, "published": "8000"}])
    proc = Service("p", "flagsmith/flagsmith", ["run-task-processor"])
    mig = Service("m", "flagsmith/flagsmith:latest", ["migrate"])
    pg = Service("postgres", "postgres:15.5-alpine")
    assert (api.role, proc.role, mig.role, pg.role) == ("api", "processor", "migrate", "postgres")
    assert api.flagsmith_tag == "2.295.2" and proc.flagsmith_tag == "latest"
    assert pg.flagsmith_tag is None
    assert api.published_port(8000) == ("0.0.0.0", 8000)
    assert pg.published_port(5432) is None


class FakeStack(Stack):
    def __init__(self, services, tmp: Path = Path(".")):
        self._services = services
        self.file = tmp / "docker-compose.yml"
        self.dir = tmp
        self._config = {"name": "fake"}

    @property
    def services(self):
        return self._services


def env_stack(env, pg_ports=None):
    return FakeStack({
        "flagsmith": Service("flagsmith", "flagsmith/flagsmith:latest", ["serve"], environment=env),
        "postgres": Service("postgres", "postgres:15", ports=pg_ports or []),
    })


def test_db_params_from_database_url():
    st = env_stack({"DATABASE_URL": "postgresql://flagsmith:s3cret@postgres:5432/flags"})
    assert st.db_params() == {"host": "postgres", "port": 5432, "user": "flagsmith", "password": "s3cret", "db": "flags"}
    assert st.db_service().name == "postgres"


def test_external_database_has_no_service():
    st = env_stack({"DATABASE_URL": "postgresql://u:p@db.rds.amazonaws.com:5432/flagsmith"})
    assert st.db_service() is None


# ---------------------------------------------------------------- security checks
def run_security(env, pg_ports=None):
    ctx = checks.Context(stack=env_stack(env, pg_ports), docker_ok=True)
    return {r.id: r for r in checks.check_security(ctx)}


def test_security_flags_upstream_defaults():
    res = run_security({"DJANGO_SECRET_KEY": "secret", "WAREHOUSE_CREDENTIALS_SECRET": "secret",
                        "DATABASE_URL": "postgresql://postgres:password@postgres:5432/flagsmith",
                        "DJANGO_ALLOWED_HOSTS": "*"})
    assert res["security.secret_key"].status == checks.FAIL
    assert res["security.warehouse"].status == checks.WARN
    assert res["security.db_password"].status == checks.WARN
    assert res["security.allowed_hosts"].status == checks.WARN
    assert res["security.signup"].status == checks.WARN


def test_security_exposed_db_with_default_password_is_fail():
    res = run_security({"DJANGO_SECRET_KEY": "x" * 64,
                        "DATABASE_URL": "postgresql://postgres:password@postgres:5432/flagsmith"},
                       pg_ports=[{"target": 5432, "published": "5432"}])
    assert res["security.db_password"].status == checks.FAIL


def test_security_hardened_passes():
    res = run_security({"DJANGO_SECRET_KEY": rand(64), "WAREHOUSE_CREDENTIALS_SECRET": rand(48),
                        "DATABASE_URL": f"postgresql://flagsmith:{rand(32)}@postgres:5432/flagsmith",
                        "DJANGO_ALLOWED_HOSTS": "flags.example.com", "PREVENT_SIGNUP": "true"})
    assert all(r.status == checks.PASS for r in res.values()), {k: v.status for k, v in res.items()}


def test_short_secret_key_fails():
    assert run_security({"DJANGO_SECRET_KEY": "abc123"})["security.secret_key"].status == checks.FAIL


def test_summary_requires_something_to_have_run():
    assert checks.summary([])["healthy"] is False
    ok = [checks.Result("a", "c", "t", checks.PASS)]
    assert checks.summary(ok)["healthy"] is True
    assert checks.summary(ok + [checks.Result("b", "c", "t", checks.FAIL)])["healthy"] is False


def test_a_crashing_check_never_crashes_the_report(monkeypatch):
    def boom(ctx):
        raise RuntimeError("kaput")
    monkeypatch.setattr(checks, "CHECKS", [("Boom", boom)])
    out = checks.run_all(checks.Context())
    assert out[0].status == checks.SKIP and "kaput" in out[0].detail


def test_unknown_only_category():
    out = checks.run_all(checks.Context(), only={"nope"})
    assert out[0].status == checks.FAIL and "Unknown category" in out[0].detail


# ---------------------------------------------------------------- keys (HTTP mocked)
class FakeHttp:
    def __init__(self, routes):
        self.routes = routes

    def __call__(self, method, url, headers=None, json_body=None, timeout=8):
        for (path, key), (status, body) in self.routes.items():
            if url.endswith(path) and (headers or {}).get("X-Environment-Key") == key:
                return fapi.HttpResult(status, body, json.dumps(body), 0.01)
        return fapi.HttpResult(403, {"detail": "Invalid or missing Environment key"}, "{}", 0.01)


def key_results(monkeypatch, routes, keys, offline=True):
    monkeypatch.setattr(fapi, "http", FakeHttp(routes))
    ctx = checks.Context(api_url="http://x", keys=keys, offline=offline)
    return checks.check_keys(ctx)


def test_client_key_explains_local_evaluation(monkeypatch):
    r = key_results(monkeypatch, {("/api/v1/flags/", "abcCLIENTkey"): (200, [{}, {}])}, ["abcCLIENTkey"])[0]
    assert r.status == checks.PASS and "Local evaluation will NOT work" in r.detail


def test_server_key_full_pass(monkeypatch):
    routes = {("/api/v1/flags/", "ser.abc"): (200, []), ("/api/v1/environment-document/", "ser.abc"): (200, {})}
    r = key_results(monkeypatch, routes, ["ser.abc"])[0]
    assert r.status == checks.PASS and "local evaluation OK" in r.detail


def test_admin_key_used_as_sdk_key(monkeypatch):
    r = key_results(monkeypatch, {}, ["5AzngPAy.guyrKLWYPgWjOafYkqu6j0MaVTD0eQeE"])[0]
    assert r.status == checks.FAIL and "organisation API key" in r.detail


def test_cloud_key_against_self_hosted(monkeypatch):
    routes = {("/flags/", "cloudKEY123"): (200, [])}  # only the SaaS URL answers 200
    monkeypatch.setattr(fapi, "http", lambda m, url, headers=None, json_body=None, timeout=8:
                        fapi.HttpResult(200, [], "[]", .01) if url.startswith(fapi.SAAS_API) else
                        fapi.HttpResult(403, {}, "{}", .01))
    ctx = checks.Context(api_url="http://x", keys=["cloudKEY123"], offline=False)
    r = checks.check_keys(ctx)[0]
    assert r.status == checks.FAIL and "Flagsmith Cloud" in r.detail


# ---------------------------------------------------------------- upgrade: version pinning
UPSTREAM = """services:
  migrate-db:
    image: docker.flagsmith.com/flagsmith/flagsmith:latest
  flagsmith:
    image: 'flagsmith/flagsmith'
  proc:
    image: "docker.flagsmith.com/flagsmith/flagsmith:2.290.0"
  postgres:
    image: postgres:15.5-alpine
"""


def test_set_version_rewrites_every_flagsmith_image(tmp_path):
    f = tmp_path / "docker-compose.yml"
    f.write_text(UPSTREAM)
    st = FakeStack({}, tmp_path)
    st.reload = lambda: None
    set_version(st, "2.295.2")
    text = f.read_text()
    assert text.count("flagsmith/flagsmith:2.295.2") == 3
    assert "image: 'flagsmith/flagsmith:2.295.2'" in text and '"docker.flagsmith.com/flagsmith/flagsmith:2.295.2"' in text
    assert "postgres:15.5-alpine" in text  # untouched


def test_set_version_uses_env_file_for_template(tmp_path):
    (tmp_path / "docker-compose.yml").write_text("image: docker.flagsmith.com/flagsmith/flagsmith:${FLAGSMITH_VERSION:?x}\n")
    (tmp_path / ".env").write_text("A=1\nFLAGSMITH_VERSION=2.294.0\nB=2\n")
    st = FakeStack({}, tmp_path)
    st.reload = lambda: None
    set_version(st, "2.295.2")
    assert (tmp_path / ".env").read_text() == "A=1\nFLAGSMITH_VERSION=2.295.2\nB=2\n"
    assert "${FLAGSMITH_VERSION" in (tmp_path / "docker-compose.yml").read_text()


# ---------------------------------------------------------------- init
def test_init_generates_unique_secrets_and_refuses_overwrite(tmp_path, monkeypatch):
    monkeypatch.setattr(fapi, "latest_release", lambda: "2.295.2")
    a = init(tmp_path / "a")
    b = init(tmp_path / "b")
    ea, eb = (tmp_path / "a/.env").read_text(), (tmp_path / "b/.env").read_text()
    get = lambda t, k: [l.split("=", 1)[1] for l in t.splitlines() if l.startswith(k + "=")][0]
    assert get(ea, "DJANGO_SECRET_KEY") != get(eb, "DJANGO_SECRET_KEY")
    assert len(get(ea, "DJANGO_SECRET_KEY")) == 64 and get(ea, "DJANGO_SECRET_KEY").isalnum()
    assert get(ea, "FLAGSMITH_VERSION") == "2.295.2" and a["version"] == "2.295.2"
    assert ".env" in (tmp_path / "a/.gitignore").read_text()
    compose = (tmp_path / "a/docker-compose.yml").read_text()
    image_lines = [l for l in compose.splitlines() if l.strip().startswith("image:")]
    assert image_lines and not any(":latest" in l for l in image_lines)
    assert "5432:5432" not in compose
    with pytest.raises(FileExistsError):
        init(tmp_path / "a")
    with pytest.raises(ValueError):
        init(tmp_path / "c", version="latest")


# ---------------------------------------------------------------- backups on disk
def fake_backup(d: Path, stamp: str, label="", version="2.295.2"):
    name = f"flagsmith-{stamp}-v{version}" + (f"-{label}" if label else "")
    (d / f"{name}.dump").write_bytes(b"PGDMP fake")
    iso = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}T{stamp[9:11]}:{stamp[11:13]}:{stamp[13:15]}+00:00"
    (d / f"{name}.json").write_text(json.dumps({"created_at": iso, "flagsmith_version": version, "label": label}))
    return name


def test_list_resolve_and_prune(tmp_path):
    old = fake_backup(tmp_path, "20261101T030000Z")
    safety = fake_backup(tmp_path, "20261102T030000Z", "pre-upgrade-to-2.295.2")
    mid = fake_backup(tmp_path, "20261103T030000Z")
    new = fake_backup(tmp_path, "20261104T030000Z")
    (tmp_path / "flagsmith-orphan.json").write_text("{}")  # metadata without a dump is ignored
    names = [b.path.stem for b in list_backups(tmp_path)]
    assert names == [new, mid, safety, old]
    st = FakeStack({}, tmp_path)
    assert resolve_backup(st, "latest", tmp_path).path.stem == new
    assert resolve_backup(st, mid, tmp_path).path.stem == mid               # bare name
    assert resolve_backup(st, mid + ".json", tmp_path).path.stem == mid     # metadata name
    removed = prune(tmp_path, keep=2)
    assert [p.stem for p in removed] == [old]                               # safety backup survives
    assert {b.path.stem for b in list_backups(tmp_path)} == {new, mid, safety}


def test_parser_has_all_commands():
    from smithy.cli import parser
    p = parser()
    for argv in (["doctor", "--json"], ["backup", "--keep", "3"], ["backups"], ["restore", "latest", "-y"],
                 ["upgrade", "--check"], ["upgrade", "--pin"], ["init", "x"], ["schedule"], ["dashboard", "--no-browser"]):
        assert p.parse_args(argv).func


def test_localhost_goes_to_ipv4_but_keeps_host_header():
    url, h = fapi._ipv4_localhost("http://localhost:8000/api/v1/flags/", {"X-Environment-Key": "k"})
    assert url == "http://127.0.0.1:8000/api/v1/flags/" and h == {"Host": "localhost:8000", "X-Environment-Key": "k"}
    assert fapi._ipv4_localhost("https://flags.example.com/x", {}) == ("https://flags.example.com/x", {})
