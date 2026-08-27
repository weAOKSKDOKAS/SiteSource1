"""The final BQ uses item rates and current client quantities, never a ranking total."""

from io import BytesIO

import pytest

from bridge import award, decisions, final_pricing, scope as scope_mod
from bridge.identity import bridge_conn
from client_boq import company_profile, store
from client_boq.models import BillItem, ClientBill
from schemas.models import ScopePackages, SorItem, TradeWorkPackage


SET = "final-price-test"


def _stand_up(monkeypatch):
    conn = bridge_conn()
    try:
        store.upsert_document_set(conn, set_id=SET, name="Final price test", slug=SET,
                                  status="reviewed")
        store.save_bill_revision(conn, ClientBill(
            set_id=SET, rev=2, source_file="client-bq.xlsx",
            items=[BillItem(bill_no="1", item_ref="1.1", full_ref="1.1",
                            description="Specialist test", unit="nr", qty=5.0)],
        ))
        scope_mod.save_scope_on(conn, SET, ScopePackages(
            project_name="Final price test",
            packages=[TradeWorkPackage(
                trade="testing", scope_summary="Specialist test",
                sor_items=[SorItem(item_ref="1.1", description="Specialist test",
                                   unit="nr", qty=5.0)],
            )],
        ))
    finally:
        conn.close()
    company_profile.save_profile(company_profile.CompanyProfile(
        currency="HKD", tax_basis="exclusive",
        sublet_overhead_pct=10, sublet_risk_pct=5, sublet_margin_pct=20,
        sublet_mobilisation_basis="included_in_subcontract",
        sublet_preliminaries_basis="included_in_subcontract",
    ))
    monkeypatch.setattr(decisions, "stored_decisions", lambda _set_id: {
        "set_id": SET, "decisions": [{"package_key": "testing", "chosen_route": "sublet"}],
        "self_perform_packages": [], "sublet_packages": ["testing"],
    })
    monkeypatch.setattr(award, "load_awards", lambda _set_id: [{
        "package_key": "testing", "firm_id": "sub-1", "firm_name": "Quoted Firm",
        "current": True, "stale_reason": "", "comparison_fingerprint": "comparison-1",
        "reply_fingerprint": "reply-1", "award_revision_id": "award-001",
        "evaluated_total": 50.0, "normalized_total": 999_999.0,
        "scope_gaps": [], "exclusions": [],
        "item_rates": [{"item_ref": "1.1", "canonical_ref": "1.1", "unit": "nr",
                        "rate": 10.0, "amount": 50.0, "tender_qty": 5.0,
                        "returned_qty": 99.0, "evaluated_amount": 50.0}],
    }])


def test_final_bq_uses_returned_rate_times_client_quantity_and_markup_once(monkeypatch):
    _stand_up(monkeypatch)

    result = final_pricing.build_current(SET)
    row = result["rows"][0]

    assert result["ready_for_approval"] is True, result["blockers"]
    assert row["cost_amount"] == 50.0, "5 client units × HK$10, not 99 returned units"
    assert row["rate_raw"] == pytest.approx(14.44)
    assert row["rate_to_submit"] == 14.0, "the costing model's rate ladder is applied once"
    assert row["amount"] == pytest.approx(70.0)
    assert result["tender_total"] == pytest.approx(70.0)
    assert result["tender_total"] != 999_999.0, "peer-normalised ranking is never final money"
    assert "client quantity 5" in row["note"]


def test_a_blocked_bq_freezes_as_a_snapshot_but_the_gate_is_at_approval(monkeypatch):
    """P0.2 — freezing is a transparent snapshot, and the HARD gate is at approval.

    With the award removed the sublet package has no priced return — a real blocker — so the build
    is not ready. Freezing it deliberately persists the snapshot carrying ``blockers`` and
    ``ready_for_approval: false`` OPENLY (the register and estimate read this mid-flight view), and
    approval is what refuses a not-ready revision by name. The audit's "an authoritative total was
    freezable over blockers" was a presentation fault, fixed on the Offer tab (label + disabled
    button), not by losing the snapshot."""
    _stand_up(monkeypatch)
    monkeypatch.setattr(award, "load_awards", lambda _set_id: [])

    frozen = final_pricing.persist_current(SET)
    assert frozen["ready_for_approval"] is False and frozen["blockers"], "blockers carried openly"
    assert frozen["revision_id"], "the snapshot persists"

    # The gate: a not-ready revision is refused at approval, by name.
    with pytest.raises(final_pricing.FinalPricingBlocked):
        final_pricing.require_current_ready_revision(SET, frozen["revision_id"])


def test_identical_inputs_reuse_the_same_immutable_revision(monkeypatch):
    _stand_up(monkeypatch)
    first = final_pricing.persist_current(SET, created_by="Estimator")
    second = final_pricing.persist_current(SET, created_by="Estimator")

    assert first["revision_id"] == "price-001"
    assert second["revision_id"] == first["revision_id"]
    assert len(final_pricing.revisions(SET)) == 1


def test_client_workbook_contains_no_internal_firm_cost_or_margin_columns(monkeypatch):
    _stand_up(monkeypatch)
    snapshot = final_pricing.persist_current(SET)

    from openpyxl import load_workbook

    book = load_workbook(BytesIO(final_pricing.workbook_bytes(snapshot, audience="client")),
                         data_only=False)
    headers = [cell.value for cell in book["Final BQ"][1]]

    assert headers == ["Bill", "Reference", "Description", "Unit", "Quantity", "Rate", "Amount"]
    assert all(word not in " ".join(headers).lower()
               for word in ("firm", "cost", "margin", "markup"))
    assert book["Final BQ"]["G2"].value.startswith("=IF(")
