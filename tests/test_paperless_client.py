"""T-275: scheme-aware HTTPS + DRF pagination in the shared client."""
from __future__ import annotations

import contextlib
import http.client
import io

import pytest

import _paperless
from paperless_stub import TOKEN


@pytest.fixture
def client_env(monkeypatch):
    """Point the in-process client at a stub (cfg() reads env every call)."""
    def _set(stub, *, scheme: str | None = None, token: str = TOKEN,
             insecure: int = 0, url: str | None = None) -> None:
        monkeypatch.setenv("PAPERLESS_URL", url or stub.base(scheme=scheme))
        monkeypatch.setenv("PAPERLESS_TOKEN", token)
        monkeypatch.setenv("PAPERLESS_INSECURE", "1" if insecure else "")
    return _set


# --- P1-02: pagination -------------------------------------------------------

def test_api_paginated_collects_125_tags_over_two_pages(monkeypatch, make_stub, client_env):
    stub = make_stub(tag_count=125)
    client_env(stub)
    tags = _paperless.api_paginated("/api/tags/")
    assert [t["id"] for t in tags] == list(range(1, 126))
    requested = [p for _, p in stub.requests]
    assert "/api/tags/" in requested                      # page 1 (no page param)
    assert "/api/tags/?page=2" in requested               # second page followed
    assert "/api/tags/?page=3" not in requested           # stopped after exhaustion


def test_api_paginated_single_page_no_next(monkeypatch, make_stub, client_env):
    stub = make_stub(tag_count=3)
    client_env(stub)
    tags = _paperless.api_paginated("/api/tags/")
    assert [t["id"] for t in tags] == [1, 2, 3]
    assert [p for _, p in stub.requests] == ["/api/tags/"]


def test_api_paginated_passes_non_paginated_list_through(monkeypatch, make_stub, client_env):
    stub = make_stub(tag_count=5)
    client_env(stub)
    assert _paperless.api_paginated("/api/misc/") == ["bare", "list"]


def test_api_paginated_wrong_token_raises_401(monkeypatch, make_stub, client_env):
    stub = make_stub(tag_count=5)
    client_env(stub, token="wrong")
    with pytest.raises(RuntimeError, match="401"):
        _paperless.api_paginated("/api/tags/")


# --- P1-01: scheme-aware connections ----------------------------------------

def test_https_self_signed_blocked_loud_without_insecure(monkeypatch, make_stub, client_env,
                                                         self_signed_cert):
    stub = make_stub(tag_count=10, tls_cert=self_signed_cert)
    client_env(stub, scheme="https")
    with pytest.raises(RuntimeError) as err:
        _paperless.api("/api/tags/")
    msg = str(err.value)
    assert "certificate verification failed" in msg.lower()
    assert "PAPERLESS_INSECURE" in msg                    # names the opt-out


def test_https_self_signed_ok_with_insecure(monkeypatch, make_stub, client_env,
                                            self_signed_cert):
    stub = make_stub(tag_count=125, tls_cert=self_signed_cert)
    client_env(stub, scheme="https", insecure=1)
    tags = _paperless.api_paginated("/api/tags/")
    assert len(tags) == 125


def test_https_scheme_against_plain_http_port_fails_loud(monkeypatch, make_stub, client_env):
    stub = make_stub(tag_count=10)                        # plain HTTP server
    client_env(stub, scheme="https")
    with pytest.raises(RuntimeError) as err:
        _paperless.api("/api/tags/")
    msg = str(err.value).lower()
    assert ("tls handshake failed" in msg) or ("connection dropped" in msg)


# --- bonus: http://...:443 misconfiguration ----------------------------------

def test_http_on_port_443_warns_once(monkeypatch):
    monkeypatch.setenv("PAPERLESS_URL", "http://127.0.0.1:443")
    monkeypatch.setenv("PAPERLESS_TOKEN", "anything")
    try:
        _paperless._warned.clear()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            conn1 = _paperless._connect(5)
            conn2 = _paperless._connect(5)                # second call: no repeat
    finally:
        _paperless._warned.clear()
    out = buf.getvalue()
    assert out.count("WARNING:") == 1
    assert "https://" in out
    assert type(conn1) is http.client.HTTPConnection
    assert type(conn2) is http.client.HTTPConnection


def test_http_on_normal_port_does_not_warn(monkeypatch):
    monkeypatch.setenv("PAPERLESS_URL", "http://127.0.0.1:8000")
    monkeypatch.setenv("PAPERLESS_TOKEN", "anything")
    try:
        _paperless._warned.clear()
        buf = io.StringIO()
        with contextlib.redirect_stderr(buf):
            _paperless._connect(5)
    finally:
        _paperless._warned.clear()
    assert buf.getvalue() == ""


# --- refactor safety: binary + multipart paths through the new _request ---

def test_api_binary_download(monkeypatch, make_stub, client_env):
    stub = make_stub(tag_count=5)
    client_env(stub)
    assert _paperless.api_binary("/api/documents/7/download/") == b"%PDF-stub-download"


def test_api_binary_wrong_token_raises(monkeypatch, make_stub, client_env):
    stub = make_stub(tag_count=5)
    client_env(stub, token="wrong")
    with pytest.raises(RuntimeError, match="401"):
        _paperless.api_binary("/api/documents/7/download/")


def test_post_document_roundtrip(monkeypatch, make_stub, client_env, tmp_path):
    stub = make_stub(tag_count=5)
    client_env(stub)
    pdf = tmp_path / "scan.pdf"
    pdf.write_bytes(b"%PDF-1.4 stub")
    out = _paperless.post_document(str(pdf), title="T")
    assert out == {"task_id": "stub-task-uuid"}
