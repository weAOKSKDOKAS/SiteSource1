"""Background Gmail reply poller — the inbound n8n trigger replacement (transport only).

Every ``GMAIL_POLL_SECONDS`` (default 120) the poller asks Gmail for reply messages carrying the
``[SiteSource Ref: …]`` correlation tag (``subject:"SiteSource Ref" has:attachment newer_than:7d``),
downloads each NEW message's attachments, and hands them to the EXISTING inbound processing path —
the same shared function ``/inbound-reply`` runs (parse → resolve ref → item-identity routing →
accumulate/supersede → re-level → regenerate the comparison). The poller decides nothing and
re-implements nothing: it moves bytes from Gmail to that function.

Idempotency: processed Gmail ``message_id``s are persisted at the Workspace root
(``processed_messages.json``, alongside the dispatch registry), so re-reading the inbox never
double-processes a reply — and a backend that was OFFLINE for days simply catches up on the next
poll (the replies sit in Gmail; nothing is lost). A message whose ref does not resolve is recorded
``unmatched`` and surfaced in the poller state — reported, never silently dropped.

The loop can never crash the app: every iteration is wrapped; a failure records ``last_error`` and
retries next tick. Polling is ON by default once Gmail is connected — automatic collection is the
product, not an option — with ``GMAIL_POLLING_ENABLED`` as an explicit override in both directions.
DEMO_MODE and a missing credential both force it off, so the demo, the test suite and an
unconfigured install never poll. The blocking Gmail/parse work runs on a worker
thread (``asyncio.to_thread``), never on the event loop.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import threading
import uuid
from functools import lru_cache
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from pipeline import reply_loop
from pipeline.workspace import Workspace

_PROCESSED_FILE = "processed_messages.json"
_REF_RE = re.compile(r"\[SiteSource Ref:\s*([^\]]+)\]")

# Replies keep the dispatched subject ("Re: … [SiteSource Ref: …]") and carry the priced return as
# an attachment; newer_than:7d bounds the scan (processed ids are persisted, so a longer outage is
# still caught up as long as the poller runs within the window — widen via GMAIL_POLL_QUERY).
DEFAULT_QUERY = 'subject:"SiteSource Ref" has:attachment newer_than:7d'

# ``ProcessReply(ref, [(filename, bytes)]) -> status`` — the injected shared processing entry
# (api.process_inbound_reply behind a thin adapter). Injected so this module never imports api.
ProcessReply = Callable[[str, list[tuple[str, bytes]]], str]

# Poller state for the status surface: read by /integrations/gmail, written under a lock here.
_STATE_LOCK = threading.Lock()
_PROCESSED_LOCK = threading.RLock()
STATE: dict = {
    "last_poll_at": None,   # ISO-8601 of the last completed poll (successful or not)
    "last_error": "",       # "" when the last poll had no per-message failures
    "last_found": 0,        # messages matching the query on the last poll
    "last_failed": 0,       # per-message failures on the last poll (transport or processing)
    "processed_total": 0,   # replies fed to processing since startup
    "unmatched_total": 0,   # replies whose ref did not resolve (surfaced, never dropped)
}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _update_state(**changes) -> None:
    with _STATE_LOCK:
        STATE.update(changes)


def _bump_state(key: str, by: int = 1) -> None:
    with _STATE_LOCK:
        STATE[key] = STATE.get(key, 0) + by


def poller_state() -> dict:
    """A snapshot of the poller's run state (for the integrations status endpoint)."""
    with _STATE_LOCK:
        return dict(STATE)


def polling_enabled() -> bool:
    """Whether the machine waits at the outbox. ON by default once Gmail is connected.

    Automatic collection is the product, not an option: an install that watches nothing and tells
    the operator to edit a ``.env`` file has replaced a feature with a configuration instruction.
    So the default flipped, and ``GMAIL_POLLING_ENABLED`` survives as an explicit override in BOTH
    directions:

    * unset  -> ON when Gmail is connected and DEMO is off
    * ``true``  -> ON (even with no credential — for tests that drive `poll_once` directly)
    * ``false`` -> OFF, always

    Two things still force it off, and both are about not making noise nobody asked for:

    * DEMO_MODE, absolutely — the demo and the test suite stay offline, no Gmail import, no task.
    * NO USABLE TOKEN/LIBRARY. An unconfigured or broken install must not poll and log the same
      guaranteed failure forever. ``token_state`` is file/import-only and opens no network.

    What makes default-on safe is the self-ingest guard (`X-SiteSource-Outbound`, see
    `poll_once`), not the default itself.
    """
    from pipeline.llm_client import demo_mode  # lazy: no import cycle at module import

    raw = os.getenv("GMAIL_POLLING_ENABLED", "").strip().lower()
    if demo_mode():
        return False
    if raw in ("0", "false", "no"):
        return False
    if raw in ("1", "true", "yes"):
        return True
    # Unset: on when there is something to poll. Imported lazily so an install without the Google
    # libs still answers this without touching them.
    from pipeline import gmail_client

    token, _detail = gmail_client.token_state()
    return gmail_client.credentials_configured() and token in ("valid", "refreshable")


def poll_seconds() -> int:
    try:
        return max(15, int(os.getenv("GMAIL_POLL_SECONDS", "120")))
    except ValueError:
        return 120


def poll_query() -> str:
    return os.getenv("GMAIL_POLL_QUERY", "").strip() or DEFAULT_QUERY


# ---------------------------------------------------------------------------
# Idempotency — processed Gmail message ids, persisted with the reply registry
# ---------------------------------------------------------------------------
def _processed_path(ws: Workspace) -> Path:
    return ws.root / _PROCESSED_FILE


def load_processed(ws: Workspace) -> dict:
    """``{message_id: {ref, status, at}}`` — every Gmail message already handled."""
    with _PROCESSED_LOCK:
        path = _processed_path(ws)
        if not path.is_file():
            return {}
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return {}


def mark_processed(ws: Workspace, message_id: str, *, ref: str, status: str) -> None:
    with _PROCESSED_LOCK:
        processed = load_processed(ws)
        processed[message_id] = {"ref": ref, "status": status, "at": _now_iso()}
        path = _processed_path(ws)
        path.parent.mkdir(parents=True, exist_ok=True)
        pending = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        pending.write_text(json.dumps(processed, indent=2), encoding="utf-8")
        pending.replace(path)


@lru_cache(maxsize=8)
def _accepts_message_id(process) -> bool:
    """Whether a reply processor declares a ``message_id`` parameter. Cached per callable."""
    try:
        return "message_id" in inspect.signature(process).parameters
    except (TypeError, ValueError):   # a builtin / C callable has no inspectable signature
        return False


def ref_from_subject(subject: str) -> str:
    """The correlation ref off a reply subject (``Re: RFQ … [SiteSource Ref: x.y.z]``), or ``""``."""
    m = _REF_RE.search(subject or "")
    return m.group(1).strip() if m else ""


# ---------------------------------------------------------------------------
# One poll — synchronous and fully testable (stub service + fake processor)
# ---------------------------------------------------------------------------
def poll_once(process: ProcessReply, *, workspace: Optional[Workspace] = None, service=None) -> dict:
    """One inbox sweep: list matching messages, skip already-processed ids, download each new
    message's attachments and feed the shared processing path. Returns a summary dict and NEVER
    raises — a Gmail/processing failure is recorded (``last_error`` / a per-message ``failed``
    entry) and retried on a later tick. A message is marked processed only after its outcome is
    known (matched / unmatched / error-free skip), so a transient failure is retried."""
    from pipeline import gmail_client  # lazy: only a live poll imports the Gmail path

    ws = workspace or Workspace()
    # `own` is its own counter, NOT folded into `skipped`. Skipping an already-processed message and
    # refusing to eat our own outbound RFQ are different events, and a single number would hide the
    # one worth watching: if `own` climbs while `processed` stays flat, the loop is talking to
    # itself. See `reply_loop.record_outbound` for why a `-from:me` filter cannot do this job.
    summary = {"found": 0, "processed": 0, "skipped": 0, "own": 0, "unmatched": 0, "failed": 0}
    try:
        messages = gmail_client.list_replies(poll_query(), service=service)
    except gmail_client.GmailUnavailable as exc:
        _update_state(last_poll_at=_now_iso(), last_error=str(exc))
        gmail_client._log("poll_unavailable", error=str(exc)[:200])
        return summary
    summary["found"] = len(messages)
    processed_ids = load_processed(ws)
    own_ids = reply_loop.outbound_message_ids(ws)
    for m in messages:
        mid = m.get("id", "")
        if not mid or mid in processed_ids:
            summary["skipped"] += 1
            continue
        # OUR OWN dispatched RFQ, come back to us because `GMAIL_TEST_RECIPIENT` addresses every
        # draft to the operator. It carries the ref tag and the BLANK Schedule of Rates, so it
        # matches the query and would resolve, parse as a bid with no rates, and supersede the
        # firm's genuine reply on the same (firm_id, trade) key.
        #
        # TWO signals, and the HEADER is the one that works. The message-id ledger is recorded when
        # the draft is CREATED, and the Gmail API replaces that id when the draft is sent — "the
        # draft is automatically deleted and a new message with an updated ID is created"
        # (developers.google.com/workspace/gmail/api/guides/drafts). Since the operator sends by
        # hand from Gmail, the ledger misses every time. `X-SiteSource-Outbound` travels with the
        # message through the send, so it survives.
        #
        # The ledger is kept as a second signal rather than deleted: it still catches a draft that
        # was never sent but is somehow listed, and two independent guards on a data-corrupting
        # failure is the right number.
        #
        # NOT marked processed: these guards are the authority on what is ours, and marking it too
        # would put the same fact in two places where they could disagree.
        if m.get("outbound") or mid in own_ids:
            summary["own"] += 1
            # The sighting is PROOF the draft was sent — the header travelled through Gmail's
            # send where the draft's message id does not survive it — so the dispatch row for
            # this ref gets its precise state here. No-op when the ref is unknown.
            reply_loop.promote_dispatch_sent(ws, ref_from_subject(m.get("subject", "")))
            continue
        ref = ref_from_subject(m.get("subject", ""))
        try:
            attachments = gmail_client.get_attachments(mid, service=service)
            # The MESSAGE ID travels with the reply when the processor can take it. A stored
            # reply carried no link back to its message, so even a current self-ingest could not
            # be identified afterwards: the outbound ledger is keyed by message id and the reply
            # file had nothing to match against.
            #
            # Passed by signature check rather than by widening the protocol: `process` is a plain
            # `(ref, attachments) -> str` callable that tests supply their own version of, and a
            # third positional would break every one of them to carry a fact only the real
            # processor wants.
            status = process(ref, attachments, **(
                {"message_id": mid} if _accepts_message_id(process) else {}))
        except gmail_client.GmailUnavailable as exc:
            # Transport failure mid-poll: NOT marked processed — retried next tick.
            summary["failed"] += 1
            _update_state(last_error=str(exc))
            continue
        except Exception as exc:  # noqa: BLE001 — a bad reply must not stall the sweep
            # Processing failure (unreadable attachment, etc.): recorded so it is visible, and
            # marked processed with the error so ONE poisoned message cannot block the inbox
            # forever; the record keeps the reason for the operator.
            summary["failed"] += 1
            mark_processed(ws, mid, ref=ref, status=f"error: {exc}")
            gmail_client._log("reply_error", message_id=mid, ref=ref, error=str(exc)[:200])
            continue
        mark_processed(ws, mid, ref=ref, status=status)
        # The processor DECORATES its status with a page-cap note ("matched (2 page-cap
        # warning(s))") so the one string the processed record keeps says a page was dropped. The
        # verdict is therefore the FIRST WORD, not the whole string — an equality test here counted
        # every capped-but-filed reply as unmatched, which told the operator to hand-assign a reply
        # that was already in the comparison.
        if status.split(" ", 1)[0] == "matched":
            summary["processed"] += 1
            _bump_state("processed_total")
        else:
            summary["unmatched"] += 1  # surfaced (state + processed record), never dropped
            _bump_state("unmatched_total")
        gmail_client._log("reply_processed", message_id=mid, ref=ref, status=status)
    # `last_error` reports the LAST POLL, so it clears only when this sweep had no failures — a
    # mid-sweep GmailUnavailable wrote it a few lines up, and an unconditional clear here erased
    # that in the same breath, leaving the status surface reading clean over a message that will
    # silently retry forever. `last_failed` keeps the count visible beside it.
    _update_state(last_poll_at=_now_iso(), last_found=summary["found"],
                  last_failed=summary["failed"],
                  **({"last_error": ""} if summary["failed"] == 0 else {}))
    return summary


async def run_forever(process: ProcessReply) -> None:  # pragma: no cover — the thin async shell
    """The background loop: one threadpooled :func:`poll_once` every ``GMAIL_POLL_SECONDS``.
    Never crashes the app — any iteration failure is recorded and the next tick retries."""
    from pipeline import gmail_client

    interval = poll_seconds()
    gmail_client._log("poller_started", interval=interval)
    while True:
        try:
            await asyncio.to_thread(poll_once, process)
        except Exception as exc:  # noqa: BLE001 — the loop itself must survive anything
            _update_state(last_poll_at=_now_iso(), last_error=str(exc))
            gmail_client._log("poll_crashed", error=str(exc)[:200])
        await asyncio.sleep(interval)
