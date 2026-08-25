"""Outbound drafting for PREPARED outbox records — the only layer between a frozen record and
the mail provider.

The split, and why it is load-bearing (ruled): the BRIDGE carries a tender into routing and
sends nothing. It prepares — validates the approval, freezes the exact reviewed content into the
durable outbox (``db.outbox.record_prepared``) and records its own draft row. THIS module
drafts: it hands one frozen record to the provider and writes the provider's identities back
onto the outbox entry (``db.outbox.mark_prepared_drafted``). ``bridge/tests/test_scaffold.py``
enforces the boundary — the scaffold modules may not even say the provider's name, and no bridge
module may import ``gmail_client``.

The attachment bytes are REBUILT from the outbox's frozen manifest rather than passed between
layers, which is the whole point of freezing them: the draft can be recreated after the browser,
the process, and the original bytes are gone.
"""

from __future__ import annotations

from pathlib import Path


class OutboundUnavailable(RuntimeError):
    """The mail provider cannot draft right now. The prepared outbox record is intact, and an
    exact retry reuses the same idempotency key rather than duplicating the work."""


def _attachment_bytes(record: dict) -> list[tuple[str, bytes]]:
    """``(filename, bytes)`` for each frozen attachment, read back from the outbox asset store."""
    out: list[tuple[str, bytes]] = []
    for att in record.get("attachments") or []:
        path = Path(str(att.get("content_path", "")))
        if not path.is_file():
            raise OutboundUnavailable(
                f"the frozen attachment {att.get('filename', '?')!r} is missing from the outbox "
                f"asset store ({path}); re-prepare the draft to rebuild it")
        out.append((str(att.get("filename", "")), path.read_bytes()))
    return out


def draft_prepared(record: dict, outbox_path: Path | str) -> dict:
    """Create a provider draft for ONE prepared outbox record and stamp its identities back.

    Returns the fields a submission response merges in verbatim. Raises
    :class:`OutboundUnavailable` when the provider refuses — the record stays ``prepared``.
    """
    from db.outbox import mark_prepared_drafted
    from pipeline.gmail_client import GmailUnavailable, create_draft_ids

    try:
        draft_id, message_id = create_draft_ids(
            str(record.get("to", "")), str(record.get("email_subject", "")),
            str(record.get("email_body", "")), _attachment_bytes(record),
            ref=str(record.get("ref", "")),
        )
    except GmailUnavailable as exc:
        raise OutboundUnavailable(str(exc)) from exc
    mark_prepared_drafted(str(record.get("idempotency_key", "")), draft_id, message_id,
                          outbox_path)
    return {
        "gmail_draft_id": draft_id,
        "gmail_message_id": message_id,
        "status": "drafted_gmail",
        "message": "Gmail draft created. Review it in Gmail before sending.",
    }
