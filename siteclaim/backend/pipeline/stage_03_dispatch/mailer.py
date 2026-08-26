"""Real email transport for dispatched bundles (Phase A) — stdlib SMTP.

The mock outbox (:mod:`db.outbox`) records "sent" bundles to a JSON file and never
touches the network; it is the offline/demo transport. This module is its live
counterpart: it builds a real MIME email per bundle, attaches the routed files
(:class:`~schemas.models.BundleAttachment`), resolves the recipient from the
address book (:func:`db.store.contact_for`), and hands it to an SMTP server.

Sending real email to a real subcontractor is outward-facing and hard to take back,
so it is gated three ways. ``send_bundles`` opens a socket only when **all** of these
hold: ``DEMO_MODE`` is off, ``dry_run`` is False, and SMTP is configured
(``SMTP_HOST`` set). Any one of them missing routes to the mock outbox instead, so a
misconfigured or offline run degrades to recording, never to a surprise blast.

``smtplib`` is imported lazily inside the transport, so importing this module — and
the entire DEMO_MODE path — never even loads it. A ``transport`` seam lets the
message-building and address-book logic be exercised with no network at all.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from email.message import EmailMessage
from mimetypes import guess_type
from pathlib import Path
from typing import Callable, Optional
import sqlite3

from db import store
from db.outbox import OUTBOX_PATH, send_mock
from pipeline.llm_client import demo_mode
from rules_engine.taxonomy import base_trade
from schemas.models import (
    BundleAttachment,
    Contact,
    DispatchBundle,
    DispatchSet,
    DispatchStatus,
)

_TRUTHY = {"1", "true", "yes", "on"}


@dataclass
class MailerConfig:
    """SMTP settings, read from the environment (see ``.env.example``)."""

    host: str = ""
    port: int = 587
    username: str = ""
    password: str = ""
    sender: str = ""
    use_starttls: bool = True

    @classmethod
    def from_env(cls) -> "MailerConfig":
        return cls(
            host=os.getenv("SMTP_HOST", "").strip(),
            port=int(os.getenv("SMTP_PORT", "587").strip() or "587"),
            username=os.getenv("SMTP_USER", "").strip(),
            password=os.getenv("SMTP_PASSWORD", ""),
            sender=os.getenv("SMTP_FROM", "").strip() or os.getenv("SMTP_USER", "").strip(),
            use_starttls=os.getenv("SMTP_STARTTLS", "true").strip().lower() in _TRUTHY,
        )

    @property
    def configured(self) -> bool:
        return bool(self.host and self.sender)


# ---------------------------------------------------------------------------
# Message building (pure — no socket, unit-testable)
# ---------------------------------------------------------------------------
def _attach_file(msg: EmailMessage, attachment: BundleAttachment) -> bool:
    """Attach ``attachment`` if its real file exists. Return True if attached."""
    if not attachment.source_path:
        return False
    path = Path(attachment.source_path)
    if not path.is_file():
        return False
    maintype, subtype = (guess_type(path.name)[0] or "application/octet-stream").split("/", 1)
    msg.add_attachment(
        path.read_bytes(), maintype=maintype, subtype=subtype, filename=path.name
    )
    return True


def build_message(bundle: DispatchBundle, contact: Contact, config: MailerConfig) -> EmailMessage:
    """Build the MIME email for one bundle: composed body + the routed real files."""
    msg = EmailMessage()
    msg["From"] = config.sender
    msg["To"] = contact.email
    msg["Subject"] = bundle.email_subject
    msg.set_content(bundle.email_body or "")
    for attachment in bundle.attachments:
        _attach_file(msg, attachment)
    return msg


# ---------------------------------------------------------------------------
# Transport (the only place a socket is opened)
# ---------------------------------------------------------------------------
def _smtplib_transport(config: MailerConfig, message: EmailMessage) -> None:
    import smtplib  # lazy — the DEMO/dry-run path never imports it

    with smtplib.SMTP(config.host, config.port, timeout=30) as server:
        if config.use_starttls:
            server.starttls()
        if config.username:
            server.login(config.username, config.password)
        server.send_message(message)


Transport = Callable[[MailerConfig, EmailMessage], None]


def _record(outbox_path: Path | str, records: list[dict]) -> None:
    from db.outbox import read_outbox  # reuse the outbox JSON reader/writer shape
    import json

    existing = read_outbox(outbox_path)
    existing.extend(records)
    path = Path(outbox_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, indent=2, ensure_ascii=False), encoding="utf-8")


def _live_enabled(dry_run: bool, config: MailerConfig) -> bool:
    """Real send happens only off-demo, not dry-run, and fully configured."""
    return not demo_mode() and not dry_run and config.configured


# ---------------------------------------------------------------------------
# The live-testing override — ONE owner, every outbound path
# ---------------------------------------------------------------------------
# `GMAIL_TEST_RECIPIENT` existed on the Gmail DRAFT path only, while this module — the one that
# opens a socket to a real subcontractor — never read it. That is worse than having no valve at
# all: it covered the reversible route and left the irreversible one open, and it read as
# protection. A draft can be deleted before it is sent; an SMTP send cannot be recalled.
#
# So the policy lives here, once, and both paths call it. Not because this module is the natural
# home of an environment variable, but because two copies of a safety rule is how one of them
# comes to be forgotten — which is exactly what happened.
def test_recipient() -> str:
    """The address every outbound message is redirected to, or ``''`` when the valve is off.

    Opt-in, off by default, and FORCED off in DEMO — DEMO sends nothing, so a redirect there would
    only be a misleading notice on a screen. Read from the environment on every call rather than
    cached, so turning it on does not need a restart.
    """
    return "" if demo_mode() else os.getenv("GMAIL_TEST_RECIPIENT", "").strip()


def test_mode_notice(address: str, what: str = "message") -> str:
    """The sentence shown wherever the override is active. Never a silent redirect: an operator
    who cannot see that the valve is on will eventually trust it when it is off."""
    return (
        f"TEST MODE — every {what} addressed to {address} (GMAIL_TEST_RECIPIENT), "
        "not the firms' real emails."
    )


def send_bundles(
    dispatch_set: DispatchSet,
    *,
    conn: Optional[sqlite3.Connection] = None,
    config: Optional[MailerConfig] = None,
    dry_run: bool = False,
    outbox_path: Path | str = OUTBOX_PATH,
    transport: Optional[Transport] = None,
) -> DispatchSet:
    """Send (or mock-send) every bundle and return the set with updated statuses.

    Offline, dry-run, or unconfigured → the mock outbox (:func:`db.outbox.send_mock`),
    every bundle ``sent_mock``. Live → a real email per bundle: a firm with an
    address-book contact is emailed with its attachments and marked ``sent``; a firm
    with **no contact** is marked ``send_failed`` (never silently dropped) and the run
    continues. Every outcome is appended to the outbox JSON for the audit trail.
    """
    config = config or MailerConfig.from_env()
    if not _live_enabled(dry_run, config):
        return send_mock(dispatch_set, outbox_path=outbox_path)

    transport = transport or _smtplib_transport
    own_conn = conn is None
    conn = conn or store.get_connection()
    # The live-testing valve. When it is set NOTHING resolved from the register is used as a
    # recipient — including for a firm that has no address at all, which without the override is a
    # send_failed. That match with the drafts path is the point: a valve that redirects some firms
    # and fails others is one an operator has to reason about, and a safety valve you have to
    # reason about is one you eventually get wrong.
    redirect = test_recipient()
    sent_bundles: list[DispatchBundle] = []
    records: list[dict] = []
    try:
        for bundle in dispatch_set.bundles:
            # Recipient chain: an address-book override for (firm, trade), else the firm's
            # registered enquiry_email, else nothing — a truly-unknown recipient fails (never a
            # silent empty To). Prefer the full Contact for its name; fall back to the register
            # address alone.
            #
            # Keyed on the BASE trade, exactly as the drafts gate resolves it: a section
            # sub-package arrives as "ground_investigation:H" while the address book is keyed on
            # "ground_investigation", so the raw key missed the operator's override here and the
            # register fallback silently won — the SMTP send then went to a different address
            # than the drafts screen had shown as "To:".
            contact = store.contact_for(conn, bundle.firm_id, base_trade(bundle.trade))
            resolved = (contact.email if contact and (contact.email or "").strip()
                        else store.firm_enquiry_email(conn, bundle.firm_id))
            to = redirect or resolved
            if not to:
                sent_bundles.append(bundle.model_copy(update={"status": DispatchStatus.SEND_FAILED}))
                records.append({
                    "firm_id": bundle.firm_id, "firm_name": bundle.firm_name, "trade": bundle.trade,
                    "status": DispatchStatus.SEND_FAILED.value, "reason": "no contact email (address book or register)",
                })
                continue
            # Built from `to`, not from `contact`: `build_message` reads `.email` for the To
            # header, so synthesising the Contact here is the single point where the redirect can
            # take effect. A contact object carrying the firm's real address must never reach it.
            recipient = Contact(
                firm_id=bundle.firm_id, trade=bundle.trade, email=to,
                contact_name=(contact.contact_name if contact else ""),
            )
            message = build_message(bundle, recipient, config)
            attached = [a.filename for a in bundle.attachments if a.source_path and Path(a.source_path).is_file()]
            # Guarded PER BUNDLE. An unguarded transport aborted the whole loop on the first SMTP
            # refusal: the endpoint 500'd, `_record` never ran, and every firm already emailed in
            # this run lost its outbox record — so a retry re-sent them. A transport failure is
            # what SEND_FAILED exists for: this bundle fails loudly with the reason, the rest of
            # the run continues, and the audit trail keeps what actually went out.
            try:
                transport(config, message)
            except Exception as exc:  # noqa: BLE001 — any transport refusal is this bundle's, not the run's
                sent_bundles.append(bundle.model_copy(update={"status": DispatchStatus.SEND_FAILED}))
                records.append({
                    "firm_id": bundle.firm_id, "firm_name": bundle.firm_name, "trade": bundle.trade,
                    "to": to, "email_subject": bundle.email_subject,
                    "status": DispatchStatus.SEND_FAILED.value,
                    "reason": f"transport failed: {type(exc).__name__}: {exc}",
                })
                continue
            sent_bundles.append(bundle.model_copy(update={"status": DispatchStatus.SENT}))
            record = {
                "firm_id": bundle.firm_id, "firm_name": bundle.firm_name, "trade": bundle.trade,
                # What was ACTUALLY used. Previously this read `contact.email`, which raised
                # AttributeError on the register-fallback path (contact is None there) and would
                # have written the firm's real address into the audit trail under a redirect.
                "to": to, "email_subject": bundle.email_subject,
                "attachments": attached, "status": DispatchStatus.SENT.value,
            }
            if redirect:
                # The trail has to show both, or a reader cannot tell a test run from a real one.
                record["test_mode"] = True
                record["redirected_from"] = resolved
            records.append(record)
    finally:
        if own_conn:
            conn.close()

    _record(outbox_path, records)
    return DispatchSet(
        bundles=sent_bundles,
        notice=test_mode_notice(redirect, "email") if redirect else "",
    )
