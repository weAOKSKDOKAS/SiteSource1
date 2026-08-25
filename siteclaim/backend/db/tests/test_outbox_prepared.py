"""The Gmail hand-off's durable, idempotent local outbox."""

import base64
import json
from pathlib import Path

from db.outbox import mark_prepared_drafted, read_outbox, record_prepared


def _draft(content: bytes = b"priced return") -> dict:
    return {
        "firm_id": "F1",
        "firm_name": "Firm One",
        "trade": "ground_investigation:2",
        "to": "firm@example.test",
        "subject": "Edited subject [SiteSource Ref: tender.F1.ground_investigation:2]",
        "body": "The exact reviewed body.",
        "ref": "tender.F1.ground_investigation:2",
        "attachments": [{
            "filename": "return.xlsx",
            "mime": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "content_b64": base64.b64encode(content).decode("ascii"),
        }],
    }


def test_prepared_outbox_freezes_exact_reviewed_text_and_reconstructable_attachments(tmp_path):
    path = tmp_path / "outbox.json"

    record = record_prepared([_draft()], path)[0]

    stored = json.loads(path.read_text(encoding="utf-8"))[0]
    assert stored["email_subject"] == _draft()["subject"]
    assert stored["email_body"] == _draft()["body"]
    manifest = stored["attachments"][0]
    assert manifest["size"] == len(b"priced return")
    assert manifest["sha256"]
    assert Path(manifest["content_path"]).read_bytes() == b"priced return"
    assert record["status"] == "prepared"


def test_an_exact_retry_is_one_record_and_preserves_gmail_identity(tmp_path):
    path = tmp_path / "outbox.json"
    first = record_prepared([_draft()], path)[0]
    mark_prepared_drafted(first["idempotency_key"], "draft-1", "message-1", path)

    retried = record_prepared([_draft()], path)[0]

    assert len(read_outbox(path)) == 1
    assert retried["status"] == "drafted_gmail"
    assert retried["gmail_draft_id"] == "draft-1"
    assert retried["gmail_message_id"] == "message-1"


def test_a_material_edit_gets_a_new_idempotency_key(tmp_path):
    path = tmp_path / "outbox.json"
    first = record_prepared([_draft()], path)[0]
    edited = _draft()
    edited["body"] = "A revised reviewed body."

    second = record_prepared([edited], path)[0]

    assert first["idempotency_key"] != second["idempotency_key"]
    assert len(read_outbox(path)) == 2


def test_the_latest_reviewed_text_can_be_recovered_after_a_browser_refresh(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import api
    from pipeline.workspace import Workspace

    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path))
    path = Workspace().artifacts_dir("tender-1", create=True) / "outbox.json"
    first = _draft()
    record_prepared([first], path)
    revised = _draft()
    revised["body"] = "The operator's later reviewed body."
    record_prepared([revised], path)

    body = TestClient(api.app).get("/dispatch/prepared/tender-1").json()

    assert len(body["drafts"]) == 1
    assert body["drafts"][0]["trade"] == "ground_investigation:2"
    assert body["drafts"][0]["body"] == "The operator's later reviewed body."
