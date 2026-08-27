"""One authoritative, versioned final BQ assembled at item level.

The self-perform engine and subcontract comparison answer different questions.  This module is the
only place that turns both answers into the rates submitted to the client.  It never uses a
peer-normalised comparison total as money: awarded item rates are extended over the client's
current quantities, while self-perform rows are copied from the costing engine without another
markup.  Every saved revision is an immutable snapshot of those inputs.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import io
import json
import sqlite3
from collections import Counter, defaultdict
from typing import Optional

from bridge.identity import bridge_conn, run_ref_for


class FinalPricingBlocked(ValueError):
    """The requested final-price act cannot proceed on the current evidence."""


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="seconds")


def _hash(value) -> str:
    body = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _money(value: Optional[float]) -> Optional[float]:
    return None if value is None else round(float(value), 2)


def ensure_tables(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS bridge_final_price_revisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            set_id TEXT NOT NULL,
            revision_id TEXT NOT NULL,
            revision_no INTEGER NOT NULL,
            input_hash TEXT NOT NULL,
            bq_rev INTEGER NOT NULL,
            snapshot_json TEXT NOT NULL,
            created_by TEXT NOT NULL DEFAULT 'operator',
            created_at TEXT NOT NULL,
            UNIQUE(set_id, revision_id),
            UNIQUE(set_id, input_hash)
        );
        CREATE INDEX IF NOT EXISTS idx_bridge_final_price_set
            ON bridge_final_price_revisions(set_id, revision_no);
        """
    )
    conn.commit()


def _priced_rows_in_order(bill, priced) -> tuple[list[tuple[object, object]], list[str]]:
    bill_rows = [item for item in bill.items if not item.is_parent]
    blockers: list[str] = []
    if len(bill_rows) != len(priced.rows):
        blockers.append(
            f"the current BQ has {len(bill_rows)} priced lines but the costing engine returned "
            f"{len(priced.rows)}; row identity cannot be conserved")
    pairs = list(zip(bill_rows, priced.rows))
    mismatches = [
        f"row {n}: BQ {item.full_ref!r} / costing {row.full_ref!r}"
        for n, (item, row) in enumerate(pairs, start=1)
        if item.full_ref != row.full_ref
    ]
    if mismatches:
        blockers.append(
            "the BQ and costing rows are not in the same order: " + "; ".join(mismatches[:5]))
    return pairs, blockers


def _scope_membership(scope) -> tuple[list[dict], dict[str, list[str]]]:
    from pipeline.routing.split import route_units

    units = route_units(scope) if scope is not None else []
    membership: dict[str, list[str]] = defaultdict(list)
    for unit in units:
        for item in unit["package"].sor_items:
            membership[item.item_ref].append(unit["package_key"])
    return units, membership


def _award_rate_map(record: dict) -> tuple[dict[str, dict], list[str]]:
    mapped: dict[str, dict] = {}
    duplicates: list[str] = []
    for rate in record.get("item_rates") or []:
        ref = (rate.get("canonical_ref") or rate.get("item_ref") or "").strip()
        if not ref:
            continue
        if ref in mapped:
            duplicates.append(ref)
        mapped[ref] = rate
    return mapped, sorted(set(duplicates))


def _commercial_blockers(profile, has_sublet: bool) -> list[str]:
    if not has_sublet:
        return []
    missing = []
    for field, label in (
        ("sublet_overhead_pct", "sublet overhead"),
        ("sublet_risk_pct", "sublet risk"),
        ("sublet_margin_pct", "sublet margin"),
        ("tax_basis", "tax basis"),
        ("sublet_mobilisation_basis", "subcontract mobilisation basis"),
        ("sublet_preliminaries_basis", "subcontract preliminaries basis"),
    ):
        value = getattr(profile, field, None)
        if value is None or (isinstance(value, str) and not value.strip()):
            missing.append(label)
    return (["Company capabilities is missing the commercial basis needed to sell subcontract "
             "work: " + ", ".join(missing)] if missing else [])


def build_current(set_id: str, rev: Optional[int] = None) -> dict:
    """Assemble the live final BQ without saving it.  Pure with respect to application state."""
    from bridge import award, decisions, scope as scope_mod
    from client_boq import company_profile, store
    from client_boq.router import _costing

    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        bill = store.load_bill(conn, ref, rev)
        if bill is None:
            raise LookupError("No client BQ revision has been imported for this tender.")
        costing = _costing(conn, ref, bill.rev)
        scope = scope_mod.load_scope_on(conn, ref)
        profile = company_profile.load_profile_on(conn)
        sweep = store.load_sweep(conn, ref, bill.rev)
        set_row = store.load_set(conn, ref) or {}
    finally:
        conn.close()

    priced = costing["priced"]
    pairs, blockers = _priced_rows_in_order(bill, priced)
    warnings: list[str] = []

    bill_counts = Counter(item.full_ref for item, _row in pairs)
    duplicate_refs = sorted(ref for ref, count in bill_counts.items() if count > 1)
    if duplicate_refs:
        blockers.append(
            "duplicate BQ references make row routing ambiguous: "
            + ", ".join(duplicate_refs[:8]))

    if scope is None:
        units: list[dict] = []
        membership: dict[str, list[str]] = {}
        blockers.append("the current BQ has not been split into routable scope packages")
    else:
        units, membership = _scope_membership(scope)

    route_state = decisions.stored_decisions(ref)
    decision_by_key = {
        row["package_key"]: row["chosen_route"] for row in route_state.get("decisions", [])
    }
    unit_keys = {unit["package_key"] for unit in units}
    decision_keys = set(decision_by_key)
    missing_routes = sorted(unit_keys - decision_keys)
    stale_routes = sorted(decision_keys - unit_keys)
    if missing_routes:
        blockers.append("routing is not confirmed for: " + ", ".join(missing_routes))
    if stale_routes:
        blockers.append("route decisions name retired packages: " + ", ".join(stale_routes))

    awards = {row["package_key"]: row for row in award.load_awards(ref)}
    has_sublet = any(route == "sublet" for route in decision_by_key.values())
    blockers.extend(_commercial_blockers(profile, has_sublet))
    factor = company_profile.selling_factor(profile)
    # The mirror of _commercial_blockers on the SELF-PERFORM side. A costing model with no markup
    # rows (or a mistyped input contributing 0%) multiplies out to a selling factor of 1.0 and
    # prices the whole tender at cost — MarkupStep.rate() reads a missing input as 0.0 without
    # raising, so nothing upstream refuses. A missing sublet margin was a hard blocker here while
    # selling our own work at cost was approvable and submittable; now neither is.
    own_factor = costing["model"].selling_factor()
    if own_factor <= 1.0:
        blockers.append(
            f"the costing model's commercial chain multiplies out to ×{own_factor:g} — "
            "self-perform work would be sold at (or below) cost. Check the markup steps and "
            "their inputs on the Costing model screen.")

    input_hashes = {
        "bq": _hash(bill.model_dump()),
        "costing": _hash({
            "priced": priced.model_dump(),
            "model": costing["model"].model_dump(),
            "site": {k: v for k, v in costing["site_readiness"].items() if k != "schedule"},
            "programme_choice": costing.get("programme_choice") or {},
            "conservation": costing["conservation"].model_dump(),
        }),
        "scope": _hash(scope.model_dump() if scope is not None else {}),
        "routes": _hash(route_state.get("decisions", [])),
        "awards": _hash([
            {k: row.get(k) for k in (
                "package_key", "firm_id", "comparison_fingerprint", "reply_fingerprint",
                "item_rates", "scope_gaps", "exclusions", "current")}
            for row in sorted(awards.values(), key=lambda value: value["package_key"])
        ]),
        "company": _hash(profile.model_dump()),
        "sweep": _hash([cost.model_dump() for cost in sweep.costs]),
    }

    site_blockers = list(costing["site_readiness"].get("blockers") or [])
    self_packages = {key for key, route in decision_by_key.items() if route == "self_perform"}
    if self_packages and site_blockers:
        blockers.extend(f"Site/maps: {message}" for message in site_blockers)
    elif site_blockers:
        warnings.append(
            "Site/maps has unfinished self-perform checks, but no package is currently routed "
            "self-perform; the subcontract quotes remain the pricing basis.")

    programme_choice = costing.get("programme_choice") or {}
    choice_blockers = list(programme_choice.get("blockers") or [])
    if self_packages and not programme_choice.get("current"):
        blockers.extend(f"Programme: {message}" for message in choice_blockers)
    elif not self_packages and choice_blockers:
        warnings.append(
            "The rig/mobilisation programme is not confirmed, but no package is currently routed "
            "self-perform; awarded subcontract rates remain the physical-work pricing basis."
        )

    # Main-contractor obligations do not disappear when every work package is sublet. The sweep
    # is therefore part of the one final BQ in every routing mix, and "routed" is insufficient
    # unless the authoritative item rows actually carry the same amount.
    if self_packages or sweep.costs:
        if not sweep.settled():
            blockers.append(
                "the unbilled-cost sweep is not settled: " + sweep.not_settled_because())
    elif decision_by_key and not self_packages:
        warnings.append(
            "Every current package is sublet and no main-contractor unbilled cost has been listed. "
            "The final BQ therefore uses the awarded returns plus the saved subcontract commercial "
            "policy; add any retained main-contractor obligation to the sweep if one exists.")
    if not priced.sweep_clean:
        blockers.append(
            "the unbilled-cost sweep has not reached authoritative item pricing: "
            + "; ".join(priced.sweep_problems or [
                f"spread applied {priced.sweep_spread_applied:,.2f} of "
                f"{priced.sweep_spread_requested:,.2f}; loadings applied "
                f"{priced.sweep_loading_applied:,.2f} of "
                f"{priced.sweep_loading_requested:,.2f}"
            ]))
    if self_packages and priced.duplicate_refs():
        blockers.append(priced.duplicate_note())

    conservation = costing["conservation"]
    if self_packages and not conservation.clean():
        blockers.append("self-perform costing is not conserved: " + conservation.headline())

    award_maps: dict[str, dict[str, dict]] = {}
    for key, route in decision_by_key.items():
        if route != "sublet":
            continue
        record = awards.get(key)
        if record is None:
            blockers.append(f"sublet package {key!r} has no award")
            continue
        if not record.get("current"):
            blockers.append(
                f"sublet award {key!r} is stale: {record.get('stale_reason') or 're-award it'}")
        if not record.get("comparison_fingerprint") or not record.get("reply_fingerprint"):
            blockers.append(f"sublet award {key!r} has no verified reply snapshot")
        if record.get("scope_gaps"):
            blockers.append(
                f"sublet award {key!r} has unresolved scope gaps: "
                + "; ".join(record["scope_gaps"][:4]))
        if record.get("exclusions"):
            blockers.append(
                f"sublet award {key!r} has unresolved exclusions: "
                + "; ".join(record["exclusions"][:4]))
        rate_map, duplicates = _award_rate_map(record)
        if duplicates:
            blockers.append(
                f"sublet award {key!r} returned duplicate item rates: {', '.join(duplicates)}")
        award_maps[key] = rate_map

    rows: list[dict] = []
    package_costs: dict[str, float] = defaultdict(float)
    unknown_cost_rows: list[str] = []
    for row_no, (item, own) in enumerate(pairs, start=1):
        memberships = membership.get(item.full_ref, [])
        package_key = memberships[0] if len(memberships) == 1 else ""
        if not memberships:
            blockers.append(f"BQ row {item.full_ref!r} is not in the current scope split")
        elif len(memberships) > 1:
            blockers.append(
                f"BQ row {item.full_ref!r} belongs to more than one route package: "
                + ", ".join(memberships))
        route = decision_by_key.get(package_key, "")

        result = {
            "row_key": f"{bill.rev}:{row_no}:{item.full_ref}",
            "row_no": row_no,
            "bill_no": item.bill_no,
            "full_ref": item.full_ref,
            "description": item.full_description(),
            "qty": item.qty,
            "unit": item.unit,
            "lump": item.lump,
            "pre_priced": item.pre_priced,
            "package_key": package_key,
            "route": route,
            "cost_source": "",
            "sell_source": "",
            "firm_id": "",
            "firm_name": "",
            "comparison_fingerprint": "",
            "reply_fingerprint": "",
            "quote_item_ref": "",
            "returned_qty": None,
            "cost_rate": None,
            "cost_amount": None,
            "subcontract_base_cost": None,
            "sweep_spread_cost": _money(own.sweep_spread_cost) or 0.0,
            "sweep_loading_cost": _money(own.sweep_loading_cost) or 0.0,
            "selling_factor": None,
            "rate_raw": None,
            "rate_to_submit": None,
            "amount": None,
            "basis_key": own.basis_key,
            "lab_key": own.lab_key,
            "prelim_key": own.prelim_key,
            "working": own.working,
            "note": own.note,
            "blockers": [],
        }

        if route == "self_perform":
            result.update({
                "cost_source": f"self_perform:{own.source or 'unknown'}",
                "sell_source": "client_fixed" if item.pre_priced else "self_perform",
                "cost_rate": _money(own.cost_basis),
                "cost_amount": _money(own.direct_cost),
                "selling_factor": own.selling_factor,
                "rate_raw": _money(own.rate_raw),
                "rate_to_submit": _money(own.rate_to_submit),
                "amount": _money(own.amount),
            })
            if own.source in {"unpriced", "placeholder"} or own.amount is None:
                result["blockers"].append(
                    f"self-perform row {item.full_ref} is {own.source or 'unpriced'}")
        elif route == "sublet":
            record = awards.get(package_key)
            quote = award_maps.get(package_key, {}).get(item.full_ref)
            if record:
                result.update({
                    "cost_source": "awarded_subcontract",
                    "firm_id": record.get("firm_id") or "",
                    "firm_name": record.get("firm_name") or "",
                    "comparison_fingerprint": record.get("comparison_fingerprint") or "",
                    "reply_fingerprint": record.get("reply_fingerprint") or "",
                })
            if quote is None:
                result["blockers"].append(
                    f"awarded return has no item rate for {item.full_ref}")
            else:
                rate = quote.get("rate")
                quoted_amount = quote.get("amount")
                returned_qty = quote.get("returned_qty")
                if item.qty is not None:
                    if rate is None:
                        result["blockers"].append(
                            f"measured item {item.full_ref} has no returned unit rate")
                        base_amount = None
                    else:
                        base_amount = float(item.qty) * float(rate)
                else:
                    base_amount = quoted_amount
                    if base_amount is None and rate is not None:
                        base_amount = rate
                sweep_cost = float(own.sweep_spread_cost or 0.0) + float(
                    own.sweep_loading_cost or 0.0)
                adjusted_cost = (float(base_amount) + sweep_cost
                                 if base_amount is not None else None)
                adjusted_rate = (
                    adjusted_cost / float(item.qty)
                    if adjusted_cost is not None and item.qty is not None and float(item.qty) > 0
                    else adjusted_cost
                )
                result.update({
                    "quote_item_ref": quote.get("item_ref") or item.full_ref,
                    "returned_qty": returned_qty,
                    "subcontract_base_cost": _money(base_amount),
                    "cost_rate": _money(adjusted_rate),
                    "cost_amount": _money(adjusted_cost),
                    "selling_factor": factor,
                })
                if returned_qty is not None and item.qty is not None \
                        and abs(float(returned_qty) - float(item.qty)) > 1e-9:
                    result["note"] = (
                        (result["note"] + " ") if result["note"] else "") + (
                        f"Subcontractor returned quantity {returned_qty:g}; evaluated and priced "
                        f"on client quantity {item.qty:g}.")
                if base_amount is not None:
                    package_costs[package_key] += float(base_amount)
                if factor is not None and adjusted_cost is not None:
                    if item.pre_priced:
                        result.update({
                            "sell_source": "client_fixed",
                            "rate_raw": _money(item.client_rate),
                            "rate_to_submit": _money(item.client_rate),
                            "amount": _money(item.client_amount if item.client_amount is not None
                                             else own.amount),
                        })
                    elif item.qty is None:
                        raw = float(adjusted_cost) * factor
                        submitted = costing["model"].round_rate(raw)
                        result.update({"sell_source": "subcontract_markup", "rate_raw": _money(raw),
                                       "rate_to_submit": _money(submitted),
                                       "amount": _money(submitted)})
                    else:
                        raw = float(adjusted_rate) * factor
                        submitted = costing["model"].round_rate(raw)
                        result.update({"sell_source": "subcontract_markup", "rate_raw": _money(raw),
                                       "rate_to_submit": _money(submitted),
                                       "amount": _money(float(item.qty) * submitted)})
        else:
            result["blockers"].append(
                f"BQ row {item.full_ref} has no confirmed self-perform/sublet route")

        if result["cost_amount"] is None:
            unknown_cost_rows.append(result["row_key"])
        if result["amount"] is None:
            result["blockers"].append(f"BQ row {item.full_ref} has no submitted amount")
        blockers.extend(result["blockers"])
        rows.append(result)

    # The award's evaluated total is an audit control, not a price source.  If the frozen item
    # rates do not re-add to it on client quantities, the snapshot is incomplete or ambiguous.
    for key, amount in package_costs.items():
        record = awards.get(key) or {}
        expected = record.get("evaluated_total")
        if expected is not None and abs(float(expected) - amount) > 0.01:
            blockers.append(
                f"awarded package {key!r} item rates add to {amount:,.2f}, but its evaluated "
                f"control total is {float(expected):,.2f}; do not scale or peer-fill the difference")

    blockers = list(dict.fromkeys(message for message in blockers if message))
    warnings = list(dict.fromkeys(message for message in warnings if message))
    self_cost = sum(row["cost_amount"] or 0.0 for row in rows if row["route"] == "self_perform")
    sub_cost = sum(row["cost_amount"] or 0.0 for row in rows if row["route"] == "sublet")
    self_sell = sum(row["amount"] or 0.0 for row in rows
                    if row["route"] == "self_perform" and not row["pre_priced"])
    sub_sell = sum(row["amount"] or 0.0 for row in rows
                   if row["route"] == "sublet" and not row["pre_priced"])
    client_fixed = sum(row["amount"] or 0.0 for row in rows if row["pre_priced"])
    tender_total = _money(sum(row["amount"] or 0.0 for row in rows)) or 0.0
    known_cost = _money(self_cost + sub_cost) or 0.0
    gross_profit = None if unknown_cost_rows else _money(tender_total - known_cost)
    gross_margin = (round(gross_profit / tender_total * 100, 4)
                    if gross_profit is not None and tender_total else None)

    body = {
        "set_id": ref,
        "revision_id": "",
        "revision_no": 0,
        "bq_rev": bill.rev,
        "source_file": bill.source_file,
        "project_name": set_row.get("name") or ref,
        "input_hashes": input_hashes,
        "created_at": "",
        "created_by": "",
        "currency": profile.currency,
        "tax_basis": profile.tax_basis,
        "commercial_policy": {
            "sublet_overhead_pct": profile.sublet_overhead_pct,
            "sublet_risk_pct": profile.sublet_risk_pct,
            "sublet_margin_pct": profile.sublet_margin_pct,
            "sublet_selling_factor": factor,
            "mobilisation_basis": profile.sublet_mobilisation_basis,
            "preliminaries_basis": profile.sublet_preliminaries_basis,
        },
        "site_basis": {
            key: value for key, value in costing["site_readiness"].items() if key != "schedule"
        },
        "rows": rows,
        "self_perform_cost_total": _money(self_cost),
        "sublet_cost_total": _money(sub_cost),
        "known_cost_total": known_cost,
        "self_perform_sell_total": _money(self_sell),
        "sublet_sell_total": _money(sub_sell),
        "client_fixed_total": _money(client_fixed),
        "tender_total": tender_total,
        "gross_profit": gross_profit,
        "gross_margin_pct": gross_margin,
        "unknown_cost_rows": unknown_cost_rows,
        "blockers": blockers,
        "warnings": warnings,
        "ready_for_approval": not blockers,
    }
    body["input_hash"] = _hash({
        "input_hashes": input_hashes,
        "rows": rows,
        "currency": body["currency"],
        "tax_basis": body["tax_basis"],
        "commercial_policy": body["commercial_policy"],
        "blockers": blockers,
        "warnings": warnings,
    })
    return body


def persist_current(set_id: str, rev: Optional[int] = None, *, created_by: str = "operator") -> dict:
    """Freeze the live assembly.  Rebuilding identical inputs returns the same revision.

    A revision may be frozen while it still has blockers — deliberately. Freezing is a transparent
    SNAPSHOT that carries its ``blockers`` and ``ready_for_approval: false`` openly; the HARD gate is
    ``require_current_ready_revision`` at approval/submission, which refuses a not-ready revision by
    name. The audit's "an authoritative total was freezable over blockers" is a PRESENTATION fault,
    fixed where it lived — the Offer tab no longer labels a not-ready total "authoritative" and
    disables the freeze button until it is ready — not a reason to lose the snapshot the register
    and estimate both rely on for their open, mid-flight view.
    """
    body = build_current(set_id, rev)
    ref = body["set_id"]
    conn = bridge_conn()
    try:
        ensure_tables(conn)
        existing = conn.execute(
            "SELECT snapshot_json FROM bridge_final_price_revisions "
            "WHERE set_id = ? AND input_hash = ?",
            (ref, body["input_hash"]),
        ).fetchone()
        if existing:
            return json.loads(existing["snapshot_json"])
        row = conn.execute(
            "SELECT COALESCE(MAX(revision_no), 0) AS n FROM bridge_final_price_revisions "
            "WHERE set_id = ?", (ref,),
        ).fetchone()
        number = int(row["n"] or 0) + 1
        frozen = {**body, "revision_no": number, "revision_id": f"price-{number:03d}",
                  "created_at": _now(), "created_by": created_by or "operator"}
        conn.execute(
            """
            INSERT INTO bridge_final_price_revisions
                (set_id, revision_id, revision_no, input_hash, bq_rev, snapshot_json,
                 created_by, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (ref, frozen["revision_id"], number, frozen["input_hash"], frozen["bq_rev"],
             json.dumps(frozen, ensure_ascii=False), frozen["created_by"], frozen["created_at"]),
        )
        conn.commit()
        return frozen
    finally:
        conn.close()


def revisions(set_id: str) -> list[dict]:
    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bridge_final_price_revisions'"
        ).fetchone():
            return []
        rows = conn.execute(
            "SELECT snapshot_json FROM bridge_final_price_revisions WHERE set_id = ? "
            "ORDER BY revision_no DESC", (ref,),
        ).fetchall()
        return [json.loads(row["snapshot_json"]) for row in rows]
    finally:
        conn.close()


def load_revision(set_id: str, revision_id: str) -> Optional[dict]:
    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        if not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='bridge_final_price_revisions'"
        ).fetchone():
            return None
        row = conn.execute(
            "SELECT snapshot_json FROM bridge_final_price_revisions "
            "WHERE set_id = ? AND revision_id = ?", (ref, revision_id),
        ).fetchone()
        return json.loads(row["snapshot_json"]) if row else None
    finally:
        conn.close()


def latest(set_id: str) -> Optional[dict]:
    saved = revisions(set_id)
    return saved[0] if saved else None


def state(set_id: str, rev: Optional[int] = None) -> dict:
    live = build_current(set_id, rev)
    saved = revisions(set_id)
    # The revision the operator can act on is the one whose inputs MATCH THE LIVE ONES, wherever
    # it sits in the history — not the highest number. `persist_current` is keyed on
    # UNIQUE(set_id, input_hash) and returns the existing row on identical inputs, so after
    # freeze → change → freeze → revert the live hash equals an OLDER revision; taking
    # max(revision_no) as `latest` made `stale` true forever, with the freeze button returning
    # the same old row and changing nothing — approve and submit were unreachable with no
    # on-screen way out. Resolved by hash: `latest` is the matching revision when one exists,
    # else the newest (so a genuinely stale screen still shows what it is stale against).
    current = next((r for r in saved if r.get("input_hash") == live.get("input_hash")), None)
    newest = current or (saved[0] if saved else None)
    return {
        "set_id": live["set_id"],
        "live": live,
        "latest": newest,
        "revision_count": len(saved),
        "stale": bool(saved) and current is None,
        "waiting_on": live["blockers"],
    }


def require_current_ready_revision(set_id: str, revision_id: str) -> dict:
    saved = load_revision(set_id, revision_id)
    if saved is None:
        raise FinalPricingBlocked(f"Final price revision {revision_id!r} does not exist.")
    live = build_current(set_id, saved.get("bq_rev"))
    if saved.get("input_hash") != live.get("input_hash"):
        raise FinalPricingBlocked(
            "The BQ, routes, awards, costing, Site basis or commercial settings changed after this "
            "price revision was built. Build and review a new final price revision.")
    if not saved.get("ready_for_approval"):
        raise FinalPricingBlocked(
            "This final price revision has unresolved blockers: "
            + "; ".join(saved.get("blockers") or ["unknown blocker"]))
    return saved


def offer_markdown(snapshot: dict) -> str:
    tax = {"exclusive": "excluding tax", "inclusive": "including tax"}.get(
        snapshot.get("tax_basis"), snapshot.get("tax_basis") or "tax basis not stated")
    currency = snapshot.get("currency") or "HKD"
    return (
        f"# Tender offer — {snapshot.get('project_name') or snapshot['set_id']}\n\n"
        f"Price revision: **{snapshot.get('revision_id') or 'live draft'}**  \n"
        f"Tendered total: **{currency} {snapshot.get('tender_total', 0):,.2f}** ({tax})\n\n"
        "We offer to execute and complete the works described in the tender documents for the "
        "tendered total above, subject to the qualifications, clarifications and departures "
        "recorded in the reviewed tender register.\n\n"
        "The attached priced BQ forms the item-by-item price schedule for this offer.\n")


def workbook_bytes(snapshot: dict, *, audience: str = "client") -> bytes:
    """Render the frozen revision.  The client workbook contains no internal cost/firm fields."""
    if audience not in {"client", "internal"}:
        raise ValueError("audience must be 'client' or 'internal'")
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill

    book = Workbook()
    sheet = book.active
    sheet.title = "Final BQ" if audience == "client" else "Final BQ - Internal"
    if audience == "client":
        headers = ["Bill", "Reference", "Description", "Unit", "Quantity", "Rate", "Amount"]
    else:
        headers = ["Bill", "Reference", "Description", "Unit", "Quantity", "Package", "Route",
                   "Cost source", "Firm", "Cost rate", "Cost amount", "Selling factor",
                   "Submitted rate", "Submitted amount", "Working / note"]
    sheet.append(headers)
    for cell in sheet[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="243447")
        cell.alignment = Alignment(wrap_text=True)

    for row in snapshot.get("rows") or []:
        if audience == "client":
            sheet.append([
                row.get("bill_no"), row.get("full_ref"), row.get("description"), row.get("unit"),
                row.get("qty"), row.get("rate_to_submit"), None,
            ])
            excel_row = sheet.max_row
            # ROUND each row's amount to 2dp so the sheet's =SUM() equals the Summary's
            # tender_total, which is the sum of the SAME per-row rounded amounts. Without the round,
            # =SUM(qty*rate) accumulated the per-row rounding the Python total had already dropped,
            # and the one workbook carried two different tender totals.
            sheet.cell(excel_row, 7).value = (
                f'=IF(F{excel_row}="","",IF(E{excel_row}="",F{excel_row},'
                f'ROUND(E{excel_row}*F{excel_row},2)))')
        else:
            sheet.append([
                row.get("bill_no"), row.get("full_ref"), row.get("description"), row.get("unit"),
                row.get("qty"), row.get("package_key"), row.get("route"), row.get("cost_source"),
                row.get("firm_name"), row.get("cost_rate"), row.get("cost_amount"),
                row.get("selling_factor"), row.get("rate_to_submit"), None,
                " ".join(v for v in (row.get("working"), row.get("note")) if v),
            ])
            excel_row = sheet.max_row
            sheet.cell(excel_row, 14).value = (
                f'=IF(M{excel_row}="","",IF(E{excel_row}="",M{excel_row},'
                f'ROUND(E{excel_row}*M{excel_row},2)))')

    total_row = sheet.max_row + 1
    amount_col = 7 if audience == "client" else 14
    sheet.cell(total_row, amount_col - 1).value = "Tender total"
    sheet.cell(total_row, amount_col - 1).font = Font(bold=True)
    sheet.cell(total_row, amount_col).value = f"=SUM({chr(64 + amount_col)}2:{chr(64 + amount_col)}{total_row - 1})"
    sheet.cell(total_row, amount_col).font = Font(bold=True)
    for row in sheet.iter_rows(min_row=2):
        for idx in ((5, 6, 7) if audience == "client" else (5, 10, 11, 12, 13, 14)):
            row[idx - 1].number_format = '#,##0.00'
    sheet.freeze_panes = "A2"
    widths = [12, 16, 62, 12, 14, 18, 18, 24, 24, 16, 16, 16, 16, 18, 56]
    for index, width in enumerate(widths[:len(headers)], start=1):
        sheet.column_dimensions[chr(64 + index)].width = width

    summary = book.create_sheet("Summary")
    summary.append(["Project", snapshot.get("project_name")])
    summary.append(["Price revision", snapshot.get("revision_id")])
    summary.append(["BQ revision", snapshot.get("bq_rev")])
    summary.append(["Currency", snapshot.get("currency")])
    summary.append(["Tax basis", snapshot.get("tax_basis")])
    summary.append(["Tender total", snapshot.get("tender_total")])
    summary["B6"].number_format = '#,##0.00'
    if audience == "internal":
        summary.append(["Known cost", snapshot.get("known_cost_total")])
        summary.append(["Gross profit", snapshot.get("gross_profit")])
        summary.append(["Gross margin %", snapshot.get("gross_margin_pct")])
        assumptions = book.create_sheet("Assumptions and blockers")
        assumptions.append(["Type", "Detail"])
        for message in snapshot.get("blockers") or []:
            assumptions.append(["BLOCKER", message])
        for message in snapshot.get("warnings") or []:
            assumptions.append(["WARNING", message])

    output = io.BytesIO()
    book.save(output)
    return output.getvalue()
