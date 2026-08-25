"""The outbound layer drafts what the bridge prepared — and only from the frozen record.

RULED boundary (see ``bridge/tests/test_scaffold.py``): the bridge freezes the exact reviewed
content into the durable outbox and records that it did; ``pipeline.outbound`` is the only layer
that hands a record to the mail provider. These tests pin the seam itself: the draft is built
from the OUTBOX record (attachments rebuilt from the frozen asset store, not passed through
memory), the provider's identities land back on the outbox entry, and a provider failure
surfaces as the neutral ``OutboundUnavailable`` with the record intact and retryable.
"""

from __future__ import annotations

import base64

import pytest

from db.outbox import read_outbox, record_prepared
from pipeline import outbound


def _prepared(tmp_path, body: bytes = b"workbook-bytes"):
    outbox_path = tmp_path / "outbox.json"
    record = record_prepared([{
        "firm_id": "client", "firm_name": "ND/2025/04", "trade": "tender_submission",
        "to": "client@example.com", "subject": "Tender submission", "body": "Please find attached.",
        "ref": "nd-2025-04/rev-1",
        "attachments": [{"filename": "priced-bq.xlsx",
                         "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                         "content_b64": base64.b64encode(body).decode("ascii")}],
    }], outbox_path)[0]
    return record, outbox_path


def test_the_draft_is_built_from_the_frozen_record_and_ids_land_on_it(tmp_path, monkeypatch):
    record, outbox_path = _prepared(tmp_path)
    seen: dict = {}

    def fake_create(to, subject, body, attachments, *, ref=""):
        seen.update(to=to, subject=subject, body=body, attachments=attachments, ref=ref)
        return "draft-9", "msg-7"

    from pipeline import gmail_client

    monkeypatch.setattr(gmail_client, "create_draft_ids", fake_create)
    result = outbound.draft_prepared(record, outbox_path)

    assert seen["to"] == "client@example.com" and seen["ref"] == "nd-2025-04/rev-1"
    # Rebuilt from the asset store — the frozen bytes, not a re-render.
    assert seen["attachments"] == [("priced-bq.xlsx", b"workbook-bytes")]
    assert result["gmail_draft_id"] == "draft-9" and result["gmail_message_id"] == "msg-7"
    assert result["status"] == "drafted_gmail"

    stamped = read_outbox(outbox_path)[0]
    assert stamped["gmail_draft_id"] == "draft-9"
    assert stamped["status"] == "drafted_gmail"


def test_a_provider_failure_is_neutral_and_leaves_the_record_prepared(tmp_path, monkeypatch):
    record, outbox_path = _prepared(tmp_path)

    from pipeline import gmail_client

    def refuse(*_a, **_k):
        raise gmail_client.GmailUnavailable("no token")

    monkeypatch.setattr(gmail_client, "create_draft_ids", refuse)
    with pytest.raises(outbound.OutboundUnavailable, match="no token"):
        outbound.draft_prepared(record, outbox_path)

    intact = read_outbox(outbox_path)[0]
    assert intact["status"] == "prepared", "nothing claimed drafted"
    assert not intact.get("gmail_draft_id")


def test_a_missing_frozen_attachment_refuses_rather_than_drafting_a_lighter_email(
    tmp_path, monkeypatch,
):
    record, outbox_path = _prepared(tmp_path)
    from pathlib import Path

    Path(record["attachments"][0]["content_path"]).unlink()

    from pipeline import gmail_client

    monkeypatch.setattr(gmail_client, "create_draft_ids",
                        lambda *a, **k: pytest.fail("the provider must not be reached"))
    with pytest.raises(outbound.OutboundUnavailable, match="missing from the outbox asset store"):
        outbound.draft_prepared(record, outbox_path)
