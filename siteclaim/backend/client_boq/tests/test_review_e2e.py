"""End-to-end DEMO test for the review slice, exercised through the HTTP API.

Runs the whole slice offline (s01→s02→s03→s07→s08) via ``POST /client-boq/review/run``, then asserts:
every status is represented in the register, citations are verified (a failed one exists), the
review→estimate gate 409s before approval and opens after, the human approve endpoint is the writer
of the verdict, and a citation_failed line cannot be confirmed.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from client_boq.models import (
    STATUS_CANDIDATE,
    STATUS_CITATION_FAILED,
    STATUS_CONFIRMED,
    STATUS_DISMISSED,
    STATUS_RULE_FLAGGED,
    STATUS_UNCOVERED,
    STATUS_UNRESOLVED,
)


def _client() -> TestClient:
    from api import app

    return TestClient(app)


def _run_review(client: TestClient) -> dict:
    # A dummy file forces multipart; DEMO ignores the bytes and returns the fixture-driven register.
    resp = client.post(
        "/client-boq/review/run",
        data={"project_name": "demo-windows"},
        files={"files": ("subcontract.pdf", b"%PDF-1.4 demo", "application/pdf")},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["status"] == "done"
    return body["result"]


def test_review_run_produces_every_status_and_gates_estimate() -> None:
    client = _client()
    result = _run_review(client)
    set_id = result["set_id"]
    counts = result["status_counts"]

    # Every status path represented in one DEMO register.
    for status in (STATUS_RULE_FLAGGED, STATUS_CANDIDATE, STATUS_UNCOVERED, STATUS_UNRESOLVED, STATUS_CITATION_FAILED):
        assert counts.get(status, 0) >= 1, f"missing status {status} in {counts}"

    # The full review ran (all three slice-2 checks folded in).
    assert result["slice"] == "2"
    regbody = result["register"]
    # 3A — one register, every check tagged by source.
    sources = {i["source"] for i in regbody["items"]}
    assert {"criteria", "scope_alignment", "program", "cashflow"} <= sources, sources
    # Unresolved criteria remain grouped for orientation and also enter the verdict queue: silence
    # is a risk position, not a machine state the human gate may approve untouched.
    assert regbody["unresolved"]["count"] >= 1
    assert any(i["status"] == STATUS_UNRESOLVED for i in regbody["line_items"])
    # 2A — the aligned section carries value + why, not just a count.
    assert regbody["aligned"] and all(a["extracted_value"] and a["why"] for a in regbody["aligned"])
    # Cash flow is present but cannot invent a contract value/programme at review time. The missing
    # inputs are a register finding and the curve remains absent until costing supplies them.
    assert regbody["cashflow"] is not None
    assert regbody["cashflow"]["points"] == []
    assert regbody["cashflow"]["working_capital_peak"] is None

    # The register is persisted and readable from the tables (source of truth).
    reg = client.get(f"/client-boq/review/register/{set_id}")
    assert reg.status_code == 200

    # Gate is closed before approval.
    assert client.get(f"/client-boq/gate/{set_id}").json()["review_approved"] is False
    assert client.post("/client-boq/estimate/run", json={"set_id": set_id}).status_code == 409

    # A citation_failed line cannot be confirmed.
    failed_item = next(d["item"] for d in result["register"]["items"] if d["status"] == STATUS_CITATION_FAILED)
    blocked = client.post("/client-boq/review/approve", json={
        "set_id": set_id, "decisions": {str(failed_item): STATUS_CONFIRMED}, "approved": False,
    })
    assert blocked.status_code == 409

    # A rule_flagged line CAN be confirmed, and approving opens the gate — the human is the verdict writer.
    flagged_item = next(d["item"] for d in result["register"]["items"] if d["status"] == STATUS_RULE_FLAGGED)
    decisions = {str(d["item"]): STATUS_DISMISSED for d in result["register"]["items"]}
    decisions[str(flagged_item)] = STATUS_CONFIRMED
    approve = client.post("/client-boq/review/approve", json={
        "set_id": set_id, "decisions": decisions, "approved": True,
    })
    assert approve.status_code == 200
    assert approve.json()["review_approved"] is True

    # Gate is now open; the verdict was persisted on that line.
    assert client.get(f"/client-boq/gate/{set_id}").json()["review_approved"] is True
    reg2 = client.get(f"/client-boq/review/register/{set_id}").json()
    confirmed = {d["item"]: d["status"] for d in reg2["register"]["items"]}
    assert confirmed[flagged_item] == STATUS_CONFIRMED


def test_dismiss_verdict_persists_and_citation_failed_can_be_dismissed() -> None:
    # The 'dismissed' verdict is a distinct human path from 'confirmed' — and a citation_failed line,
    # which cannot be CONFIRMED, CAN be dismissed. Exercise both, end to end.
    client = _client()
    result = _run_review(client)
    set_id = result["set_id"]
    items = result["register"]["items"]
    candidate_item = next(d["item"] for d in items if d["status"] == STATUS_CANDIDATE)
    failed_item = next(d["item"] for d in items if d["status"] == STATUS_CITATION_FAILED)

    resp = client.post("/client-boq/review/approve", json={
        "set_id": set_id,
        "decisions": {str(candidate_item): STATUS_DISMISSED, str(failed_item): STATUS_DISMISSED},
        "approved": False,
    })
    assert resp.status_code == 200

    reg = client.get(f"/client-boq/review/register/{set_id}").json()
    status = {d["item"]: d["status"] for d in reg["register"]["items"]}
    assert status[candidate_item] == STATUS_DISMISSED
    assert status[failed_item] == STATUS_DISMISSED  # a failed citation may be dismissed, not confirmed


def test_closing_with_untouched_machine_findings_is_rejected_atomically() -> None:
    client = _client()
    result = _run_review(client)
    set_id = result["set_id"]
    target = next(d for d in result["register"]["items"] if d["status"] != STATUS_CITATION_FAILED)
    was = target["status"]

    response = client.post("/client-boq/review/approve", json={
        "set_id": set_id,
        "decisions": {str(target["item"]): STATUS_DISMISSED},
        "approved": True,
    })
    assert response.status_code == 409 and "machine status" in response.json()["detail"]
    assert client.get(f"/client-boq/gate/{set_id}").json()["review_approved"] is False
    after = client.get(f"/client-boq/review/register/{set_id}").json()["register"]["items"]
    assert next(item for item in after if item["item"] == target["item"])["status"] == was
