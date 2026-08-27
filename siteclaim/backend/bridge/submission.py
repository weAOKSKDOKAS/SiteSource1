"""The back of the tender funnel: final approval, then submission — decision + record.

Two stores, both beside ``bridge/decisions.py`` and both the same shape as ``bridge_route_decisions``:
a per-tender human decision keyed on ``run_ref``, lazy DDL, ``decided_by``/``decided_at`` provenance.

* ``bridge_final_approvals`` — the last human gate before the tender goes out: ``approve`` or
  ``revise``. A ``revise`` MUST say what to correct (node 47). The machine never writes this row;
  the operator does, through the confirm endpoint, exactly as a route decision is recorded.
* ``bridge_tender_submissions`` — the act of submitting. It FREEZES the offer letter at the moment
  it goes out (an immutable snapshot, so a later letter edit never rewrites what was submitted),
  records the proof the operator supplies, and refuses outright unless an ``approve`` exists. You
  cannot submit a tender nobody approved — a hard precondition, not a soft warning.

What this does NOT do: it does not build the letter (``estimate/s06_offer.py`` owns that, and is
off-limits), does not send anything, and does not invent a deadline or a proof. An unknown deadline
makes ``on_time`` NULL, shown as "deadline unknown" — never a fabricated pass.

Table names carry the ``bridge_`` prefix to match ``bridge_route_decisions``; the brief wrote
``tender_submissions`` and this reconciles it with the module's real convention.
"""

from __future__ import annotations

import datetime as _dt
import base64
import hashlib
import json
import re
import sqlite3
from typing import Optional

from bridge.identity import bridge_conn, run_ref_for

# The two verdicts a final approval can carry. `revise` is not a rejection of the tender — it is a
# note that something must be corrected before it goes out (node 47), so it REQUIRES a rationale.
APPROVE = "approve"
REVISE = "revise"
FINAL_VERDICTS = (APPROVE, REVISE)


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return bool(row["n"])


# ---------------------------------------------------------------------------
# Final approval — the last human gate before submission (node 46/47)
# ---------------------------------------------------------------------------
def ensure_final_approval_table(conn: sqlite3.Connection) -> None:
    """Create ``bridge_final_approvals`` if absent (lazy DDL, idempotent).

    ``set_id`` is the PRIMARY KEY: one final verdict per tender, re-deciding updates in place — the
    same idempotence ``bridge_route_decisions`` gets from its UNIQUE constraint, here at tender
    granularity because there is exactly one tender to approve.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bridge_final_approvals (
            set_id      TEXT PRIMARY KEY,
            verdict     TEXT NOT NULL,                       -- 'approve' | 'revise'
            rationale   TEXT NOT NULL DEFAULT '',            -- REQUIRED for 'revise' (what to correct)
            approved_by TEXT NOT NULL DEFAULT 'operator',
            approved_at TEXT NOT NULL,
            -- WHAT THE ARITHMETIC SAID AT THE MOMENT SOMEBODY SIGNED. Frozen, not looked up: the
            -- model moves after an approval, and "was this tender conserved when it was approved"
            -- must not become "is it conserved now".
            conservation TEXT NOT NULL DEFAULT ''
            ,price_revision_id TEXT NOT NULL DEFAULT ''
            ,price_input_hash TEXT NOT NULL DEFAULT ''
            ,offer_hash TEXT NOT NULL DEFAULT ''
            ,pricing_ready INTEGER
            ,pricing_readiness TEXT NOT NULL DEFAULT '[]'
        );
        """
    )
    _add_column(conn, "bridge_final_approvals", "conservation", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "bridge_final_approvals", "price_revision_id", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "bridge_final_approvals", "price_input_hash", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "bridge_final_approvals", "offer_hash", "TEXT NOT NULL DEFAULT ''")
    _add_column(conn, "bridge_final_approvals", "pricing_ready", "INTEGER")
    _add_column(conn, "bridge_final_approvals", "pricing_readiness", "TEXT NOT NULL DEFAULT '[]'")
    conn.commit()


def _add_column(conn: sqlite3.Connection, table: str, column: str, spec: str) -> None:
    """Add a column to a table that already exists. Idempotent, applied by shape.

    ``CREATE TABLE IF NOT EXISTS`` never alters an existing table and this repo has no migration
    framework, so a database created before a column has to be brought forward here. Additive only,
    and with a DEFAULT: a row written before the column existed must read back as something honest.
    """
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if existing and column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {spec}")


def _approval_row(row: sqlite3.Row) -> dict:
    return {
        "set_id": row["set_id"], "verdict": row["verdict"], "rationale": row["rationale"] or "",
        "approved_by": row["approved_by"] or "operator", "approved_at": row["approved_at"] or "",
        # What the conservation check said when this verdict was given. Empty on a verdict recorded
        # before the column existed, or one where the costing could not be built — and the sentence
        # itself says which, because "" and "it was clean" must never be the same reading.
        "conservation": (row["conservation"] if "conservation" in row.keys() else "") or "",
        "price_revision_id": (row["price_revision_id"]
                              if "price_revision_id" in row.keys() else "") or "",
        "price_input_hash": (row["price_input_hash"]
                             if "price_input_hash" in row.keys() else "") or "",
        "offer_hash": (row["offer_hash"] if "offer_hash" in row.keys() else "") or "",
        "pricing_ready": (None if "pricing_ready" not in row.keys() or row["pricing_ready"] is None
                          else bool(row["pricing_ready"])),
        "pricing_readiness": json.loads(
            (row["pricing_readiness"] if "pricing_readiness" in row.keys() else "[]") or "[]"),
    }


def confirm_final_approval(set_id: str, verdict: str, rationale: str = "", *,
                           approved_by: str = "operator", price_revision_id: str = "") -> dict:
    """Record the human's final verdict on the whole tender. THE sole writer of this row.

    Mirrors ``decisions.confirm_routes``: validates before it writes, keys on ``run_ref_for`` at the
    boundary, upserts (re-deciding replaces), stamps who and when. ``revise`` without a rationale is
    refused — node 47 is "what to correct", and a revise verdict that says nothing to correct is not
    a decision anybody can act on.

    IT ALSO FREEZES THE CONSERVATION VERDICT, and does not block on it. That is a decision, so it is
    stated: an unconserved model **warns and is recorded, it does not refuse**. A basis nothing
    claims may genuinely not be required by this contract, and refusing a correct tender because
    arithmetic cannot tell which is the case would make the product wrong more often than the
    estimator is. But the failure this closes is that a HK$3,038,117 leak reached a screen reporting
    `unpriced: []` and `placeholders: []` — everything priced, nothing missing, a third of the cost
    gone. So the verdict is put in front of the person signing and frozen ON the signature: an
    approval given over an unconserved model becomes a fact on the record instead of a memory.

    Frozen rather than looked up, for the same reason the letter is: the model moves after an
    approval, and *was this tender conserved when it was approved* must not silently become *is it
    conserved now*.
    """
    ref = run_ref_for(set_id)
    if verdict not in FINAL_VERDICTS:
        raise ValueError(f"the verdict must be 'approve' or 'revise'; got {verdict!r}")
    text = (rationale or "").strip()
    if verdict == REVISE and not text:
        raise ValueError("a 'revise' verdict must say what to correct — rationale is required.")

    price = None
    if verdict == APPROVE:
        from bridge import decisions as decisions_mod, final_pricing

        saved = final_pricing.revisions(ref)
        if price_revision_id:
            price = final_pricing.require_current_ready_revision(ref, price_revision_id.strip())
        elif saved:
            raise final_pricing.FinalPricingBlocked(
                "Choose the final price revision being approved. A price approval cannot float "
                "free of the BQ, routes and awarded quotes it signs.")
        elif decisions_mod.stored_decisions(ref).get("decisions"):
            # No revision built at all, but the tender has ROUTING DECISIONS. The fall-through below
            # would approve at the offer LETTER's price — which is the self-perform estimate alone
            # and carries none of the routed or sublet packages. Approving a routed tender at half
            # its scope is exactly what the final-BQ engine exists to prevent; refuse until one is
            # built, the same shape as the "choose the revision" refusal above.
            raise final_pricing.FinalPricingBlocked(
                "This tender has routing decisions, so its price is the final BQ across every "
                "package — not the offer letter's self-perform estimate alone. Build and choose a "
                "final price revision before approving.")

    price_id = price.get("revision_id", "") if price else ""
    price_hash = price.get("input_hash", "") if price else ""
    if price:
        from bridge.final_pricing import offer_markdown

        offer_hash = hashlib.sha256(offer_markdown(price).encode("utf-8")).hexdigest()
        pricing_ready = 1
        readiness = []
    else:
        offer_hash, pricing_ready, readiness = "", None, []

    conn = bridge_conn()
    try:
        ensure_final_approval_table(conn)
        conn.execute(
            """
            INSERT INTO bridge_final_approvals
                (set_id, verdict, rationale, approved_by, approved_at, conservation,
                 price_revision_id, price_input_hash, offer_hash, pricing_ready, pricing_readiness)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(set_id) DO UPDATE SET
                verdict = excluded.verdict, rationale = excluded.rationale,
                approved_by = excluded.approved_by, approved_at = excluded.approved_at,
                conservation = excluded.conservation,
                price_revision_id = excluded.price_revision_id,
                price_input_hash = excluded.price_input_hash, offer_hash = excluded.offer_hash,
                pricing_ready = excluded.pricing_ready,
                pricing_readiness = excluded.pricing_readiness
            """,
            (ref, verdict, text, approved_by, _now(), conservation_sentence(ref), price_id,
             price_hash, offer_hash, pricing_ready, json.dumps(readiness, ensure_ascii=False)),
        )
        conn.commit()
        return load_final_approval(ref) or {}
    finally:
        conn.close()


def conservation_verdict(set_id: str) -> tuple[str, Optional[bool]]:
    """``(sentence, clean)`` — what the arithmetic said, and whether that is good news.

    THREE STATES, and they must not collapse into two. ``clean`` is ``True`` when every basis
    balances, ``False`` when the cost does not come out once, and ``None`` when the check could not
    be run at all. A caller that branches on the sentence being non-empty gets the middle and the
    last one wrong, and a caller that branches on it being EMPTY reads "we do not know" as "it is
    fine" — which is the failure this whole package exists to refuse.

    The sentence is always present, including on a clean tender, because it is going onto a
    signature: a record that says nothing when the news was good cannot be told from a record
    written before anybody checked.

    Reads the single owner of the verdict (``client_boq.router.conservation_state``) rather than
    re-deriving it: three implementations of one law is how two of them come to disagree. Never
    raises — an approval must not fail because a read-only check fell over.
    """
    try:
        from client_boq.router import conservation_state

        state = conservation_state(set_id)
    except Exception as exc:  # noqa: BLE001 — an approval must never fail on a read-only check
        return f"the conservation check could not be run ({exc})", None
    if not state.get("checked"):
        return (f"the conservation check could not be run: "
                f"{state.get('not_checked_because') or 'no reason given'}"), None
    return state.get("headline", ""), bool(state.get("clean"))


def conservation_sentence(set_id: str) -> str:
    """The sentence alone, for the frozen record. See :func:`conservation_verdict`."""
    return conservation_verdict(set_id)[0]


def load_final_approval(set_id: str) -> Optional[dict]:
    """The persisted final verdict for a tender, or ``None`` — a pure read. "Not yet decided" is a
    STATE, not an error."""
    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        if not _table_exists(conn, "bridge_final_approvals"):
            return None
        row = conn.execute(
            "SELECT * FROM bridge_final_approvals WHERE set_id = ?", (ref,)).fetchone()
        return _approval_row(row) if row else None
    finally:
        conn.close()


def is_approved(set_id: str) -> bool:
    """True when the tender carries an ``approve`` final verdict — the submission precondition."""
    approval = load_final_approval(set_id)
    return bool(approval and approval["verdict"] == APPROVE)


# ---------------------------------------------------------------------------
# Submission — freeze the final version + record the proof (node 48)
# ---------------------------------------------------------------------------
class NotApproved(RuntimeError):
    """The tender has no ``approve`` final verdict, so it cannot be submitted — a HARD precondition.

    Distinct from ``decisions.ReviewNotApproved`` (the soft review gate): this one never softens.
    A tender that goes out the door without a final sign-off is precisely what this gate exists to
    make impossible, so there is no ``REVIEW_GATE=soft`` equivalent here.
    """


def ensure_submission_table(conn: sqlite3.Connection) -> None:
    """Create ``bridge_tender_submissions`` if absent (lazy DDL, idempotent). ``set_id`` PK: one
    submission of record per tender."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bridge_tender_submissions (
            set_id          TEXT PRIMARY KEY,
            submitted_at    TEXT NOT NULL,
            deadline        TEXT NOT NULL DEFAULT '',        -- from set meta; '' when none parsed
            on_time         INTEGER,                          -- 1/0/NULL(unknown deadline)
            letter_snapshot TEXT NOT NULL DEFAULT '{}',       -- FROZEN LetterOfOffer JSON, immutable
            price_snapshot  REAL,                             -- the price at submission (from the letter)
            price_str       TEXT NOT NULL DEFAULT '',
            approval_ref    TEXT NOT NULL DEFAULT '',         -- who/when authorised (from the approval row)
            proof           TEXT NOT NULL DEFAULT '',         -- operator-supplied; never fabricated
            submitted_by    TEXT NOT NULL DEFAULT 'operator',
            price_revision_id TEXT NOT NULL DEFAULT '',
            price_input_hash TEXT NOT NULL DEFAULT '',
            offer_snapshot TEXT NOT NULL DEFAULT '',
            channel TEXT NOT NULL DEFAULT 'manual',
            draft_id TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS bridge_tender_submission_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            set_id TEXT NOT NULL,
            submission_id TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            submitted_at TEXT NOT NULL,
            UNIQUE(set_id, submission_id)
        );
        -- Provider identities deliberately absent (ruled): the bridge records THAT a draft was
        -- prepared and its idempotency key; the ids the mail provider hands back live on the
        -- durable outbox record (db/outbox.py), which is where the draft can actually be
        -- reconstructed from. Reads merge them back by key.
        CREATE TABLE IF NOT EXISTS bridge_submission_drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            set_id TEXT NOT NULL,
            price_revision_id TEXT NOT NULL,
            idempotency_key TEXT NOT NULL,
            recipient TEXT NOT NULL,
            subject TEXT NOT NULL,
            body_hash TEXT NOT NULL,
            status TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT 'operator',
            created_at TEXT NOT NULL,
            UNIQUE(set_id, idempotency_key)
        );
        """
    )
    for column, spec in (
        ("price_revision_id", "TEXT NOT NULL DEFAULT ''"),
        ("price_input_hash", "TEXT NOT NULL DEFAULT ''"),
        ("offer_snapshot", "TEXT NOT NULL DEFAULT ''"),
        ("channel", "TEXT NOT NULL DEFAULT 'manual'"),
        ("draft_id", "TEXT NOT NULL DEFAULT ''"),
    ):
        _add_column(conn, "bridge_tender_submissions", column, spec)
    conn.commit()


def deadline_for(conn: sqlite3.Connection, set_id: str) -> tuple[str, bool]:
    """``(deadline, known)`` from the client_boq set meta.

    The deadline is the tender's close date (``client_boq/ingest/close_date.py`` writes it), and it
    is only KNOWN when a human confirmed it or the reader found it — ``reading`` / ``not_found``
    both mean "we do not have one", and an empty string means the same. A deadline we do not have
    must never become a fabricated on-time pass; the caller turns ``known=False`` into ``on_time``
    NULL, shown as "deadline unknown".
    """
    from client_boq import store as cb_store

    meta = cb_store.load_set_meta(conn, set_id)
    date = (meta.get("close_date") or "").strip()
    known = bool(date) and (meta.get("close_date_status") in {"found", "confirmed"})
    return (date if known else ""), known


def _on_time(submitted_at: str, deadline: str, known: bool) -> Optional[int]:
    """1 when submitted on or before the deadline, 0 when after, ``None`` when the deadline is
    unknown. ISO strings compare lexicographically in UTC, which is how ``_now`` and the close-date
    parser both write them; a malformed either-side degrades to unknown rather than a false pass."""
    if not known or not deadline:
        return None
    try:
        # Compare on the DATE the tender is due against the date it went out — a close date is a
        # day ("30 September 2026"), not a clock time, so comparing timestamps would call a 9am
        # submission "late" against a same-day deadline stored as midnight.
        return 1 if submitted_at[:10] <= deadline[:10] else 0
    except (TypeError, IndexError):
        return None


def _submission_row(row: sqlite3.Row) -> dict:
    return {
        "set_id": row["set_id"], "submitted_at": row["submitted_at"],
        "deadline": row["deadline"] or "", "on_time": row["on_time"],
        "letter_snapshot": json.loads(row["letter_snapshot"] or "{}"),
        "price_snapshot": row["price_snapshot"], "price_str": row["price_str"] or "",
        "approval_ref": row["approval_ref"] or "", "proof": row["proof"] or "",
        "submitted_by": row["submitted_by"] or "operator",
        "price_revision_id": (row["price_revision_id"]
                              if "price_revision_id" in row.keys() else "") or "",
        "price_input_hash": (row["price_input_hash"]
                             if "price_input_hash" in row.keys() else "") or "",
        "offer_snapshot": (row["offer_snapshot"]
                           if "offer_snapshot" in row.keys() else "") or "",
        "channel": (row["channel"] if "channel" in row.keys() else "manual") or "manual",
        "draft_id": (row["draft_id"] if "draft_id" in row.keys() else "") or "",
    }


def record_submission(set_id: str, *, proof: str = "", submitted_by: str = "operator") -> dict:
    """Freeze the offer at the moment it goes out and record the proof. THE writer of this row.

    Three things, in order:

    1. **Refuses unless a final ``approve`` exists.** A hard precondition — you cannot submit an
       unapproved tender — raised as :class:`NotApproved`, never softened.
    2. **Freezes the current ``LetterOfOffer``** into ``letter_snapshot`` + ``price_snapshot``. The
       snapshot is immutable: a later letter edit re-runs the estimate and rewrites
       ``client_boq_letters``, but this row is what was actually submitted and must not move with
       it. That is the whole reason it is a copy and not a foreign key.
    3. **Computes ``on_time``** against the tender's deadline, NULL when the deadline is unknown.

    ``proof`` is stored verbatim — a portal reference, a filename, whatever the operator supplies —
    and is never invented. Re-submitting replaces (upsert), which is the honest model of a
    corrected re-submission before the deadline; the frozen letter is re-frozen from the current
    one at that later moment, which is correct because that later letter is what went out.
    """
    ref = run_ref_for(set_id)

    if not is_approved(ref):
        raise NotApproved(
            "This tender has no final approval yet — record it in the approval panel on the "
            "Offer screen, just above Submit. A tender cannot go out unapproved."
        )

    conn = bridge_conn()
    try:
        from client_boq import store as cb_store

        letter = cb_store.load_letter(conn, ref)
        approval = conn.execute(
            "SELECT * FROM bridge_final_approvals WHERE set_id = ?", (ref,)
        ).fetchone()
        approval_ref = (f"{approval['approved_by']} @ {approval['approved_at']}"
                        if approval else "")

        price_revision_id = ((approval["price_revision_id"]
                              if approval and "price_revision_id" in approval.keys() else "") or "")
        if price_revision_id:
            from bridge import final_pricing

            frozen_price = final_pricing.require_current_ready_revision(ref, price_revision_id)
            if frozen_price.get("input_hash") != (approval["price_input_hash"] or ""):
                raise NotApproved(
                    "The approved price fingerprint does not match its saved BQ revision. Build "
                    "and approve a new revision before recording submission.")
            offer_snapshot = final_pricing.offer_markdown(frozen_price)
            letter_json = json.dumps({"markdown": offer_snapshot}, ensure_ascii=False)
            price_snapshot = frozen_price.get("tender_total")
            price_str = f"{frozen_price.get('currency') or 'HKD'} {price_snapshot:,.2f}"
            price_input_hash = frozen_price.get("input_hash") or ""
        else:
            if letter is None:
                raise NotApproved(
                    "This tender is approved but has no offer letter or bound final BQ to submit — "
                    "build the final price on the Offer tab first.")
            offer_snapshot = ""
            letter_json = letter.model_dump_json()
            price_snapshot = letter.price
            price_str = letter.price_str
            price_input_hash = ""

        deadline, known = deadline_for(conn, ref)
        submitted_at = _now()
        on_time = _on_time(submitted_at, deadline, known)

        ensure_submission_table(conn)
        conn.execute(
            """
            INSERT INTO bridge_tender_submissions
                (set_id, submitted_at, deadline, on_time, letter_snapshot, price_snapshot,
                 price_str, approval_ref, proof, submitted_by, price_revision_id,
                 price_input_hash, offer_snapshot, channel, draft_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'manual', '')
            ON CONFLICT(set_id) DO UPDATE SET
                submitted_at = excluded.submitted_at, deadline = excluded.deadline,
                on_time = excluded.on_time, letter_snapshot = excluded.letter_snapshot,
                price_snapshot = excluded.price_snapshot, price_str = excluded.price_str,
                approval_ref = excluded.approval_ref, proof = excluded.proof,
                submitted_by = excluded.submitted_by,
                price_revision_id = excluded.price_revision_id,
                price_input_hash = excluded.price_input_hash,
                offer_snapshot = excluded.offer_snapshot, channel = excluded.channel,
                draft_id = excluded.draft_id
            """,
            (ref, submitted_at, deadline, on_time, letter_json, price_snapshot,
             price_str, approval_ref, (proof or "").strip(), submitted_by,
             price_revision_id, price_input_hash, offer_snapshot),
        )
        projection = conn.execute(
            "SELECT * FROM bridge_tender_submissions WHERE set_id = ?", (ref,)).fetchone()
        snapshot = _submission_row(projection)
        submission_id = "submission-" + hashlib.sha256(
            json.dumps(snapshot, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]
        conn.execute(
            "INSERT OR IGNORE INTO bridge_tender_submission_revisions "
            "(set_id, submission_id, snapshot_json, submitted_at) VALUES (?, ?, ?, ?)",
            (ref, submission_id, json.dumps(snapshot, ensure_ascii=False), submitted_at),
        )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM bridge_tender_submissions WHERE set_id = ?", (ref,)).fetchone()
        return _submission_row(row)
    finally:
        conn.close()


def load_submission(set_id: str) -> Optional[dict]:
    """The submission record for a tender, or ``None`` — a pure read. The frozen snapshot inside it
    is what went out, whatever the live letter says now."""
    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        if not _table_exists(conn, "bridge_tender_submissions"):
            return None
        row = conn.execute(
            "SELECT * FROM bridge_tender_submissions WHERE set_id = ?", (ref,)).fetchone()
        return _submission_row(row) if row else None
    finally:
        conn.close()


def is_submitted(set_id: str) -> bool:
    return load_submission(set_id) is not None


def prepare_submission_draft(
    set_id: str, *, revision_id: str, to: str, subject: str = "", body: str = "",
    created_by: str = "operator",
) -> dict:
    """Prepare the exact approved offer into the durable outbox. PREPARE ONLY, never a send —
    and (ruled) never a provider call either: the bridge freezes the reviewed content and
    records its draft row, and the router hands the frozen record to ``pipeline.outbound`` for
    the actual provider draft. When live drafting is still owed, the returned payload carries it
    under ``"_handoff"`` for the router to pop and pass on."""
    from bridge import final_pricing
    from client_boq import store as cb_store
    from db.outbox import record_prepared
    from pipeline.llm_client import demo_mode
    from pipeline.stage_03_dispatch.mailer import test_recipient
    from pipeline.workspace import Workspace

    ref = run_ref_for(set_id)
    recipient = (to or "").strip()
    if not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", recipient):
        raise ValueError("Enter a valid client/MC email address before creating the draft.")
    approval = load_final_approval(ref)
    if not approval or approval.get("verdict") != APPROVE:
        raise NotApproved("Approve the exact final BQ revision before creating its Gmail draft.")
    approved_revision = approval.get("price_revision_id") or ""
    chosen = (revision_id or approved_revision).strip()
    if not chosen or chosen != approved_revision:
        raise NotApproved(
            "The Gmail draft must use the exact final price revision that was approved.")
    snapshot = final_pricing.require_current_ready_revision(ref, chosen)
    if snapshot.get("input_hash") != approval.get("price_input_hash"):
        raise NotApproved(
            "The approved price fingerprint no longer matches this revision. Build and approve a "
            "new revision before drafting the submission.")

    title = snapshot.get("project_name") or ref
    resolved_subject = (subject or "").strip() or f"Tender submission — {title}"
    resolved_body = (body or "").strip() or (
        "Dear Sir/Madam,\n\n"
        f"Please find attached our tender submission for {title}. The attached priced BQ is "
        f"revision {chosen} and totals {snapshot.get('currency') or 'HKD'} "
        f"{snapshot.get('tender_total', 0):,.2f}.\n\n"
        "Please acknowledge receipt.\n\nRegards,\nTendering Team"
    )
    redirected = test_recipient()
    actual_to = redirected or recipient
    workbook = final_pricing.workbook_bytes(snapshot, audience="client")
    offer = final_pricing.offer_markdown(snapshot).encode("utf-8")
    attachments = [
        (f"{ref}-{chosen}-priced-bq.xlsx", workbook),
        (f"{ref}-{chosen}-offer.md", offer),
    ]
    raw_size = sum(len(data) for _name, data in attachments)
    if raw_size > 18 * 1024 * 1024:
        raise ValueError(
            f"The submission attachments total {raw_size / (1024 * 1024):.1f} MiB. Reduce them "
            "below 18 MiB before creating a Gmail draft.")

    outbox_path = Workspace().artifacts_dir(ref) / "outbox.json"
    draft = {
        "firm_id": "client", "firm_name": title, "trade": "tender_submission",
        "to": actual_to, "subject": resolved_subject, "body": resolved_body,
        "ref": f"{ref}/{chosen}",
        "attachments": [
            {"filename": name,
             "mime": ("application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                      if name.endswith(".xlsx") else "text/markdown"),
             "content_b64": base64.b64encode(data).decode("ascii")}
            for name, data in attachments
        ],
    }
    prepared = record_prepared([draft], outbox_path)[0]
    key = prepared["idempotency_key"]
    # An exact retry finds the provider identities already stamped on the frozen record — the
    # outbox, not this table, is where they live (ruled).
    draft_id = prepared.get("gmail_draft_id", "")
    message_id = prepared.get("gmail_message_id", "")
    if demo_mode():
        status = "prepared_local"
    elif draft_id:
        status = "drafted"
    else:
        status = "prepared"

    _write_draft_row(ref, chosen, key, actual_to, resolved_subject, resolved_body, status,
                     created_by)
    payload = {
        "set_id": ref, "price_revision_id": chosen,
        "status": "drafted_gmail" if draft_id else status,
        "to": actual_to, "original_to": recipient,
        "test_recipient_active": bool(redirected), "subject": resolved_subject,
        "body": resolved_body, "gmail_draft_id": draft_id,
        "gmail_message_id": message_id, "idempotency_key": key,
        "attachments": [{"filename": name, "size": len(data)} for name, data in attachments],
        "submitted": False,
        "message": ("Prepared locally in DEMO mode; no Gmail connection was used."
                    if demo_mode() else
                    ("Gmail draft created. Review it in Gmail before sending." if draft_id else
                     "Prepared into the outbox; the draft is being handed to the mail layer.")),
    }
    if status == "prepared":
        payload["_handoff"] = {"record": prepared, "path": str(outbox_path)}
    return payload


def _write_draft_row(ref: str, revision_id: str, key: str, recipient: str, subject: str,
                     body: str, status: str, created_by: str) -> None:
    conn = bridge_conn()
    try:
        ensure_submission_table(conn)
        conn.execute(
            """
            INSERT INTO bridge_submission_drafts
                (set_id, price_revision_id, idempotency_key, recipient, subject, body_hash,
                 status, created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(set_id, idempotency_key) DO UPDATE SET status = excluded.status
            """,
            (ref, revision_id, key, recipient, subject,
             hashlib.sha256(body.encode("utf-8")).hexdigest(),
             status, created_by or "operator", _now()),
        )
        conn.commit()
    finally:
        conn.close()


def record_provider_draft(payload: dict, provider: dict) -> dict:
    """Merge the outbound layer's draft identities into the prepared payload and mark the bridge
    row ``drafted``. The identities themselves stay on the outbox record, which the outbound
    layer already stamped; the bridge keeps only the state word."""
    conn = bridge_conn()
    try:
        ensure_submission_table(conn)
        conn.execute(
            "UPDATE bridge_submission_drafts SET status = 'drafted' "
            "WHERE set_id = ? AND idempotency_key = ?",
            (payload.get("set_id", ""), payload.get("idempotency_key", "")),
        )
        conn.commit()
    finally:
        conn.close()
    merged = {**payload, **provider}
    merged.pop("_handoff", None)
    return merged


def load_submission_drafts(set_id: str) -> list[dict]:
    """Draft rows with the provider identities merged back in from the durable outbox.

    The bridge table stores THAT a draft was prepared; the ids the mail provider handed back
    live on the outbox record (ruled), keyed by the same idempotency key. Rows written before
    the split may still carry their own id columns — the outbox wins when it knows better."""
    from db.outbox import read_outbox
    from pipeline.workspace import Workspace

    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        if not _table_exists(conn, "bridge_submission_drafts"):
            return []
        rows = conn.execute(
            "SELECT * FROM bridge_submission_drafts WHERE set_id = ? ORDER BY created_at DESC",
            (ref,),
        ).fetchall()
    finally:
        conn.close()
    by_key = {
        str(record.get("idempotency_key", "")): record
        for record in read_outbox(Workspace().artifacts_dir(ref) / "outbox.json")
        if record.get("idempotency_key")
    }
    drafts: list[dict] = []
    for row in rows:
        draft = dict(row)
        record = by_key.get(str(draft.get("idempotency_key", ""))) or {}
        for field in ("gmail_draft_id", "gmail_message_id"):
            draft[field] = record.get(field) or draft.get(field, "") or ""
        if record.get("status") == "drafted_gmail":
            draft["status"] = "drafted_gmail"
        drafts.append(draft)
    return drafts


def submission_state(set_id: str) -> dict:
    """Everything the Offer/Submit surface reads in one call — approval, submission, deadline, and
    whether a letter exists to submit. A pure read; the step chip and the panel share it.

    ``letter_ready`` is the deterministic precondition the UI shows before approval is even offered:
    there is nothing to approve until the estimate has assembled a letter of offer.
    """
    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        from client_boq import store as cb_store

        letter = cb_store.load_letter(conn, ref)
        deadline, known = deadline_for(conn, ref)
    finally:
        conn.close()
    sentence, clean = conservation_verdict(ref)
    approval = load_final_approval(ref)
    final_state = None
    final_error = ""
    try:
        from bridge import final_pricing

        final_state = final_pricing.state(ref)
    except Exception as exc:  # noqa: BLE001 — an older/partial tender still shows legacy state
        final_error = str(exc)
    approval_current = bool(
        approval and approval.get("price_revision_id") and final_state
        and final_state.get("latest")
        and approval.get("price_revision_id") == final_state["latest"].get("revision_id")
        and approval.get("price_input_hash") == final_state["live"].get("input_hash")
    )
    return {
        "set_id": ref,
        "approval": approval,
        "submission": load_submission(ref),
        "deadline": deadline,
        "deadline_known": known,
        "letter_ready": bool(letter is not None or (final_state and final_state.get("latest"))),
        "final_pricing": final_state,
        "final_pricing_error": final_error,
        "approval_current": approval_current,
        "submission_drafts": load_submission_drafts(ref),
        # THE LIVE CONSERVATION VERDICT, beside the frozen one on the approval. Both, deliberately:
        # the frozen one says what was true when somebody signed, this one says what is true now,
        # and a model edited after approval is exactly the case where those differ and somebody
        # needs to see that they do. It warns; it never blocks — see `confirm_final_approval`.
        #
        # The sentence and the FLAG travel together because the sentence alone cannot be branched
        # on: it is non-empty when the news is good, when it is bad, and when nothing could be
        # checked. `conservation_clean` is True / False / None for exactly those three.
        "conservation": sentence,
        "conservation_clean": clean,
    }
