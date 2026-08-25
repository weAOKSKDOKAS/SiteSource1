"""Mock outbox for dispatched bundles — a JSON file, never the network.

``send_mock`` flips each bundle's status to ``sent_mock`` and appends a timestamped
record to ``backend/fixtures/out/outbox.json``. There is no SMTP, no socket, no
external call: "sending" is recording. The UI renders the outbox so the demo can
show that the right bundle went to the right firm.
"""

from __future__ import annotations

import datetime as _dt
import base64
import hashlib
import json
import threading
import uuid
from pathlib import Path

from schemas.models import DispatchSet, DispatchStatus

OUTBOX_PATH = Path(__file__).resolve().parents[1] / "fixtures" / "out" / "outbox.json"
_OUTBOX_LOCK = threading.RLock()


def read_outbox(outbox_path: Path | str = OUTBOX_PATH) -> list[dict]:
    with _OUTBOX_LOCK:
        path = Path(outbox_path)
        if not path.is_file():
            return []
        return json.loads(path.read_text(encoding="utf-8"))


def _write_outbox(records: list[dict], outbox_path: Path | str) -> None:
    """Write a complete JSON value via a same-directory replace, never a half-written audit."""
    path = Path(outbox_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    pending.write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
    pending.replace(path)


def _freeze_attachments(raw: list[dict], outbox_path: Path | str) -> list[dict]:
    """Store each attachment blob once and return a small, reconstructable manifest."""
    asset_dir = Path(outbox_path).parent / f"{Path(outbox_path).stem}.assets"
    manifest: list[dict] = []
    for att in raw:
        data = base64.b64decode(str(att.get("content_b64", "")), validate=True)
        digest = hashlib.sha256(data).hexdigest()
        asset_dir.mkdir(parents=True, exist_ok=True)
        blob = asset_dir / digest
        if not blob.is_file():
            pending = asset_dir / f".{digest}.{uuid.uuid4().hex}.tmp"
            pending.write_bytes(data)
            try:
                pending.replace(blob)
            finally:
                if pending.exists():
                    pending.unlink()
        manifest.append({
            "filename": str(att.get("filename", "")),
            "mime": str(att.get("mime", "application/octet-stream")),
            "sha256": digest,
            "size": len(data),
            "content_path": str(blob),
        })
    return manifest


def record_prepared(drafts: list[dict], outbox_path: Path | str = OUTBOX_PATH) -> list[dict]:
    """Freeze exact Gmail-ready enquiries locally without claiming they were sent.

    ``/dispatch/drafts`` has always returned ``outbox_written=true`` and promised that a Gmail
    failure leaves the work in the outbox, but it never wrote anything.  Store the reviewed body,
    resolved recipient, correlation ref, and fully materialised attachment payloads so the draft
    can actually be reconstructed after browser state is gone.  Exact retries replace the same
    idempotency key instead of adding an indistinguishable duplicate.  ``prepared`` is not sent.
    """
    with _OUTBOX_LOCK:
        timestamp = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
        records = read_outbox(outbox_path)
        by_key = {
            str(record.get("idempotency_key")): i
            for i, record in enumerate(records)
            if record.get("idempotency_key")
        }
        prepared: list[dict] = []
        for draft in drafts:
            attachments = _freeze_attachments(draft.get("attachments") or [], outbox_path)
            identity = {
                "firm_id": str(draft.get("firm_id", "")),
                "firm_name": str(draft.get("firm_name", "")),
                "trade": str(draft.get("trade", "")),
                "to": str(draft.get("to", "")),
                "email_subject": str(draft.get("subject", "")),
                "email_body": str(draft.get("body", "")),
                "ref": str(draft.get("ref", "")),
                "attachments": attachments,
            }
            canonical = json.dumps(identity, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            prior = records[by_key[key]] if key in by_key else {}
            frozen = {
                **identity,
                "status": prior.get("status", "prepared"),
                "prepared_at": prior.get("prepared_at", timestamp),
                "idempotency_key": key,
            }
            # Preserve the Gmail identity on an exact retry. It makes this endpoint idempotent
            # after a response is lost or the operator refreshes and clicks again.
            for field in ("gmail_draft_id", "gmail_message_id", "drafted_at"):
                if prior.get(field):
                    frozen[field] = prior[field]
            if key in by_key:
                records[by_key[key]] = frozen
            else:
                by_key[key] = len(records)
                records.append(frozen)
            prepared.append(frozen)
        _write_outbox(records, outbox_path)
        return prepared


def mark_prepared_drafted(
    idempotency_key: str,
    draft_id: str,
    message_id: str,
    outbox_path: Path | str = OUTBOX_PATH,
) -> None:
    """Attach Gmail's identities to one frozen outbox entry immediately after creation."""
    with _OUTBOX_LOCK:
        records = read_outbox(outbox_path)
        for record in records:
            if record.get("idempotency_key") == idempotency_key:
                record.update({
                    "status": "drafted_gmail",
                    "gmail_draft_id": draft_id,
                    "gmail_message_id": message_id,
                    "drafted_at": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds"),
                })
                _write_outbox(records, outbox_path)
                return
    raise OSError("prepared enquiry disappeared before its Gmail draft could be recorded")


def send_mock(dispatch_set: DispatchSet, outbox_path: Path | str = OUTBOX_PATH) -> DispatchSet:
    """Record the bundles as 'sent' and return the set with status ``sent_mock``."""
    sent = DispatchSet(
        bundles=[b.model_copy(update={"status": DispatchStatus.SENT_MOCK}) for b in dispatch_set.bundles]
    )
    timestamp = _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")
    with _OUTBOX_LOCK:
        records = read_outbox(outbox_path)
        for bundle in sent.bundles:
            records.append({
                "firm_id": bundle.firm_id,
                "firm_name": bundle.firm_name,
                "trade": bundle.trade,
                "email_subject": bundle.email_subject,
                "bundle_doc_refs": bundle.bundle_doc_refs,
                "sent_at": timestamp,
            })
        _write_outbox(records, outbox_path)
    return sent
