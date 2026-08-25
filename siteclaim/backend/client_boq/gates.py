"""How hard the review→downstream gate bites. Read from the environment, decided per deployment.

Live tendering fails closed: review and Bid decisions are hard gates unless an operator explicitly
sets a soft override. Demo mode defaults soft so the showcase can traverse the whole workflow.

The line this holds: soft does not mean silent. A gate that stops being a gate and says nothing is
worse than no gate at all, because the absence of a warning reads as approval. Every soft-mode
bypass carries :data:`SOFT_GATE_WARNING` on the response or the job, and the UI renders it in
amber. Nothing is approved, nothing is inferred, and the register still says exactly what it said.

Why not ``client_boq/rules.py``: that module is the eight deterministic THRESHOLD rules for review
s03 — pure numeric predicates over strings the model extracted, one per row of the criteria table's
threshold section. A deployment-mode switch read from the environment is not a threshold rule and
would be the only thing in there that touched ``os.getenv``. It lives here instead.
"""

from __future__ import annotations

import os

from pipeline.llm_client import demo_mode

# The one sentence every soft-mode bypass says, verbatim, wherever it surfaces. One string so the
# operator sees the same words on the Route tab, on an estimate job, and in a log — three different
# phrasings of one condition would read as three different conditions.
SOFT_GATE_WARNING = (
    "Review register not approved — routing/pricing is proceeding on UNREAD contract terms "
    "(REVIEW_GATE=soft)."
)

_HARD = "hard"
_SOFT = "soft"


def review_gate_mode() -> str:
    """Explicit mode, otherwise soft in DEMO and hard in LIVE.

    ``'soft'``: an unapproved review register does not block downstream steps — it warns.
    ``'hard'``: the original behaviour, a 409 until the register is approved.

    An invalid value follows the safe deployment default: hard in live, soft in demo.
    """
    value = os.getenv("REVIEW_GATE", "").strip().lower()
    if value in {_HARD, _SOFT}:
        return value
    return _SOFT if demo_mode() else _HARD


def review_gate_is_soft() -> bool:
    """Convenience for the call sites, which all ask the same yes/no question."""
    return review_gate_mode() == _SOFT


# ---------------------------------------------------------------------------
# The BID gate — the same switch, one decision earlier
# ---------------------------------------------------------------------------
# The review gate asks "has anybody read the terms?". This one asks the question before it: "has
# anybody decided we are pursuing this at all?" — because routing and sourcing used to begin on the
# assumption that every tender was being chased, and a shortlist assembled for a tender nobody
# meant to bid is work spent on nothing.
#
# Same semantics as REVIEW_GATE, deliberately: live defaults hard, demo defaults soft, and soft
# never means silent. A gate that stops being a gate and says nothing is worse than no gate at all,
# because the absence of a warning reads as approval.
#
# What it does NOT gate: the review itself. Deciding whether to bid comes AFTER reading the
# contract — gating the Register on a bid decision would invert the order the estimator works in
# and make the decision unmakeable.
BID_GATE_UNDECIDED = (
    "No bid/no-bid decision has been recorded for this tender — routing/sourcing is proceeding on "
    "a tender nobody has decided to pursue (BID_GATE=soft)."
)
BID_GATE_NO_BID = (
    "This tender was marked NO-BID; sourcing is proceeding anyway (BID_GATE=soft)."
)
BID_GATE_CLARIFY = (
    "The bid decision is CLARIFY — open questions are unresolved, and routing/sourcing is "
    "proceeding anyway (BID_GATE=soft)."
)
BID_GATE_STALE = (
    "The recorded BID decision belongs to an earlier tender/review basis — routing/sourcing is "
    "proceeding without a current Bid decision (BID_GATE=soft)."
)


def bid_gate_mode() -> str:
    """Explicit mode, otherwise soft in DEMO and hard in LIVE.

    Invalid live configuration fails closed; demo remains traversable.
    """
    value = os.getenv("BID_GATE", "").strip().lower()
    if value in {_HARD, _SOFT}:
        return value
    return _SOFT if demo_mode() else _HARD


def bid_gate_is_soft() -> bool:
    return bid_gate_mode() == _SOFT
