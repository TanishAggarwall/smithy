"""Local web dashboard for Smithy. Standard library only; binds to 127.0.0.1 by default.

Every /api/* request must carry the per-run token that is embedded in the page,
and the Host header must be localhost — so other websites open in the same
browser can't trigger backups (CSRF / DNS-rebinding protection).
"""
from __future__ import annotations

import json
import secrets
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qs, urlparse

from .. import __version__
from .. import flagsmith_api as fapi
from ..backup import create_backup, list_backups
from ..checks import Context, run_all, summary
from ..compose import ComposeError, Stack

LOCK = threading.Lock()  # one backup / doctor run at a time


class App:
    def __init__(self, stack: Optional[Stack], stack_error: Optional[str], api_url: Optional[str],
                 backup_dir: Optional[Path]):
        self.stack, self.stack_error = stack, stack_error
        self.api_url = fapi.normalise_base(api_url or (stack.api_url() if stack else "http://localhost:8000"))
        self.backup_dir = backup_dir or (stack.dir / "backups" if stack else None)
        self.token = secrets.token_urlsafe(24)

    def ctx(self, **kw) -> Context:
        return Context(stack=self.stack, stack_error=self.stack_error, api_url=self.api_url,
                       backup_dir=self.backup_dir, **kw)

    def doctor(self, keys=None, offline=False) -> dict:
        ctx = self.ctx(keys=keys or [], offline=offline)
        results = run_all(ctx)
        return {"api_url": self.api_url, "compose": str(self.stack.file) if self.stack else None,
                "summary": summary(results), "results": [r.to_dict() for r in results]}

    def keys(self, keys) -> dict:
        ctx = self.ctx(keys=keys)
        return {"results": [r.to_dict() for r in run_all(ctx, only={"keys"})]}

    def backups(self) -> list:
        return [b.to_dict() for b in list_backups(self.backup_dir)] if self.backup_dir else []

    def backup(self, label: str = "") -> dict:
        if not self.stack:
            raise ComposeError(self.stack_error or "No compose stack.")
        return create_backup(self.stack, self.backup_dir, label=label or "dashboard").to_dict()

    def upgrade_plan(self) -> dict:
        from ..upgrade import UpgradeError, plan
        if not self.stack:
            raise ComposeError(self.stack_error or "No compose stack.")
        try:
            return plan(self.stack, None)
        except UpgradeError as e:
            return {"error": str(e)}


def make_handler(app: App, allowed_hosts: set):
    page = resources.files("smithy").joinpath("dashboard/static/index.html").read_text(encoding="utf-8")
    page = page.replace("__SMITHY_TOKEN__", app.token).replace("__SMITHY_VERSION__", __version__)

    class H(BaseHTTPRequestHandler):
        server_version = "smithy"

        def log_message(self, fmt, *args):  # keep the terminal quiet
            pass

        def _send(self, code: int, body, ctype="application/json"):
            data = body.encode() if isinstance(body, str) else json.dumps(body, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
                             "font-src https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:")
            self.end_headers()
            self.wfile.write(data)

        def _guard(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in allowed_hosts:
                self._send(403, {"error": "bad host"})
                return False
            if self.path.startswith("/api/") and self.headers.get("X-Smithy-Token") != app.token:
                self._send(403, {"error": "missing or wrong X-Smithy-Token"})
                return False
            return True

        def do_GET(self):
            if not self._guard():
                return
            u = urlparse(self.path)
            try:
                if u.path == "/":
                    return self._send(200, page, "text/html")
                if u.path == "/api/doctor":
                    q = parse_qs(u.query)
                    with LOCK:
                        return self._send(200, app.doctor(offline=q.get("offline") == ["1"]))
                if u.path == "/api/backups":
                    return self._send(200, app.backups())
                if u.path == "/api/upgrade":
                    return self._send(200, app.upgrade_plan())
            except Exception as e:
                return self._send(500, {"error": str(e)})
            self._send(404, {"error": "not found"})

        def do_POST(self):
            if not self._guard():
                return
            length = min(int(self.headers.get("Content-Length") or 0), 64 * 1024)
            try:
                body = json.loads(self.rfile.read(length) or b"{}")
            except ValueError:
                return self._send(400, {"error": "invalid JSON"})
            try:
                if self.path == "/api/backup":
                    with LOCK:
                        return self._send(200, app.backup(str(body.get("label", ""))[:40]))
                if self.path == "/api/keys":
                    keys = [str(k).strip() for k in body.get("keys", []) if str(k).strip()][:5]
                    return self._send(200, app.keys(keys))
            except Exception as e:
                return self._send(500, {"error": str(e)})
            self._send(404, {"error": "not found"})

    return H


def serve(stack, stack_error, host="127.0.0.1", port=8787, api_url=None, open_browser=True, backup_dir=None):
    from rich.console import Console
    app = App(stack, stack_error, api_url, backup_dir)
    allowed = {"localhost", "127.0.0.1", host}
    httpd = ThreadingHTTPServer((host, port), make_handler(app, allowed))
    url = f"http://localhost:{port}/" if host in ("127.0.0.1", "localhost") else f"http://{host}:{port}/"
    Console().print(f"[bold]Smithy dashboard[/] running at [cyan]{url}[/] for Flagsmith at {app.api_url}. Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
