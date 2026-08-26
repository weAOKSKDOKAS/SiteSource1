"""Selecting the bill part(s) from a client_boq set — a human gate, never automatic.

``PartSpec.category`` is written by an AI interpretation stage. Letting it silently decide which
document produces every priced row in a tender is exactly the class of thing this codebase gates,
so the bridge PROPOSES and a human CONFIRMS.

The confirmation is a **set** of part ids, not one: a real tender can carry a bill of quantities
AND a separate daywork or provisional-items schedule, and both are priceable (``PART_CATEGORIES``
defines ``pricing`` as "bills of quantities, schedules of rates, fee proposals" — a family). Every
confirmed part yields items; every unconfirmed part — including a ``pricing`` part the human left
out — becomes context only. Two pricing parts is therefore not an error, it is a choice.

The confirmation lives in a table in THIS package, keyed by ``set_id``. No column is added to any
``client_boq_*`` table. The UNIQUE constraint is on ``(set_id, part_id)`` from the start: adding
it later would cost a migration.
"""

from __future__ import annotations

import datetime as _dt
import sqlite3

# The one place that decides which of a part's two categories is authoritative. Imported rather
# than reimplemented so the Route proposal and the review's skip-list can never disagree about
# what a part IS — they read the same answer from the same function.
from client_boq.review.s01_ingest import effective_category
from pipeline.stage_01_ingest.workbook import is_workbook

BILL_CATEGORY = "pricing"  # PART_CATEGORIES value that proposes a part as the priced bill


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def ensure_tables(conn: sqlite3.Connection) -> None:
    """Create the bridge's bill-part table if absent (lazy DDL, idempotent).

    UNIQUE ``(set_id, part_id)`` is deliberate and present from the first version: a
    re-confirmation must update in place, never accumulate duplicate rows that would each be
    read back as another bill part.
    """
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bridge_bill_parts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            set_id TEXT NOT NULL,
            part_id TEXT NOT NULL,
            confirmed_by TEXT NOT NULL DEFAULT 'operator',
            confirmed_at TEXT NOT NULL,
            UNIQUE(set_id, part_id)
        );
        CREATE INDEX IF NOT EXISTS idx_bridge_bill_parts_set ON bridge_bill_parts(set_id);
        """
    )
    conn.commit()


def _set_parts(conn: sqlite3.Connection, set_id: str) -> list[tuple]:
    """The set's parts at their latest revision — client_boq's operative view, read-only."""
    from client_boq import store as cb_store

    return cb_store.load_parts(conn, set_id)


def _describe(spec, pdf_path: str, proposed: set[str], confirmed: set[str]) -> dict:
    # `pages` is None for a WORKBOOK, rather than a number that looks like a measurement.
    #
    # `page_count()` is `end - start + 1`. A whole-file part from an archive is given
    # `start=1, end=1` for want of anything better (bridge/archive.py:377 — the manifest is planned
    # from the central directory, which decompresses nothing and so cannot know a page count). For
    # a PDF that bound is corrected as the bytes pass through extraction. For a workbook it never
    # is, because a workbook HAS no pages — so the Route list read "1 pages" about an xlsx, which
    # is an arbitrary placeholder rendered as a fact.
    #
    # Keyed on the format, not on `has_pdf`: a part with `start=5, end=62` and no cut file spans a
    # genuine 58 pages of its source document. Not having been cut is a different statement from
    # not having a page count, and suppressing that number would throw away something true.
    is_book = is_workbook(spec.source_doc or spec.title)
    pages = None if is_book else spec.page_count()
    return {
        "part_id": spec.part_id,
        "n": spec.n,
        "title": spec.title,
        "category": spec.category,
        "pages": pages,
        "scanned": bool(spec.scanned),
        # WHY this part yields no text, in words, rather than a bare `scanned` chip that reads as
        # "needs OCR" when the real answer is "needs the Excel reader". Derived from the same
        # facts the chips are, so the two cannot disagree.
        "unreadable_reason": (
            "" if pdf_path
            else "a workbook (.xlsx) — no page images; the workbook reader handles it"
            if is_book
            else "no page file was produced for this part"
        ),
        # pdf_path can legitimately be "" (client_boq/store.py:649); a part with no cut pdf can
        # contribute no text, so the human sees that BEFORE choosing it as the bill.
        "has_pdf": bool(pdf_path),
        "source_doc": spec.source_doc,
        "rev": spec.rev,
        "proposed": spec.part_id in proposed,
        "confirmed": spec.part_id in confirmed,
    }


def candidates_on(conn: sqlite3.Connection, set_id: str) -> dict:
    """``bq_candidates`` against a caller-owned connection."""
    ensure_tables(conn)
    parts = _set_parts(conn, set_id)
    stored = {
        row["part_id"]
        for row in conn.execute(
            "SELECT part_id FROM bridge_bill_parts WHERE set_id = ?", (set_id,)
        ).fetchall()
    }
    live_ids = {spec.part_id for spec, _p, _c in parts}
    # The INTERPRETED category, not the planner's guess. The planner is shown a digest with no
    # body text, and on the first real bill it said `other` — so Route reported "No part is
    # categorised 'pricing', so nothing is proposed" about a 26-page bill of quantities and made
    # the operator find it by hand. The interpreter had read the pages and knew; its answer was
    # already the third element of every tuple here, discarded as `_c`.
    # A part with NO cut pdf can contribute no text, so it cannot be the priced bill — whatever
    # its category says. Observed on the real pack:
    #
    #     TA #2/BQ/E-ND_2025_04-BQ-2.xlsx   pricing   proposed   scanned
    #
    # A workbook, correctly categorised `pricing` and correctly carrying no PDF, put forward as
    # the document that produces every priced row. `_describe` has computed `has_pdf` all along
    # precisely so a human sees this BEFORE choosing — the proposal simply never consulted it.
    #
    # It stays SELECTABLE. The gate exists so a person can override a bad proposal, and a
    # workbook is a real bill that the workbook reader handles; what is wrong is putting it
    # forward as the answer when nothing here can read it.
    proposed = {
        spec.part_id for spec, path, ctx in parts
        if effective_category(spec, ctx)[0] == BILL_CATEGORY and bool(path)
    }
    confirmed = stored & live_ids
    # A stored id whose part no longer exists (a re-split dropped or renamed it). Surfaced, never
    # silently discarded — the operator has to know their confirmation no longer covers the set.
    stale = sorted(stored - live_ids)

    if not parts:
        message = (
            f"No parts found for set {set_id!r} — ingest and approve the split manifest first."
        )
    elif not proposed:
        # Two different reasons for an empty proposal, and they need different sentences. Telling
        # someone "no part is categorised pricing" about a set holding four workbooks all
        # categorised pricing would send them looking for a document that is sitting right there.
        unreadable = [
            spec.part_id for spec, path, ctx in parts
            if effective_category(spec, ctx)[0] == BILL_CATEGORY and not path
        ]
        if unreadable:
            message = (
                f"{len(unreadable)} pricing part(s) were found — {', '.join(unreadable)} — but none "
                "has a readable page file, so none is proposed. A workbook (.xlsx) arrives as a "
                "workbook: it is a real bill and the workbook reader handles it, but nothing here "
                "can show you its pages to choose from. Select it below if it is the bill."
            )
        else:
            # Degrade honestly: never guess the bill from a title.
            message = (
                "No part is categorised 'pricing' — neither by the interpreter that read the pages "
                "nor by the planner that read the structure — so nothing is proposed. Choose the "
                "priced bill yourself from the full list below."
            )
    elif len(proposed) == 1:
        message = "One pricing part found and pre-selected. Confirm it, or choose a different set."
    else:
        message = (
            f"{len(proposed)} pricing parts found and pre-selected (a bill of quantities and a "
            "daywork or provisional-items schedule are both priceable). Confirm the set you want."
        )
    if stale:
        message += f" NOTE: {len(stale)} previously confirmed part(s) no longer exist in this set: {', '.join(stale)}."

    return {
        "set_id": set_id,
        "parts": [_describe(spec, path, proposed, confirmed) for spec, path, _c in parts],
        "proposed": sorted(proposed),
        "confirmed": [pid for pid in (s.part_id for s, _p, _c in parts) if pid in confirmed],
        "stale_confirmed": stale,
        "message": message,
    }


def bq_candidates(set_id: str) -> dict:
    """Every part in the set with what a human needs to choose the bill, and what is proposed.

    Read-only — it does not register the set (a GET must not write). ``proposed`` is every part
    whose category is ``pricing``; when there is none, the full list comes back with nothing
    proposed and a message saying so, rather than a guess from the title.
    """
    from bridge.identity import bridge_conn, run_ref_for

    conn = bridge_conn()
    try:
        return candidates_on(conn, run_ref_for(set_id))
    finally:
        conn.close()


def confirm_on(
    conn: sqlite3.Connection, set_id: str, part_ids: list[str], *, confirmed_by: str = "operator"
) -> dict:
    """``confirm_bill_parts`` against a caller-owned connection."""
    ensure_tables(conn)
    wanted = [pid.strip() for pid in (part_ids or []) if pid and pid.strip()]
    if not wanted:
        raise ValueError(
            "Confirm at least one bill part — the priced bill is what produces every item, so an "
            "empty confirmation cannot be stored."
        )
    parts = _set_parts(conn, set_id)
    if not parts:
        raise LookupError(
            "No parts found for this tender — upload its documents first.")

    live_ids = {spec.part_id for spec, _p, _c in parts}
    unknown = [pid for pid in wanted if pid not in live_ids]
    if unknown:
        # Never store a phantom part: it would read back as a bill part and then fail, or worse,
        # quietly shrink the bill.
        raise ValueError(
            f"Unknown part id(s): {', '.join(sorted(unknown))}. This tender's parts are: "
            f"{', '.join(sorted(live_ids))}."
        )

    prior = {
        row["part_id"]
        for row in conn.execute(
            "SELECT part_id FROM bridge_bill_parts WHERE set_id = ?", (set_id,)
        ).fetchall()
    }
    changed_basis = prior != set(dict.fromkeys(wanted))
    stamp = _now()
    # Replace the whole confirmation: this is a set, and re-confirming means "these, not those".
    conn.execute("DELETE FROM bridge_bill_parts WHERE set_id = ?", (set_id,))
    conn.executemany(
        "INSERT INTO bridge_bill_parts (set_id, part_id, confirmed_by, confirmed_at) "
        "VALUES (?, ?, ?, ?)",
        [(set_id, pid, confirmed_by, stamp) for pid in dict.fromkeys(wanted)],
    )
    dropped: dict[str, int] = {}
    if changed_basis:
        # The split, routes, shortlist and award are all answers to "what is in this bill?". A
        # different confirmed set makes those snapshots false. They are current-state tables (not
        # an audit log), so remove them in the same transaction; dispatch/reply ledgers remain as
        # history and are never deleted here.
        for table in (
            "bridge_scopes",
            "package_routes",
            "bridge_route_decisions",
            "bridge_shortlists",
            "bridge_shortlist_approvals",
            "bridge_package_awards",
        ):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
            ).fetchone()
            if exists:
                key_col = "run_ref" if table == "package_routes" else "set_id"
                count = conn.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE {key_col} = ?", (set_id,)
                ).fetchone()["n"]
                if count:
                    dropped[table] = int(count)
                conn.execute(f"DELETE FROM {table} WHERE {key_col} = ?", (set_id,))
    conn.commit()
    payload = candidates_on(conn, set_id)
    # SAID, never silent: propose_routes reports the decisions a re-route invalidated; the deeper
    # reset here (a different bill basis) destroyed confirmed routes, shortlists and awards with
    # no message at all — an operator re-ticking the bill to add a daywork schedule lost N routed
    # decisions and M awards and had to discover it screen by screen.
    if dropped:
        human = {
            "bridge_scopes": "the scope split",
            "package_routes": "the routing proposal",
            "bridge_route_decisions": "confirmed route decision(s)",
            "bridge_shortlists": "shortlist row(s)",
            "bridge_shortlist_approvals": "shortlist approval(s)",
            "bridge_package_awards": "award(s)",
        }
        payload["dropped"] = dropped
        payload["dropped_note"] = (
            "changing the confirmed bill reset downstream state: "
            + "; ".join(f"{count} {human.get(table, table)}" for table, count in dropped.items())
            + ". Re-run the split, re-confirm the routes, and re-award any sublet package.")
    return payload


def confirm_bill_parts(
    set_id: str, part_ids: list[str], *, confirmed_by: str = "operator"
) -> dict:
    """Record the human's chosen SET of bill parts for ``set_id`` and return the stored state.

    Rejects an id that is not a real part of the set, and rejects an empty selection. Replaces any
    previous confirmation. Registers the tender's umbrella row — this is the bridge's first
    mutating touch of the set.
    """
    from bridge.identity import bridge_conn, register_set_on, run_ref_for

    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        out = confirm_on(conn, ref, part_ids, confirmed_by=confirmed_by)
        register_set_on(conn, ref)
        return out
    finally:
        conn.close()


def confirmed_bill_parts(conn: sqlite3.Connection, set_id: str) -> list[str]:
    """The confirmed bill ``part_id``s for ``set_id``, in document order — empty when unconfirmed.

    Ordered by client_boq's own part ordering rather than by insertion, so the assembled
    ``doc_text`` follows the document rather than the order a human happened to click.
    """
    ensure_tables(conn)
    stored = {
        row["part_id"]
        for row in conn.execute(
            "SELECT part_id FROM bridge_bill_parts WHERE set_id = ?", (set_id,)
        ).fetchall()
    }
    if not stored:
        return []
    return [spec.part_id for spec, _p, _c in _set_parts(conn, set_id) if spec.part_id in stored]
