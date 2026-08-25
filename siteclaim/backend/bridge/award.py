"""The sublet award, persisted — which firm won a package, at what levelled total.

The same decision+record family as ``bridge_route_decisions`` and the final approval: a per-package
human decision keyed on ``run_ref``, lazy DDL, provenance columns, one sole writer. It exists
because the award lived only in React state — the sourcing screen's ``awards`` dict died with the
tab, so nothing downstream could ever know what a sublet package costs, and the tender total could
not be assembled at all (node 43's gap).

**The award is the human's.** The ranking recommends; the radio is a person; this records what they
pressed, with the levelled total of the return they chose. It never computes a number of its own.

**The double-count front door is here.** A package whose confirmed route is self-perform cannot
take a sub award — recording one would put the same work on both sides of the tender total. Refused
by name, not silently allowed and reconciled later.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import sqlite3
from typing import Optional

from bridge.identity import bridge_conn, run_ref_for


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return bool(row["n"])


def ensure_award_table(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bridge_package_awards (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            set_id      TEXT NOT NULL,
            package_key TEXT NOT NULL,
            firm_id     TEXT NOT NULL,
            firm_name   TEXT NOT NULL DEFAULT '',
            total       REAL,                        -- the levelled total of the chosen return
            evaluated_total REAL,                   -- returned item rates × tender quantities
            normalized_total REAL,                  -- common scope incl. peer-valued gaps
            comparison_fingerprint TEXT NOT NULL DEFAULT '',
            reply_fingerprint TEXT NOT NULL DEFAULT '',
            reply_json TEXT NOT NULL DEFAULT '{}',
            item_rates_json TEXT NOT NULL DEFAULT '[]',
            scope_gaps_json TEXT NOT NULL DEFAULT '[]',
            exclusions_json TEXT NOT NULL DEFAULT '[]',
            award_revision_id TEXT NOT NULL DEFAULT '',
            quote_status TEXT NOT NULL DEFAULT 'legacy_unverified',
            decided_by  TEXT NOT NULL DEFAULT 'operator',
            decided_at  TEXT NOT NULL,
            UNIQUE(set_id, package_key)
        );
        CREATE INDEX IF NOT EXISTS idx_bridge_package_awards_set ON bridge_package_awards(set_id);
        CREATE TABLE IF NOT EXISTS bridge_package_award_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            set_id TEXT NOT NULL,
            package_key TEXT NOT NULL,
            award_revision_id TEXT NOT NULL,
            revision_no INTEGER NOT NULL,
            snapshot_fingerprint TEXT NOT NULL,
            snapshot_json TEXT NOT NULL,
            decided_by TEXT NOT NULL DEFAULT 'operator',
            decided_at TEXT NOT NULL,
            UNIQUE(set_id, package_key, award_revision_id),
            UNIQUE(set_id, package_key, snapshot_fingerprint)
        );
        """
    )
    for column, spec in (
        ("evaluated_total", "REAL"),
        ("normalized_total", "REAL"),
        ("comparison_fingerprint", "TEXT NOT NULL DEFAULT ''"),
        ("reply_fingerprint", "TEXT NOT NULL DEFAULT ''"),
        ("reply_json", "TEXT NOT NULL DEFAULT '{}'"),
        ("item_rates_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("scope_gaps_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("exclusions_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("award_revision_id", "TEXT NOT NULL DEFAULT ''"),
        ("quote_status", "TEXT NOT NULL DEFAULT 'legacy_unverified'"),
    ):
        existing = {row[1] for row in conn.execute("PRAGMA table_info(bridge_package_awards)")}
        if column not in existing:
            conn.execute(f"ALTER TABLE bridge_package_awards ADD COLUMN {column} {spec}")
    conn.commit()


def _row(row: sqlite3.Row) -> dict:
    def decoded(column: str, fallback):
        try:
            return json.loads(row[column] or json.dumps(fallback))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError):
            return fallback

    return {
        "set_id": row["set_id"], "package_key": row["package_key"], "firm_id": row["firm_id"],
        "firm_name": row["firm_name"] or "", "total": row["total"],
        "evaluated_total": row["evaluated_total"] if "evaluated_total" in row.keys() else None,
        "normalized_total": row["normalized_total"] if "normalized_total" in row.keys() else None,
        "comparison_fingerprint": (row["comparison_fingerprint"]
                                   if "comparison_fingerprint" in row.keys() else "") or "",
        "reply_fingerprint": (row["reply_fingerprint"]
                              if "reply_fingerprint" in row.keys() else "") or "",
        "reply": decoded("reply_json", {}),
        "item_rates": decoded("item_rates_json", []),
        "scope_gaps": decoded("scope_gaps_json", []),
        "exclusions": decoded("exclusions_json", []),
        "award_revision_id": (row["award_revision_id"]
                              if "award_revision_id" in row.keys() else "") or "",
        "quote_status": (row["quote_status"] if "quote_status" in row.keys()
                         else "legacy_unverified") or "legacy_unverified",
        "decided_by": row["decided_by"] or "operator", "decided_at": row["decided_at"] or "",
    }


def _fingerprint(value) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def active_comparison(set_id: str) -> dict:
    """Server-owned active replies, levelled against this tender's stored canonical scope."""
    from bridge import scope as scope_mod
    from pipeline import reply_loop
    from pipeline.stage_04_level.level import level_bids
    from pipeline.routing.split import route_units
    from pipeline.workspace import Workspace

    ref = run_ref_for(set_id)
    scope = scope_mod.load_scope(ref)
    if scope is None:
        raise ValueError("the tender has no stored scope split to level an award against")
    replies = reply_loop.tender_replies(Workspace(), ref)
    levelled = level_bids(replies, scope)
    unit_items = {
        unit["package_key"]: [item.model_dump() for item in unit["package"].sor_items]
        for unit in route_units(scope)
    }
    fingerprints = {
        key: _fingerprint({
            "package_key": key,
            "canonical_items": items,
            "active_replies": [
                reply.model_dump() for reply in replies if reply.trade == key
            ],
        })
        for key, items in unit_items.items()
    }
    return {
        "scope": scope, "replies": replies, "levelled": levelled,
        "fingerprints": fingerprints,
    }


class StaleComparison(ValueError):
    """The browser awarded a comparison that changed before the human press reached the server."""


def record_active_award(set_id: str, package_key: str, firm_id: str, *,
                        comparison_fingerprint: str = "",
                        decided_by: str = "operator") -> dict:
    """Resolve the selected firm from current server replies and freeze its item-rate snapshot."""
    key = (package_key or "").strip()
    # Validate the human route before loading reply evidence.  Apart from being the natural gate,
    # this keeps the error actionable when a stale browser tries to award a self-perform package
    # on a tender whose scope/replies have not been built yet.
    from bridge import decisions

    routes = decisions.stored_decisions(run_ref_for(set_id))
    if key in routes.get("self_perform_packages", []):
        raise ValueError(
            f"package {key!r} is routed SELF-PERFORM — re-route it to sublet before awarding it")
    if key not in routes.get("sublet_packages", []):
        raise ValueError(
            f"package {key!r} has no confirmed sublet route — confirm the routing first")
    if not comparison_fingerprint:
        raise ValueError(
            "The current comparison fingerprint is required. Refresh Level & compare, review the "
            "returns now on screen, and award from that comparison.")

    state = active_comparison(set_id)
    current_fingerprint = state["fingerprints"].get(key, "")
    if not current_fingerprint:
        raise ValueError(f"package {key!r} is not a current routed unit of this tender")
    if comparison_fingerprint and comparison_fingerprint != current_fingerprint:
        raise StaleComparison(
            f"The comparison for {key!r} changed after it was shown. Refresh Level & compare, "
            "review the current return, and award again; no stale price was recorded.")
    bid = next((b for b in state["levelled"]
                if b.trade == key and b.firm_id == (firm_id or "").strip()), None)
    reply = next((r for r in state["replies"]
                  if r.trade == key and r.firm_id == (firm_id or "").strip()), None)
    if bid is None or reply is None:
        raise ValueError(
            f"firm {firm_id!r} has no current active return for package {key!r}; refresh the "
            "comparison or restore the correct reply before awarding")
    if not any(rate.rate is not None or rate.amount is not None for rate in bid.item_rates):
        raise ValueError(
            f"firm {bid.firm_name!r} returned no priced coverage for package {key!r}; a zero/non-bid "
            "cannot be awarded")

    saved = record_award(
        set_id, key, bid.firm_id, bid.firm_name, bid.normalized_total,
        decided_by=decided_by, evaluated_total=bid.evaluated_total,
        normalized_total=bid.normalized_total,
        comparison_fingerprint=current_fingerprint,
        reply_fingerprint=_fingerprint(reply.model_dump()), reply=reply.model_dump(),
        item_rates=[rate.model_dump() for rate in bid.item_rates],
        scope_gaps=list(bid.scope_gaps), exclusions=list(bid.exclusions),
    )
    return {**saved, "current": True, "stale_reason": ""}


def record_award(set_id: str, package_key: str, firm_id: str, firm_name: str = "",
                 total: Optional[float] = None, *, decided_by: str = "operator",
                 evaluated_total: Optional[float] = None,
                 normalized_total: Optional[float] = None,
                 comparison_fingerprint: str = "", reply_fingerprint: str = "",
                 reply: Optional[dict] = None, item_rates: Optional[list[dict]] = None,
                 scope_gaps: Optional[list[str]] = None,
                 exclusions: Optional[list[str]] = None) -> dict:
    """Record the human's award for one package — THE sole writer. Re-awarding replaces.

    Refuses a package whose confirmed route is self-perform: the estimate prices that side, and an
    award there would count the same work twice. A package with NO confirmed route also refuses —
    the award follows the routing decision, never precedes it.
    """
    from bridge import decisions

    ref = run_ref_for(set_id)
    key = (package_key or "").strip()
    if not key:
        raise ValueError("an award needs the package it is for")
    if not (firm_id or "").strip():
        raise ValueError("an award needs the firm that won it")

    state = decisions.stored_decisions(ref)
    if key in state.get("self_perform_packages", []):
        raise ValueError(
            f"package {key!r} is routed SELF-PERFORM — the estimate prices it, and a sub award "
            f"there would count the same work on both sides of the tender total. Re-route it to "
            f"sublet first if that is what is meant.")
    if key not in state.get("sublet_packages", []):
        raise ValueError(
            f"package {key!r} has no confirmed sublet route — the award follows the routing "
            f"decision. Confirm the routing on the Route tab first.")

    conn = bridge_conn()
    try:
        ensure_award_table(conn)
        conn.execute(
            """
            INSERT INTO bridge_package_awards
                (set_id, package_key, firm_id, firm_name, total, evaluated_total,
                 normalized_total, comparison_fingerprint, reply_fingerprint, reply_json,
                 item_rates_json, scope_gaps_json, exclusions_json, award_revision_id,
                 quote_status, decided_by, decided_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, ?, ?)
            ON CONFLICT(set_id, package_key) DO UPDATE SET
                firm_id = excluded.firm_id, firm_name = excluded.firm_name,
                total = excluded.total, evaluated_total = excluded.evaluated_total,
                normalized_total = excluded.normalized_total,
                comparison_fingerprint = excluded.comparison_fingerprint,
                reply_fingerprint = excluded.reply_fingerprint,
                reply_json = excluded.reply_json, item_rates_json = excluded.item_rates_json,
                scope_gaps_json = excluded.scope_gaps_json,
                exclusions_json = excluded.exclusions_json,
                award_revision_id = excluded.award_revision_id,
                quote_status = excluded.quote_status, decided_by = excluded.decided_by,
                decided_at = excluded.decided_at
            """,
            (ref, key, firm_id.strip(), (firm_name or "").strip(), total, evaluated_total,
             normalized_total, comparison_fingerprint, reply_fingerprint,
             json.dumps(reply or {}, ensure_ascii=False),
             json.dumps(item_rates or [], ensure_ascii=False),
             json.dumps(scope_gaps or [], ensure_ascii=False),
             json.dumps(exclusions or [], ensure_ascii=False),
             ("verified_snapshot" if comparison_fingerprint and reply_fingerprint else
              "legacy_unverified"), decided_by, _now()),
        )
        # A verified award is immutable history plus a current pointer. Re-awarding moves the
        # pointer; it never erases the price/firm the estimator previously selected.
        if comparison_fingerprint and reply_fingerprint:
            payload = {
                "set_id": ref, "package_key": key, "firm_id": firm_id.strip(),
                "firm_name": (firm_name or "").strip(), "total": total,
                "evaluated_total": evaluated_total, "normalized_total": normalized_total,
                "comparison_fingerprint": comparison_fingerprint,
                "reply_fingerprint": reply_fingerprint, "reply": reply or {},
                "item_rates": item_rates or [], "scope_gaps": scope_gaps or [],
                "exclusions": exclusions or [], "decided_by": decided_by,
            }
            snapshot_fingerprint = _fingerprint(payload)
            prior = conn.execute(
                "SELECT award_revision_id FROM bridge_package_award_revisions "
                "WHERE set_id = ? AND package_key = ? AND snapshot_fingerprint = ?",
                (ref, key, snapshot_fingerprint),
            ).fetchone()
            if prior:
                award_revision_id = prior["award_revision_id"]
            else:
                number = conn.execute(
                    "SELECT COALESCE(MAX(revision_no), 0) AS n "
                    "FROM bridge_package_award_revisions WHERE set_id = ? AND package_key = ?",
                    (ref, key),
                ).fetchone()["n"] + 1
                award_revision_id = f"award-{number:03d}"
                frozen = {**payload, "award_revision_id": award_revision_id,
                          "revision_no": number, "decided_at": _now(),
                          "snapshot_fingerprint": snapshot_fingerprint}
                conn.execute(
                    """
                    INSERT INTO bridge_package_award_revisions
                        (set_id, package_key, award_revision_id, revision_no,
                         snapshot_fingerprint, snapshot_json, decided_by, decided_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (ref, key, award_revision_id, number, snapshot_fingerprint,
                     json.dumps(frozen, ensure_ascii=False), decided_by, frozen["decided_at"]),
                )
            conn.execute(
                "UPDATE bridge_package_awards SET award_revision_id = ?, "
                "quote_status = 'verified_snapshot' WHERE set_id = ? AND package_key = ?",
                (award_revision_id, ref, key),
            )
        conn.commit()
        row = conn.execute(
            "SELECT * FROM bridge_package_awards WHERE set_id = ? AND package_key = ?",
            (ref, key)).fetchone()
        return _row(row)
    finally:
        conn.close()


def clear_award(set_id: str, package_key: str) -> bool:
    """Withdraw an award (the operator pressed 'skip', or is re-levelling). True when one existed."""
    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        if not _table_exists(conn, "bridge_package_awards"):
            return False
        cur = conn.execute(
            "DELETE FROM bridge_package_awards WHERE set_id = ? AND package_key = ?",
            (ref, (package_key or "").strip()))
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def load_awards(set_id: str, *, include_status: bool = True) -> list[dict]:
    """Every recorded award for the tender — a pure read, ordered by package."""
    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        if not _table_exists(conn, "bridge_package_awards"):
            return []
        rows = conn.execute(
            "SELECT * FROM bridge_package_awards WHERE set_id = ? ORDER BY package_key",
            (ref,)).fetchall()
        records = [_row(r) for r in rows]
    finally:
        conn.close()
    if not include_status:
        return records
    try:
        current = active_comparison(ref)["fingerprints"]
    except Exception as exc:  # noqa: BLE001 — unreadable current evidence makes an award stale
        for record in records:
            record.update({"current": False, "stale_reason": f"current replies could not be checked: {exc}"})
        return records
    for record in records:
        saved = record.get("comparison_fingerprint") or ""
        now = current.get(record["package_key"], "")
        is_current = bool(saved and now and saved == now)
        record.update({
            "current": is_current,
            "stale_reason": "" if is_current else (
                "the active reply/scope comparison changed after this award" if saved else
                "legacy award has no frozen reply comparison; award it again from Level & compare"
            ),
        })
    return records


def load_award_revisions(set_id: str, package_key: str = "") -> list[dict]:
    """Immutable award history. Clearing/re-awarding the current pointer never removes this."""
    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        if not _table_exists(conn, "bridge_package_award_revisions"):
            return []
        where = "WHERE set_id = ?"
        params: tuple = (ref,)
        if package_key:
            where += " AND package_key = ?"
            params = (ref, package_key.strip())
        rows = conn.execute(
            "SELECT snapshot_json FROM bridge_package_award_revisions " + where
            + " ORDER BY package_key, revision_no DESC", params,
        ).fetchall()
        return [json.loads(row["snapshot_json"]) for row in rows]
    finally:
        conn.close()
