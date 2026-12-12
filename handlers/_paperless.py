#!/usr/bin/env python3
"""Shared Paperless REST client for iowap-paperless handlers (T-232).

Auth: `Authorization: Token <key>` (NOT Bearer). post_document answers
only {"task_id": ...} — the doc id arrives later via related_document_ids
inside the consume task; poll it with poll_consume_task().

T-275: PAPERLESS_URL's scheme decides HTTP vs HTTPS (HTTPSConnection with
certificate verification ON; PAPERLESS_INSECURE=1 skips ONLY verification,
for self-signed certificates). List endpoints paginate at 100/page —
handlers that need the complete list use api_paginated(), a bare api()
silently loses everything past page 1.
"""
from __future__ import annotations

import http.client
import json
import os
import ssl
import sys
import time
import urllib.parse
import uuid


def cfg() -> tuple[str, str]:
    base = os.environ.get("PAPERLESS_URL", "http://127.0.0.1:8000").rstrip("/")
    tok = os.environ.get("PAPERLESS_TOKEN", "")
    return base, tok


def _insecure() -> bool:
    """PAPERLESS_INSECURE=1: skip TLS certificate verification (self-signed)."""
    return os.environ.get("PAPERLESS_INSECURE", "").strip().lower() in ("1", "true", "yes")


_warned: set[str] = set()


def _warn(message: str) -> None:
    """One-shot stderr warning (handlers' stdout is the JSON envelope)."""
    if message in _warned:
        return
    _warned.add(message)
    print(f"[iowap-paperless] WARNING: {message}", file=sys.stderr, flush=True)


def _host_port() -> tuple[str, int]:
    base, _ = cfg()
    parts = urllib.parse.urlsplit(base)
    host = parts.hostname or "127.0.0.1"
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return host, port


def _connect(timeout: int) -> http.client.HTTPConnection:
    """Open the scheme-aware connection to the configured Paperless host.

    T-275 P1-01: https URLs get HTTPSConnection with certificate
    verification ON by default (PAPERLESS_INSECURE=1 turns verification
    off). Previously EVERY request went out as plain HTTP — an https URL
    against :443 either failed with raw protocol garble or, worse, a
    plaintext-only server made it look like HTTPS "worked".
    """
    base, _ = cfg()
    parsed = urllib.parse.urlsplit(base)
    scheme = parsed.scheme.lower()
    host, port = _host_port()
    if scheme == "https":
        if _insecure():
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            return http.client.HTTPSConnection(host, port, context=ctx, timeout=timeout)
        return http.client.HTTPSConnection(host, port, timeout=timeout)
    if scheme == "http" and parsed.port == 443:
        _warn(
            "PAPERLESS_URL is plain http:// against port 443 — port 443 "
            f"usually serves HTTPS. Did you mean https://{parsed.hostname}/? "
            f"(PAPERLESS_URL={base})"
        )
    return http.client.HTTPConnection(host, port, timeout=timeout)


def _headers(body: bytes | None, extra: dict | None = None) -> dict:
    _, tok = cfg()
    h = {"Authorization": f"Token {tok}"}
    if body is not None:
        h["Content-Type"] = "application/json"
    if extra:
        h.update(extra)
    return h


def _json_or_text(raw: bytes):
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return raw.decode("utf-8", "replace")


def _request(method: str, path: str, body: bytes | None, headers: dict,
             timeout: int = 60) -> tuple[int, bytes]:
    """One http.client roundtrip: (status, raw body), status NOT checked here.

    urllib is NOT used here: its HTTPError path raised
    'ValueError: I/O operation on closed file' in this unprivileged LXC
    (verified live 2026-10-18), masking the real status.

    TLS failures against an https-scheme PAPERLESS_URL are re-raised as
    RuntimeError with the likely cause (scheme mix-up vs. untrusted cert) —
    with the scheme-aware connect a "plain HTTP to TLS port" misconfig can
    no longer slip through quietly, it fails loud and diagnosable.
    """
    base, _ = cfg()
    scheme = urllib.parse.urlsplit(base).scheme.lower()
    host, port = _host_port()
    conn = _connect(timeout)
    try:
        conn.request(method, path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
    except ssl.SSLCertVerificationError as exc:  # self-signed / wrong hostname
        raise RuntimeError(
            f"TLS certificate verification FAILED against {host}:{port} "
            f"(PAPERLESS_URL={base}): {exc}. Self-signed certificate? Set "
            "PAPERLESS_INSECURE=1 to accept untrusted certificates, or install "
            "a correctly signed certificate."
        ) from exc
    except ssl.SSLError as exc:  # e.g. WRONG_VERSION_NUMBER: server speaks plain HTTP
        if scheme != "https":
            raise
        raise RuntimeError(
            f"TLS handshake FAILED against {host}:{port} (PAPERLESS_URL={base}): "
            f"{exc}. This port probably does not speak HTTPS — check http vs. "
            "https in PAPERLESS_URL. PAPERLESS_INSECURE=1 only disables "
            "certificate verification, it does not fix the scheme."
        ) from exc
    except (ConnectionResetError, http.client.RemoteDisconnected) as exc:
        if scheme == "https":
            raise RuntimeError(
                f"Connection dropped against {host}:{port} (PAPERLESS_URL={base}) "
                f"during the request: {exc}. With scheme=https this is usually the "
                "server aborting the TLS handshake — check http vs. https in "
                "PAPERLESS_URL."
            ) from exc
        raise
    finally:
        conn.close()
    return status, raw


def _roundtrip(method: str, path: str, body: bytes | None = None,
               extra_headers: dict | None = None, timeout: int = 60):
    """http.client roundtrip, 200-299 -> parsed body, else RuntimeError(HTTP n)."""
    status, raw = _request(method, path, body, _headers(body, extra_headers), timeout)
    parsed = _json_or_text(raw)
    if 200 <= status < 300:
        return status, parsed
    detail = parsed if isinstance(parsed, str) else json.dumps(parsed)[:200]
    raise RuntimeError(f"HTTP {status} from {path}: {detail}")


def api(path: str, *, method: str = "GET", body: dict | None = None, timeout: int = 60):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    return _roundtrip(method, path, data, None, timeout)[1]


def _next_path(next_url: str | None) -> str | None:
    """DRF `next` URL (absolute, or None on the last page) → request path.

    DRF builds absolute URLs against ITS view of the host (proxies make it
    differ from PAPERLESS_URL); only path+query are reused, the connection
    always stays on the configured host.
    """
    if not next_url:
        return None
    parts = urllib.parse.urlsplit(next_url)
    return parts.path + (f"?{parts.query}" if parts.query else "")


def api_paginated(path: str, *, timeout: int = 60, max_pages: int = 200) -> list:
    """Collect `results` across ALL pages of a paginated endpoint (T-275 P1-02).

    Paperless-ngx paginates list endpoints at page_size=100 by default:
    a bare api("/api/tags/") silently drops every entry past page 1, so
    tag resolution broke once the instance held >100 tags. This follows
    DRF's `next` and additionally honours `count` (stops as soon as every
    listed item is collected). A non-paginated reply (bare JSON array)
    passes through unchanged; `seen`/`max_pages` guard against a server
    serving a circular or endless `next`.
    """
    collected: list = []
    seen: set[str] = set()
    page: str | None = path
    while page and page not in seen and len(seen) < max_pages:
        seen.add(page)
        out = api(page, timeout=timeout)
        if not isinstance(out, dict):  # endpoint without DRF pagination
            return list(out)
        collected.extend(out.get("results") or [])
        count = out.get("count")
        if isinstance(count, int) and len(collected) >= count:
            break
        page = _next_path(out.get("next"))
    return collected


def api_binary(path: str, *, timeout: int = 60) -> bytes:
    status, raw = _request("GET", path, None, _headers(None), timeout)
    if not 200 <= status < 300:
        raise RuntimeError(f"HTTP {status} from {path}: {raw[:200]}")
    return raw


def post_document(path: str, *, title: str | None = None, timeout: int = 120) -> dict:
    """POST /api/documents/post_document/ (multipart) → {"task_id": ...}."""
    boundary = f"iowap{uuid.uuid4().hex}"
    fname = os.path.basename(path)
    chunks: list[bytes] = []

    def field(name: str, content: str | None = None, is_file: bool = False):
        disp = f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\""
        if is_file:
            disp += f"; filename=\"{fname}\""
        prefix = disp + "\r\n\r\n"
        blob = open(path, "rb").read() if is_file else (content or "").encode("utf-8")
        chunks.append(prefix.encode("utf-8") + blob + b"\r\n")

    field("document", is_file=True)
    if title:
        field("title", title)
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)
    headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    status, raw = _request("POST", "/api/documents/post_document/", body,
                           _headers(body, headers), timeout)
    if status >= 300:
        raise RuntimeError(f"HTTP {status} from post_document: {raw[:200]}")
    out = json.loads(raw or b"{}")
    # Paperless >= 2.x antwortet teils mit der nackten UUID als JSON-String
    # (statt {"task_id": ...}) — beide Formen akzeptieren.
    if isinstance(out, str):
        return {"task_id": out}
    return out


def poll_consume_task(task_id: str, *, timeout: int = 180) -> dict:
    """Consume status lives in /api/tasks/ — success carries related_document_ids."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        out = api(f"/api/tasks/?task_id={urllib.parse.quote(task_id)}")
        results = out.get("results") or []
        if results:
            task = results[0]
            status = (task.get("status") or "").lower()
            if status == "success":
                rids = task.get("related_document_ids") or []
                if rids:
                    return {"ok": True, "doc_id": rids[0]}
                return {"ok": False, "error": "consume succeeded but task carried no related_document_ids"}
            if status in ("failure", "failed"):
                return {"ok": False, "error": f"consume task failed: {task.get('result')}"}
        time.sleep(2.0)
    return {"ok": False, "error": f"consume task poll timed out after {timeout}s"}


def read_stdin() -> dict:
    return json.load(sys.stdin)


def emit(result: dict) -> None:
    print(json.dumps({"status": "completed", "result": result, "error": None}))


def fail(message: str) -> None:
    print(json.dumps({"status": "error", "result": None, "error": message}))
