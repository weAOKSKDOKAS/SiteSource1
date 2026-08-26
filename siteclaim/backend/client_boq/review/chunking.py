"""Clause chunking for the review's whole-set AI passes (s02–s05).

``s01_ingest`` was re-architected to chunk at a character budget with per-chunk gap recording,
because a real binder cannot go to a model in one call. The four stages after it each still
concatenated EVERY clause of EVERY part into a single prompt — on the reference pack that is a
206-part set in one request — so the first live binder either blew the completion budget
(``CompletionTruncated``) or the context window, the exception escaped ``_run_review_job``, and
every s01 call already paid for was thrown away with it.

This module is the shared repair: contiguous clause runs under a budget, one model call per run,
results merged by the caller, and a truncated or failed chunk recorded as a NAMED GAP — clauses
that were sent and not answered are unread evidence, exactly like a part whose PDF is missing —
never an exception that destroys the run.
"""

from __future__ import annotations

from typing import Callable, Optional, TypeVar

from client_boq.models import ClauseItem, ParsedDocumentSet

T = TypeVar("T")

#: Characters of clause text per call. The same order of magnitude as s01's per-part budget: large
#: enough that a normal single-document review stays ONE call (identical behaviour to before),
#: small enough that a full binder becomes a dozen ordinary calls instead of one impossible one.
CHUNK_CHAR_BUDGET = 48_000


def clause_chunks(parsed: ParsedDocumentSet,
                  budget: int = CHUNK_CHAR_BUDGET) -> list[list[ClauseItem]]:
    """Contiguous runs of clauses whose rendered text stays under ``budget`` characters.

    Contiguous on purpose — a clause's neighbours are its context, and shuffling clauses into
    size-balanced bins would strip it. A single clause larger than the whole budget still ships
    alone (it cannot be split without cutting a sentence a citation may quote).
    """
    chunks: list[list[ClauseItem]] = []
    current: list[ClauseItem] = []
    used = 0
    for clause in parsed.clauses:
        size = len(clause.heading) + len(clause.text) + len(clause.clause_id) + 8
        if current and used + size > budget:
            chunks.append(current)
            current, used = [], 0
        current.append(clause)
        used += size
    if current:
        chunks.append(current)
    return chunks


def call_per_chunk(
    parsed: ParsedDocumentSet,
    call: Callable[[list[ClauseItem], int, int], T],
    *,
    on_gap: Optional[Callable[[str], None]] = None,
    stage: str = "",
    budget: int = CHUNK_CHAR_BUDGET,
) -> list[T]:
    """Run ``call(chunk, index, total)`` per chunk, collecting the results that succeeded.

    A chunk whose call raises — ``CompletionTruncated``, a provider fault, a parse failure —
    becomes a gap note naming the clause range that went unanswered, and the OTHER chunks'
    results survive. The caller merges what came back; the gap rides the same ledger the approve
    guard reads, so a partial pass can never quietly read as a complete one.
    """
    chunks = clause_chunks(parsed, budget)
    results: list[T] = []
    for i, chunk in enumerate(chunks):
        try:
            results.append(call(chunk, i, len(chunks)))
        except Exception as exc:  # noqa: BLE001 — one chunk's failure is a gap, not a lost run
            if on_gap is not None:
                first, last = chunk[0].clause_id, chunk[-1].clause_id
                on_gap(
                    f"{stage or 'review'}: clauses {first}–{last} ({len(chunk)} clause(s), "
                    f"chunk {i + 1} of {len(chunks)}) were sent and not answered "
                    f"({type(exc).__name__}: {str(exc)[:200]}) — they were NOT analysed by this "
                    f"stage")
    return results
