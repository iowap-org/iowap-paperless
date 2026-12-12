"""Threaded stub of the Paperless-ngx REST surface (T-275 test helper).

Serves the endpoints the handlers touch, paginated the way Paperless-ngx
does (page_size default 100 → >100 tags span two pages):

- GET  /api/tags/                          DRF pages {count, next, results}
- GET  /api/documents/?tags=<id>&page...   count 42 (inbox count path)
- GET  /api/documents/?query=...           one result doc (id 7, tags [115])
- GET  /api/documents/<id>/                {"id", "tags": [1] for doc 7}
- GET  /api/documents/<id>/download/       raw PDF bytes
- GET  /api/correspondents/                single page, 3 entries
- GET  /api/misc/                          bare JSON list (non-paginated)
- PATCH /api/documents/<id>/               body recorded in .patched
- POST /api/documents/post_document/       {"task_id": "stub-task-uuid"}

Everything requires the Token header; a wrong token answers HTTP 401.
TLS variants wrap the socket with a self-signed certificate so the
scheme-aware client code is exercised end to end.
"""
from __future__ import annotations

import json
import os
import re
import ssl
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

TOKEN = "stub-token"
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HANDLERS = os.path.join(REPO, "handlers")


class StubPaperless:
    PAGE_SIZE = 100

    def __init__(self, *, tag_count: int = 125, tls_cert: tuple[str, str] | None = None):
        self.tag_count = tag_count
        self.tls_cert = tls_cert
        self.requests: list[tuple[str, str]] = []   # (method, full path incl. query)
        self.patched: dict[str, dict] = {}          # path -> last PATCH body
        self.port: int | None = None
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        holder = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, *args, **kwargs) -> None:  # silence test noise
                pass

            def _reply_json(self, code: int, payload) -> None:
                blob = json.dumps(payload).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)

            def _reply_raw(self, code: int, blob: bytes) -> None:
                self.send_response(code)
                self.send_header("Content-Type", "application/pdf")
                self.send_header("Content-Length", str(len(blob)))
                self.end_headers()
                self.wfile.write(blob)

            def _auth_ok(self) -> bool:
                holder.requests.append((self.command, self.path))
                if self.headers.get("Authorization", "") == f"Token {TOKEN}":
                    return True
                self._reply_json(401, {"detail": "Invalid token."})
                return False

            def do_GET(self) -> None:
                if not self._auth_ok():
                    return
                path = urlsplit(self.path)
                qs = parse_qs(path.query)
                if path.path == "/api/tags/":
                    page = max(1, int(qs.get("page", ["1"])[0]))
                    start = (page - 1) * holder.PAGE_SIZE
                    stop = start + holder.PAGE_SIZE
                    results = [{"id": i, "name": f"Tag {i:03d}", "slug": f"tag-{i:03d}"}
                               for i in range(start + 1, min(stop, holder.tag_count) + 1)]
                    nxt = (f"http://stub/api/tags/?page={page + 1}"
                           if stop < holder.tag_count else None)
                    self._reply_json(200, {"count": holder.tag_count, "next": nxt,
                                           "previous": None, "results": results})
                elif path.path == "/api/misc/":
                    self._reply_json(200, ["bare", "list"])
                elif path.path == "/api/correspondents/":
                    self._reply_json(200, {"count": 3, "next": None, "results": [
                        {"id": 1, "name": "ACME"}, {"id": 2, "name": "Stadtwerke"},
                        {"id": 3, "name": "Kabelwerk"}]})
                elif re.fullmatch(r"/api/documents/\d+/download/", path.path):
                    self._reply_raw(200, b"%PDF-stub-download")
                elif path.path == "/api/documents/":
                    if "tags" in qs:  # inbox: documents under one tag
                        self._reply_json(200, {"count": 42, "next": None, "results": []})
                    else:  # search: a single result doc tagged with a page-2 tag id
                        self._reply_json(200, {"count": 1, "next": None, "results": [
                            {"id": 7, "title": "Scan 42", "tags": [115],
                             "created": "2026-01-02T03:04:05Z", "content": "x" * 300}]})
                elif re.fullmatch(r"/api/documents/\d+/", path.path):
                    match = re.fullmatch(r"/api/documents/(\d+)/", path.path)
                    doc_id = int(match.group(1)) if match else 0
                    self._reply_json(200, {"id": doc_id, "title": f"Doc {doc_id}",
                                           "tags": [1] if doc_id == 7 else [],
                                           "content": "stub body"})
                else:
                    self._reply_json(404, {"detail": f"unhandled GET path {path.path}"})

            def do_PATCH(self) -> None:
                if not self._auth_ok():
                    return
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                holder.patched[urlsplit(self.path).path] = json.loads(raw or b"{}")
                self._reply_json(200, {"ok": True})

            def do_POST(self) -> None:
                if not self._auth_ok():
                    return
                length = int(self.headers.get("Content-Length", "0") or 0)
                self.rfile.read(length)
                if urlsplit(self.path).path == "/api/documents/post_document/":
                    self._reply_json(200, {"task_id": "stub-task-uuid"})
                else:
                    self._reply_json(404, {"detail": f"unhandled POST path {self.path}"})

        self._handler_cls = _Handler

    def start(self) -> None:
        server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler_cls)
        if self.tls_cert:
            ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            ctx.load_cert_chain(self.tls_cert[0], self.tls_cert[1])
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
        self.port = server.server_address[1]
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        if self._server:
            self._server.shutdown()
            self._server.server_close()
        if self._thread:
            self._thread.join(timeout=5)

    def base(self, *, scheme: str | None = None) -> str:
        s = scheme or ("https" if self.tls_cert else "http")
        return f"{s}://127.0.0.1:{self.port}"


def env_for(stub: StubPaperless, *, extra: dict | None = None) -> dict[str, str]:
    """Subprocess env: parent PAPERLESS_* stripped, then stub URL/token."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("PAPERLESS")}
    env["PAPERLESS_URL"] = stub.base()
    env["PAPERLESS_TOKEN"] = TOKEN
    env.update(extra or {})
    return env


def run_handler(name: str, envelope: dict, env: dict,
                *, timeout: int = 60) -> tuple[int, dict, str]:
    """Run handlers/<name>.py as a real subprocess (stdin/stdout contract)."""
    proc = subprocess.run(
        [sys.executable, os.path.join(HANDLERS, f"{name}.py")],
        input=json.dumps(envelope), capture_output=True, text=True,
        env=env, timeout=timeout)
    try:
        out = json.loads(proc.stdout) if proc.stdout.strip() else {}
    except ValueError:
        out = {}
    return proc.returncode, out, proc.stderr
