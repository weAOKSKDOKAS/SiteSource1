"""An unread page fails closed at the APPROVAL gate, not at the read. RULED.

Both wrong ends of this have now been tried. Originally a failed chunk was swallowed and a
register assembled from fewer clauses than the pack contains could be APPROVED — a sign-off over
pages nobody saw. An automated pass then inverted it: the READ raised, which destroyed every
clause that had been read (a rate-limit on chunk 40 of 41 threw away 40 chunks of paid work) and
broke every caller that reviews a set with a deliberately absent file.

The ruled shape keeps both truths, and this file pins the gate half of it (the read half is
pinned in ``test_review_ingest_parallel.py``): the run records what it could not read on
``ParsedDocumentSet.unread``, per-line verdicts stay recordable meanwhile, and
``/review/approve`` refuses to CLOSE the register while any gap stands — naming the parts, so
the re-run is targeted.
"""

from __future__ import annotations

import json

from fastapi.testclient import TestClient


def _client() -> TestClient:
    from api import app

    return TestClient(app)


def _reviewed_set(client: TestClient) -> tuple[str, dict]:
    resp = client.post("/client-boq/review/run", data={"project_name": "unread-gate"},
                       files={"files": ("subcontract.pdf", b"%PDF-1.4 demo", "application/pdf")})
    assert resp.status_code == 200
    result = resp.json()["result"]
    return result["set_id"], result["register"]


def _record_gap(set_id: str, sentences: list[str]) -> None:
    """Write recorded gaps into the stored parse, as a live run would have."""
    from client_boq import store

    conn = store.get_conn()
    try:
        row = conn.execute(
            "SELECT parsed_json FROM client_boq_document_sets WHERE set_id = ?", (set_id,)
        ).fetchone()
        blob = json.loads(row["parsed_json"])
        blob["unread"] = sentences
        conn.execute(
            "UPDATE client_boq_document_sets SET parsed_json = ? WHERE set_id = ?",
            (json.dumps(blob), set_id),
        )
        conn.commit()
    finally:
        conn.close()


def test_the_register_cannot_close_over_an_unread_part() -> None:
    client = _client()
    set_id, register = _reviewed_set(client)
    _record_gap(set_id, ["02-cc Conditions of Contract: its split PDF is missing"])

    # Every line decided — the gap must be the ONLY thing standing, so this failure cannot be
    # mistaken for the all-lines-decided rule.
    decisions = {str(item["item"]): "dismissed" for item in register["items"]}

    refused = client.post("/client-boq/review/approve", json={
        "set_id": set_id, "decisions": decisions, "approved": True,
    })
    assert refused.status_code == 409
    detail = refused.json()["detail"]
    assert "never read" in detail
    assert "02-cc Conditions of Contract" in detail, "the gap is NAMED, so the re-run is targeted"

    # Verdicts stay recordable while the gap stands — only CLOSING is refused.
    recorded = client.post("/client-boq/review/approve", json={
        "set_id": set_id, "decisions": decisions, "approved": False,
    })
    assert recorded.status_code == 200

    # The gap repaired (a re-run that read everything), the same close succeeds.
    _record_gap(set_id, [])
    closed = client.post("/client-boq/review/approve", json={
        "set_id": set_id, "decisions": decisions, "approved": True,
    })
    assert closed.status_code == 200, closed.text


def test_a_parse_saved_before_the_field_existed_still_approves() -> None:
    """Legacy parses have no ``unread`` key at all; that must read as "no recorded gaps", not as
    a refusal — an approved historical set must not become unapprovable by upgrade."""
    from client_boq import store

    client = _client()
    set_id, register = _reviewed_set(client)

    conn = store.get_conn()
    try:
        row = conn.execute(
            "SELECT parsed_json FROM client_boq_document_sets WHERE set_id = ?", (set_id,)
        ).fetchone()
        blob = json.loads(row["parsed_json"])
        blob.pop("unread", None)
        conn.execute(
            "UPDATE client_boq_document_sets SET parsed_json = ? WHERE set_id = ?",
            (json.dumps(blob), set_id),
        )
        conn.commit()
    finally:
        conn.close()

    decisions = {str(item["item"]): "dismissed" for item in register["items"]}
    closed = client.post("/client-boq/review/approve", json={
        "set_id": set_id, "decisions": decisions, "approved": True,
    })
    assert closed.status_code == 200, closed.text
