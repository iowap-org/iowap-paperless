"""T-275 P1-02: the four /api/tags/ handler paths survive >100 tags.

Every handler runs as a REAL subprocess (stdin/stdout envelope contract)
against StubPaperless holding 125 tags served over 2 pages of 100 —
with the old code every tag past page 1 was invisible, so these tests
would fail with "unknown tag names" / unresolved ids.
"""
from __future__ import annotations

from paperless_stub import env_for, run_handler

ENVELOPE_HULL = {"task_id": "t-275-test", "capability": "test"}


def _assert_completed(out: dict) -> dict:
    assert out.get("status") == "completed", out
    assert out.get("error") is None
    return out["result"]


def _paths(stub) -> list[str]:
    return [p for _, p in stub.requests]


def test_tag_resolves_names_across_page_boundary(make_stub):
    stub = make_stub(tag_count=125)
    code, out, err = run_handler(
        "paperless_tag",
        {**ENVELOPE_HULL, "input": {"doc_id": 7, "tags": ["Tag 001", "Tag 115"],
                                    "mode": "append"}},
        env_for(stub))
    assert code == 0, err
    result = _assert_completed(out)
    assert result == {"doc_id": 7, "tag_ids": [1, 115]}   # "Tag 115" lives on page 2
    assert stub.patched["/api/documents/7/"] == {"tags": [1, 115]}
    assert "/api/tags/?page=2" in _paths(stub)


def test_apply_writes_verdict_with_page2_tags(make_stub):
    stub = make_stub(tag_count=125)
    code, out, err = run_handler(
        "paperless_apply",
        {**ENVELOPE_HULL, "input": {"doc_id": 9, "title": "Verdict by AI",
                                    "tags": ["Tag 120"]}},
        env_for(stub))
    assert code == 0, err
    result = _assert_completed(out)
    assert result["applied"] == {"title": "Verdict by AI", "tags": [120]}
    assert stub.patched["/api/documents/9/"] == {"title": "Verdict by AI", "tags": [120]}
    assert "/api/tags/?page=2" in _paths(stub)


def test_search_resolves_tag_name_beyond_page1(make_stub):
    stub = make_stub(tag_count=125)
    code, out, err = run_handler(
        "paperless_search",
        {**ENVELOPE_HULL, "input": {"query": "Scan", "limit": 10}},
        env_for(stub))
    assert code == 0, err
    result = _assert_completed(out)
    assert result["count"] == 1
    doc = result["documents"][0]
    assert doc["id"] == 7
    assert doc["tags"] == ["Tag 115"]                     # id 115 lives on page 2
    assert "/api/tags/?page=2" in _paths(stub)


def test_inbox_counts_tag_beyond_page1(make_stub):
    stub = make_stub(tag_count=125)
    code, out, err = run_handler(
        "paperless_inbox", {**ENVELOPE_HULL, "input": {}},
        env_for(stub, extra={"PAPERLESS_INBOX_TAG": "Tag 104"}))
    assert code == 0, err
    result = _assert_completed(out)
    assert result == {"inbox_tag": "Tag 104", "count": 42}
    assert "/api/documents/?tags=104&page_size=1" in _paths(stub)
    assert "/api/tags/?page=2" in _paths(stub)


# --- P1-01, subprocess-level: the handler actually talks TLS -----------------

def test_inbox_over_https_tls_self_signed_with_insecure(make_stub, self_signed_cert):
    stub = make_stub(tag_count=125, tls_cert=self_signed_cert)
    code, out, err = run_handler(
        "paperless_inbox", {**ENVELOPE_HULL, "input": {}},
        env_for(stub, extra={"PAPERLESS_INBOX_TAG": "Tag 104", "PAPERLESS_INSECURE": "1"}))
    assert code == 0, err
    result = _assert_completed(out)
    assert result["inbox_tag"] == "Tag 104"
    assert result["count"] == 42


def test_inbox_over_https_self_signed_without_flag_fails_loud(make_stub, self_signed_cert):
    stub = make_stub(tag_count=125, tls_cert=self_signed_cert)
    code, out, err = run_handler(
        "paperless_inbox", {**ENVELOPE_HULL, "input": {}},
        env_for(stub, extra={"PAPERLESS_INBOX_TAG": "Tag 104"}))
    assert code != 0                                      # loud crash, no envelope
    assert out.get("status") != "completed"
    assert "certificate verification" in err.lower()
    assert "PAPERLESS_INSECURE" in err
