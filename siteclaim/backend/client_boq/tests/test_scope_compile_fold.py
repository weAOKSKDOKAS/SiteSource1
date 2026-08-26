"""Spec for the fold — the scope of record COMPILED from the register, in the register.

The Scope tab is gone. What it did — turn the register's confirmed departures, the open queries and
the applied addenda into the scope of record, then freeze it — now happens in one endpoint,
``POST /estimate/scope/compile``, called from the Register's additions panel.

The doctrine is unchanged, only the tedium is removed:

  * A CONFIRMED DEPARTURE is already the human's decision to press that position, so it maps itself
    in — a register verdict carried forward, not a machine walking a line into the scope. It lands
    as a QUALIFICATION and it is not a fallback: nothing is waiting on anyone.
  * An OPEN QUERY still maps as an unaccepted FALLBACK. It blocks the freeze until a person accepts
    or rewrites it — the whole reason the gate exists.
  * The freeze is still an explicit human action, and it is still the ONLY writer of the gate.

So every line that becomes priced is still backed by a human act: the register verdict, the
acceptance of each fallback, and the freeze itself. Compile only spares the drag-from-a-rail step
for the lines the register had already decided.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

fitz = pytest.importorskip("fitz")  # PyMuPDF


@pytest.fixture
def client(tmp_path, monkeypatch) -> TestClient:
    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path / "workspace"))
    from api import app

    return TestClient(app)


def _binder(pages: int = 12) -> bytes:
    doc = fitz.open()
    for i in range(1, pages + 1):
        doc.new_page().insert_text((72, 100), f"Binder page {i} of {pages}", fontsize=11)
    doc.set_toc([
        [1, "Conditions of Tender", 1],
        [1, "Scope of Works", 5],
        [1, "Pricing Schedule", 9],
    ])
    data = doc.tobytes()
    doc.close()
    return data


@pytest.fixture
def reviewed(client: TestClient):
    """A set with the register CLOSED — one confirmed departure, one open query — and NO scope draft
    yet. Compile is what ensures the draft, so the fixture stops short of it deliberately."""
    resp = client.post(
        "/client-boq/ingest/upload",
        data={"project_name": "fold-demo"},
        files={"files": ("binder.pdf", _binder(), "application/pdf")},
    )
    set_id = resp.json()["result"]["set_id"]
    client.post("/client-boq/ingest/manifest/approve", json={"set_id": set_id})
    client.post("/client-boq/ingest/split", json={"set_id": set_id})
    client.post("/client-boq/review/run", data={"project_name": "fold-demo", "set_id": set_id})

    items = client.get(f"/client-boq/review/register/{set_id}").json()["register"]["line_items"]
    confirmable = next(i for i in items if i["status"] != "citation_failed")
    queryable = next(i for i in items if i["item"] != confirmable["item"])
    decisions = {str(i["item"]): "dismissed" for i in items}
    decisions[str(confirmable["item"])] = "confirmed"
    decisions[str(queryable["item"])] = "query"
    client.post("/client-boq/review/approve", json={
        "set_id": set_id, "decisions": decisions, "approved": True,
    })
    return client, set_id


def _compile(client: TestClient, set_id: str) -> dict:
    resp = client.post("/client-boq/estimate/scope/compile", json={"set_id": set_id})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _update_item(client: TestClient, set_id: str, item_id: str, **fields) -> dict:
    resp = client.post("/client-boq/estimate/scope/item",
                       json={"set_id": set_id, "item_id": item_id, **fields})
    assert resp.status_code == 200, resp.text
    return resp.json()


# ---------------------------------------------------------------------------
# Compile maps the register — and ensures the seed draft in DEMO
# ---------------------------------------------------------------------------
def test_compile_pulls_the_register_into_the_additions(reviewed):
    client, set_id = reviewed
    body = _compile(client, set_id)

    sections = {i["section"] for i in body["items"]}
    assert "qualifications" in sections, "a confirmed departure becomes a qualification"
    assert "fallbacks" in sections, "an open query becomes a fallback"

    # The departure carries the register's own decision — it is not a fallback and nothing waits.
    dep = next(i for i in body["items"] if i["section"] == "qualifications")
    assert dep["is_fallback"] is False
    # The open query is a fallback nobody has accepted.
    rfi = next(i for i in body["items"] if i["section"] == "fallbacks")
    assert rfi["is_fallback"] is True and rfi["accepted"] is False


def test_compile_ensures_the_seed_draft_so_freezing_is_possible(reviewed):
    """The letter-seed draft did not exist in the fixture. Compile runs it inline in DEMO, so the
    approve endpoint no longer 404s for a missing draft."""
    client, set_id = reviewed
    assert client.get(f"/client-boq/estimate/scope/{set_id}").status_code == 404
    _compile(client, set_id)
    assert client.get(f"/client-boq/estimate/scope/{set_id}").status_code == 200


# ---------------------------------------------------------------------------
# The gate survives the fold
# ---------------------------------------------------------------------------
def test_an_open_query_blocks_the_freeze_until_it_is_accepted(reviewed):
    client, set_id = reviewed
    body = _compile(client, set_id)
    assert body["blocking"], "an unaccepted fallback must be reported as blocking"

    refused = client.post("/client-boq/estimate/scope/approve",
                          json={"set_id": set_id, "approved": True})
    assert refused.status_code == 409, "freezing over an unaccepted fallback is refused"

    rfi = next(i for i in body["items"] if i["is_fallback"])
    _update_item(client, set_id, rfi["item_id"], accept=True)

    after = _compile(client, set_id)
    assert after["blocking"] == [], "accepting the fallback clears the block"
    frozen = client.post("/client-boq/estimate/scope/approve",
                         json={"set_id": set_id, "approved": True})
    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["scope_approved"] is True


# ---------------------------------------------------------------------------
# Idempotent, and a person's work is never overwritten
# ---------------------------------------------------------------------------
def test_recompiling_preserves_edits_and_accepts_and_does_not_duplicate(reviewed):
    client, set_id = reviewed
    first = _compile(client, set_id)
    count = len(first["items"])

    # A person edits the departure line and accepts the fallback.
    dep = next(i for i in first["items"] if not i["is_fallback"])
    rfi = next(i for i in first["items"] if i["is_fallback"])
    _update_item(client, set_id, dep["item_id"],
                 text="We price the temporary works to our own method statement.")
    _update_item(client, set_id, rfi["item_id"], accept=True)

    again = _compile(client, set_id)
    assert len(again["items"]) == count, "compile is a sync, not an append — no duplicates"
    dep_again = next(i for i in again["items"] if i["item_id"] == dep["item_id"])
    rfi_again = next(i for i in again["items"] if i["item_id"] == rfi["item_id"])
    assert dep_again["text"].startswith("We price the temporary works")
    assert dep_again["badge"] == "user", "editing stamps the line the person's own"
    assert rfi_again["accepted"] is True, "an accepted fallback stays accepted across a recompile"
