"""The Gmail reply poller (inbound n8n-trigger replacement) — fully offline: a stubbed Gmail
service, a scripted processor, no Google SDK, no socket. The poller is transport only: it feeds
the SAME shared processing path the /inbound-reply route runs (proven by the agreement test)."""

from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from pipeline import reply_loop, reply_poller
from pipeline.tests.test_gmail_client import StubService, _b64url
from pipeline.workspace import Workspace


def _message(mid: str, ref: str, filename: str = "return.xlsx", data: bytes = b"PK-bytes") -> tuple[dict, dict]:
    """(list entry, get_results payload) for one reply message carrying ``ref`` + one attachment.
    The single payload serves both the metadata read (headers) and the attachment walk (parts)."""
    payload = {"payload": {
        "headers": [{"name": "Subject", "value": f"Re: RFQ [SiteSource Ref: {ref}]"}],
        "filename": "", "body": {},
        "parts": [{"filename": filename, "body": {"data": _b64url(data)}}],
    }}
    return {"id": mid}, payload


def _service(*messages: tuple[dict, dict]) -> StubService:
    return StubService(
        list_result={"messages": [m for m, _p in messages]},
        get_results={m["id"]: p for m, p in messages},
    )


class Recorder:
    """A scripted processor: records every (ref, attachments) call, returns a fixed status."""

    def __init__(self, status="matched"):
        self.calls: list[tuple[str, list]] = []
        self.status = status

    def __call__(self, ref, attachments):
        self.calls.append((ref, attachments))
        return self.status


def test_poll_once_feeds_each_new_message_to_the_processor_and_persists_the_id(tmp_path):
    ws = Workspace(tmp_path)
    svc = _service(_message("m1", "t.f1.gi:H", data=b"xlsx-1"))
    rec = Recorder()
    summary = reply_poller.poll_once(rec, workspace=ws, service=svc)
    assert summary == {"found": 1, "processed": 1, "skipped": 0, "own": 0, "unmatched": 0, "failed": 0}
    assert rec.calls == [("t.f1.gi:H", [("return.xlsx", b"xlsx-1")])]  # ref + real bytes handed over
    assert reply_poller.load_processed(ws)["m1"]["status"] == "matched"  # persisted for idempotency


def test_poll_once_dedupes_on_the_persisted_message_id(tmp_path):
    # The idempotency requirement: the poller re-reads the inbox, so a processed message_id is
    # skipped on every later sweep — including after a restart (the file persists).
    ws = Workspace(tmp_path)
    svc = _service(_message("m1", "t.f1.gi:H"))
    rec = Recorder()
    reply_poller.poll_once(rec, workspace=ws, service=svc)
    summary2 = reply_poller.poll_once(rec, workspace=ws, service=svc)
    assert len(rec.calls) == 1                                    # processed exactly once
    assert summary2 == {"found": 1, "processed": 0, "skipped": 1, "own": 0, "unmatched": 0, "failed": 0}


def test_an_unresolvable_ref_is_reported_never_dropped(tmp_path):
    ws = Workspace(tmp_path)
    svc = _service(_message("m9", "unknown.ref.x"))
    summary = reply_poller.poll_once(Recorder(status="unmatched"), workspace=ws, service=svc)
    assert summary["unmatched"] == 1 and summary["processed"] == 0
    assert reply_poller.load_processed(ws)["m9"]["status"] == "unmatched"   # surfaced on the record
    assert reply_poller.poller_state()["unmatched_total"] >= 1              # and on the status surface


def test_gmail_down_records_the_error_and_never_raises(tmp_path):
    class DownService(StubService):
        def list(self, userId, q, maxResults):
            return type("C", (), {"execute": lambda self_: (_ for _ in ()).throw(RuntimeError("offline"))})()

    ws = Workspace(tmp_path)
    summary = reply_poller.poll_once(Recorder(), workspace=ws, service=DownService())
    assert summary == {"found": 0, "processed": 0, "skipped": 0, "own": 0, "unmatched": 0, "failed": 0}
    assert "offline" in reply_poller.poller_state()["last_error"]


def test_a_poisoned_message_is_recorded_failed_and_does_not_stall_the_sweep(tmp_path):
    ws = Workspace(tmp_path)
    svc = _service(_message("bad", "t.f1.gi:H"), _message("good", "t.f2.gi:H"))

    def flaky(ref, attachments):
        if ref == "t.f1.gi:H":
            raise ValueError("unreadable attachment")
        return "matched"

    summary = reply_poller.poll_once(flaky, workspace=ws, service=svc)
    assert summary["failed"] == 1 and summary["processed"] == 1   # the good message still lands
    processed = reply_poller.load_processed(ws)
    assert processed["bad"]["status"].startswith("error:")        # visible reason, not silence
    assert processed["good"]["status"] == "matched"


def test_ref_extraction_from_a_reply_subject():
    assert reply_poller.ref_from_subject("Re: RFQ — GI [SiteSource Ref: ge-2026-14.f1.gi:H]") == "ge-2026-14.f1.gi:H"
    assert reply_poller.ref_from_subject("no tag here") == ""


def test_polling_is_off_in_demo_and_on_by_default_once_gmail_is_connected(monkeypatch):
    """The four states of `polling_enabled()`, with the credential pinned in BOTH directions.

    The credential is what decides the UNSET case — automatic collection is the product, so an
    install with Gmail connected polls without being told to, and an install with nothing to poll
    stays quiet rather than logging a failure every tick. This test used to leave
    `GOOGLE_CLIENT_ID` / `GOOGLE_CLIENT_SECRET` to whatever the machine happened to have, so it
    read "off by default" on a developer box with no credential and failed on one with. The
    environment is not the subject of the test: both vars are set explicitly for each case.
    """
    connected = {"GOOGLE_CLIENT_ID": "cid", "GOOGLE_CLIENT_SECRET": "secret"}

    # 1. DEMO, explicitly enabled -> still OFF. Absolute: the demo and the suite stay offline.
    for k, v in connected.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("GMAIL_POLLING_ENABLED", "true")
    assert reply_poller.polling_enabled() is False

    # 2. Outside DEMO, unset, NO credential -> OFF. The real default-off case: there is nothing to
    #    poll, and every tick would be an error in a loop.
    monkeypatch.setenv("DEMO_MODE", "false")
    monkeypatch.delenv("GMAIL_POLLING_ENABLED", raising=False)
    for k in connected:
        monkeypatch.delenv(k, raising=False)
    assert reply_poller.polling_enabled() is False

    # 3. Outside DEMO, unset, credential AND a usable token PRESENT -> ON. The default that makes
    #    the machine wait at the outbox; the self-ingest guard is what makes it safe, not an
    #    opt-in flag. Both halves of "connected" are pinned: a credential with no usable token
    #    must NOT poll (it would log the same guaranteed failure every tick), and this test used
    #    to stub only the credential half.
    from pipeline import gmail_client

    for k, v in connected.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setattr(gmail_client, "token_state", lambda: ("valid", ""))
    assert reply_poller.polling_enabled() is True

    # 4. The explicit override still wins in both directions.
    monkeypatch.setenv("GMAIL_POLLING_ENABLED", "false")
    assert reply_poller.polling_enabled() is False
    monkeypatch.setenv("GMAIL_POLLING_ENABLED", "true")
    for k in connected:
        monkeypatch.delenv(k, raising=False)     # true means true, credential or not
    assert reply_poller.polling_enabled() is True


# -- the route and the poller run the SAME processing path (one shared function) --------------
def _priced_return_xlsx(tmp_path) -> bytes:
    """Our own dispatched SoR sheet returned with rates filled — parses with NO model call."""
    from pipeline.stage_03_dispatch.attachments import generate_sor_sheet
    from schemas.models import SorItem, TradeWorkPackage

    pkg = TradeWorkPackage(
        trade="external_works", scope_summary="Landscape",
        sor_items=[SorItem(item_ref="R-01", description="Soft landscape", unit="m2", qty=200.0)],
        source_refs=["Schedule of Rates"],
    )
    path = generate_sor_sheet(pkg, "GE/2026/14", tmp_path / "reply.xlsx")
    wb = load_workbook(path)
    ws = wb.active
    header_row = next(r for r in range(1, ws.max_row + 1) if ws.cell(row=r, column=1).value == "Item")
    for r in range(header_row + 1, ws.max_row + 1):
        if ws.cell(row=r, column=1).value == "R-01":
            ws.cell(row=r, column=5, value=350)
    buffer = BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


def test_route_and_poller_agree_because_they_share_one_processing_function(tmp_path, monkeypatch):
    # The regression the refactor must hold: the HTTP route and the poller call the SAME
    # process_inbound_reply — the stored reply records are identical either way.
    import api

    monkeypatch.setenv("DEMO_MODE", "false")
    xlsx = _priced_return_xlsx(tmp_path)
    ref = "ge-2026-14.TGD-LAND.external_works"

    # (a) the HTTP route, in its own workspace
    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path / "route-ws"))
    ws_a = Workspace()
    reply_loop.record_dispatch(ws_a, ref, "GE/2026/14", "TGD-LAND", "external_works")
    client = TestClient(api.app)
    resp = client.post("/inbound-reply", files={"files": ("return.xlsx", xlsx,
                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
                       data={"ref": ref})
    assert resp.status_code == 200 and resp.json()["status"] == "matched"
    via_route = [r.model_dump() for r in reply_loop.tender_replies(ws_a, "GE/2026/14")]

    # (b) the poller, in a fresh workspace, same bytes arriving as a Gmail attachment
    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path / "poller-ws"))
    ws_b = Workspace()
    reply_loop.record_dispatch(ws_b, ref, "GE/2026/14", "TGD-LAND", "external_works")
    svc = _service(_message("m1", ref, data=xlsx))
    summary = reply_poller.poll_once(api._poller_process_reply, workspace=ws_b, service=svc)
    assert summary["processed"] == 1
    via_poller = [r.model_dump() for r in reply_loop.tender_replies(ws_b, "GE/2026/14")]

    assert via_route == via_poller                                # identical stored replies
    assert via_route and via_route[0]["line_items"]               # and a real priced return landed


def test_a_page_capped_reply_is_still_counted_matched(tmp_path):
    """The processor DECORATES its status ("matched (2 page-cap warning(s))") so the processed
    record says a page was dropped. An equality test on the whole string counted every such reply
    unmatched — a filed reply reported as needing manual assignment. The verdict is the first word."""
    ws = Workspace(tmp_path)
    svc = _service(_message("m1", "t.f1.gi:H"))
    summary = reply_poller.poll_once(
        Recorder(status="matched (2 page-cap warning(s))"), workspace=ws, service=svc)
    assert summary["processed"] == 1 and summary["unmatched"] == 0
    # The decorated string is exactly what the processed record keeps — that is its purpose.
    assert reply_poller.load_processed(ws)["m1"]["status"] == "matched (2 page-cap warning(s))"


def test_a_mid_sweep_failure_survives_on_the_status_surface(tmp_path):
    """`last_error` was cleared unconditionally at the end of every sweep, erasing the transport
    error recorded a few lines up — the surface read clean over a message retrying forever."""
    class HalfDown(StubService):
        def get(self, userId, id, **kwargs):  # noqa: A002 — the Gmail API's own parameter name
            # The metadata pass (list enrichment) succeeds for both; only the FULL get that
            # fetches "bad"'s attachments blips — the per-message transport-failure path.
            if id == "bad" and kwargs.get("format") != "metadata":
                return type("C", (), {"execute": lambda self_: (_ for _ in ()).throw(
                    RuntimeError("quota blip"))})()
            return super().get(userId, id, **kwargs)

    good_entry, good_payload = _message("good", "t.f2.gi:H")
    bad_entry, bad_payload = _message("bad", "t.f1.gi:H")
    svc = HalfDown(list_result={"messages": [bad_entry, good_entry]},
                   get_results={"good": good_payload, "bad": bad_payload})
    ws = Workspace(tmp_path)
    summary = reply_poller.poll_once(Recorder(), workspace=ws, service=svc)
    state = reply_poller.poller_state()
    assert summary["failed"] == 1 and summary["processed"] == 1
    assert state["last_failed"] == 1, "the count of per-message failures is on the surface"
    assert "quota blip" in state["last_error"], "the mid-sweep error survived the sweep's end"


def test_dispatch_rows_count_outstanding_from_the_drafts_state_and_promote_on_sighting(tmp_path):
    """Nothing in the app can watch the operator press Send inside Gmail, so `drafted_gmail` is
    the shipping path's terminal in-app state — it must start the awaiting bookkeeping, or the
    outstanding count, the awaiting notes, and fallback matching are dead on the only live path.
    The poller's sighting of the sent message (the outbound header) promotes the row to `sent`."""
    ws = Workspace(tmp_path)
    reply_loop.record_dispatch(ws, "t.f1.gi:H", "tender-1", "f1", "gi:H", state="drafted_gmail")
    reply_loop.record_dispatch(ws, "t.f2.gi:H", "tender-1", "f2", "gi:H", state="legacy-unknown")
    outstanding = reply_loop.outstanding_dispatches(ws)
    assert [row["ref"] for row in outstanding] == ["t.f1.gi:H"], \
        "a Gmail draft is outstanding; a legacy row with an unknown state still is not"

    # The sent RFQ comes back carrying the outbound header: proof of the send, not a reply.
    entry, payload = _message("own1", "t.f1.gi:H")
    payload["payload"]["headers"].append({"name": "X-SiteSource-Outbound", "value": "1"})
    entry["outbound"] = True
    svc = _service((entry, payload))
    summary = reply_poller.poll_once(Recorder(), workspace=ws, service=svc)
    assert summary["own"] == 1
    rows = {row["ref"]: row for row in reply_loop.dispatch_records(ws)}
    assert rows["t.f1.gi:H"]["state"] == "sent", "the sighting promoted the row to its precise state"
