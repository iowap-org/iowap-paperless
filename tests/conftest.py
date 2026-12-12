"""Pytest fixtures for the iowap-paperless tests (T-275)."""
from __future__ import annotations

import os
import subprocess
import sys

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _p in (REPO, os.path.join(REPO, "handlers")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from paperless_stub import StubPaperless  # noqa: E402


@pytest.fixture(scope="session")
def self_signed_cert(tmp_path_factory):
    """openssl-generated self-signed cert pair for the TLS stubs."""
    base = tmp_path_factory.mktemp("tls")
    crt, key = base / "stub.crt", base / "stub.key"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(crt), "-days", "2",
         "-subj", "/CN=127.0.0.1",
         "-addext", "subjectAltName=IP:127.0.0.1,DNS:localhost"],
        check=True, capture_output=True)
    return str(crt), str(key)


@pytest.fixture
def make_stub():
    """Factory fixture: StubPaperless(**kw) starts immediately, stops at teardown."""
    made: list[StubPaperless] = []

    def _make(**kwargs) -> StubPaperless:
        stub = StubPaperless(**kwargs)
        stub.start()
        made.append(stub)
        return stub

    yield _make
    for stub in made:
        stub.stop()
