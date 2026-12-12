"""HTTP entrypoint: serves the AmoBot API (/api) and the admin panel
(/panel) from one stdlib ThreadingHTTPServer."""
from __future__ import annotations

import json
import os
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .api import Api
from .config import Config
from .panel import Panel
from .service import Service
from .store import Store
from .watcher import Watcher


def build_server(base_dir: str) -> ThreadingHTTPServer:
    cfg = Config(os.path.join(base_dir, "config.json"))
    store = Store(os.path.join(base_dir, "bridge.db"))
    service = Service(cfg, store)
    api = Api(service)
    panel = Panel(service)
    watcher = Watcher(service)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt, *args):  # keep stdout clean
            pass

        # -- helpers ------------------------------------------------------
        def _send(self, status, body: bytes, content_type="text/html; "
                  "charset=utf-8", headers=None):
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _send_json(self, status, obj):
            self._send(status, json.dumps(obj, ensure_ascii=False)
                       .encode("utf-8"), "application/json; charset=utf-8")

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length") or 0)
            return self.rfile.read(length) if length else b""

        def _cookies(self) -> dict:
            out = {}
            for part in (self.headers.get("Cookie") or "").split(";"):
                if "=" in part:
                    k, v = part.strip().split("=", 1)
                    out[k] = v
            return out

        # -- routing --------------------------------------------------------
        def _route(self, method: str):
            parsed = urllib.parse.urlparse(self.path)
            parts = [p for p in parsed.path.split("/") if p != ""]
            if parts[:1] == ["api"]:
                if not api.authorized(self.headers):
                    return self._send_json(
                        401, {"detail": "unauthorized"})
                raw = self._read_body()
                try:
                    body = json.loads(raw) if raw else {}
                except json.JSONDecodeError:
                    return self._send_json(
                        400, {"detail": "invalid json"})
                query = {k: v[0] for k, v in urllib.parse
                         .parse_qs(parsed.query).items()}
                status, obj = api.handle(method, parts[1:], body, query)
                return self._send_json(status, obj)
            if parts[:1] == ["panel"]:
                form = {}
                if method == "POST":
                    raw = self._read_body().decode("utf-8", "replace")
                    form = {k: v[0] for k, v in urllib.parse
                            .parse_qs(raw).items()}
                status, html, headers = panel.handle(
                    method, parts[1:],
                    urllib.parse.parse_qs(parsed.query), form,
                    self._cookies())
                return self._send(status, html.encode("utf-8"),
                                  headers=headers)
            if parsed.path in ("/", ""):
                return self._send(302, b"", headers={
                    "Location": "/panel/"})
            if parsed.path == "/health":
                return self._send_json(200, {"ok": True})
            return self._send_json(404, {"detail": "not found"})

        def do_GET(self):
            self._route("GET")

        def do_POST(self):
            self._route("POST")

        def do_PUT(self):
            self._route("PUT")

        def do_DELETE(self):
            self._route("DELETE")

    host = cfg.data["listen"]["host"]
    port = int(cfg.data["listen"]["port"])
    server = ThreadingHTTPServer((host, port), Handler)
    server.watcher = watcher  # type: ignore[attr-defined]
    return server


def main():
    base_dir = os.environ.get(
        "BRIDGE_HOME",
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..",
                     "data"))
    base_dir = os.path.abspath(base_dir)
    os.makedirs(base_dir, exist_ok=True)
    server = build_server(base_dir)
    server.watcher.start()  # type: ignore[attr-defined]
    host, port = server.server_address[:2]
    print(f"amo-bridge listening on {host}:{port} (data: {base_dir})",
          flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.watcher.stop()  # type: ignore[attr-defined]
        server.shutdown()


if __name__ == "__main__":
    main()
