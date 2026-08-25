"""REVIEW stage 06 — cash-flow profile from payment terms + program.

Bucket (mapping doc task 8): **Deterministic**. No AI call. From the extracted payment terms (retention
%, assessment/claim lag), priced contract value and confirmed programme duration,
compute a monthly high-level cash-flow profile: monthly claims, receipts lagged by the assessment
period and reduced by retention, retention released at its trigger, and the running cumulative
position. Pure math, reproducible.

Per locked decision 3A the curve attaches to the register as its own ``cashflow`` section; a
commercial finding that needs a human verdict (e.g. sustained negative cash flow) becomes a tagged
``source == cashflow`` line item.
"""

from __future__ import annotations

import re
from typing import Optional

from client_boq.models import (
    SOURCE_CASHFLOW,
    STATUS_CANDIDATE,
    CashflowPoint,
    CashflowSection,
    ContextSummary,
    DepartureItem,
    ParsedDocumentSet,
)

_NUMBER_RE = re.compile(r"(\d+(?:\.\d+)?)")

# There are intentionally no plausible business defaults. A million-dollar contract, six-month
# programme, one-month lag and ten-percent retention produced a beautiful curve about a project
# that did not exist. ``compute_cashflow`` still accepts explicit numbers; ``check_cashflow`` emits
# an input-gap finding until the real tender/costing inputs exist.
DEFAULT_MARGIN = 0.10  # explicit helper default only; check_cashflow never assumes it
_BUSINESS_DAYS_PER_MONTH = 20


def _num(value: str) -> Optional[float]:
    m = _NUMBER_RE.search(value or "")
    return float(m.group(1)) if m else None


def compute_cashflow(
    contract_value: float, months: int, lag_months: int, retention_pct: float,
    release_month: int, margin: float = DEFAULT_MARGIN,
) -> CashflowSection:
    """Deterministic monthly cash-flow profile. Costs are spent over the construction months; each
    month's claim is certified and paid (less retention) ``lag_months`` later; retention is released
    in ``release_month``. Returns the curve, negative periods, the working-capital peak (most-negative
    cumulative), and plain-text findings."""
    months = max(1, months)
    lag_months = max(0, lag_months)
    monthly_claim = contract_value / months
    monthly_cost = contract_value * (1 - margin) / months
    retention_total = contract_value * (retention_pct / 100.0)
    horizon = max(months + lag_months, release_month)

    points: list[CashflowPoint] = []
    cumulative = 0.0
    peak = 0.0
    negative: list[str] = []
    for m in range(1, horizon + 1):
        inflow = 0.0
        # Receipts: claims from month (m - lag), net of retention.
        claim_month = m - lag_months
        if 1 <= claim_month <= months:
            inflow += monthly_claim * (1 - retention_pct / 100.0)
        if m == release_month:
            inflow += retention_total
        outflow = monthly_cost if 1 <= m <= months else 0.0
        net = round(inflow - outflow, 2)
        cumulative = round(cumulative + net, 2)
        peak = min(peak, cumulative)
        if cumulative < 0:
            negative.append(f"M{m}")
        points.append(CashflowPoint(period=f"M{m}", inflow=round(inflow, 2),
                                    outflow=round(outflow, 2), net=net, cumulative=cumulative))

    findings: list[str] = []
    if negative:
        findings.append(f"{len(negative)} month(s) of negative cumulative cash flow ({', '.join(negative)}).")
    findings.append(f"Working-capital peak (funding requirement): {abs(peak):.2f}.")
    assumptions = [
        f"Contract value assumed {contract_value:.0f}.",
        f"Duration {months} month(s); receipt lag {lag_months} month(s); retention {retention_pct:.1f}%; "
        f"retention released in M{release_month}; margin {margin*100:.0f}%.",
    ]
    return CashflowSection(points=points, negative_periods=negative, working_capital_peak=round(peak, 2),
                           findings=findings, assumptions=assumptions)


def _retention_pct(criteria_items: list[DepartureItem]) -> Optional[float]:
    for it in criteria_items:
        if it.criterion_id == "PS-04":
            n = _num(it.extracted_value)
            if n is not None:
                return n
    return None


def _lag_months(criteria_items: list[DepartureItem]) -> Optional[int]:
    for it in criteria_items:
        if it.criterion_id == "PS-01":
            n = _num(it.extracted_value)
            if n is not None:
                return max(1, round(n / _BUSINESS_DAYS_PER_MONTH))
    return None


def check_cashflow(
    parsed: ParsedDocumentSet, summary: ContextSummary, criteria_items: list[DepartureItem],
    *, program_months: Optional[int] = None, contract_value: Optional[float] = None,
    margin: Optional[float] = None, release_month: Optional[int] = None,
) -> tuple[CashflowSection, list[DepartureItem]]:
    """Compute only from real inputs; otherwise surface one explicit input-gap register line."""
    lag = _lag_months(criteria_items)
    retention = _retention_pct(criteria_items)
    missing: list[str] = []
    if contract_value is None or contract_value <= 0:
        missing.append("priced contract value")
    if program_months is None or program_months <= 0:
        missing.append("confirmed programme duration")
    if lag is None:
        missing.append("certification/payment lag")
    if retention is None:
        missing.append("retention percentage")
    if release_month is None or release_month <= 0:
        missing.append("retention release timing")
    if margin is None or not 0 <= margin < 1:
        missing.append("approved cost margin")

    if missing:
        sentence = (
            "Cash flow was not calculated because the following real inputs are missing: "
            + ", ".join(missing)
            + ". Complete costing/programme and the payment-term review; no placeholder curve was used."
        )
        section = CashflowSection(
            points=[], negative_periods=[], working_capital_peak=None,
            findings=[sentence], assumptions=[],
        )
        return section, [DepartureItem(
            clause="", source=SOURCE_CASHFLOW, kind="input_missing", status=STATUS_CANDIDATE,
            clause_area="Cash-flow inputs", rationale=sentence,
            proposed_position="Complete and approve the missing inputs before relying on cash-flow exposure.",
        )]

    section = compute_cashflow(
        contract_value, program_months, lag, retention, release_month, margin,
    )

    lines: list[DepartureItem] = []
    if section.negative_periods:
        lines.append(DepartureItem(
            clause="", source=SOURCE_CASHFLOW, kind="working_capital", status=STATUS_CANDIDATE,
            rationale=(f"Sustained negative cash flow across {len(section.negative_periods)} month(s); "
                       f"peak funding requirement {abs(section.working_capital_peak):.0f}. A commercial "
                       f"adjustment to payment terms is recommended."),
        ))
    return section, lines
