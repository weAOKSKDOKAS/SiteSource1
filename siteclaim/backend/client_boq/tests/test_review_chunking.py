"""The review's whole-set AI passes chunk, and a set with nothing readable refuses to review.

Trap 10's lesson applied to s02–s05: a real binder cannot go to a model in one call, and the four
stages after s01 each concatenated EVERY clause into a single prompt — so the first live binder
truncated, the exception escaped the job, and every s01 call already paid for died with it. The
chunking module splits the clause list into contiguous runs; a failed chunk becomes a NAMED GAP in
the same ledger the approve guard reads, never a lost run.
"""

from __future__ import annotations

import pytest

from client_boq.models import ClauseItem, ParsedDocumentSet
from client_boq.review import chunking


def _parsed(n_clauses: int, text_len: int = 100) -> ParsedDocumentSet:
    return ParsedDocumentSet(
        set_id="chunk-test", name="chunk-test", slug="chunk-test",
        clauses=[
            ClauseItem(clause_id=f"C{i:03d}", heading=f"Clause {i}", text="x" * text_len,
                       source_doc="doc.pdf")
            for i in range(n_clauses)
        ],
    )


class TestClauseChunks:
    def test_a_small_set_is_one_chunk_so_behaviour_is_unchanged(self):
        chunks = chunking.clause_chunks(_parsed(10))
        assert len(chunks) == 1 and len(chunks[0]) == 10

    def test_a_binder_splits_into_contiguous_runs_covering_every_clause(self):
        parsed = _parsed(200, text_len=1_000)
        chunks = chunking.clause_chunks(parsed, budget=48_000)
        assert len(chunks) > 1
        flat = [c.clause_id for chunk in chunks for c in chunk]
        assert flat == [c.clause_id for c in parsed.clauses], "contiguous, complete, in order"

    def test_one_giant_clause_still_ships_alone_rather_than_being_dropped(self):
        parsed = _parsed(3, text_len=60_000)
        chunks = chunking.clause_chunks(parsed, budget=48_000)
        assert len(chunks) == 3, "each oversized clause is its own chunk — never cut, never lost"


class TestCallPerChunk:
    def test_a_failed_chunk_is_a_named_gap_and_the_others_survive(self):
        parsed = _parsed(30, text_len=2_000)
        gaps: list[str] = []

        def call(chunk, i, n):
            if i == 1:
                raise RuntimeError("completion truncated at 16k")
            return [c.clause_id for c in chunk]

        results = chunking.call_per_chunk(parsed, call, on_gap=gaps.append,
                                          stage="s03 criteria match", budget=20_000)
        assert results, "the surviving chunks' results came back"
        assert len(gaps) == 1
        assert "s03 criteria match" in gaps[0]
        assert "were sent and not answered" in gaps[0]
        assert "RuntimeError" in gaps[0]
        # The gap NAMES the clause range, so the reader knows exactly what was not analysed.
        assert "C0" in gaps[0]

    def test_no_on_gap_still_returns_the_survivors(self):
        parsed = _parsed(4)

        def boom(chunk, i, n):
            raise ValueError("nope")

        assert chunking.call_per_chunk(parsed, boom) == []


class TestAReviewOverNothingRefuses:
    def test_a_set_with_no_readable_parts_refuses_rather_than_reviewing_nothing(self, monkeypatch):
        """Approve the manifest, skip the split, run the review: the old fallback fired a model
        call over an empty document list and the register closed over a tender nobody read."""
        from client_boq.review import run as review_run

        monkeypatch.setattr(review_run, "demo_mode", lambda: False)
        monkeypatch.setattr(review_run, "_ingested_parts", lambda set_id: ([], []))
        with pytest.raises(ValueError) as err:
            review_run.run_review([], "empty-set", set_id="empty-set")
        assert "no readable split parts" in str(err.value)
        assert "nobody read" in str(err.value)

    def test_lost_pdfs_are_named_in_the_refusal(self, monkeypatch):
        from client_boq.review import run as review_run

        monkeypatch.setattr(review_run, "demo_mode", lambda: False)
        monkeypatch.setattr(review_run, "_ingested_parts",
                            lambda set_id: ([], ["01-COT Conditions of Tender"]))
        with pytest.raises(ValueError) as err:
            review_run.run_review([], "lost-set", set_id="lost-set")
        assert "lost their cut PDF" in str(err.value)
