"""REVIEW stage 02 — condense the document set into a commercial-risk summary.

Bucket (mapping doc task 2): **AI draft** (human-reviewed). One ``complete_json`` pass produces the
structured summary the review doc specifies — scope responsibilities that affect price; testing /
inspection / certification / permit obligations; client assumptions and constraints; interfaces with
other trades; and items to clarify or exclude. A draft only: it grounds the later checks and decides
nothing. DEMO returns the fixture offline.
"""

from __future__ import annotations

from typing import Callable, Optional

from client_boq.models import ContextSummary, ParsedDocumentSet
from client_boq.review import chunking
from pipeline.llm_client import LLMClient, demo_mode
from client_boq.llm import make_client

DEMO_FIXTURE = "cases/client_boq/review_context_summary.json"

_SYSTEM = (
    "You are an expert construction contract manager. You summarise a document set into a compact "
    "commercial-risk summary focused only on price and terms. You draft; you do not decide. "
    "Return ONLY JSON matching the schema."
)

_INSTRUCTION = (
    "From the clauses below, produce a structured commercial-risk summary. Populate:\n"
    "- summary: 2-4 sentences on what is being built and what drives commercial risk\n"
    "- scope_responsibilities: scope items that materially affect price\n"
    "- obligations: testing, inspection, certification or permit obligations\n"
    "- client_assumptions: client assumptions or constraints that shift risk to the contractor\n"
    "- interfaces: interfaces/dependencies with other trades\n"
    "- clarifications: items that could reasonably require clarification or exclusion\n"
    "Ignore generic descriptions. Focus only on what affects price, programme, or contractual "
    "exposure.\n\n=== CLAUSES ===\n"
)


def summarise_context(parsed: ParsedDocumentSet,
                      on_gap: Optional[Callable[[str], None]] = None) -> ContextSummary:
    """Draft the structured commercial-risk summary from the parsed document set. Draft only.

    CHUNKED over the clause list (a real binder is far past any one call — trap 10's lesson,
    applied here the way s01 already applies it): one call per contiguous clause run, the partial
    summaries merged by field. A single-document set stays one call, exactly as before. A chunk
    that fails is a named gap through ``on_gap``, never a lost run.
    """
    client = make_client()  # app-wide model setting applied here (client_boq/llm.py)
    if demo_mode():
        return client.complete_json(
            system=_SYSTEM, user=_INSTRUCTION, target_model=ContextSummary,
            demo_fixture=DEMO_FIXTURE, purpose="client_boq-review-summary",
        )

    def one(chunk, i, n):
        lines = [f"[{c.source_doc} · {c.clause_id}] {c.heading}: {c.text}" for c in chunk]
        prefix = (f"(part {i + 1} of {n} of the document set — summarise THESE clauses; the "
                  f"parts are merged afterwards)\n" if n > 1 else "")
        return client.complete_json(
            system=_SYSTEM, user=prefix + _INSTRUCTION + "\n".join(lines),
            target_model=ContextSummary, purpose="client_boq-review-summary",
        )

    partials = chunking.call_per_chunk(parsed, one, on_gap=on_gap, stage="s02 summary")
    if not partials:
        return ContextSummary()
    if len(partials) == 1:
        return partials[0]
    # Merge by field: list fields concatenate (order preserved, no dedup that could drop a
    # near-duplicate that is actually two different obligations); the prose summaries join.
    merged = ContextSummary(summary=" ".join(p.summary for p in partials if p.summary))
    for field in ("scope_responsibilities", "obligations", "client_assumptions",
                  "interfaces", "clarifications"):
        if field in ContextSummary.model_fields:
            combined = [entry for p in partials for entry in getattr(p, field, [])]
            merged = merged.model_copy(update={field: combined})
    return merged
