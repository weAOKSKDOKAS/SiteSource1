"""Prompt 3 — human-edited enquiry drafts through the dispatch gate.

The person reviews the composed enquiry emails, edits any draft, and confirms;
the send (mock outbox in DEMO) carries EXACTLY the edited subject/body, matched
by (trade, firm). Untouched firms keep the composed text. Offline under the DEMO
autouse fixture.
"""

from fastapi.testclient import TestClient

from api import app

client = TestClient(app)


def _shortlist_and_scope():
    case = client.get("/demo/hero").json()
    scope = client.post("/ingest", json={"tender": case["tender"]}).json()
    shortlist = client.post("/shortlist", json={"scope": scope}).json()
    return shortlist, scope, case


def test_draft_overrides_land_in_the_sent_bundles():
    shortlist, scope, case = _shortlist_and_scope()
    approvals = {"electrical": ["F-EL-02", "F-EL-04"]}

    # 1) compose without sending — the drafts the person reviews in the modal
    drafted = client.post("/dispatch", json={
        "shortlist": shortlist, "approvals": approvals,
        "scope": scope, "project_name": case["name"], "send": False,
    }).json()
    assert {b["firm_id"] for b in drafted["bundles"]} == {"F-EL-02", "F-EL-04"}
    assert all(b["status"] == "approved" for b in drafted["bundles"])
    composed = {b["firm_id"]: b for b in drafted["bundles"]}

    # 2) the person edits ONE draft; the send carries exactly the edited text
    edited_subject = "RFQ — Electrical package — please price by Friday [edited]"
    edited_body = "Dear team,\n\nPlease find our edited enquiry.\n\nBuying Team"
    sent = client.post("/dispatch", json={
        "shortlist": shortlist, "approvals": approvals,
        "scope": scope, "project_name": case["name"], "send": True,
        "draft_overrides": [
            {"trade": "electrical", "firm_id": "F-EL-02", "subject": edited_subject, "body": edited_body},
        ],
    }).json()
    by_firm = {b["firm_id"]: b for b in sent["bundles"]}
    # The person's prose is preserved, and the non-editable correlation tag is restored if the
    # edit removed it so the eventual reply can still be assigned to this tender.
    assert by_firm["F-EL-02"]["email_subject"].startswith(edited_subject)
    assert "[SiteSource Ref:" in by_firm["F-EL-02"]["email_subject"]
    assert by_firm["F-EL-02"]["email_body"] == edited_body
    assert by_firm["F-EL-02"]["status"] == "sent_mock"
    # the untouched firm keeps its composed draft
    assert by_firm["F-EL-04"]["email_subject"] == composed["F-EL-04"]["email_subject"]
    assert by_firm["F-EL-04"]["email_body"] == composed["F-EL-04"]["email_body"]


def test_blank_override_fields_keep_the_composed_value():
    shortlist, scope, case = _shortlist_and_scope()
    approvals = {"electrical": ["F-EL-02"]}
    drafted = client.post("/dispatch", json={
        "shortlist": shortlist, "approvals": approvals,
        "scope": scope, "project_name": case["name"], "send": False,
    }).json()
    composed = drafted["bundles"][0]

    sent = client.post("/dispatch", json={
        "shortlist": shortlist, "approvals": approvals,
        "scope": scope, "project_name": case["name"], "send": True,
        "draft_overrides": [
            {"trade": "electrical", "firm_id": "F-EL-02", "subject": "", "body": "Only the body was edited."},
        ],
    }).json()
    bundle = sent["bundles"][0]
    assert bundle["email_subject"] == composed["email_subject"]  # blank -> composed kept
    assert bundle["email_body"] == "Only the body was edited."


# -- /dispatch/drafts: Gmail directly, and a Gmail failure NEVER fails the dispatch ------------
def test_dispatch_drafts_in_demo_skips_gmail_and_stays_offline():
    shortlist, scope, case = _shortlist_and_scope()
    body = client.post("/dispatch/drafts", json={
        "shortlist": shortlist, "approvals": {"electrical": ["F-EL-02"]},
        "scope": scope, "project_name": case["name"],
    }).json()
    assert body["outbox_written"] is True
    assert body["drafted"] == [] and body["failed"] == []      # nothing attempted, nothing failed
    assert "DEMO" in body["message"]                            # said plainly, not silently
    assert {b["firm_id"] for b in body["bundles"]} == {"F-EL-02"}
    # the resolved recipient is exposed even in DEMO (no Gmail) — the gate can SHOW each "To:"
    to_by_firm = {r["firm_id"]: r["to"] for r in body["recipients"]}
    assert to_by_firm.get("F-EL-02")                           # F-EL-02's address-book contact resolved


def test_dispatch_drafts_with_gmail_down_returns_partial_success_never_500(monkeypatch, tmp_path):
    # The production regression this replaces: with the transport down the endpoint 500'd and the
    # UI showed a dead "Failed to fetch". Now: HTTP 200, every firm in `failed` with an actionable
    # reason, the outbox intact, and the top-level message says how to fix it and that nothing is lost.
    from schemas.models import DispatchBundle, DispatchSet

    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("GMAIL_TOKEN_PATH", str(tmp_path / "absent-token.json"))
    bundles = DispatchSet(bundles=[DispatchBundle(
        firm_id="F-EL-02", firm_name="Firm", trade="electrical",
        email_subject="RFQ [SiteSource Ref: t.F-EL-02.electrical]", email_body="please price",
    )])
    monkeypatch.setattr("api.build_dispatch", lambda *a, **k: bundles)

    resp = client.post("/dispatch/drafts", json={"shortlist": {"per_trade": {}},
                                                 "approvals": {"electrical": ["F-EL-02"]}})
    assert resp.status_code == 200                              # NEVER a 500 for a Gmail failure
    body = resp.json()
    assert body["drafted"] == [] and body["outbox_written"] is True
    assert [f["firm_id"] for f in body["failed"]] == ["F-EL-02"]
    assert "Gmail drafts unavailable" in body["message"]        # actionable, top-level
    assert "outbox" in body["message"]                          # says the work is not lost
    assert body["bundles"][0]["status"] != "drafted_gmail"      # not claimed drafted when it wasn't


def test_dispatch_drafts_resolves_the_register_enquiry_email_not_no_contact(monkeypatch, tmp_path):
    # THE BUG: a shortlisted register firm plainly HAS firms.enquiry_email but no contacts row, and
    # was reported "no contact email". It must resolve to the register address now — so when Gmail
    # is down it fails on the TRANSPORT (with the actionable Gmail reason), never for want of a To.
    from db import store
    from schemas.models import DispatchBundle, DispatchSet

    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path))
    monkeypatch.setenv("GMAIL_TOKEN_PATH", str(tmp_path / "absent.json"))  # Gmail down
    conn = store.get_connection()
    row = conn.execute(
        "SELECT f.firm_id, f.enquiry_email FROM firms f LEFT JOIN contacts c ON c.firm_id = f.firm_id "
        "WHERE f.enquiry_email != '' AND c.firm_id IS NULL LIMIT 1"
    ).fetchone()
    conn.close()
    fid, email = row["firm_id"], row["enquiry_email"]
    bundles = DispatchSet(bundles=[DispatchBundle(
        firm_id=fid, firm_name="Register Firm", trade="general",
        email_subject=f"RFQ [SiteSource Ref: t.{fid}.general]", email_body="please price")])
    monkeypatch.setattr("api.build_dispatch", lambda *a, **k: bundles)

    body = client.post("/dispatch/drafts", json={"shortlist": {"per_trade": {}}, "approvals": {}}).json()
    assert {r["firm_id"]: r["to"] for r in body["recipients"]} == {fid: email}   # register address resolved
    assert [f["firm_id"] for f in body["failed"]] == [fid]
    assert "no contact email" not in body["failed"][0]["reason"]                 # not the old bug's report


# -- GMAIL_TEST_RECIPIENT: a live-testing safety valve that never emails a real subcontractor -----
class _OkGmailService:
    """A stub Gmail service whose draft-create always succeeds — keeps the test offline (no Google
    SDK, no socket) while letting create_gmail_drafts reach the real per-firm recipient handling."""

    def users(self):
        return self

    def drafts(self):
        return self

    def create(self, userId, body):  # noqa: N803 — the Gmail API's own parameter name
        return self

    def execute(self):
        return {"id": "draft-ok"}


class _CountingGmailService(_OkGmailService):
    def __init__(self):
        self.creates = 0

    def create(self, userId, body):  # noqa: N803 — Gmail's parameter name
        self.creates += 1
        return self

    def execute(self):
        return {"id": f"draft-{self.creates}", "message": {"id": f"message-{self.creates}"}}


def _two_firm_bundles(with_email: str, no_email: str):
    from schemas.models import DispatchBundle, DispatchSet

    return DispatchSet(bundles=[
        DispatchBundle(firm_id=with_email, firm_name="Register Firm", trade="general",
                       email_subject=f"RFQ [SiteSource Ref: t.{with_email}.general]", email_body="price"),
        DispatchBundle(firm_id=no_email, firm_name="No-Email Firm", trade="general",
                       email_subject=f"RFQ [SiteSource Ref: t.{no_email}.general]", email_body="price"),
    ])


def _firm_with_a_register_email() -> str:
    from db import store

    conn = store.get_connection()
    row = conn.execute(
        "SELECT f.firm_id, f.enquiry_email FROM firms f LEFT JOIN contacts c ON c.firm_id = f.firm_id "
        "WHERE f.enquiry_email != '' AND c.firm_id IS NULL LIMIT 1"
    ).fetchone()
    conn.close()
    return row["firm_id"], row["enquiry_email"]


def test_gmail_test_recipient_overrides_every_firm_to_the_test_inbox(monkeypatch, tmp_path):
    # With the override set, EVERY draft is addressed to the operator's own inbox: a firm with a real
    # register email is redirected, and a firm with none drafts to the test inbox instead of failing
    # "no contact email". Never silent — the overridden To is on recipients[] (shown on the gate) and
    # the message opens with a TEST MODE notice. A stub Gmail service keeps it fully offline.
    with_email, _email = _firm_with_a_register_email()
    no_email = "F-NO-EMAIL-XYZ"                                   # not in the register -> resolves to nothing

    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("GMAIL_TEST_RECIPIENT", "test@example.com")
    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path))
    monkeypatch.setattr("pipeline.gmail_client.build_service", lambda: _OkGmailService())
    monkeypatch.setattr("api.build_dispatch", lambda *a, **k: _two_firm_bundles(with_email, no_email))

    body = client.post("/dispatch/drafts", json={"shortlist": {"per_trade": {}}, "approvals": {}}).json()
    to_by_firm = {r["firm_id"]: r["to"] for r in body["recipients"]}
    assert to_by_firm == {with_email: "test@example.com", no_email: "test@example.com"}   # every To overridden
    assert body["failed"] == []                                                           # no firm fails for a missing To
    assert set(body["drafted"]) == {with_email, no_email}                                 # both drafted to the test inbox
    assert body["message"].startswith("TEST MODE")                                        # loud, not a silent redirect


def test_without_the_override_a_no_email_firm_still_reports_no_contact(monkeypatch, tmp_path):
    # Env unset -> byte-for-byte the current behaviour: the firm with a register email resolves to it,
    # and the firm with none is reported "no contact email on file" (never a silent empty To).
    with_email, email = _firm_with_a_register_email()
    no_email = "F-NO-EMAIL-XYZ"

    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.delenv("GMAIL_TEST_RECIPIENT", raising=False)
    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path))
    monkeypatch.setattr("pipeline.gmail_client.build_service", lambda: _OkGmailService())
    monkeypatch.setattr("api.build_dispatch", lambda *a, **k: _two_firm_bundles(with_email, no_email))

    body = client.post("/dispatch/drafts", json={"shortlist": {"per_trade": {}}, "approvals": {}}).json()
    to_by_firm = {r["firm_id"]: r["to"] for r in body["recipients"]}
    assert to_by_firm == {with_email: email, no_email: ""}                    # the real chain, unchanged
    assert not body["message"].startswith("TEST MODE")                        # no test notice
    assert body["drafted"] == [with_email]                                    # the resolvable firm drafts as before
    reasons = {f["firm_id"]: f["reason"] for f in body["failed"]}
    assert "no contact email" in reasons[no_email]                            # the no-email firm still reported


def test_retrying_the_same_reviewed_enquiry_does_not_duplicate_the_gmail_draft(monkeypatch, tmp_path):
    from schemas.models import DispatchBundle, DispatchSet

    service = _CountingGmailService()
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("GMAIL_TEST_RECIPIENT", "test@example.com")
    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path))
    monkeypatch.setattr("pipeline.gmail_client.build_service", lambda: service)
    monkeypatch.setattr("api.build_dispatch", lambda *a, **k: DispatchSet(bundles=[DispatchBundle(
        firm_id="F1", firm_name="Firm", trade="ground_investigation:2",
        email_subject="Reviewed [SiteSource Ref: tender.F1.ground_investigation:2]",
        email_body="Exact reviewed body",
    )]))
    payload = {"shortlist": {"per_trade": {}}, "approvals": {}, "project_name": "Tender"}

    first = client.post("/dispatch/drafts", json=payload).json()
    second = client.post("/dispatch/drafts", json=payload).json()

    assert service.creates == 1
    assert first["drafted_pairs"][0]["existing"] is False
    assert second["drafted_pairs"][0]["existing"] is True
    assert second["drafted_pairs"][0]["trade"] == "ground_investigation:2"


def test_one_firm_on_two_packages_has_two_unambiguous_results(monkeypatch, tmp_path):
    from schemas.models import DispatchBundle, DispatchSet

    service = _CountingGmailService()
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("GMAIL_TEST_RECIPIENT", "test@example.com")
    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path))
    monkeypatch.setattr("pipeline.gmail_client.build_service", lambda: service)
    monkeypatch.setattr("api.build_dispatch", lambda *a, **k: DispatchSet(bundles=[
        DispatchBundle(
            firm_id="F1", firm_name="Firm", trade="ground_investigation:1",
            email_subject="One [SiteSource Ref: tender.F1.ground_investigation:1]", email_body="One",
        ),
        DispatchBundle(
            firm_id="F1", firm_name="Firm", trade="ground_investigation:2",
            email_subject="Two [SiteSource Ref: tender.F1.ground_investigation:2]", email_body="Two",
        ),
    ]))

    body = client.post("/dispatch/drafts", json={
        "shortlist": {"per_trade": {}}, "approvals": {}, "project_name": "Tender",
    }).json()

    assert service.creates == 2
    assert {(result["trade"], result["firm_id"]) for result in body["drafted_pairs"]} == {
        ("ground_investigation:1", "F1"),
        ("ground_investigation:2", "F1"),
    }


def test_post_contacts_is_disabled_in_demo():
    resp = client.post("/contacts", json={"firm_id": "F-EL-02", "trade": "electrical", "email": "x@y.com"})
    assert resp.status_code == 409  # never mutate the committed demo DB


def test_post_contacts_upserts_an_override_on_a_live_db(monkeypatch, tmp_path):
    from db import seed, store

    path = tmp_path / "live.db"
    seed.build_database(path)
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.setenv("SITESOURCE_DB", str(path))
    resp = client.post("/contacts", json={
        "firm_id": "F-EL-02", "trade": "fire_services", "email": "desk@override.example", "contact_name": "Desk"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["firm_id"] == "F-EL-02" and body["email"] == "desk@override.example"
    conn = store.get_connection(path)
    assert store.recipient_email(conn, "F-EL-02", "fire_services") == "desk@override.example"  # now wins
    conn.close()
