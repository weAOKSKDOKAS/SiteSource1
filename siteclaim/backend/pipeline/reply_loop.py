"""The reply loop — correlate an inbound subcontractor reply to its tender/firm/trade.

Closing the loop so an emailed reply lands in the right tender's comparison without a
manual upload. Two matchers, in strict order:

1. **Correlation ref (primary, deterministic).** On dispatch a stable ref
   ``<tender>.<firm>.<trade>`` is put in the email subject (``[SiteSource Ref: <ref>]``)
   and the mapping ``ref -> {tender_id, firm_id, trade}`` is recorded in a registry
   (a JSON file at the Workspace root). The reply keeps the ref in its subject, so the
   Gmail reply poller (or a manual /inbound-reply POST) passes it back and the backend
   resolves the reply with a pure registry lookup — no model, no guessing.
2. **AI fallback (secondary, best-effort).** Only when a reply arrives with *no* ref
   (a fresh email) does :func:`fallback_match` read the attachment and pick the matching
   outstanding dispatch — and only if it is confident. If it cannot, the caller reports
   "unmatched — needs manual assignment" rather than guessing.

Replies accumulate per tender (deduped by firm — a resend replaces the earlier reply),
so the comparison grows as replies come in; the caller re-levels all of a tender's
replies and regenerates the xlsx with the existing, unforked leveling/export code.

DEMO_MODE: the registry, accumulation, and resolution are pure JSON/dict work (offline).
The fallback goes through ``complete_json``, so it short-circuits to a fixture and opens
no socket offline; the module imports no provider SDK.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from pydantic import BaseModel, ValidationError

from pipeline.llm_client import LLMClient
from pipeline.workspace import Workspace, tender_slug
from schemas.models import BidReply

_REGISTRY_FILE = "dispatch_registry.json"
_REPLIES_FILE = "replies.json"
_MIN_FALLBACK_CONFIDENCE = 0.6
_JSON_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# Correlation ref (primary)
# ---------------------------------------------------------------------------
def make_ref(tender_id: str, firm_id: str, trade: str) -> str:
    """A stable correlation ref for one (tender, firm, trade).

    Dot-separated because tender slugs, firm ids, and trade keys never contain a dot,
    so the three parts stay unambiguous and the ref is safe inside an email subject.
    """
    return f"{tender_slug(tender_id)}.{firm_id}.{trade}"


def subject_with_ref(subject: str, ref: str) -> str:
    """Append the correlation tag the reply poller reads back off the reply's subject."""
    tag = f"[SiteSource Ref: {ref}]"
    # A reviewed draft already carries its tag.  Reusing it at the Gmail hand-off must not append a
    # second copy merely because the bundle is being materialised again.
    return subject if tag in subject else f"{subject} {tag}"


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------
def _read_json(path: Path, default):
    with _JSON_LOCK:
        if not path.is_file():
            return default
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return default


def _write_json(path: Path, value) -> None:
    with _JSON_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        pending.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")
        pending.replace(path)


# ---------------------------------------------------------------------------
# Registry (ref -> {tender_id, firm_id, trade})
# ---------------------------------------------------------------------------
def _registry_path(ws: Workspace) -> Path:
    return ws.root / _REGISTRY_FILE


def record_dispatch(
    ws: Workspace,
    ref: str,
    tender_id: str,
    firm_id: str,
    trade: str,
    *,
    state: str = "sent",
) -> None:
    """Record correlation identity and its transport state.

    ``drafted_gmail`` rows DO count as outstanding (see :func:`outstanding_dispatches` for why:
    the operator sends by hand in Gmail and nothing in the app can watch the press, so drafts are
    the shipping path's terminal in-app state) and are promoted to ``sent`` when the poller sights
    the sent message. Legacy rows with no state still start no awaiting clock.
    """
    with _JSON_LOCK:
        registry = _read_json(_registry_path(ws), {})
        registry[ref] = {
            "tender_id": tender_id, "firm_id": firm_id, "trade": trade, "state": state,
        }
        _write_json(_registry_path(ws), registry)


def resolve_ref(ws: Workspace, ref: str) -> Optional[dict]:
    """Resolve a correlation ref deterministically (the primary path). None if unknown."""
    if not ref:
        return None
    found = _read_json(_registry_path(ws), {}).get(ref)
    if not found:
        return None
    return {key: found.get(key, "") for key in ("tender_id", "firm_id", "trade")}


def dispatch_records(ws: Workspace) -> list[dict]:
    """Every correlation row, including drafts and legacy records whose send state is unknown."""
    return [
        {"ref": ref, **info, "state": info.get("state", "recorded")}
        for ref, info in _read_json(_registry_path(ws), {}).items()
    ]


def outstanding_dispatches(ws: Workspace) -> list[dict]:
    """Enquiries out of the app's hands — ``sent``, and ``drafted_gmail``.

    ``drafted_gmail`` counts because it is the SHIPPING outbound path's terminal in-app state:
    both frontends dispatch with ``dry_run`` (no SMTP), the operator presses Send inside Gmail,
    and nothing in the app can observe that press directly — so a "known sent only" filter left
    this list permanently empty on the only path anyone uses. Four consumers went dead with it:
    the replies screen's outstanding count, the comparison's awaiting-note, the workbook's
    dispatched-but-unreturned sheets, and ``fallback_match``'s candidate pool (an untagged reply
    could never match). A draft the operator deletes unsent overstates this list until it is
    re-prepared — visible and correctable, where the old behaviour hid a real enquiry forever.
    When the poller SIGHTS the sent message (the ``X-SiteSource-Outbound`` header coming back),
    :func:`promote_dispatch_sent` upgrades the row to ``sent`` — the precise state, where
    observable. Legacy rows with no state still start no clock.
    """
    return [row for row in dispatch_records(ws)
            if row.get("state") in ("sent", "drafted_gmail")]


def promote_dispatch_sent(ws: Workspace, ref: str) -> None:
    """Mark one correlation row ``sent`` — called on PROOF, the poller sighting the outbound
    message itself (its ``X-SiteSource-Outbound`` header survives Gmail's send where the draft's
    message id does not). Unknown ref or already-``sent`` row: a no-op, never an error."""
    if not ref:
        return
    with _JSON_LOCK:
        registry = _read_json(_registry_path(ws), {})
        row = registry.get(ref)
        if row and row.get("state") != "sent":
            row["state"] = "sent"
            _write_json(_registry_path(ws), registry)


# ---------------------------------------------------------------------------
# Outbound ledger — the messages WE sent, so the poller cannot ingest its own tail
# ---------------------------------------------------------------------------
# Every dispatched RFQ is addressed to the operator by `GMAIL_TEST_RECIPIENT` during live testing,
# so it lands in the very mailbox the poller watches — carrying `[SiteSource Ref: …]` and an
# attachment, which is exactly `DEFAULT_QUERY`. Unguarded, `poll_once` would resolve its ref, parse
# the BLANK Schedule of Rates as a bid with no rates, and `accumulate_replies` would file it —
# superseding the firm's genuine reply on the same `(firm_id, trade)` key, because that is the
# supersede identity (`_key` above).
#
# Filtering by `-from:me` or `-in:sent` is not available: in this test loop the operator is both
# sender and recipient, so either drops the genuine reply too. Identity has to be explicit.
#
# Additive only, never pruned here. A ledger that forgets is a ledger that lets the message back
# in, and the file is a few dozen bytes per dispatch.
_OUTBOUND_FILE = "outbound_messages.json"


def _outbound_path(ws: Workspace) -> Path:
    return ws.root / _OUTBOUND_FILE


def record_outbound(ws: Workspace, message_id: str, *, ref: str = "", to: str = "") -> None:
    """Record a message WE created, so the poller can recognise it as ours.

    The MESSAGE id, not the draft id: `list_replies` returns messages, and a draft id would never
    match one. ``ref`` and ``to`` are kept for the operator reading the file, never matched on.
    """
    if not message_id:
        return
    with _JSON_LOCK:
        ledger = _read_json(_outbound_path(ws), {})
        ledger[message_id] = {"ref": ref, "to": to, "recorded_at": _now_iso()}
        _write_json(_outbound_path(ws), ledger)


def outbound_message_ids(ws: Workspace) -> set[str]:
    """Every message id this system created. Empty when nothing has been drafted."""
    return set(_read_json(_outbound_path(ws), {}))


# ---------------------------------------------------------------------------
# Per-tender reply accumulation
# ---------------------------------------------------------------------------
def _replies_path(ws: Workspace, tender_id: str) -> Path:
    return ws.tender_dir(tender_id) / _REPLIES_FILE


# A reply is stored as a RECORD, not a bare BidReply, so the registry keeps history: a firm's new
# reply for the same (firm, routed-unit) SUPERSEDES the prior one in the comparison, but the prior
# stays on file (status "superseded"), and an operator can WITHDRAW a bad upload — nothing is ever
# deleted silently. Legacy files (a flat list of BidReply) are read transparently as active records.
_ACTIVE = "active"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _key(reply: dict) -> tuple[str, str]:
    """(firm_id, routed-unit key) — the identity a reply supersedes / is withdrawn on."""
    return (reply.get("firm_id", ""), reply.get("trade", ""))


def _load_records(ws: Workspace, tender_id: str) -> list[dict]:
    """Every stored reply record for ``tender_id`` (each ``{reply, received_at, status}``), reading
    a legacy flat ``BidReply`` list as active records so an older registry keeps working."""
    records: list[dict] = []
    for entry in _read_json(_replies_path(ws, tender_id), []):
        if not isinstance(entry, dict):
            continue
        if "reply" in entry:
            records.append(entry)  # new record format
        elif "firm_id" in entry:  # legacy bare BidReply -> wrap as an active record
            records.append({"reply": entry, "received_at": None, "status": _ACTIVE})
    return records


def _save_records(ws: Workspace, tender_id: str, records: list[dict]) -> None:
    _write_json(_replies_path(ws, tender_id), records)


def tender_reply_records(ws: Workspace, tender_id: str) -> list[dict]:
    """All reply records (active + superseded + withdrawn + migrated), for the operator view."""
    return _load_records(ws, tender_id)


def tender_replies(ws: Workspace, tender_id: str) -> list[BidReply]:
    """The ACTIVE replies for ``tender_id`` — what the comparison / leveling reads (a superseded or
    withdrawn reply is history and never entered into the levelled set)."""
    return [BidReply.model_validate(r["reply"]) for r in _load_records(ws, tender_id) if r.get("status") == _ACTIVE]


def accumulate_replies(
    ws: Workspace, tender_id: str, new_replies: list[BidReply], *, received_at: Optional[str] = None,
    message_id: str = "",
) -> list[BidReply]:
    """Store one firm's inbound (possibly SEVERAL per-unit bids) and return the ACTIVE replies.

    Keep-latest per (firm, routed unit): a new bid for the same (firm, ``trade``) supersedes the
    prior active one — the prior is kept as history (status "superseded"), never dropped. A firm can
    hold active bids in several units at once; only the units in this batch are superseded.

    ``message_id`` — WHICH GMAIL MESSAGE THIS CAME FROM, when it came from one. A record carried no
    link back to its message, so even a CURRENT self-ingest could not be identified after the fact:
    the outbound ledger is keyed by message id and the reply file had none to match against. Five
    of the operator's own dispatched RFQs sat in a comparison as returns from nobody, and nothing
    on the record could say so.

    Additive, defaulting empty. Every reply file written before this loads unchanged, and a manual
    upload — which has no message — honestly carries none. This RECORDS; it never withdraws,
    re-levels or deletes. A record that is merely labelled is still history, and withdrawing stays
    the operator's only way to change a comparison.
    """
    with _JSON_LOCK:
        stamp = received_at or _now_iso()
        records = _load_records(ws, tender_id)
        incoming = {(r.firm_id, r.trade) for r in new_replies}
        for rec in records:
            if rec.get("status") == _ACTIVE and _key(rec["reply"]) in incoming:
                rec["status"] = "superseded"
        records.extend({"reply": r.model_dump(), "received_at": stamp, "status": _ACTIVE,
                        "message_id": message_id} for r in new_replies)
        _save_records(ws, tender_id, records)
        return [
            BidReply.model_validate(r["reply"])
            for r in records if r.get("status") == _ACTIVE
        ]


def accumulate_reply(ws: Workspace, tender_id: str, reply: BidReply) -> list[BidReply]:
    """Store a single ``reply`` (keep-latest on its (firm, unit)) and return the active replies."""
    return accumulate_replies(ws, tender_id, [reply])


def withdraw_reply(ws: Workspace, tender_id: str, firm_id: str, package_key: str) -> bool:
    """Human gate: withdraw a firm's active reply for one routed unit from the comparison (marks it
    "withdrawn" — kept as history, never deleted). Returns True if an active reply was withdrawn."""
    with _JSON_LOCK:
        records = _load_records(ws, tender_id)
        found = False
        for rec in records:
            if rec.get("status") == _ACTIVE and _key(rec["reply"]) == (firm_id, package_key):
                rec["status"] = "withdrawn"
                found = True
        if found:
            _save_records(ws, tender_id, records)
        return found


def migrate_stale_replies(ws: Workspace, tender_id: str, scope) -> list[dict]:
    """Re-key STALE active reply records into the tender's real routed units by re-running the
    item-identity routing on their stored lines. A record is stale when re-routing its lines does
    NOT reproduce exactly its stored key — a pre-fix reply stamped with the ref trade (all 70 G/H/J
    lines under one key), or one synthesised on a now-wrong key. The stale record is kept as history
    (status "migrated") and its lines re-emitted as correctly-keyed active records; anything that
    re-keys with extras (or cannot re-key at all) is surfaced as needing attention — never dropped.
    Idempotent: a record whose lines already all route to its own key is untouched."""
    from pipeline.stage_04_level.route_items import route_reply_lines  # lazy: no import cycle

    with _JSON_LOCK:
        records = _load_records(ws, tender_id)
        needs_attention: list[dict] = []
        changed = False
        for rec in list(records):
            if rec.get("status") != _ACTIVE:
                continue
            stored_key = rec["reply"].get("trade")
            reply = BidReply.model_validate(rec["reply"])
            result = route_reply_lines(reply.line_items, scope)
            if set(result.by_key) == {stored_key} and not result.extras:
                continue  # already correctly keyed — leave it
            rec["status"] = "migrated"
            changed = True
            for key, lines in result.by_key.items():
                records.append({
                    "reply": BidReply(firm_id=reply.firm_id, trade=key, line_items=lines,
                                      exclusions=reply.exclusions).model_dump(),
                    "received_at": rec.get("received_at"), "status": _ACTIVE,
                })
            if result.extras or not result.by_key:
                needs_attention.append({
                    "firm_id": reply.firm_id, "stale_key": stored_key or "",
                    "extras": len(result.extras), "rekeyed": bool(result.by_key),
                })
        if changed:
            _save_records(ws, tender_id, records)
        return needs_attention


def comparison_path(ws: Workspace, tender_id: str) -> Path:
    """Where this tender's accumulating leveled comparison xlsx is written."""
    return ws.artifacts_dir(tender_id, create=True) / "comparison.xlsx"


def comparison_file(ws: Workspace, tender_id: str) -> Path:
    """The comparison xlsx path WITHOUT creating the directory (for a read / serve)."""
    return ws.artifacts_dir(tender_id) / "comparison.xlsx"


def replies_last_received(ws: Workspace, tender_id: str) -> Optional[str]:
    """ISO-8601 UTC time the tender's replies file last changed (when the newest reply
    landed), or ``None`` if no reply has arrived yet."""
    path = _replies_path(ws, tender_id)
    if not path.is_file():
        return None
    return datetime.fromtimestamp(path.stat().st_mtime, tz=timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# AI fallback (secondary) — only when no ref is present
# ---------------------------------------------------------------------------
class RefMatch(BaseModel):
    """The fallback matcher's verdict — which outstanding dispatch the reply belongs to."""

    matched: bool = False
    ref: str = ""
    confidence: float = 0.0


_FALLBACK_SYSTEM = (
    "A subcontractor's priced reply arrived with no correlation reference. Given the "
    "attached reply document and a list of outstanding sub-contract enquiries (each with "
    "a ref, firm, trade and project), decide which ONE enquiry this reply answers. Match "
    "on the firm's name and the trade/scope shown in the document. If you cannot identify "
    "a single confident match, set matched=false. Never guess. Return JSON with matched, "
    "the chosen ref, and a confidence 0..1."
)


def _fallback_prompt(candidates: list[dict]) -> str:
    lines = "\n".join(
        f"- ref={c['ref']} | firm={c['firm_id']} | trade={c['trade']} | project={c['tender_id']}"
        for c in candidates
    )
    return f"Outstanding enquiries:\n{lines}\n\nWhich ref does the attached reply answer?"


def fallback_match(
    images: list[str],
    ws: Workspace,
    *,
    demo_fixture: Optional[str] = None,
    client: Optional[LLMClient] = None,
    min_confidence: float = _MIN_FALLBACK_CONFIDENCE,
) -> Optional[dict]:
    """Best-effort match of a ref-less reply to an outstanding dispatch, or None.

    Secondary to :func:`resolve_ref`. Returns None (→ "unmatched, needs manual
    assignment") when there are no outstanding dispatches, the model is not confident,
    or it names a ref that was never dispatched.
    """
    candidates = outstanding_dispatches(ws)
    if not candidates:
        return None
    client = client or LLMClient()
    try:
        result = client.complete_json(
            system=_FALLBACK_SYSTEM,
            user=_fallback_prompt(candidates),
            target_model=RefMatch,
            demo_fixture=demo_fixture,
            images=images,
            purpose="reply-match",
        )
    except (RuntimeError, FileNotFoundError, ValidationError, ValueError):
        return None
    known = {c["ref"] for c in candidates}
    if result.matched and result.confidence >= min_confidence and result.ref in known:
        return resolve_ref(ws, result.ref)
    return None
