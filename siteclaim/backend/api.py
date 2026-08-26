"""SiteSource HTTP API — thin driver over the five-stage pipeline.

One POST per stage, plus the Excel download and the demo loaders. The chassis
pattern is preserved: ``.env`` is auto-loaded before anything reads env, DEMO_MODE
is respected end-to-end (the routes call the same stage functions the offline runner
does), CORS is permissive for local dev, and ``/health`` reports ``demo_mode``.

Phase A live-engine routes sit alongside the demo ones: ``/ingest-upload`` reads a
real tender and persists the originals; ``/dispatch`` can route real attachments and
send real email (gated — see ``mailer``); ``/level-upload`` catches a subcontractor's
returned Schedule of Rates; ``/contacts`` exposes the address book.
"""

import asyncio
import base64
import logging
import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

from dotenv import load_dotenv

# Before anything reads env. The test suite is unaffected: conftest.py pre-sets every
# outcome-changing variable, and load_dotenv(override=False) leaves present keys alone.
load_dotenv(Path(__file__).resolve().parent / ".env")

from fastapi import FastAPI, File, Form, HTTPException, UploadFile  # noqa: E402
from fastapi.middleware.cors import CORSMiddleware  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from pipeline import documents  # noqa: E402
from pipeline.documents import extract_document, to_images  # noqa: E402
from pipeline.llm_client import demo_mode  # noqa: E402
from pipeline.stage_01_ingest.classify import classify_documents  # noqa: E402
from pipeline.stage_01_ingest.doc_index import (  # noqa: E402
    UnrecognisedItem,
    build_doc_index,
    quarantine_unrecognised_items,
    save_doc_index,
)

# The provenance backstop moved to doc_index (beside build_doc_index, which produces the
# ``sr_sections`` it checks against) so every ingest path can apply it — the bridge included, which
# would otherwise ship weaker than /ingest-upload. Alias kept: this name is already imported
# elsewhere, and a move must not break its callers.
_quarantine_unrecognised_items = quarantine_unrecognised_items
from pipeline.stage_01_ingest.ingest import ingest_tender  # noqa: E402
from pipeline.stage_02_shortlist.shortlist import shortlist  # noqa: E402
from pipeline.stage_03_dispatch.dispatch import build_dispatch  # noqa: E402
from pipeline.stage_03_dispatch.mailer import (  # noqa: E402
    send_bundles,
    test_mode_notice as mailer_test_mode_notice,
    test_recipient as mailer_test_recipient,
)
from pipeline.stage_04_level.export_xlsx import OUT_PATH, export_leveling_xlsx  # noqa: E402
from pipeline.stage_04_level.level import level_bids, load_demo_replies, merge_replies, parse_bid_reply  # noqa: E402
from pipeline.stage_04_level.reply_xlsx import is_xlsx_upload, parse_sor_xlsx  # noqa: E402
from pipeline.stage_04_level.route_items import route_reply_lines, section_totals  # noqa: E402
from pipeline.stage_05_recommend.recommend import recommend  # noqa: E402
from pipeline.workspace import (  # noqa: E402
    Workspace,
    anchor_name_on_contract,
    tender_slug,
)
from pipeline.scope_store import load_scope, save_scope  # noqa: E402
from pipeline import reply_loop, reply_poller  # noqa: E402
from pipeline.benchmark import actuals_xlsx, matcher, tender_snapshot  # noqa: E402
from pipeline.benchmark.eos_reason import EOS_REASON_FIXTURE, extract_reason_candidates  # noqa: E402
from pipeline.routing.recommend import ROUTE_SUGGESTIONS_FIXTURE, recommend_routes  # noqa: E402
from pipeline.routing.signal import package_signal  # noqa: E402
from pipeline.routing.split import route_units  # noqa: E402
from db import benchmark as bench, estimate as est, project as uproject, refresh, routing, store  # noqa: E402
from schemas.routing import (  # noqa: E402
    ROUTES,
    SUBLET,
    SELF_PERFORM,
    AnalyzeRequest,
    ConfirmRoutesRequest,
    RouteDecisionResult,
    RoutePackage,
    RouteProposal,
)
from schemas.benchmark import (  # noqa: E402
    ActualItem,
    ActualsUploadResponse,
    BenchmarkSummary,
    ConfirmMatchesRequest,
    MatchPair,
    MatchProposal,
    Project,
    ProjectCreate,
    ProjectEOS,
    ProjectUpdate,
    ReasonCandidate,
    ReasonCode,
    ReasonRequest,
    TenderItem,
    TenderUploadResponse,
    VarianceReasonSuggestions,
    VarianceRecord,
)
from schemas.estimate import (  # noqa: E402
    EstimateCheckRequest,
    EstimateCheckResult,
    EstimateDraftResult,
    EstimateFinding,
    EstimateItem,
    EstimateItemsRequest,
    EstimateItemUpdate,
    EstimateProject,
    EstimateProjectCreate,
    EstimateProjectUpdate,
    FromPackageRequest,
    LetterOfOffer,
    RatePrecedent,
    RateSuggestions,
    ToBenchmarkResult,
)
from pipeline.estimate.checks import ESTIMATE_CHECK_FIXTURE, check_estimate  # noqa: E402
from pipeline.estimate.draft import ESTIMATE_DRAFT_FIXTURE, draft_estimate  # noqa: E402
from pipeline.estimate.letter import LETTER_FIXTURE, draft_letter  # noqa: E402
from pipeline.estimate.rates import suggest_rates  # noqa: E402
from schemas.project import DashboardPackage, ProjectDashboard, ProjectSummary  # noqa: E402
from client_boq.router import router as client_boq_router  # noqa: E402 — the client→BOQ module (self-contained)
from bridge.router import router as bridge_router  # noqa: E402 — the join between the two halves
from schemas.models import (  # noqa: E402
    BidLineItem,
    BidReply,
    Contact,
    DispatchBundle,
    DispatchSet,
    DispatchStatus,
    DocType,
    FirmProfile,
    FirmsPage,
    LevelledBid,
    Recommendation,
    ScopePackages,
    ShortlistSet,
    TenderDocument,
    TenderPackage,
)

# Canonical demo fixtures (only consulted when DEMO_MODE is on).
SCOPE_FIXTURE = "cases/clean/scope_packages.json"
DISPATCH_FIXTURE = "cases/clean/dispatch.json"
REPLIES_FIXTURE = "cases/messy/bid_replies.json"
RATIONALE_FIXTURE = "cases/clean/recommendation_rationale.json"
INBOUND_REPLY_FIXTURE = "cases/inbound/reply.json"          # DEMO parse of an inbound reply
INBOUND_FALLBACK_FIXTURE = "cases/inbound/fallback_match.json"  # DEMO AI fallback verdict

_log = logging.getLogger("sitesource.api")


@asynccontextmanager
async def _lifespan(app: FastAPI):
    """Start the Gmail reply poller when explicitly enabled or when a usable token is present.

    DEMO, unconfigured credentials, broken libraries and unusable tokens stay off; shutdown always
    cancels the task cleanly.
    """
    task = None
    if reply_poller.polling_enabled():
        task = asyncio.create_task(reply_poller.run_forever(_poller_process_reply))
    yield
    if task is not None:
        task.cancel()


app = FastAPI(
    title="SiteSource API",
    version="0.3.0",
    description="AI subcontractor-sourcing and bid-leveling platform.",
    lifespan=_lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(Exception)
async def _unhandled_error(request, exc):  # noqa: ANN001 — Starlette's handler signature
    """A crash must reach the screen as a sentence, not as "Failed to fetch".

    Starlette routes a bare ``Exception`` to the OUTERMOST middleware — outside CORS — so an
    unhandled error's 500 carried no CORS headers, the browser refused to show it to the page,
    and every server crash surfaced as the no-noun network error. Observed live on the Route tab.
    The header is set by hand here because this response never passes through the CORS middleware;
    it mirrors the ``allow_origins=["*"]`` policy above and must change with it.

    The traceback goes to the server log, where it belongs — the person at the screen gets what
    they can act on. Under TestClient the exception still propagates (Starlette re-raises after
    the handler), so tests that assert on raises are unaffected.
    """
    _log.exception("unhandled error on %s %s", request.method, request.url.path)
    from fastapi.responses import JSONResponse

    return JSONResponse(
        status_code=500,
        content={"detail": (
            "Something went wrong on the server while handling this. The app is still up and "
            "nothing you entered was lost. Try the action once more; if it fails again, the "
            "server log has the full trace under this time stamp.")},
        headers={"Access-Control-Allow-Origin": "*"},
    )

# The client→BOQ capability (REVIEW then ESTIMATE). Self-contained under /client-boq; this single
# include is the module's only footprint in the app entrypoint. See backend/client_boq/CONTEXT.md.
app.include_router(client_boq_router)

# The bridge: one tender from an approved client_boq review, through a human bill-part
# confirmation and a scope split, into the routing fork. See backend/bridge/CONTEXT.md.
app.include_router(bridge_router)


# ---------------------------------------------------------------------------
# Health
# ---------------------------------------------------------------------------
@app.get("/health")
def health() -> dict[str, object]:
    """Liveness probe; reports whether the server is offline (DEMO_MODE) and how hard the
    review gate bites (``soft`` is the V1 default — see ``client_boq/gates.py``)."""
    from client_boq.gates import review_gate_mode

    return {"status": "ok", "demo_mode": demo_mode(), "review_gate": review_gate_mode()}


class GmailStatus(BaseModel):
    """The Gmail integration's health, so a broken credential is visible BEFORE the operator
    clicks (on the dispatch gate and Level & compare), not after a failed action."""

    status: str                 # "connected" | "not_configured" | "error" | "demo"
    detail: str = ""            # the actionable next step when not connected
    credentials_configured: bool = False
    token_state: str = ""       # valid | refreshable | expired | unreadable | missing | no_libs
    polling_enabled: bool = False
    poll_seconds: int = 0
    last_poll_at: Optional[str] = None
    last_error: str = ""
    last_draft_error: str = ""  # the last real draft attempt's failure — reveals a dead token the
                                # network-free token_state() still reports "connected" (cleared on
                                # the next successful draft, so recovery is reflected)
    drafts_created: int = 0     # this run
    replies_processed: int = 0  # this run (poller)
    replies_unmatched: int = 0  # this run (poller) — surfaced, needing manual assignment


@app.get("/integrations/gmail", response_model=GmailStatus)
def get_gmail_status() -> GmailStatus:
    """The Gmail integration status: credential present, token state (checked WITHOUT any network
    call — a status read never triggers a refresh), poller state, and this run's counters."""
    from pipeline import gmail_client

    if demo_mode():
        return GmailStatus(status="demo", detail="DEMO mode — Gmail integration is off (fully offline).")
    configured = gmail_client.credentials_configured()
    tok_state, tok_detail = gmail_client.token_state()
    state = reply_poller.poller_state()
    connected = tok_state in ("valid", "refreshable")
    if connected:
        status, detail = "connected", ""
    elif not configured and tok_state == "missing":
        status, detail = "not_configured", (
            "Gmail is not set up — add GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET to backend/.env and "
            "run `python -m pipeline.gmail_client` once (see docs/EMAIL_SETUP.md)."
        )
    else:
        status, detail = "error", tok_detail
    return GmailStatus(
        status=status, detail=detail, credentials_configured=configured, token_state=tok_state,
        polling_enabled=reply_poller.polling_enabled(), poll_seconds=reply_poller.poll_seconds(),
        last_poll_at=state.get("last_poll_at"), last_error=state.get("last_error", ""),
        last_draft_error=gmail_client.last_draft_error(),
        drafts_created=gmail_client.drafts_created(),
        replies_processed=state.get("processed_total", 0),
        replies_unmatched=state.get("unmatched_total", 0),
    )


@app.get("/coverage")
def coverage() -> dict:
    """Database-coverage figures (read live from the DB) for the screening line:
    total firms, firms carrying public flags, flags by type, distinct trades, and
    how many carry an assessable closeout record."""
    conn = store.get_connection()
    try:
        return store.coverage(conn)
    finally:
        conn.close()


@app.get("/contacts", response_model=list[Contact])
def contacts() -> list[Contact]:
    """The subcontractor address book (Phase A) — where each trade's RFQ is sent."""
    conn = store.get_connection()
    try:
        return store.all_contacts(conn)
    finally:
        conn.close()


class ContactUpsert(BaseModel):
    firm_id: str
    trade: str
    email: str
    contact_name: str = ""


@app.post("/contacts", response_model=Contact)
def upsert_contact(req: ContactUpsert) -> Contact:
    """Set or override where a firm's RFQ for a trade is sent — an operator address that wins over
    the register ``enquiry_email``. Makes the 'no contact email' advice actionable when the register
    address is wrong or missing. Human-gated, deterministic. Refused in DEMO_MODE so the committed
    demo DB is never mutated."""
    if demo_mode():
        raise HTTPException(status_code=409, detail="Setting contacts is disabled in DEMO_MODE.")
    email = req.email.strip()
    if not email:
        raise HTTPException(status_code=422, detail="email is required")
    conn = store.get_connection()
    try:
        return store.upsert_contact(conn, req.firm_id.strip(), req.trade.strip(), email, req.contact_name.strip())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        conn.close()


_FIRMS_PAGE_SIZES = {10, 25, 50, 100}


@app.get("/firms", response_model=FirmsPage)
def get_firms(q: str = "", trade: str = "", limit: int = 25, offset: int = 0) -> FirmsPage:
    """Browse the proprietary firm database — the **real-provenance register firms only** (the
    same 140/46 population ``/coverage`` counts). Illustrative demo firms and partner-archive
    firms never appear. Optional name substring ``q`` and canonical ``trade`` filter; paginated
    (``limit`` in {10,25,50,100}, default 25). Pure DB read — offline, no LLM."""
    lim = limit if limit in _FIRMS_PAGE_SIZES else 25
    off = max(0, offset)
    conn = store.get_connection()
    try:
        items, total = store.firms_page(conn, q=q, trade=trade, limit=lim, offset=off)
    finally:
        conn.close()
    return FirmsPage(items=items, total=total, limit=lim, offset=off)


@app.get("/firms/{firm_id}", response_model=FirmProfile)
def get_firm(firm_id: str) -> FirmProfile:
    """The full fused profile for one firm (registration, trades, closeout, public flags with
    their issuing source/reference, award history). 404 if unknown."""
    conn = store.get_connection()
    try:
        firm = store.firm_profile(conn, firm_id)
    finally:
        conn.close()
    if firm is None:
        raise HTTPException(status_code=404, detail=f"No firm {firm_id}.")
    return firm


# ---------------------------------------------------------------------------
# Refresh — semi-automated public-data ingest with a human-confirm gate (Phase C)
# ---------------------------------------------------------------------------
class PublicFlagIn(BaseModel):
    signal_type: str
    label: str
    date: str | None = None
    source: str | None = None
    reference: str | None = None


class PublicRecordIn(BaseModel):
    model_config = {"extra": "ignore"}  # tolerate scrape-only keys (confidence, sources_used, …)
    firm_id: str
    name_en: str | None = None
    name_zh: str | None = None
    registered_grade: str | None = None
    value_band: str | None = None
    registers: list[str] = Field(default_factory=list)
    trades: list[str] = Field(default_factory=list)
    public_flags: list[PublicFlagIn] = Field(default_factory=list)
    award_history: list[dict] = Field(default_factory=list)


class StageRequest(BaseModel):
    records: list[PublicRecordIn] = Field(default_factory=list)


class ConfirmRequest(BaseModel):
    batch_id: str | None = None
    firm_ids: list[str] | None = None


def _refresh_write_guard() -> None:
    if demo_mode():
        raise HTTPException(status_code=409, detail="Refresh is disabled in DEMO_MODE.")


def _require_live_target(conn) -> None:
    """Refresh writes only ever land in a clean live-profile database — never the
    committed demo/pitch DB. Guarding by the target's profile (not just the DEMO_MODE
    flag) means a live run that forgets to set SITESOURCE_DB cannot mutate the demo DB."""
    if store._meta(conn, "profile", "demo") != "live":
        raise HTTPException(
            status_code=409,
            detail="Refresh applies only to a live-profile database; point SITESOURCE_DB at sitesource_live.db.",
        )


@app.post("/refresh/stage")
def post_refresh_stage(req: StageRequest) -> dict:
    """Stage new public records/flags for human review (nothing lands until confirmed)."""
    _refresh_write_guard()
    conn = store.get_connection()
    try:
        _require_live_target(conn)
        return refresh.stage_records(conn, [r.model_dump() for r in req.records])
    finally:
        conn.close()


@app.get("/refresh/pending")
def get_refresh_pending() -> list[dict]:
    """What is waiting for a human to confirm or reject."""
    conn = store.get_connection()
    try:
        return refresh.list_pending(conn)
    finally:
        conn.close()


@app.post("/refresh/confirm")
def post_refresh_confirm(req: ConfirmRequest) -> dict:
    """Apply staged records/flags into the live database (the human gate)."""
    _refresh_write_guard()
    conn = store.get_connection()
    try:
        _require_live_target(conn)
        return refresh.confirm_pending(conn, batch_id=req.batch_id, firm_ids=req.firm_ids)
    finally:
        conn.close()


@app.post("/refresh/reject")
def post_refresh_reject(req: ConfirmRequest) -> dict:
    """Reject staged records/flags (kept as an audit trail, never applied)."""
    _refresh_write_guard()
    conn = store.get_connection()
    try:
        _require_live_target(conn)
        return refresh.reject_pending(conn, batch_id=req.batch_id, firm_ids=req.firm_ids)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Demo loaders — the seeded tender and replies the wizard starts from
# ---------------------------------------------------------------------------
def _demo_tender() -> TenderPackage:
    docs = [
        TenderDocument(doc_type=DocType.METHOD_OF_MEASUREMENT, filename="method_of_measurement.pdf"),
        TenderDocument(doc_type=DocType.PARTICULAR_SPECIFICATION, filename="particular_specification.pdf"),
        TenderDocument(doc_type=DocType.TENDER_ADDENDUM, filename="tender_addendum.pdf"),
        TenderDocument(doc_type=DocType.SCHEDULE_OF_RATES, filename="schedule_of_rates.pdf"),
    ]
    return TenderPackage(
        project_name="Kwun Tong Commercial Tower — Category-A Office Fit-out",
        description="Cat-A office fit-out across 12 floors.",
        documents=docs,
    )


# Three deterministic demo scenarios — same tender + seeded DB, different bid
# replies (and focus trade), each isolating one catch. All reproduce identically.
_DEMO_CASES = {
    # The golden walkthrough — the whole product in one confirm-routing. The Kwun Tong
    # 4-package tender routes TWO trades to SUBLET (electrical + mechanical & plumbing —
    # priced replies below, with the risk catch in the mechanical section) and TWO to
    # SELF-PERFORM (fire services + joinery — their routed estimates open with baked rate
    # precedent from the demo benchmark corpus). It reuses the verified two-trade sublet
    # bundle (two sections, the flagged-cheapest mechanical bidder) for the sourcing half,
    # so the golden path needs no separate reply fixture; the self-perform half is the
    # seeded corpus (db/golden_demo.py).
    "golden": {
        "name": "Golden — the full walkthrough",
        "blurb": "Full walkthrough — two trades sourced, two self-performed. Route electrical and mechanical & plumbing to sublet for two leveling sections and two awards (the cheapest mechanical bidder carries an unpaid adjudication — recommended against despite price); route fire services and joinery to self-perform and price each line against live rate precedent from the benchmark corpus.",
        "hero_trade": "electrical",
        "replies_fixture": "cases/scenarios/two_trade_replies.json",
        "rationale_fixture": "cases/scenarios/two_trade_rationale_electrical.json",
        "rationale_fixtures": {
            "electrical": "cases/scenarios/two_trade_rationale_electrical.json",
            "mechanical_plumbing": "cases/scenarios/two_trade_rationale_mechanical.json",
        },
    },
    "hero": {
        "name": "Hero — the cheapest bidder, flagged",
        "blurb": "Electrical: the cheapest, best-matching bidder looks clean on the bid sheet but carries an active winding-up petition and two safety prosecutions — recommended against despite the lowest price.",
        "hero_trade": "electrical",
        "replies_fixture": "cases/scenarios/hero_replies.json",
        "rationale_fixture": "cases/scenarios/hero_rationale.json",
    },
    "messy": {
        "name": "Messy — leveling changes the ranking",
        "blurb": "Electrical: a reply hides an understated line, an unpriced provisional sum, and an exclusion; leveling corrects the total so the cheapest clean bid changes.",
        "hero_trade": "electrical",
        "replies_fixture": REPLIES_FIXTURE,
        "rationale_fixture": RATIONALE_FIXTURE,
    },
    # Per-section flow (Prompt 1): priced replies for TWO trades, so routing both to
    # sublet yields two leveling sections and two awards — and the risk catch fires in
    # the second section too (the cheapest mechanical bidder carries an unpaid
    # adjudication, a fatal flag).
    "two_trade": {
        "name": "Two-trade — electrical + mechanical sourced",
        "blurb": "Route electrical AND mechanical & plumbing to sublet: two leveling sections and two risk-adjusted awards. The cheapest mechanical bidder carries an unpaid adjudication — recommended against despite price.",
        "hero_trade": "electrical",
        "replies_fixture": "cases/scenarios/two_trade_replies.json",
        "rationale_fixture": "cases/scenarios/two_trade_rationale_electrical.json",
        "rationale_fixtures": {
            "electrical": "cases/scenarios/two_trade_rationale_electrical.json",
            "mechanical_plumbing": "cases/scenarios/two_trade_rationale_mechanical.json",
        },
    },
}


class DemoCaseSummary(BaseModel):
    id: str
    name: str
    hero_trade: str
    blurb: str


class DemoCase(DemoCaseSummary):
    tender: TenderPackage
    replies: list[BidReply]
    rationale_fixture: str
    # Per-trade rationale fixtures for the per-section recommend path. Single-trade
    # scenarios carry {hero_trade: rationale_fixture}; a multi-trade scenario names one
    # fixture per sourced trade. A trade with no entry narrates via the offline template.
    rationale_fixtures: dict[str, str] = Field(default_factory=dict)


@app.get("/demo/cases", response_model=list[DemoCaseSummary])
def demo_cases() -> list[DemoCaseSummary]:
    return [
        DemoCaseSummary(id=cid, name=m["name"], hero_trade=m["hero_trade"], blurb=m["blurb"])
        for cid, m in _DEMO_CASES.items()
    ]


@app.get("/demo/{case_id}", response_model=DemoCase)
def demo_case(case_id: str) -> DemoCase:
    m = _DEMO_CASES.get(case_id)
    if m is None:
        raise HTTPException(status_code=404, detail=f"Unknown demo case {case_id!r}.")
    return DemoCase(
        id=case_id,
        name=m["name"],
        hero_trade=m["hero_trade"],
        blurb=m["blurb"],
        tender=_demo_tender(),
        replies=load_demo_replies(m["replies_fixture"]),
        rationale_fixture=m["rationale_fixture"],
        rationale_fixtures=m.get("rationale_fixtures") or {m["hero_trade"]: m["rationale_fixture"]},
    )


# ---------------------------------------------------------------------------
# Stage 01 — ingest
# ---------------------------------------------------------------------------
class IngestRequest(BaseModel):
    tender: TenderPackage
    demo_fixture: str | None = SCOPE_FIXTURE


class DocKind(BaseModel):
    """How one uploaded document was classified — surfaced so a wrong assignment (e.g. a Method of
    Measurement mistaken for a Schedule of Rates) is visible at ingest, not discovered as phantom
    packages at Route."""

    filename: str
    doc_type: str
    source: str  # filename | title | llm | fallback | "" (unclassified)


class IngestUploadResponse(BaseModel):
    """The scope split plus the trade-tagged tender, so the client can hand the tagged
    tender to ``/dispatch`` for per-trade document routing. ``tender_slug`` is the
    server-derived slug the client uses to poll ``/tender/{slug}/replies`` (so it never
    re-implements the slug logic). ``classification`` lists each document's resolved kind and
    how it was decided (deterministic filename / title, the LLM, or a fail-safe fallback);
    ``unrecognised_items`` lists any extracted item quarantined because its section is not one the
    Schedule of Rates itself declares."""

    scope: ScopePackages
    tender: TenderPackage
    tender_slug: str = ""
    classification: list[DocKind] = Field(default_factory=list)
    unrecognised_items: list[UnrecognisedItem] = Field(default_factory=list)


@app.post("/ingest", response_model=ScopePackages)
def post_ingest(req: IngestRequest) -> ScopePackages:
    return ingest_tender(req.tender, demo_fixture=req.demo_fixture)


DEFAULT_UPLOAD_PROJECT_NAME = "Uploaded tender"  # the /ingest-upload form default


# --- Async ingest: background job store + polling ----------------------------
# A live tender ingest runs for minutes (chunked per-section LLM calls) — well past a
# client/proxy timeout, which killed the one-long-request `/ingest-upload` at ~2m45s. So the
# route now returns immediately with a job id and the heavy work runs on a worker thread; the
# client polls `/ingest-status`. The store is in-process and ephemeral (a restart drops all
# jobs — acceptable for a single-operator tool). DEMO stays instant and creates NO job.
@dataclass
class _IngestJob:
    status: str = "queued"      # queued | running | done | error
    stage: str = "uploading"    # uploading | classifying | extracting | splitting
    done: int = 0               # chunks extracted so far (0 until extraction starts)
    total: int = 0              # total chunks (0 until known)
    result: Optional[IngestUploadResponse] = None
    error: str = ""
    warnings: list[str] = field(default_factory=list)  # non-fatal per-section extraction notes


class _IngestJobStore:
    """Thread-safe per-process registry for background ingest jobs."""

    def __init__(self) -> None:
        self._jobs: dict[str, _IngestJob] = {}
        self._lock = threading.Lock()

    def create(self) -> str:
        job_id = uuid.uuid4().hex
        with self._lock:
            self._jobs[job_id] = _IngestJob()
        return job_id

    def get(self, job_id: str) -> Optional[_IngestJob]:
        with self._lock:
            return self._jobs.get(job_id)

    def update(self, job_id: str, **changes) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            for key, value in changes.items():
                setattr(job, key, value)

    def add_warning(self, job_id: str, message: str) -> None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                job.warnings.append(message)


_INGEST_JOBS = _IngestJobStore()
# A tiny dedicated pool so the extraction (sync `def`) runs off the event loop and off
# Starlette's request threadpool — /health and /ingest-status keep answering during a long run.
_INGEST_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="ingest")


class IngestChunkProgress(BaseModel):
    done: int
    total: int


class IngestJobState(BaseModel):
    """The kick-off + status envelope. Live: the kick-off returns ``{job_id, status:queued}``
    and the client polls this shape until ``done``. DEMO: the kick-off returns
    ``{status:done, result}`` inline with no job (offline, instant). ``result`` carries the
    scope split + trade-tagged tender only when ``status == "done"``."""

    job_id: Optional[str] = None
    status: str                    # queued | running | done | error
    stage: str = ""                # uploading | classifying | extracting | splitting
    progress: Optional[IngestChunkProgress] = None
    error: Optional[str] = None
    result: Optional[IngestUploadResponse] = None
    warnings: list[str] = Field(default_factory=list)  # per-section batches that couldn't be read


def _ingest_live(
    files_data: list[tuple[str, Optional[str], bytes]], project_name: str,
    *, progress_cb: Optional[Callable[[str, int, int], None]] = None,
    on_error: Optional[Callable[[str], None]] = None,
) -> IngestUploadResponse:
    """The live ingest pipeline over already-read file bytes (the long part). Extracts each
    document's text/scanned pages, classifies (kind + trade routing), runs the chunked
    priced-item extraction gated to the Schedule(s) of Rates, then late-saves the originals and
    the structural doc index under ONE final name and returns the scope split + tagged tender.

    ``progress_cb(stage, done, total)`` reports the stage and per-chunk progress for the live
    read-out; it never changes the result. Provider routing (text→DeepSeek, images→Claude) and
    the per-section split are unchanged — this is the same body that ran inline before, moved
    onto a worker so it can take as long as it needs."""
    # Seed every upload as the NEUTRAL kind, never SCHEDULE_OF_RATES: classification must PROMOTE a
    # document into the priced path, so a classification hiccup can never leave the SoR seed in place
    # and turn a Method of Measurement's item-like rows into phantom priced items.
    tender = TenderPackage(
        project_name=project_name,
        documents=[TenderDocument(doc_type=DocType.GENERAL, filename=fn or "upload") for fn, _ct, _data in files_data],
    )
    workspace = Workspace()
    originals: list[tuple[str, bytes]] = []  # saved late — under the final name (below)
    per_doc_images: list[list[str]] = []    # first pages for classification — scanned docs only
    doc_texts: list[str] = []               # extracted text layer, per document (index-aligned)
    doc_page_images: list[list[str]] = []   # scanned-page renders, per document
    for filename, content_type, data in files_data:
        originals.append((filename or "upload", data))
        try:
            # Text-first: extract each page's text layer, rendering a page to an image only
            # when it is scanned.
            # The page caps are REPORTED here. `TEXT_MAX_PAGES` never opens a 400-page binder's
            # last 200 pages, and `IMAGE_MAX_PAGES` drops drawings past the eighth — both were
            # silent, and a document read in part is indistinguishable downstream from a document
            # that says less.
            text, page_images = extract_document(
                data, content_type, on_note=on_error, filename=filename or "upload")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        doc_texts.append(text)
        doc_page_images.append(page_images)
        # Classification is text-first too: a doc with a text layer is classified from its
        # text (no render); only a scanned doc needs pages, and we reuse the ones already
        # rendered above rather than rasterising again.
        per_doc_images.append([] if text.strip() else page_images[:2])

    # Classify each document FIRST (kind + trade routing) so item extraction can be gated
    # to the Schedule(s) of Rates: a Method of Measurement lists item-like rows that are
    # NOT priceable, and extracting over every document's text yielded phantom sor_items
    # live. Only schedule_of_rates text/images feed the priced-item split; every other
    # document informs the trade split as bounded context but never produces a line item.
    if progress_cb:
        progress_cb("classifying", 0, 0)
    tagged = classify_documents(tender, per_doc_images, per_doc_text=doc_texts)
    # Surface every document that ended NEUTRAL because classification could not place it (a hiccup /
    # low confidence / unrecognised label): it is routed as context, not the priced path — loud, so
    # the operator sees it at ingest rather than discovering phantom packages at Route.
    if on_error:
        for doc in tagged.documents:
            if doc.doc_type_source == "fallback":
                on_error(f"{doc.filename!r} could not be classified — routed as context, no items extracted")
    sor_text_parts: list[str] = []
    context_parts: list[str] = []
    scope_images: list[str] = []
    for doc, text, page_images, (_fn, content_type, data) in zip(tagged.documents, doc_texts, doc_page_images, files_data):
        label = doc.filename or "document"
        if doc.doc_type == DocType.SCHEDULE_OF_RATES:
            sor_text, sor_images = text, page_images
            # A scanned / mixed SoR is a ruled 5-column table: re-read it TABLE-AWARE so the
            # Clause Ref / Unit / Rate columns survive (plain OCR linearises and drops columns).
            # Defensive — any failure (incl. tesseract absent) keeps the plain extraction above.
            if not text.strip() or page_images:
                try:
                    structured, structured_images = extract_document(
                        data, content_type, table_aware=True,
                        on_note=on_error, filename=filename or "upload")
                except Exception:  # noqa: BLE001 — table-aware OCR must never break ingest
                    structured, structured_images = "", []
                if structured.strip():
                    sor_text, sor_images = structured, structured_images
            if sor_text.strip():
                sor_text_parts.append(f"=== {label} ===\n{sor_text}")
            scope_images += sor_images  # only genuinely non-text SoR pages reach vision
        elif text.strip():
            context_parts.append(f"=== {label} ===\n{text}")

    def _on_chunk(done: int, total: int) -> None:
        if progress_cb:
            progress_cb("extracting", done, total)

    scope = ingest_tender(
        tender, images=scope_images,
        doc_text="\n\n".join(sor_text_parts), context_text="\n\n".join(context_parts),
        progress_cb=_on_chunk, on_error=on_error,
    )

    # Provenance backstop: an extracted item must belong to a section the Schedule of Rates ITSELF
    # declares. Index each document structurally (reused for the assembler below), and when at least
    # one SoR indexed its own section headers, quarantine any item whose section is not among them —
    # surfaced and never routed. With no SoR headers to check against (a fully unindexed SoR), skip
    # the guard rather than block a legitimate ingest. Deterministic; makes any leak visible.
    doc_index_entries = build_doc_index(
        [(doc.filename or "upload", doc.doc_type, data)
         for doc, (_fn, data) in zip(tagged.documents, originals)]
    )
    sr_sections = {c for e in doc_index_entries if e.kind == "schedule_of_rates" for c in e.sor_section_pages}
    unrecognised_items: list[UnrecognisedItem] = []
    if sr_sections:
        scope, unrecognised_items = _quarantine_unrecognised_items(scope, sr_sections)
        if on_error:
            for it in unrecognised_items:
                on_error(f"item {it.item_ref!r} — {it.reason} (SoR sections {sorted(sr_sections)}); quarantined, not routed")

    # Adopt the extracted contract name when the form was left at its default (the split
    # reads the real name off the documents, e.g. "Contract No. GE/2026/14 — ..."); an
    # explicit operator value is kept. Either way scope, tender, and the saved originals
    # carry the SAME final name, so dispatch attaches from — and the ref registry keys
    # off — the same workspace slug.
    if progress_cb:
        progress_cb("splitting", 0, 0)
    extracted = scope.project_name.strip()
    final_name = project_name
    if project_name == DEFAULT_UPLOAD_PROJECT_NAME and extracted and extracted != DEFAULT_UPLOAD_PROJECT_NAME:
        final_name = extracted
    # Anchor the tender's identity on its Hong Kong contract number: when the finalised name does
    # not already embed one (the extracted title dropped it) but the documents carry one, prepend
    # it so `tender_slug` yields the stable, human `ge-2026-14` rather than a name hash. New ingests
    # only (this runs solely on the live path); `tender_slug` is unchanged and already-recorded refs
    # store their own full name, so they keep resolving.
    base_name = "" if final_name == DEFAULT_UPLOAD_PROJECT_NAME else final_name
    final_name = anchor_name_on_contract(base_name, "\n".join(sor_text_parts + context_parts)) or final_name
    for filename, data in originals:
        workspace.save_upload(final_name, filename, data)
    # Persist the structural per-document index (kind, spec section, text layer, clause -> page)
    # already built above for the provenance guard — reused by the relevant-document assembler.
    save_doc_index(workspace, final_name, doc_index_entries)

    scope = scope.model_copy(update={"project_name": final_name})
    tagged = tagged.model_copy(update={"project_name": final_name})
    # Persist the canonical scope split so the inbound-reply loop can route each returned line to
    # its true SoR section by item identity, instead of stamping it with the enquiry's trade.
    save_scope(workspace, final_name, scope)
    return IngestUploadResponse(
        scope=scope, tender=tagged, tender_slug=tender_slug(final_name),
        classification=[
            DocKind(filename=d.filename, doc_type=d.doc_type.value, source=d.doc_type_source)
            for d in tagged.documents
        ],
        unrecognised_items=unrecognised_items,
    )


def _run_ingest_job(job_id: str, files_data: list[tuple[str, Optional[str], bytes]], project_name: str) -> None:
    """Background worker: run the live ingest and record its progress/result/error on the job.
    An extraction failure (a bad chunk / provider error) surfaces as ``status:error`` with the
    message — never an unhandled crash on the worker thread."""
    _INGEST_JOBS.update(job_id, status="running", stage="classifying")

    def cb(stage: str, done: int, total: int) -> None:
        _INGEST_JOBS.update(job_id, stage=stage, done=done, total=total)

    def on_err(message: str) -> None:
        # A per-section batch the extractor couldn't read even at the floor — recorded as a
        # non-fatal warning so the run still completes with the sections that did extract.
        _INGEST_JOBS.add_warning(job_id, message)

    try:
        result = _ingest_live(files_data, project_name, progress_cb=cb, on_error=on_err)
        _INGEST_JOBS.update(job_id, status="done", stage="splitting", result=result)
    except HTTPException as exc:
        _INGEST_JOBS.update(job_id, status="error", error=str(exc.detail))
    except Exception as exc:  # noqa: BLE001 — any extraction failure becomes a job error, not a crash
        _INGEST_JOBS.update(job_id, status="error", error=str(exc))


@app.post("/ingest-upload", response_model=IngestJobState)
def post_ingest_upload(
    files: list[UploadFile] = File(...),
    project_name: str = Form(DEFAULT_UPLOAD_PROJECT_NAME),
) -> IngestJobState:
    """Kick off a live tender ingest as a BACKGROUND job and return immediately — the extraction
    on a big tender runs for minutes (chunked per-section LLM calls), far past a client/proxy
    timeout, so it must not ride one long request. The uploaded bytes are read here (the
    UploadFile is bound to this request), a job is created, and the heavy classify + chunked
    extraction runs on a worker thread that updates the job's stage/progress; the client polls
    ``GET /ingest-status/{job_id}``.

    DEMO_MODE stays instant and creates NO job: the baked scope fixture is returned inline as a
    ``done`` state, the tender left untagged (no model, no network) — the demo scenarios and the
    hero catch are untouched."""
    files_data = [(f.filename or "upload", f.content_type, f.file.read()) for f in files]
    if demo_mode():
        tender = TenderPackage(
            project_name=project_name,
            documents=[TenderDocument(doc_type=DocType.SCHEDULE_OF_RATES, filename=fn) for fn, _ct, _data in files_data],
        )
        result = IngestUploadResponse(
            scope=ingest_tender(tender, demo_fixture=SCOPE_FIXTURE), tender=tender,
            tender_slug=tender_slug(project_name),
        )
        return IngestJobState(job_id=None, status="done", stage="splitting", result=result)

    job_id = _INGEST_JOBS.create()
    _INGEST_POOL.submit(_run_ingest_job, job_id, files_data, project_name)
    return IngestJobState(job_id=job_id, status="queued", stage="uploading")


@app.get("/ingest-status/{job_id}", response_model=IngestJobState)
def get_ingest_status(job_id: str) -> IngestJobState:
    """Poll a background ingest job. Returns the ScopePackages result only when ``status==done``;
    an unknown or expired job id is a 404. Sync handler."""
    job = _INGEST_JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Unknown or expired ingest job")
    progress = IngestChunkProgress(done=job.done, total=job.total) if job.total else None
    return IngestJobState(
        job_id=job_id, status=job.status, stage=job.stage, progress=progress,
        error=job.error or None, result=job.result if job.status == "done" else None,
        warnings=list(job.warnings),
    )


# ---------------------------------------------------------------------------
# Stage 02 — shortlist
# ---------------------------------------------------------------------------
class ShortlistRequest(BaseModel):
    scope: ScopePackages
    include_public: bool = False  # live engine sets True; demo/default stays assessed-firm
    k: int | None = None  # cap per trade's ranked list; None (demo/default) returns all


@app.post("/shortlist", response_model=ShortlistSet)
def post_shortlist(req: ShortlistRequest) -> ShortlistSet:
    return shortlist(req.scope, include_public=req.include_public, k=req.k)


# ---------------------------------------------------------------------------
# Stage 03 — dispatch
# ---------------------------------------------------------------------------
class DraftOverride(BaseModel):
    """A human-edited enquiry draft for one (trade, firm). The approve-before-send gate
    lets the person edit the composed subject/body; the outbox (and, later, the real
    send) carries EXACTLY the edited text. An empty field keeps the composed value."""

    trade: str
    firm_id: str
    subject: str = ""
    body: str = ""


class AttachmentOverride(BaseModel):
    """The human gate's per-document decisions for one section's relevant-only bundle (keyed by
    package_key). ``removed`` drops documents the person excluded; ``whole`` expands a sliced
    document to the whole file. Applied only on the Gmail-draft assembly path so the bundle that
    is base64'd matches exactly what the person confirmed in the preview."""

    package_key: str
    removed: list[str] = Field(default_factory=list)  # source_doc names to exclude
    whole: list[str] = Field(default_factory=list)    # sliced source_docs to send whole instead


class DispatchRequest(BaseModel):
    # Canonical client_boq identity. Empty only for the standalone procurement workflow.
    set_id: str = ""
    shortlist: ShortlistSet
    approvals: dict[str, list[str]] = Field(default_factory=dict)
    scope: ScopePackages | None = None
    tender: TenderPackage | None = None  # live: routes real attachments by document
    project_name: str = ""
    send: bool = False
    dry_run: bool = False  # force the mock outbox even when SMTP is configured
    demo_fixture: str | None = DISPATCH_FIXTURE
    draft_overrides: list[DraftOverride] = Field(default_factory=list)
    attachment_overrides: list[AttachmentOverride] = Field(default_factory=list)
    # Explicit human acknowledgement of degraded/missing documents shown in the attachment plan.
    # Only the client_boq live path (set_id present) requires it; standalone procurement keeps its
    # existing API contract.
    plan_warnings_acknowledged: bool = False


def _validate_client_dispatch(
    set_id: str,
    approvals: dict[str, list[str]],
    scope: ScopePackages | None,
    shortlist: ShortlistSet | None = None,
) -> None:
    """Recheck the authoritative tender state before any client_boq dispatch work.

    The browser used to post an entire stale scope/shortlist as if it were authority. A later
    no-bid, reopened review, or sublet→self-perform decision did not matter: the old payload still
    drafted. Standalone procurement has no ``set_id`` and keeps its existing contract.
    """
    if not set_id or demo_mode():
        return
    from bridge import bid as bid_mod, decisions as decision_mod
    from bridge.identity import bridge_conn, run_ref_for
    from client_boq import store as cb_store

    ref = run_ref_for(set_id)
    conn = bridge_conn()
    try:
        if not cb_store.review_is_approved(conn, ref):
            raise HTTPException(
                status_code=409,
                detail="The review register was reopened or is not approved. Close that gate before drafting.",
            )
        decision = bid_mod.load_bid_decision(ref)
        if (decision or {}).get("verdict") != bid_mod.BID:
            raise HTTPException(
                status_code=409,
                detail="This tender is not currently marked BID. Confirm BID before contacting firms.",
            )
        proposal = routing.read_proposal(conn, ref)
        route_rows = decision_mod.load_decisions(conn, ref)
    finally:
        conn.close()

    proposal_keys = {row["package_key"] for row in proposal}
    route_by_key = {row["package_key"]: row["chosen_route"] for row in route_rows}
    if not proposal_keys or set(route_by_key) != proposal_keys:
        raise HTTPException(
            status_code=409,
            detail="Routing is incomplete or stale. Re-propose and confirm every current package.",
        )
    active_sublet = {key for key, route in route_by_key.items() if route == SUBLET}
    scope_keys = {pkg.trade for pkg in (scope.packages if scope is not None else [])}
    if scope is None or scope_keys != active_sublet:
        raise HTTPException(
            status_code=409,
            detail=(
                "The sourcing scope no longer matches the confirmed sublet packages. Reload "
                "Sourcing; current sublet packages are: " + ", ".join(sorted(active_sublet))
            ),
        )
    selected_keys = {key for key, firms in approvals.items() if firms}
    stale_selected = sorted(selected_keys - active_sublet)
    if stale_selected:
        raise HTTPException(
            status_code=409,
            detail=f"Selected firms remain on non-sublet package(s): {', '.join(stale_selected)}.",
        )
    if shortlist is not None:
        invalid: list[str] = []
        for key, firms in approvals.items():
            candidates = {c.firm.firm_id for c in shortlist.per_trade.get(key, [])}
            invalid.extend(f"{key}/{firm}" for firm in firms if firm not in candidates)
        if invalid:
            raise HTTPException(
                status_code=409,
                detail=f"Selected firm(s) are not on the current shortlist: {', '.join(invalid)}.",
            )


def _tender_ref(project_name: str) -> str:
    """The canonical id for this tender's artifacts — resolved ONCE, here, at the boundary.

    Every endpoint below is handed a ``project_name`` and every artifact is addressed by an id, and
    those were not the same string: the bridge writes a tender's workspace under its ``set_id``
    while these endpoints slugged the display name, so ``/dispatch/plan`` read a different (stale)
    directory and reported the pack empty. See :func:`bridge.identity.tender_ref` — it is an exact
    lookup through ``unified_projects``, and a tender the bridge never registered resolves to its
    own name exactly as before.

    Resolved at the boundary rather than inside ``Workspace`` so there is no hidden query on a path
    lookup, and so ONE call fixes the doc index, the spec map, the generated sheets and the
    attachments together — they are all keyed by the same id.
    """
    from bridge.identity import tender_ref

    try:
        return tender_ref(project_name)
    except Exception:  # noqa: BLE001 — never fail a dispatch on the identity registry
        _log.warning("could not resolve the tender ref for %r", project_name, exc_info=True)
        return project_name


def _confirmed_spec_map(tender_id: str) -> dict[str, str]:
    """``{bill_section: ps_section}`` as a PERSON CONFIRMED it, for the dispatch planner.

    Read here rather than inside ``plan_for_firms`` because ``pipeline`` does not import ``bridge``
    and this is not the place to start that. Both call sites below pass it, so the gate preview and
    the drafts cannot disagree about which specification is enclosed.

    ``tender_id`` here is the tender's human ``project_name`` — what ``/dispatch/plan`` is given —
    while the confirmations were written under the bridge's ``set_id``. ``spec_map.storage_key``
    reconciles the two through ``tender_slug``, the same equivalence ``Workspace`` already uses to
    make the doc index reachable by either. Wiring this without it was the defect: six
    confirmations sat in the table while the gate reported that none was confirmed.

    Only CONFIRMED rows exist in that table — a proposal is never written until a person decides —
    so there is no filter here that could accidentally let an unconfirmed one through. A read
    failure degrades to "nothing confirmed", which is the safe direction: the whole specification
    goes out flagged rather than a mapping nobody stood behind.
    """
    from bridge.spec_map import load_spec_map

    try:
        return {code: row.ps_section for code, row in load_spec_map(tender_id).items()
                if row.ps_section}
    except Exception:  # noqa: BLE001 — never fail a dispatch preview on the mapping store
        _log.warning("could not read the confirmed specification map for %r", tender_id, exc_info=True)
        return {}


def _apply_draft_overrides(dispatch: DispatchSet, overrides: list[DraftOverride]) -> DispatchSet:
    """Replace composed subject/body with the human's edits, matched by (trade, firm).

    The correlation tag is structural, not editable prose. Preserve the canonical tag even if a
    subject edit removes it; otherwise the Gmail draft succeeds but its eventual reply cannot be
    assigned to this tender.
    """
    import re

    if not overrides:
        return dispatch
    by_key = {(o.trade, o.firm_id): o for o in overrides}
    bundles = []
    for bundle in dispatch.bundles:
        edit = by_key.get((bundle.trade, bundle.firm_id))
        if edit is not None:
            subject = edit.subject or bundle.email_subject
            match = re.search(r"\[SiteSource Ref:\s*([^\]]+)\]", bundle.email_subject)
            if match:
                subject = reply_loop.subject_with_ref(subject, match.group(1).strip())
            bundle = bundle.model_copy(update={
                "email_subject": subject,
                "email_body": edit.body or bundle.email_body,
            })
        bundles.append(bundle)
    return DispatchSet(bundles=bundles)


def _complete_draft_overrides(
    overrides: list[DraftOverride],
) -> dict[tuple[str, str], tuple[str, str]]:
    """Reviewed subject/body pairs that can bypass a second model composition pass.

    A partial override still needs the composed value for its blank field, so only complete pairs
    are safe to reuse as the whole draft.  ``_apply_draft_overrides`` remains the final authority
    for both complete and partial edits.
    """
    return {
        (o.trade, o.firm_id): (o.subject, o.body)
        for o in overrides
        if o.subject.strip() and o.body.strip()
    }


@app.post("/dispatch", response_model=DispatchSet)
def post_dispatch(req: DispatchRequest) -> DispatchSet:
    # Live runs get a workspace so the SoR sheets are generated and real originals
    # (persisted at ingest-upload) are attached; the demo describes bundles only.
    _validate_client_dispatch(req.set_id, req.approvals, req.scope, req.shortlist)
    workspace = None if demo_mode() else Workspace()
    ref = _tender_ref(req.project_name)
    dispatch = build_dispatch(
        req.shortlist, req.approvals, demo_fixture=req.demo_fixture,
        scope=req.scope, project_name=req.project_name,
        tender=req.tender, tender_id=ref, workspace=workspace,
        precomposed=_complete_draft_overrides(req.draft_overrides),
        record_registry=False,
    )
    dispatch = _apply_draft_overrides(dispatch, req.draft_overrides)
    if not req.send:
        return dispatch
    outbox_path = (
        workspace.artifacts_dir(ref, create=True) / "outbox.json"
        if workspace is not None else None
    )
    sent = send_bundles(
        dispatch,
        dry_run=req.dry_run,
        **({"outbox_path": outbox_path} if outbox_path is not None else {}),
    )
    # A transport attempt is not a dispatch.  Register only messages SMTP confirms as sent; a
    # dry-run/mock outbox and a per-firm send_failed result cannot create an "awaiting reply" row.
    if workspace is not None:
        for bundle in sent.bundles:
            if bundle.status == DispatchStatus.SENT:
                outbound_ref = reply_loop.make_ref(ref, bundle.firm_id, bundle.trade)
                reply_loop.record_dispatch(
                    workspace, outbound_ref, ref, bundle.firm_id, bundle.trade)
    return sent


# --- Relevant-document assembler + Gmail draft hand-off (direct API) --------
class DispatchPlanRequest(BaseModel):
    set_id: str = ""
    scope: ScopePackages | None = None
    approvals: dict[str, list[str]] = Field(default_factory=dict)
    project_name: str = ""



def _substitution_notice(plans) -> str:
    """One sentence naming every package whose priced-return document is NOT the sliced original.

    The design sends the ORIGINAL Schedule of Rates, sliced to the unit's section pages, because a
    subcontractor returns what they were sent. On CEDD ND/2025/04 the draft carried
    ``SoR_ground-investigation-4.xlsx`` instead and nothing said so — the substitution was correct
    (the bill arrived as a workbook, so there was no PDF to slice) and completely silent.

    So it is stated on the gate, BEFORE anything is drafted, and the operator decides.
    """
    from pipeline.stage_03_dispatch.relevant_docs import SUBSTITUTED

    swapped = [
        (key, att) for key, plan in plans.items()
        for att in plan.attachments if SUBSTITUTED in att.flags
    ]
    if not swapped:
        return ""
    modes = {att.mode for _k, att in swapped}
    which = ", ".join(sorted(key for key, _a in swapped))
    return (
        f"PRICED-RETURN DOCUMENT SUBSTITUTED for {len(swapped)} package(s) ({which}): sending the "
        f"{'generated .xlsx sheet' if 'generated' in modes else 'whole bill'} rather than the "
        "original Schedule of Rates sliced to each unit's section. " + swapped[0][1].reason
    )


@app.post("/dispatch/plan")
def post_dispatch_plan(req: DispatchPlanRequest) -> list[dict]:
    """The relevant-only attachment plan per dispatched section (the human-gate preview): each
    document with its mode (sliced / whole / generated), page range, reason, flags, plus any
    referenced-but-unsupplied spec sections. Reads the run's persisted doc_index; empty in DEMO
    (no upload) so the plan is just the SoR sheet. Sync handler.

    Every attachment carries its ``flags``, and a priced-return document that is NOT the sliced
    original is flagged ``substituted_priced_return`` with a reason saying why — so the gate can
    show the substitution BEFORE drafting from data it already receives. The response shape is
    unchanged: two frontends read this as a list, and moving it to carry one sentence would break
    both to say something the list already contains."""
    from pipeline.stage_03_dispatch.attachments import build_attachments
    from pipeline.stage_03_dispatch.drafts import plan_for_firms

    _validate_client_dispatch(req.set_id, req.approvals, req.scope)
    workspace = None if demo_mode() else Workspace()
    ref = _tender_ref(req.project_name)   # ONE identity for every artifact this handler touches
    if workspace is not None and req.scope is not None:
        # Write each package's pricing workbook BEFORE planning, so the gate previews exactly what
        # the drafts will carry. `/dispatch/drafts` gets this for free — `build_dispatch` runs
        # first and generates the same file — and without it here the preview would list one
        # attachment where the enquiry sends two. The write is idempotent and derived entirely
        # from the package's own `sor_items`; it composes nothing and sends nothing.
        for package_key in req.approvals:
            build_attachments(package_key, req.scope, None, project_name=req.project_name,
                              tender_id=ref, workspace=workspace)
    plans = plan_for_firms(req.scope, req.approvals, tender_id=ref,
                           workspace=workspace, spec_map=_confirmed_spec_map(ref))
    return [p.model_dump() for p in plans.values()]


class DraftFailure(BaseModel):
    """One enquiry Gmail could not draft, with the actionable reason (no contact email, missing
    credential, API error). Surfaced, never a 500 — the enquiry stays in the outbox."""

    firm_id: str
    trade: str = ""
    reason: str


class DraftRecipient(BaseModel):
    """The resolved 'To:' address for one firm (address-book override or the register
    enquiry_email), so the gate can SHOW each recipient before/at drafting. Empty when neither
    source has an address — that firm is reported in ``failed``."""

    firm_id: str
    trade: str = ""
    to: str = ""


class DraftTarget(BaseModel):
    """One exact Gmail draft result. Firm id alone is ambiguous when a firm prices two packages."""

    firm_id: str
    trade: str
    draft_id: str = ""
    ref: str = ""
    existing: bool = False


class DispatchDraftsResponse(BaseModel):
    """The Gmail-draft hand-off result: which firms now have a draft in Gmail, which failed and
    why, the resolved recipient per firm, and — always — that the composed enquiries are safe in
    the outbox (a Gmail failure never loses the assembled work; drafting can simply be run again)."""

    drafted: list[str] = Field(default_factory=list)   # firm ids with a Gmail draft created
    drafted_pairs: list[DraftTarget] = Field(default_factory=list)
    failed: list[DraftFailure] = Field(default_factory=list)
    recipients: list[DraftRecipient] = Field(default_factory=list)  # resolved To per firm
    outbox_written: bool = True
    message: str = ""  # top-level actionable notice (Gmail unconfigured / DEMO), "" when all good
    bundles: list[DispatchBundle] = Field(default_factory=list)


class PreparedDraft(BaseModel):
    """One reviewed enquiry recovered from this tender's durable local outbox."""

    firm_id: str
    trade: str
    subject: str
    body: str
    status: str = "prepared"


@app.get("/dispatch/prepared/{set_id}")
def get_prepared_dispatch_drafts(set_id: str) -> dict:
    """Reload-safe reviewed drafts for one tender, latest edit per exact firm/package pair.

    The modal state used to die with the browser. Retrying after a refresh therefore recomposed
    new prose and could evade content-based Gmail idempotency, even though the exact reviewed text
    was already frozen locally. This read returns text only; attachment blobs stay in the outbox.
    """
    from db.outbox import read_outbox

    ref = _tender_ref(set_id)
    path = Workspace().artifacts_dir(ref, create=False) / "outbox.json"
    latest: dict[tuple[str, str], PreparedDraft] = {}
    for record in read_outbox(path):
        firm_id = str(record.get("firm_id", "")).strip()
        trade = str(record.get("trade", "")).strip()
        subject = str(record.get("email_subject", ""))
        body = str(record.get("email_body", ""))
        if not (firm_id and trade and subject.strip() and body.strip()):
            continue
        latest[(trade, firm_id)] = PreparedDraft(
            firm_id=firm_id,
            trade=trade,
            subject=subject,
            body=body,
            status=str(record.get("status", "prepared")),
        )
    return {
        "set_id": ref,
        "drafts": [draft.model_dump() for draft in latest.values()],
    }


@app.post("/dispatch/drafts", response_model=DispatchDraftsResponse)
def post_dispatch_drafts(req: DispatchRequest) -> DispatchDraftsResponse:
    """Assemble each approved firm's relevant-only attachment set (sliced/whole PDFs + the
    priced-return sheet) and create ONE Gmail draft per firm via the Gmail API (no n8n). The
    human gate approves the plan first, and holds after: drafts only, never a send. A Gmail
    failure returns partial success (``failed`` + ``message``), never a 500 — the enquiries are
    already prepared in the outbox and can be drafted again. Sync handler."""
    from pipeline.stage_03_dispatch.drafts import assemble_firm_attachments, create_gmail_drafts, plan_for_firms
    from pipeline.stage_03_dispatch.relevant_docs import apply_attachment_overrides
    from rules_engine.taxonomy import base_trade

    _validate_client_dispatch(req.set_id, req.approvals, req.scope, req.shortlist)
    if req.set_id and not demo_mode():
        expected = {
            (trade, firm_id)
            for trade, firm_ids in req.approvals.items()
            for firm_id in firm_ids
        }
        if not expected:
            raise HTTPException(status_code=400, detail="Select at least one firm before drafting.")
        reviewed = set(_complete_draft_overrides(req.draft_overrides))
        missing_review = sorted(expected - reviewed)
        if missing_review:
            named = ", ".join(f"{trade}/{firm}" for trade, firm in missing_review)
            raise HTTPException(
                status_code=409,
                detail=(
                    "Review a non-empty subject and body for every selected enquiry before Gmail "
                    f"drafting. Missing review: {named}."
                ),
            )
    workspace = None if demo_mode() else Workspace()
    ref = _tender_ref(req.project_name)   # the SAME identity the preview resolved
    dispatch = build_dispatch(
        req.shortlist, req.approvals, demo_fixture=req.demo_fixture, scope=req.scope,
        project_name=req.project_name, tender=req.tender, tender_id=ref, workspace=workspace,
        precomposed=_complete_draft_overrides(req.draft_overrides),
        record_registry=False,
    )
    dispatch = _apply_draft_overrides(dispatch, req.draft_overrides)

    ws = workspace or Workspace()
    index_error = ""
    if not demo_mode() and req.scope is not None and req.scope.packages:
        from bridge.doc_index_state import doc_index_state

        state = doc_index_state(ref)
        if not state["exists"] or state["stale"]:
            index_error = state["warning"] or (
                f"The document index for {state['tender_slug']!r} is not ready. Re-run the scope "
                "split before creating Gmail drafts."
            )
    plans = plan_for_firms(req.scope, req.approvals, tender_id=ref, workspace=ws,
                           spec_map=_confirmed_spec_map(ref))
    if req.set_id and not demo_mode():
        selected_trades = {trade for trade, firm_ids in req.approvals.items() if firm_ids}
        planless = sorted(
            trade for trade in selected_trades
            if trade not in plans or not plans[trade].attachments
        )
        if planless:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Every selected package needs an attachment plan before Gmail drafting. "
                    f"Missing plan: {', '.join(planless)}."
                ),
            )
        warned = sorted(
            trade for trade in selected_trades
            if plans[trade].missing_specs or any(
                flag == "scanned_whole" or "not_located" in flag or "substitut" in flag
                for attachment in plans[trade].attachments
                for flag in attachment.flags
            )
        )
        if warned and not req.plan_warnings_acknowledged:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Review and acknowledge the missing, substituted, scanned, or unsliced "
                    f"document warning(s) for: {', '.join(warned)}."
                ),
            )
    # The human gate's per-section remove/expand decisions — the assembled set matches exactly
    # what the person confirmed in the preview (keyed by package_key == the bundle's trade).
    overrides_by_key = {o.package_key: o for o in req.attachment_overrides}
    # Live-testing safety valve: when set, every draft is addressed here instead of the firm's
    # resolved recipient, so a test round-trip never emails a real subcontractor. Opt-in, off by
    # default, forced off in DEMO. Shown per-firm on the gate (never a silent redirect).
    # ONE owner for this policy — `mailer.test_recipient()`. It was derived independently here
    # and nowhere else, which is precisely how the SMTP path in the same file came to be missing
    # it: a second copy of a safety rule is how the first one gets forgotten.
    test_recipient = mailer_test_recipient()
    if test_recipient:
        print(f"[dispatch] test_recipient override active -> {test_recipient} ({len(dispatch.bundles)} firms)", flush=True)
    conn = store.get_connection()
    # Every planned attachment whose source could not be found. It was skipped silently before, so
    # a draft with NOTHING attached was indistinguishable from a draft with everything attached —
    # the preview reads the doc index and never touches disk, so it showed the full set either way.
    # Gmail's message limit includes MIME/base64 overhead. 18 MiB raw leaves conservative room
    # below the 25 MiB message ceiling for headers, boundaries and encoding.
    max_raw_attachment_bytes = 18 * 1024 * 1024
    try:
        drafts: list[dict] = []
        for b in dispatch.bundles:
            plan = plans.get(b.trade)
            if plan is not None and b.trade in overrides_by_key:
                ov = overrides_by_key[b.trade]
                plan = apply_attachment_overrides(plan, removed=ov.removed, whole=ov.whole)
            missing_for_draft: list[str] = []
            attachments = assemble_firm_attachments(
                plan, ws, req.project_name, b.trade,
                on_note=missing_for_draft.append,
            ) if plan else []
            # Correlation identity is structural. Never try to recover it from prose a person can
            # edit; the exact same canonical function created the subject tag above.
            correlation_ref = reply_loop.make_ref(ref, b.firm_id, b.trade)
            # Recipient chain: address-book override for (firm, trade), else the firm's registered
            # enquiry_email, else empty (reported in `failed`, never a silent empty To). The
            # GMAIL_TEST_RECIPIENT override, when set, wins over the whole chain (live-testing only).
            resolved = store.recipient_email(conn, b.firm_id, base_trade(b.trade)) or ""
            to = test_recipient or resolved
            preflight_error = ""
            strict_client_preflight = bool(req.set_id and not demo_mode())
            if plan is None and strict_client_preflight:
                preflight_error = f"Draft blocked because {b.trade!r} has no attachment plan."
            elif missing_for_draft and not demo_mode():
                gone = "; ".join(dict.fromkeys(missing_for_draft))
                preflight_error = f"Draft blocked because planned attachment(s) are missing: {gone}."
            else:
                raw_bytes = sum(
                    len(base64.b64decode(str(att.get("content_b64", "")), validate=True))
                    for att in attachments
                )
                if not demo_mode() and raw_bytes > max_raw_attachment_bytes:
                    preflight_error = (
                        f"Draft blocked because its attachments total {raw_bytes / (1024 * 1024):.1f} MiB; "
                        "reduce the bundle below 18 MiB so the encoded Gmail message stays within "
                        "Gmail's size limit."
                    )
            drafts.append({
                "firm_id": b.firm_id, "firm_name": b.firm_name, "trade": b.trade, "to": to,
                "subject": b.email_subject, "body": b.email_body,
                "ref": correlation_ref, "attachments": attachments,
                "preflight_error": preflight_error,
            })
    finally:
        conn.close()

    # A Gmail outage must leave the exact reviewed draft and materialised attachments recoverable,
    # not merely a response flag claiming an outbox exists. Store per tender so tests and concurrent
    # jobs cannot pollute the committed demo fixture or one another.
    outbox_written = True
    outbox_error = ""
    outbox_path = ws.artifacts_dir(ref) / "outbox.json"
    prepared_records: list[dict] = []
    try:
        from db.outbox import record_prepared

        prepared_records = record_prepared(drafts, outbox_path)
        for draft, prepared in zip(drafts, prepared_records):
            draft["idempotency_key"] = prepared["idempotency_key"]
    except (OSError, ValueError) as exc:
        outbox_written = False
        outbox_error = f"The local outbox could not be written ({exc})."

    drafted_targets = [
        DraftTarget(
            firm_id=record["firm_id"], trade=record["trade"],
            draft_id=record.get("gmail_draft_id", ""), ref=record.get("ref", ""), existing=True,
        )
        for record in prepared_records
        if record.get("status") == "drafted_gmail" and record.get("gmail_draft_id")
    ]
    existing_keys = {
        record["idempotency_key"]
        for record in prepared_records
        if record.get("status") == "drafted_gmail" and record.get("gmail_draft_id")
    }
    raw_pending = [d for d in drafts if d.get("idempotency_key") not in existing_keys]
    blocked_pending = [d for d in raw_pending if d.get("preflight_error")]
    pending_drafts = [d for d in raw_pending if not d.get("preflight_error")]
    drafted_ids: list[str] = [target.firm_id for target in drafted_targets]
    failures: list[DraftFailure] = [
        DraftFailure(
            firm_id=d["firm_id"], trade=d["trade"], reason=str(d["preflight_error"]),
        )
        for d in blocked_pending
    ]
    message = ""
    if not outbox_written:
        failures = [
            DraftFailure(firm_id=d["firm_id"], trade=d["trade"], reason=outbox_error)
            for d in drafts
        ]
        message = outbox_error
    elif index_error:
        failures.extend([
            DraftFailure(firm_id=d["firm_id"], trade=d["trade"], reason=index_error)
            for d in pending_drafts
        ])
        message = index_error
    elif demo_mode():
        # DEMO stays fully offline: no Gmail import, no token read — the assembled bundles are
        # returned and the mock outbox remains the record.
        message = "DEMO mode — Gmail drafting is off; the enquiries are recorded in the mock outbox."
    else:
        # Record every created draft's MESSAGE id before the poller can ever see it. Each RFQ is
        # addressed to the operator by `GMAIL_TEST_RECIPIENT` during live testing, so it lands in
        # the watched mailbox carrying `[SiteSource Ref: …]` and the blank SoR — matching
        # `DEFAULT_QUERY` exactly. Without this the poller would resolve its ref, parse the blank
        # sheet as a bid with no rates, and supersede the firm's genuine reply on the same
        # (firm_id, trade) key. A `-from:me` filter cannot help: here the operator is both sender
        # and recipient, so it would drop the genuine reply too.
        callback_errors: list[str] = []

        def _record_created(rec: dict) -> None:
            drafted_targets.append(DraftTarget(
                firm_id=rec["firm_id"], trade=rec["trade"], draft_id=rec["draft_id"],
                ref=rec["ref"], existing=False,
            ))
            try:
                from db.outbox import mark_prepared_drafted

                mark_prepared_drafted(
                    rec["idempotency_key"], rec["draft_id"], rec["message_id"], outbox_path)
                reply_loop.record_outbound(ws, rec["message_id"], ref=rec["ref"], to=rec["to"])
            except (OSError, ValueError) as exc:
                # Gmail already succeeded. Report the audit failure without converting a real
                # draft into a false transport failure or throwing a 500 that invites a duplicate.
                callback_errors.append(str(exc))
            # Previewing no longer writes the dispatch registry.  A successful Gmail hand-off is
            # the first moment this firm/package genuinely exists downstream.
            if rec.get("ref") and rec.get("trade"):
                try:
                    reply_loop.record_dispatch(
                        ws, rec["ref"], ref, rec["firm_id"], rec["trade"], state="drafted_gmail")
                except (OSError, ValueError) as exc:
                    callback_errors.append(str(exc))

        raw_drafted, raw_failed = create_gmail_drafts(pending_drafts, on_created=_record_created)
        drafted_ids.extend(raw_drafted)
        failures.extend(DraftFailure(**f) for f in raw_failed)
        if callback_errors:
            outbox_written = False
            message = (
                "Gmail created the draft(s), but their local audit update failed — do not retry "
                f"until the outbox is checked ({callback_errors[0]})."
            )
        if failures and not drafted_ids:
            message = (
                f"Gmail drafts unavailable — {failures[0].reason} "
                "The enquiries are prepared in the outbox and can be drafted again."
            )
        elif failures and not message:
            message = (
                f"{len(failures)} enquiry draft(s) were blocked or failed; the successful drafts "
                "are in Gmail and every reviewed enquiry remains in the local outbox."
            )
    # Belt and braces on the gate: the plan preview flags the substitution, and so does the
    # response that actually created the drafts. If the operator skipped the preview, this is the
    # last place the swap is stated before the enquiry leaves.
    swap = _substitution_notice(plans)
    if swap:
        message = f"{swap} {message}".strip() if message else swap
    if test_recipient:
        note = mailer_test_mode_notice(test_recipient, "draft")
        message = f"{note} {message}".strip() if message else note
    drafted_set = {(target.trade, target.firm_id) for target in drafted_targets}
    bundles = [
        b.model_copy(update={"status": DispatchStatus.DRAFTED_GMAIL})
        if (b.trade, b.firm_id) in drafted_set else b
        for b in dispatch.bundles
    ]
    # The resolved recipient per firm (register enquiry_email or an operator override), so the gate
    # shows each "To:" — computed from the assembled drafts regardless of the Gmail outcome.
    recipients = [
        DraftRecipient(firm_id=d["firm_id"], trade=d["trade"], to=d["to"])
        for d in drafts
    ]
    return DispatchDraftsResponse(
        drafted=drafted_ids, drafted_pairs=drafted_targets, failed=failures, recipients=recipients,
        outbox_written=outbox_written, message=message, bundles=bundles,
    )


# ---------------------------------------------------------------------------
# Stage 04 — level (+ Excel export)
# ---------------------------------------------------------------------------
class LevelRequest(BaseModel):
    replies: list[BidReply] = Field(default_factory=list)
    scope: ScopePackages | None = None
    demo_fixture: str | None = REPLIES_FIXTURE


@app.post("/level", response_model=list[LevelledBid])
def post_level(req: LevelRequest) -> list[LevelledBid]:
    # The empty-set fixture fallback is a DEMO convenience only — on a live run an empty
    # replies set must never fabricate the scenario bids (no demo leak into a live run).
    replies = req.replies or (load_demo_replies(req.demo_fixture) if demo_mode() else [])
    levelled = level_bids(replies, req.scope)
    export_leveling_xlsx(levelled, replies, path=OUT_PATH,
                         project_name=req.scope.project_name if req.scope else "")
    return levelled


class LevelSection(BaseModel):
    """One sublet trade's leveling — that trade's bids only, never mixed."""

    trade: str
    levelled: list[LevelledBid] = Field(default_factory=list)


class LevelAllResponse(BaseModel):
    sections: list[LevelSection] = Field(default_factory=list)


@app.post("/level-all", response_model=LevelAllResponse)
def post_level_all(req: LevelRequest) -> LevelAllResponse:
    """Per-section leveling: group the replies by their ``trade`` and level each trade
    only against its own bids (the peer item reference never crosses trades). Returns one
    section per trade, in first-seen reply order, and refreshes the downloadable Excel as
    a multi-sheet workbook (one sheet per trade). Sync handler — pure Layer-1 math."""
    # The empty-set fixture fallback is a DEMO convenience only — a live run with zero
    # replies renders the awaiting state and must never receive the scenario bids.
    replies = req.replies or (load_demo_replies(req.demo_fixture) if demo_mode() else [])
    trades: list[str] = []
    for reply in replies:
        if reply.trade not in trades:
            trades.append(reply.trade)
    sections = [
        LevelSection(trade=trade, levelled=level_bids([r for r in replies if r.trade == trade], req.scope))
        for trade in trades
    ]
    flat = [b for s in sections for b in s.levelled]
    export_leveling_xlsx(flat, replies, path=OUT_PATH,
                         project_name=req.scope.project_name if req.scope else "")
    return LevelAllResponse(sections=sections)


def _read_reply_files(
    items: list[tuple[str, Optional[str], bytes]], notes: Optional[list[str]] = None,
) -> tuple[list[BidReply], list[str]]:
    """Split reply files (``(filename, content_type, bytes)``) into deterministically-parsed SoR
    sheets and rasterised pages.

    An xlsx reply is our own dispatched SoR sheet returned with the Rate column filled — we
    authored the format, so it parses with openpyxl and NO model call (``parse_sor_xlsx``). PDFs
    and images keep the existing vision/text parse path. Raises ``ValueError`` on an unreadable
    file — the HTTP route maps it to a 400; the poller records it against that message.

    **A return is rendered to ``REPLY_MAX_PAGES``, not ``IMAGE_MAX_PAGES``.** The 8-page cap is
    right for sampling a binder we are mostly reading as text, and wrong for an answer: firms are
    sent a sliced section and reply in kind, a CEDD section runs past 8 pages, and a page nobody
    looked at reads downstream as a scope gap rather than as a page nobody looked at.

    ``notes`` — pass a list and any page actually dropped is named on it, per file. The truncation
    used to be entirely silent. Optional, and the return shape is unchanged, so every existing
    caller keeps working exactly as it did.
    """
    sheets: list[BidReply] = []
    images: list[str] = []
    for filename, content_type, data in items:
        if is_xlsx_upload(filename, content_type):
            sheets.append(parse_sor_xlsx(data))
        else:
            images += to_images(
                data, content_type, max_pages=documents.REPLY_MAX_PAGES,
                on_note=(lambda m, fn=filename: notes.append(f"{fn or 'the return'}: {m}"))
                if notes is not None else None,
            )
    return sheets, images


def _read_reply_uploads(
    files: list[UploadFile], notes: Optional[list[str]] = None,
) -> tuple[list[BidReply], list[str]]:
    """The multipart wrapper over :func:`_read_reply_files`. Sync (called from sync route
    handlers): reads the spooled upload directly so the blocking render/parse runs in FastAPI's
    threadpool, not on the event loop."""
    try:
        return _read_reply_files(
            [(f.filename or "", f.content_type, f.file.read()) for f in files], notes)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _parse_reply(
    sheets: list[BidReply], images: list[str], *, firm_id: str, trade: str,
    demo_fixture: str | None = None,
) -> BidReply:
    """One BidReply from the uploads. Sheets are already parsed (deterministic); the
    model is consulted only when there are pages for it to read (or for the DEMO
    fixture). Identity is forced by ``merge_replies`` — the ref/form stays
    authoritative on every path."""
    if sheets and not images:
        return merge_replies(sheets, firm_id, trade)  # pure xlsx reply -> no LLM at all
    parsed = parse_bid_reply(firm_id=firm_id, trade=trade, images=images, demo_fixture=demo_fixture)
    return merge_replies(sheets + [parsed], firm_id, trade) if sheets else parsed


class MisdirectedHint(BaseModel):
    """A return uploaded/sent FOR one enquiry whose lines actually price ANOTHER unit strongly — the
    exact operator mistake (wrong file to the wrong enquiry). Advisory only: nothing moves until the
    human confirms 'Attach to {matched_unit}'."""

    target_unit: str      # the enquiry the return was uploaded/sent for
    matched_unit: str     # the unit its lines actually match
    matched_items: int    # distinct canonical items of matched_unit the return priced
    unit_total: int       # matched_unit's canonical item total (the denominator)


def _misdirect_hint(
    lines: list[BidLineItem], scope: Optional[ScopePackages], target_trade: str,
) -> Optional[MisdirectedHint]:
    """A misdirected-return hint when the return priced NOTHING for its target enquiry but its lines
    match another routed unit strongly (that unit holds the majority of everything that matched).
    Pure Layer-1 routing over the tender's canonical scope; ``None`` when no scope or no clear
    mismatch. Never moves anything — the operator confirms."""
    if scope is None or not lines:
        return None
    result = route_reply_lines(lines, scope)
    counts = {
        key: len({r.canonical_ref or "" for r in result.routed if r.package_key == key})
        for key in result.by_key
    }
    if counts.get(target_trade, 0) > 0 or not counts:
        return None  # the target got coverage (or nothing matched at all) -> not a clear misdirect
    others = {k: n for k, n in counts.items() if k != target_trade and n > 0}
    if not others:
        return None
    best = max(others, key=lambda k: others[k])
    total_matched = sum(counts.values())
    if others[best] <= 0.5 * total_matched:  # no single MAJORITY other unit (a tie is too weak to flag)
        return None
    return MisdirectedHint(
        target_unit=target_trade, matched_unit=best,
        matched_items=others[best], unit_total=section_totals(scope).get(best, 0),
    )


class LevelUploadResponse(BaseModel):
    """A manual priced-return upload: the levelled bid(s), plus a misdirected hint when the return
    looks like it belongs to a different enquiry (the operator confirms a reattach; nothing auto-moves)."""

    levelled: list[LevelledBid] = Field(default_factory=list)
    misdirected: Optional[MisdirectedHint] = None
    # NO `notes` field here, deliberately. A page the render cap dropped IS reported on this path —
    # it reaches `process_inbound_reply`'s `extras`, which is written into the comparison workbook
    # the operator opens — but it is not on this JSON response, because
    # `test_level_upload_files.py::test_the_response_shape_did_not_move` pins this shape as the
    # frontend contract. Widening it is a one-line change and that test's call to make.


@app.post("/level-upload", response_model=LevelUploadResponse)
def post_level_upload(
    files: list[UploadFile] = File(...),
    firm_id: str = Form(...),
    trade: str = Form(...),
    tender: str = Form(""),
) -> LevelUploadResponse:
    """Inbound channel (Phase A): the operator drops a subcontractor's returned
    Schedule of Rates here for one enquiry (``trade``). In DEMO_MODE the baked levelled
    comparison is returned; live, an xlsx (our returned SoR sheet) is parsed deterministically and a
    PDF/image is parsed by Layer 2; Layer 1 levels the result.

    ``tender`` (the tender slug) lets the misdirect guard route the return against the persisted
    scope: if it priced nothing for ``trade`` but matches another unit strongly, a hint is returned
    so the operator can reattach it — nothing moves automatically.

    **This runs the SAME path a polled reply runs** (:func:`process_inbound_reply`), entered with
    explicit identity because the operator picked the firm and the package on the screen.

    It did not, and that was the defect: it parsed the upload, called ``level_bids`` on that ONE
    reply, wrote ``OUT_PATH`` and returned. It never accumulated onto the tender, never wrote the
    replies registry, and never regenerated the tender comparison — so a returned Schedule of Rates
    was levelled alone, in memory, and gone on the next refresh, while ``tenderReplies`` (which
    reads the registry the upload never wrote) kept showing the firm as awaiting. Two intake
    channels that are meant to be one path were not.

    Sync handler (threadpool): the blocking parse/level below never stalls the loop."""
    if demo_mode():
        if tender:
            # DEMO with a tender FILES THE REPLY FOR REAL, through the same one path live uses —
            # only the parse is baked (the fixture reply), everything after (routing onto the
            # scope, the replies registry, accumulation, re-levelling) is the real machinery. The
            # old branch returned the baked comparison and filed NOTHING, so `active_comparison`
            # had no replies, its fingerprints were empty, and the award radio always failed with
            # "the current comparison fingerprint is required" — DEMO could not traverse award →
            # combine → final pricing → approval → submission at all, on the exact mode the
            # walkthrough promises can traverse the whole workflow. The uploaded file's bytes are
            # deliberately not read: DEMO opens no parser on operator files, and the fixture
            # stands in for the parse exactly as it does on the polled path.
            filed = process_inbound_reply(
                "", [], [],
                identity={"tender_id": tender_slug(tender), "firm_id": firm_id, "trade": trade},
            )
            return LevelUploadResponse(levelled=filed.comparison, misdirected=filed.misdirected)
        levelled = level_bids([], demo_fixture=REPLIES_FIXTURE)
        export_leveling_xlsx(levelled, load_demo_replies(REPLIES_FIXTURE), path=OUT_PATH)
        return LevelUploadResponse(levelled=levelled)

    notes: list[str] = []
    sheets, images = _read_reply_uploads(files, notes)
    if not tender:
        # No tender means no registry to file against — accumulation is per tender, and inventing a
        # slug would file the return under a tender that does not exist. The old in-memory
        # behaviour is kept for this case rather than failing an upload the UI can still make;
        # every caller in this repo passes the set id, so it is the unreachable branch, not the one
        # the operator hits.
        reply = _parse_reply(sheets, images, firm_id=firm_id, trade=trade)
        levelled = level_bids([reply])
        export_leveling_xlsx(levelled, [reply], path=OUT_PATH)
        return LevelUploadResponse(levelled=levelled, misdirected=None)

    filed = process_inbound_reply(
        "", sheets, images,
        # Explicit identity: no ref is invented, and the AI fallback is not consulted to re-derive
        # what the operator already told us.
        identity={"tender_id": tender_slug(tender), "firm_id": firm_id, "trade": trade},
        notes=notes,
    )
    # `LevelUploadResponse` is unchanged so the frontend contract does not move: `comparison` is
    # the re-levelled set of every reply on the tender, which is what `levelled` always meant —
    # it was simply a set of one before.
    return LevelUploadResponse(levelled=filed.comparison, misdirected=filed.misdirected)


class SectionCoverage(BaseModel):
    """How much of one SoR section this reply priced: the canonical package key it routed to, and
    the count of that section's items the reply covered vs the section's total."""

    package_key: str
    section: str = ""
    priced_items: int = 0
    section_total: int = 0


class InboundReplyResponse(BaseModel):
    """The outcome of an inbound reply: matched onto a tender's growing comparison, or
    unmatched (needs manual assignment). ``comparison`` is the re-leveled set of every
    reply received for the tender so far."""

    status: str  # "matched" | "unmatched"
    detail: str = ""
    tender_id: str = ""
    firm_id: str = ""
    trade: str = ""
    reply_count: int = 0
    comparison: list[LevelledBid] = Field(default_factory=list)
    # Per section THIS reply priced: canonical items covered vs the section total (the minimal
    # coverage signal — the full reconciliation UI is a later layer).
    sections: list[SectionCoverage] = Field(default_factory=list)
    # Returned lines that matched no canonical SoR item — surfaced, never folded into a section's
    # totals (the subcontractor priced something outside this tender). Display notes, one per line.
    extras: list[str] = Field(default_factory=list)
    # A hint when the reply came in on this enquiry's ref but its lines price another unit strongly —
    # the item-identity routing already filed it under the matched unit; this surfaces the mismatch.
    misdirected: Optional[MisdirectedHint] = None


def process_inbound_reply(
    ref: str, sheets: list[BidReply], images: list[str], *, workspace: Optional[Workspace] = None,
    identity: Optional[dict] = None, notes: Optional[list[str]] = None,
    message_id: str = "",
) -> InboundReplyResponse:
    """The ONE inbound-reply processing path — shared verbatim by the HTTP route and the Gmail
    poller (neither reimplements it): resolve the correlation ref deterministically (AI matching
    only for a ref-less reply), parse, route each priced line to its true SoR section by item
    identity, accumulate/supersede onto the tender, re-level, and regenerate the comparison xlsx.
    This fills the comparison only — a human still awards.

    ``identity`` is the EXPLICIT-IDENTITY entry, used by ``/level-upload``: the operator picked the
    firm and the package on the screen, so ``{tender_id, firm_id, trade}`` is already known and
    both correlation steps are skipped. It must not invent a ref (the upload never had one and a
    fabricated ref would pollute the registry a real reply resolves against), and it must not run
    the AI fallback to re-derive identity a human already supplied.

    Everything AFTER identity is the same code on both paths, which is the point: an uploaded
    return accumulates, supersedes and re-levels exactly as a polled one does. They used to
    diverge, and an uploaded return was levelled alone in memory and gone on refresh.
    """
    workspace = workspace or Workspace()
    if identity is not None:
        resolved = identity
    else:
        resolved = reply_loop.resolve_ref(workspace, ref)  # primary: deterministic
        if resolved is None:  # secondary: best-effort AI, only for a ref-less reply
            resolved = reply_loop.fallback_match(
                images, workspace, demo_fixture=INBOUND_FALLBACK_FIXTURE if demo_mode() else None
            )
    if resolved is None:
        return InboundReplyResponse(status="unmatched", detail="unmatched — needs manual assignment")

    tender_id, firm_id, trade = resolved["tender_id"], resolved["firm_id"], resolved["trade"]
    parsed = _parse_reply(
        sheets, images, firm_id=firm_id, trade=trade,
        demo_fixture=INBOUND_REPLY_FIXTURE if demo_mode() else None,
    )

    # The ref fixes tender + firm, NOT the section: a firm often returns items from a wider set of
    # sections than the enquiry named. Route each priced line to its true SoR section by matching
    # item identity against the tender's canonical scope, and produce one bid per section it priced.
    scope = load_scope(workspace, tender_id)
    if scope is not None:
        # Re-key any stale pre-fix reply into the tender's real routed units before we re-level,
        # so an old misrouted entry stops flooding another unit's comparison.
        reply_loop.migrate_stale_replies(workspace, tender_id, scope)
    new_replies, extras_notes, coverage = _route_reply(
        parsed, scope, firm_id=firm_id, trade=trade, tender_id=tender_id
    )
    # Pages the render cap dropped, FIRST — before the routing notes. A reply built from part of a
    # document is a different thing from a reply that priced part of a schedule, and the reader has
    # to know which one they are looking at before anything else on this list means what it says.
    extras_notes = (notes or []) + extras_notes

    replies = reply_loop.accumulate_replies(workspace, tender_id, new_replies,
                                            message_id=message_id)
    levelled = level_bids(replies, scope)  # scope-aware leveling (reserved param now populated)
    awaiting = _awaiting_by_unit(workspace, tender_id, replies)  # enquired-but-not-replied per unit
    units, unit_items = _sheet_layout(workspace, tender_id, scope, levelled, replies)
    export_leveling_xlsx(levelled, replies, path=reply_loop.comparison_path(workspace, tender_id),
                         project_name=tender_id, extras=extras_notes or None, awaiting=awaiting,
                         units=units, unit_items=unit_items)
    export_leveling_xlsx(levelled, replies, path=OUT_PATH, project_name=tender_id,
                         extras=extras_notes or None, awaiting=awaiting,
                         units=units, unit_items=unit_items)  # refresh /leveling.xlsx
    return InboundReplyResponse(
        status="matched", tender_id=tender_id, firm_id=firm_id, trade=trade,
        reply_count=len(replies), comparison=levelled, sections=coverage, extras=extras_notes,
        misdirected=_misdirect_hint(parsed.line_items, scope, trade),
    )


@app.post("/inbound-reply", response_model=InboundReplyResponse)
def post_inbound_reply(
    files: list[UploadFile] = File(...),
    ref: str = Form(""),
) -> InboundReplyResponse:
    """Close the reply loop: a subcontractor's reply attachment plus the correlation ref from its
    subject. Normally the background Gmail poller feeds this same processing path directly; this
    route stays as the manual/testing entry point (and for any external forwarder). See
    :func:`process_inbound_reply` for the shared pipeline.

    Sync handler (threadpool): the blocking parse/level never stalls the loop."""
    # Read the attachment on the live path: an xlsx (our returned SoR sheet) parses
    # deterministically, a PDF/image is rasterised for parse + fallback; DEMO uses fixtures.
    sheets: list[BidReply] = []
    images: list[str] = []
    notes: list[str] = []
    if not demo_mode():
        sheets, images = _read_reply_uploads(files, notes)
    return process_inbound_reply(ref, sheets, images, notes=notes)


def _poller_process_reply(ref: str, attachments: list[tuple[str, bytes]],
                          message_id: str = "") -> str:
    """The Gmail poller's adapter onto the SHARED processing path: read the downloaded attachment
    bytes exactly as the route reads uploads, then run :func:`process_inbound_reply`. Returns the
    outcome status ("matched" / "unmatched") the poller records against the message id.

    The content type is derived from the FILENAME, because a Gmail attachment arrives as
    ``(filename, bytes)`` and this adapter used to pass ``None``.

    That was fine for a workbook — ``is_xlsx_upload`` falls back to the filename — and fatal for a
    PDF: ``to_images(data, None)`` raises ``Unsupported document type None``, ``poll_once`` catches
    it, records ``error: …`` and MARKS THE MESSAGE PROCESSED so it is never retried. A priced PDF
    return arriving by email was dropped with an error record. Never exercised until now, because
    polling has never been on.
    """
    import mimetypes

    typed = [(fn, mimetypes.guess_type(fn)[0], data) for fn, data in attachments]
    notes: list[str] = []
    sheets, images = _read_reply_files(typed, notes)
    status = process_inbound_reply(ref, sheets, images, notes=notes,
                                   message_id=message_id).status
    # The poller records ONE string per message id, and it is the only place a dropped page would
    # ever be visible on this path — so it is said here rather than left to the comparison alone.
    return f"{status} ({len(notes)} page-cap warning(s))" if notes else status


def _awaiting_by_unit(workspace: Workspace, tender_id: str, active_replies: list[BidReply]) -> dict[str, list[str]]:
    """``routed-unit key -> firm ids enquired on that unit but not yet (actively) replied`` — the
    comparison's coverage note, read from the dispatch registry against the active replies."""
    canonical = tender_slug(tender_id)
    replied = {(r.firm_id, r.trade) for r in active_replies}
    awaiting: dict[str, list[str]] = {}
    for d in reply_loop.outstanding_dispatches(workspace):
        if tender_slug(d["tender_id"]) != canonical or (d["firm_id"], d["trade"]) in replied:
            continue
        awaiting.setdefault(d["trade"], []).append(d["firm_id"])
    return awaiting


def _sheet_layout(
    workspace: Workspace, tender_id: str, scope: Optional[ScopePackages],
    levelled: list[LevelledBid], replies: list[BidReply],
) -> tuple[list[str], dict[str, list]]:
    """``(ordered sheet universe, {unit key -> canonical SoR items})`` for the comparison export: the
    universe is this tender's DISPATCHED units (from the registry) unioned with any levelled/reply
    unit, so every dispatched enquiry gets a canonical-anchored sheet even when its return is empty or
    absent. ``unit_items`` (from the persisted scope's routed units) anchors each sheet on ITS
    canonical items. Empty when no scope is persisted (an older tender) -> reply-anchored fallback."""
    unit_items: dict[str, list] = {}
    if scope is not None:
        from pipeline.routing.split import route_units  # lazy: the routed-unit vocabulary
        unit_items = {u["package_key"]: u["package"].sor_items for u in route_units(scope)}
    canonical = tender_slug(tender_id)
    dispatched = {
        d["trade"] for d in reply_loop.outstanding_dispatches(workspace)
        if tender_slug(d["tender_id"]) == canonical
    }
    order: list[str] = [key for key in unit_items if key in dispatched]  # dispatched units, scope order
    for b in levelled:
        if b.trade not in order:
            order.append(b.trade)
    for r in replies:
        if r.trade not in order:
            order.append(r.trade)
    return order, unit_items


def _extra_note(firm_id: str, line: BidLineItem) -> str:
    """A one-line note for a returned line that matched no canonical SoR item — the operator sees
    the subcontractor priced something outside this tender."""
    rate = f" (rate {line.rate:,.2f})" if line.rate is not None else ""
    desc = f" — {line.description}" if line.description else ""
    return f"{firm_id} · {line.item_ref}{desc}{rate}"


def _route_reply(
    parsed: BidReply, scope: Optional[ScopePackages], *, firm_id: str, trade: str, tender_id: str,
) -> tuple[list[BidReply], list[str], list[SectionCoverage]]:
    """Split a parsed reply into one :class:`BidReply` per SoR section the firm priced, plus the
    out-of-scope extras (display notes) and the per-section coverage signal. With no canonical scope
    (an older tender / the demo path) it degrades to today's behaviour — one bid stamped with the
    ref trade, no coverage — and logs the skip. The LLM already parsed the lines; routing is
    deterministic Layer 1 (:mod:`route_items`)."""
    if scope is None:
        _log.info("inbound routing skipped for %s — no persisted scope; stamping ref trade %r", tender_id, trade)
        return [parsed.model_copy(update={"firm_id": firm_id, "trade": trade})], [], []

    result = route_reply_lines(parsed.line_items, scope)
    # One bid per section; trade = the canonical package key (e.g. "ground_investigation:H"). The
    # firm's exclusions apply across its return, so they ride on each section; the document total
    # is not a section total, so claimed_total is left unset per section.
    new_replies = [
        BidReply(firm_id=firm_id, trade=key, line_items=lines, exclusions=parsed.exclusions)
        for key, lines in result.by_key.items()
    ]
    if not new_replies:
        # Nothing matched a canonical item (all extras / empty) — keep the firm on the enquiry's
        # trade with no priced lines rather than dropping it silently; the extras are still surfaced.
        new_replies = [BidReply(firm_id=firm_id, trade=trade, exclusions=parsed.exclusions)]

    # Coverage: distinct canonical items this reply priced per section, against the section total.
    totals = section_totals(scope)
    priced: dict[str, set[str]] = {}
    for r in result.routed:
        if r.package_key:
            priced.setdefault(r.package_key, set()).add(r.canonical_ref or "")
    coverage = [
        SectionCoverage(
            package_key=key, section=key.split(":", 1)[1] if ":" in key else "",
            priced_items=len(priced.get(key, set())), section_total=totals.get(key, 0),
        )
        for key in result.by_key
    ]
    return new_replies, [_extra_note(firm_id, li) for li in result.extras], coverage


@app.get("/leveling.xlsx")
def get_leveling_xlsx() -> FileResponse:
    if not OUT_PATH.is_file():
        replies = load_demo_replies(REPLIES_FIXTURE)
        export_leveling_xlsx(level_bids(replies), replies, path=OUT_PATH)
    return FileResponse(
        OUT_PATH,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename="leveling.xlsx",
    )


# ---------------------------------------------------------------------------
# Reply visibility — which replies have landed for a tender (Phase A operator view)
# ---------------------------------------------------------------------------
class TenderReplyInfo(BaseModel):
    firm_id: str
    trade: str  # the routed-unit package_key this reply covers (aligned with the enquiry key)
    line_items: int
    claimed_total: float | None = None
    status: str = "active"  # active | superseded | withdrawn | migrated (history is never deleted)
    received_at: str | None = None
    # OUR OWN DISPATCHED RFQ, ingested as if it were a return. True only when this record's Gmail
    # message id is in the outbound ledger — so it is a fact, not an inference from the content.
    # A LABEL AND NOTHING MORE: nothing is deleted and nothing is auto-withdrawn, because a record
    # that is merely labelled is still history and withdrawing stays the operator's only way to
    # change a comparison. Always False for a record stored before the id was recorded, and for a
    # manual upload, which has no message.
    own_outbound: bool = False


class TenderRepliesResponse(BaseModel):
    """The accumulator/registry state for one tender: who has replied (with item counts),
    when the latest reply landed, who is still outstanding, and whether the comparison
    xlsx is ready to download."""

    tender_slug: str
    reply_count: int
    last_received: str | None = None
    replies: list[TenderReplyInfo] = Field(default_factory=list)
    outstanding: list[dict] = Field(default_factory=list)  # dispatched, not yet replied
    # EVERY dispatched enquiry for this tender, replied or not — the persisted record of who was
    # asked. `outstanding` is this list minus whoever has answered, which is the wrong shape for a
    # screen that must show landed AND awaiting side by side.
    #
    # Level & compare used to rebuild this from `dispatch.bundles`, which is React state and dies
    # with the browser session: six replies sat on disk and the screen said "No dispatched packages
    # yet", because no dispatch had happened in THAT tab. A reply that exists must be visible
    # regardless of what the session did.
    #
    # `firm_name` is resolved from the firm register where it is known and falls back to the id —
    # the correlation registry stores identity, not display text, and a missing name is not a
    # reason to hide a dispatched enquiry.
    dispatched: list[dict] = Field(default_factory=list)
    comparison_available: bool = False
    # The authoritative, reload-safe comparison from every ACTIVE reply. The live desk must not
    # POST its empty in-memory demo matrix to /level-all and replace this result with nothing.
    levelled: list[LevelledBid] = Field(default_factory=list)
    # routed-unit package_key -> that unit's SoR item count (the denominator for a reply's coverage,
    # so the operator reads "31/31 H items priced" not a bare count). Empty when no scope is persisted.
    unit_totals: dict[str, int] = Field(default_factory=dict)
    # Per routed unit, binds an award click to the exact active replies + canonical scope shown.
    comparison_fingerprints: dict[str, str] = Field(default_factory=dict)


def _firm_names(firm_ids: set[str]) -> dict[str, str]:
    """``firm_id -> firm_name`` for the ids we can resolve. Never raises.

    The correlation registry stores identity, not display text, so a rebuilt dispatch list has ids
    and no names. An unreadable or unseeded firm database is not a reason to hide a dispatched
    enquiry — the caller falls back to the id.
    """
    if not firm_ids:
        return {}
    try:
        conn = store.get_connection()
    except Exception:  # noqa: BLE001 — no database is a display problem, not a failure
        return {}
    try:
        # `name_en` is the display column — `store.firm_from_row` maps it to `.name`, and there is
        # no `name` column to select.
        rows = conn.execute(
            f"SELECT firm_id, name_en FROM firms WHERE firm_id IN ({','.join('?' * len(firm_ids))})",
            tuple(sorted(firm_ids)),
        ).fetchall()
        return {r["firm_id"]: r["name_en"] for r in rows if r["name_en"]}
    except Exception:  # noqa: BLE001 — an unseeded/absent table degrades to ids
        return {}
    finally:
        conn.close()


@app.get("/tender/{slug}/replies", response_model=TenderRepliesResponse)
def get_tender_replies(slug: str) -> TenderRepliesResponse:
    """Which replies have accumulated for a tender (keyed by slug). Read-only; the
    frontend refreshes it manually (no polling loop). The path param is re-slugified so
    either the slug or a slash-free tender name resolves to the same tender."""
    workspace = Workspace()
    canonical = tender_slug(slug)
    # Migrate on load: re-key any stale reply stored under a non-routed-unit key (a pre-fix
    # misrouted entry) into the tender's real units, so the received join and comparison align.
    scope = load_scope(workspace, canonical)
    if scope is None:
        # The archive/client-BQ path persists its canonical split in SQLite, while the standalone
        # procurement path persists scope.json in the workspace.  They are the same tender and
        # must level on the same quantities.  Falling back here closes the seam without copying a
        # second source of truth or making the bridge award and the Level screen disagree.
        try:
            from bridge.scope import load_scope as load_bridge_scope

            scope = load_bridge_scope(canonical)
        except Exception:  # noqa: BLE001 — an older tender may genuinely have neither store
            scope = None
    if scope is not None:
        reply_loop.migrate_stale_replies(workspace, canonical, scope)
    records = reply_loop.tender_reply_records(workspace, canonical)
    active_replies = reply_loop.tender_replies(workspace, canonical)
    own_ids = reply_loop.outbound_message_ids(workspace)
    active = [r for r in records if r.get("status") == "active"]
    replied = {(r["reply"].get("firm_id"), r["reply"].get("trade")) for r in active}  # aligned keys
    mine = [d for d in reply_loop.dispatch_records(workspace)
            if tender_slug(d["tender_id"]) == canonical]
    outstanding = [
        {"firm_id": d["firm_id"], "trade": d["trade"]}
        for d in mine
        if d.get("state") == "sent" and (d["firm_id"], d["trade"]) not in replied
    ]
    names = _firm_names({d["firm_id"] for d in mine})
    dispatched = [
        {
            "firm_id": d["firm_id"], "trade": d["trade"], "ref": d.get("ref", ""),
            "firm_name": names.get(d["firm_id"], d["firm_id"]),
            "received": (d["firm_id"], d["trade"]) in replied,
            "state": d.get("state", "recorded"),
        }
        for d in mine
    ]
    try:
        from bridge.award import active_comparison

        fingerprints = active_comparison(canonical)["fingerprints"]
    except Exception:  # noqa: BLE001 — replies still render; award endpoint will name the gap
        fingerprints = {}
    return TenderRepliesResponse(
        tender_slug=canonical,
        reply_count=len(active),
        last_received=reply_loop.replies_last_received(workspace, canonical),
        replies=[
            TenderReplyInfo(
                firm_id=r["reply"].get("firm_id", ""), trade=r["reply"].get("trade", ""),
                line_items=len(r["reply"].get("line_items", [])), claimed_total=r["reply"].get("claimed_total"),
                status=r.get("status", "active"), received_at=r.get("received_at"),
                own_outbound=bool(r.get("message_id")) and r.get("message_id") in own_ids,
            )
            for r in records
        ],
        outstanding=outstanding,
        dispatched=dispatched,
        comparison_available=reply_loop.comparison_file(workspace, canonical).is_file(),
        levelled=level_bids(active_replies, scope),
        unit_totals=section_totals(scope) if scope is not None else {},
        comparison_fingerprints=fingerprints,
    )


class WithdrawReplyRequest(BaseModel):
    firm_id: str
    package_key: str  # the routed-unit key of the reply to withdraw from the comparison


@app.post("/tender/{slug}/replies/withdraw")
def post_withdraw_reply(slug: str, req: WithdrawReplyRequest) -> dict:
    """Human gate: withdraw a firm's reply for one routed unit from the comparison (a bad upload
    never permanently pollutes an award). The reply is kept as history, not deleted; the comparison
    is re-levelled from the remaining active replies. Nothing auto-deletes."""
    workspace = Workspace()
    canonical = tender_slug(slug)
    if not reply_loop.withdraw_reply(workspace, canonical, req.firm_id, req.package_key):
        raise HTTPException(status_code=404, detail="No active reply for that firm and unit.")
    scope = load_scope(workspace, canonical)
    replies = reply_loop.tender_replies(workspace, canonical)  # active only
    levelled = level_bids(replies, scope)
    awaiting = _awaiting_by_unit(workspace, canonical, replies)
    units, unit_items = _sheet_layout(workspace, canonical, scope, levelled, replies)
    export_leveling_xlsx(levelled, replies, path=reply_loop.comparison_path(workspace, canonical),
                         project_name=canonical, awaiting=awaiting, units=units, unit_items=unit_items)
    export_leveling_xlsx(levelled, replies, path=OUT_PATH, project_name=canonical,
                         awaiting=awaiting, units=units, unit_items=unit_items)
    return {
        "withdrawn": True,
        "firm_id": req.firm_id,
        "package_key": req.package_key,
        "reply_count": len(replies),
        "levelled": [bid.model_dump() for bid in levelled],
    }


@app.get("/tender/{slug}/comparison.xlsx")
def get_tender_comparison(slug: str) -> FileResponse:
    """Download this tender's accumulating leveled comparison xlsx (404 until a reply lands)."""
    comp = reply_loop.comparison_file(Workspace(), tender_slug(slug))
    if not comp.is_file():
        raise HTTPException(status_code=404, detail="No comparison for this tender yet.")
    return FileResponse(
        comp,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=f"comparison-{tender_slug(slug)}.xlsx",
    )


# ---------------------------------------------------------------------------
# Stage 05 — recommend
# ---------------------------------------------------------------------------
class RecommendRequest(BaseModel):
    levelled: list[LevelledBid]
    trade: str
    demo_fixture: str | None = RATIONALE_FIXTURE
    scope: ScopePackages | None = None  # the unit's canonical total feeds the coverage reason line


@app.post("/recommend", response_model=Recommendation)
def post_recommend(req: RecommendRequest) -> Recommendation:
    unit_total = section_totals(req.scope).get(req.trade) if req.scope is not None else None
    return recommend(req.levelled, req.trade, demo_fixture=req.demo_fixture, unit_total=unit_total)


class RecommendSection(BaseModel):
    """One sublet trade's risk-adjusted recommendation (its own award downstream)."""

    trade: str
    recommendation: Recommendation


class RecommendAllRequest(BaseModel):
    levelled: list[LevelledBid] = Field(default_factory=list)
    # trade -> rationale fixture (DEMO). A trade with no entry narrates via the offline
    # deterministic template — Layer 2 only ever narrates; the ranking is Layer 1's.
    demo_fixtures: dict[str, str] = Field(default_factory=dict)
    scope: ScopePackages | None = None  # per-unit canonical totals feed each coverage reason line


class RecommendAllResponse(BaseModel):
    sections: list[RecommendSection] = Field(default_factory=list)


@app.post("/recommend-all", response_model=RecommendAllResponse)
def post_recommend_all(req: RecommendAllRequest) -> RecommendAllResponse:
    """Per-section recommend: one risk-adjusted recommendation per trade present in the
    levelled set (``recommend`` already filters to the trade's own bids). The award for
    each stays a human decision recorded by the UI. Sync handler."""
    trades: list[str] = []
    for bid in req.levelled:
        if bid.trade not in trades:
            trades.append(bid.trade)
    unit_totals = section_totals(req.scope) if req.scope is not None else {}
    return RecommendAllResponse(
        sections=[
            RecommendSection(
                trade=trade,
                recommendation=recommend(
                    req.levelled, trade, demo_fixture=req.demo_fixtures.get(trade),
                    unit_total=unit_totals.get(trade),
                ),
            )
            for trade in trades
        ]
    )


# ===========================================================================
# Benchmark estimator (Phase B1 — the variance spine)
#
# Projects capture the priced tender (tender_items) vs the actual outturn
# (actual_items), item-matched behind a human confirm gate into variance_records.
# Cost data is local SQLite only. Writes target the active DB (SITESOURCE_DB or the
# packaged demo DB) — benchmark CRUD is NOT gated to the live profile (unlike
# /refresh), because the pitch flow must work in demo too; the demo/live separation
# is by projects.provenance ('demo' seeded, 'live' operator-created), and
# /benchmark/summary counts only 'live'. See docs/PRODUCT_ARCHITECTURE_benchmark_estimator.md.
# ===========================================================================
def _require_project(conn, project_id: int) -> dict:
    project = bench.get_project(conn, project_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"No benchmark project {project_id}.")
    return project


@app.post("/benchmark/projects", response_model=Project)
def post_benchmark_project(req: ProjectCreate) -> Project:
    conn = store.get_connection()
    try:
        return Project(**bench.create_project(
            conn, name=req.name, trade=req.trade, client=req.client,
            contract_ref=req.contract_ref, notes=req.notes, source="manual",
        ))
    finally:
        conn.close()


@app.get("/benchmark/projects", response_model=list[Project])
def get_benchmark_projects() -> list[Project]:
    conn = store.get_connection()
    try:
        return [Project(**p) for p in bench.list_projects(conn)]
    finally:
        conn.close()


@app.get("/benchmark/projects/{project_id}", response_model=Project)
def get_benchmark_project(project_id: int) -> Project:
    conn = store.get_connection()
    try:
        return Project(**_require_project(conn, project_id))
    finally:
        conn.close()


@app.patch("/benchmark/projects/{project_id}", response_model=Project)
def patch_benchmark_project(project_id: int, req: ProjectUpdate) -> Project:
    """Update project fields; ``status='closed'`` closes it (stamps closed_at)."""
    conn = store.get_connection()
    try:
        _require_project(conn, project_id)
        try:
            updated = bench.update_project(conn, project_id, req.model_dump(exclude_none=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return Project(**updated)
    finally:
        conn.close()


@app.post("/benchmark/{project_id}/tender-upload", response_model=TenderUploadResponse)
def post_benchmark_tender_upload(
    project_id: int,
    files: list[UploadFile] = File(...),
    source_doc: str = Form(""),
) -> TenderUploadResponse:
    """Capture the old priced tender. xlsx (our SoR-sheet layout) parses deterministically
    with openpyxl (rates kept, qty optional); a PDF/image is parsed by the chunked reply
    parser on the live engine (in DEMO_MODE a PDF is rejected — upload the xlsx)."""
    conn = store.get_connection()
    try:
        _require_project(conn, project_id)
        items: list[dict] = []
        source = "tender-upload"
        for upload in files:
            data = upload.file.read()
            try:
                if is_xlsx_upload(upload.filename, upload.content_type):
                    items += tender_snapshot.tender_items_from_xlsx(data)
                    source = "tender-xlsx"
                elif demo_mode():
                    raise HTTPException(
                        status_code=400,
                        detail="PDF tender parsing runs on the live engine — upload the SoR-sheet xlsx in DEMO.",
                    )
                else:
                    items += tender_snapshot.tender_items_from_document(data, upload.content_type)
                    source = "tender-pdf"
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        written = bench.replace_tender_items(conn, project_id, items, source=source, source_doc=source_doc)
        return TenderUploadResponse(
            project_id=project_id, source=source, item_count=len(written),
            items=[TenderItem(**it) for it in written],
        )
    finally:
        conn.close()


@app.post("/benchmark/{project_id}/link-scope", response_model=TenderUploadResponse)
def post_benchmark_link_scope(project_id: int, scope: ScopePackages) -> TenderUploadResponse:
    """The compounding loop (§10): capture a tender already run through the sourcing
    pipeline (its ScopePackages) into this project's tender snapshot. Scope items are
    unpriced (rate stays null) — the item_refs seed later matching."""
    conn = store.get_connection()
    try:
        _require_project(conn, project_id)
        items = tender_snapshot.tender_items_from_scope(scope)
        written = bench.replace_tender_items(conn, project_id, items, source="pipeline-link", source_doc=scope.project_name)
        return TenderUploadResponse(
            project_id=project_id, source="pipeline-link", item_count=len(written),
            items=[TenderItem(**it) for it in written],
        )
    finally:
        conn.close()


_ACTUALS_PDF_TRUTHY = {"1", "true", "yes", "on"}


def _actuals_pdf_enabled() -> bool:
    """PDF actuals parsing (the chunked LLM fallback) is opt-in — default off, so cost
    data stays deterministic and local unless the operator turns it on."""
    return os.getenv("ACTUALS_PDF_PARSE", "").strip().lower() in _ACTUALS_PDF_TRUTHY


def _eos_pdf_enabled() -> bool:
    """PDF EOS-narrative extraction is opt-in — default off (mirrors ACTUALS_PDF_PARSE).
    The narrative can always be pasted as text; a PDF is only read when explicitly enabled,
    keeping the cost-data-never-leaves posture intact (EOS supplies reasons, not numbers)."""
    return os.getenv("EOS_PDF_PARSE", "").strip().lower() in _ACTUALS_PDF_TRUTHY


@app.get("/benchmark/actuals-template.xlsx")
def get_actuals_template(project: int) -> FileResponse:
    """Download the Final Account template for a project, pre-filled with its tender item
    refs/descriptions so the operator only types the actual numbers."""
    conn = store.get_connection()
    try:
        proj = _require_project(conn, project)
        items = bench.tender_items(conn, project)
    finally:
        conn.close()
    out = Workspace().artifacts_dir(f"benchmark-{project}", create=True) / "actuals-template.xlsx"
    actuals_xlsx.build_actuals_template(proj["name"], items, out)
    return FileResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=f"actuals-template-{project}.xlsx",
    )


@app.post("/benchmark/{project_id}/actuals-upload", response_model=ActualsUploadResponse)
def post_actuals_upload(
    project_id: int,
    files: list[UploadFile] = File(...),
    source_doc: str = Form(""),
) -> ActualsUploadResponse:
    """Capture the actual outturn. xlsx (the Final Account template) parses
    deterministically with openpyxl — granularity detected per row (item vs section-totals
    vs project-total), tolerant of blank cells and typed-in numbers. A wrong-layout
    workbook returns a clean 400. A PDF is rejected unless ``ACTUALS_PDF_PARSE=true`` (and
    then only on the live engine), keeping cost data deterministic and local by default."""
    conn = store.get_connection()
    try:
        _require_project(conn, project_id)
        items: list[dict] = []
        source = "actuals-xlsx"
        for upload in files:
            data = upload.file.read()
            try:
                if is_xlsx_upload(upload.filename, upload.content_type):
                    items += actuals_xlsx.parse_actuals_xlsx(data)
                elif not _actuals_pdf_enabled():
                    raise HTTPException(
                        status_code=400,
                        detail="PDF actuals parsing is off. Use the Final Account xlsx template, "
                        "or set ACTUALS_PDF_PARSE=true to enable the LLM parse fallback.",
                    )
                elif demo_mode():
                    raise HTTPException(
                        status_code=400,
                        detail="PDF actuals parsing runs on the live engine — upload the xlsx template in DEMO.",
                    )
                else:
                    text, images = extract_document(data, upload.content_type)
                    reply = parse_bid_reply(firm_id="", trade="", images=images, doc_text=text)
                    items += [{
                        "item_ref": li.item_ref, "description": li.description or "", "unit": li.unit or "",
                        "qty": li.qty, "rate": li.rate, "amount": li.amount, "section": "", "granularity": "item",
                    } for li in reply.line_items]
                    source = "actuals-pdf"
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        written = bench.replace_actual_items(conn, project_id, items, source=source, source_doc=source_doc)
        granularities = sorted({it["granularity"] for it in written})
        return ActualsUploadResponse(
            project_id=project_id, source=source, item_count=len(written),
            granularities=granularities, items=[ActualItem(**it) for it in written],
        )
    finally:
        conn.close()


# -- EOS narrative (Phase 2) — the field account behind the variances -----------------
@app.post("/benchmark/{project_id}/eos-upload", response_model=ProjectEOS)
def post_eos_upload(
    project_id: int,
    files: list[UploadFile] = File(default=[]),
    narrative: str = Form(""),
    summary: str = Form(""),
    source_doc: str = Form(""),
) -> ProjectEOS:
    """Attach the project's End-of-Site (EOS) narrative — the field account of WHY prices
    moved between tender and outturn. Narrative-only: it supplies reasons, never numbers, so
    the cost-data posture is untouched. Paste the narrative as text (the default, deterministic,
    offline path), or upload the EOS PDF when ``EOS_PDF_PARSE=true`` (its text layer is
    extracted deterministically; images are noted, not parsed for figures). One report per
    project — a re-upload replaces. The reason is still written only by the human confirm gate."""
    conn = store.get_connection()
    try:
        project = _require_project(conn, project_id)
        text = (narrative or "").strip()
        has_images = False
        doc = source_doc.strip()
        for upload in files:
            data = upload.file.read()
            if not data:
                continue
            if not _eos_pdf_enabled():
                raise HTTPException(
                    status_code=400,
                    detail="EOS file parsing is off. Paste the narrative text, or set "
                    "EOS_PDF_PARSE=true to extract the EOS PDF's text layer.",
                )
            if demo_mode():
                raise HTTPException(
                    status_code=400,
                    detail="EOS PDF extraction runs on the live engine — paste the narrative text in DEMO.",
                )
            try:
                extracted, images = extract_document(data, upload.content_type)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            text = (text + "\n\n" + extracted).strip() if text else extracted.strip()
            has_images = has_images or bool(images)
            doc = doc or (upload.filename or "")
        if not text:
            raise HTTPException(
                status_code=400,
                detail="No EOS narrative provided. Paste the narrative text or upload the EOS PDF "
                "(with EOS_PDF_PARSE=true).",
            )
        # An EOS on a demo project stays 'demo' so the fictional narrative never reads as live.
        stored = bench.attach_eos(
            conn, project_id, narrative=text, summary=summary.strip(),
            source_doc=doc, has_images=has_images, provenance=project["provenance"],
        )
        return ProjectEOS(**stored)
    finally:
        conn.close()


@app.get("/benchmark/{project_id}/eos", response_model=Optional[ProjectEOS])
def get_eos(project_id: int) -> Optional[ProjectEOS]:
    """The project's attached EOS narrative, or null when none is attached."""
    conn = store.get_connection()
    try:
        _require_project(conn, project_id)
        stored = bench.get_eos(conn, project_id)
        return ProjectEOS(**stored) if stored else None
    finally:
        conn.close()


# -- Matching, the confirm gate, variance table, reasons, summary --------------------
def _variance_response(records: list[dict]) -> list[VarianceRecord]:
    """Attach the deterministic reason hint (never written without the human's code)."""
    return [VarianceRecord(**{**r, "suggested_reason": matcher.suggest_reason(r)}) for r in records]


@app.get("/benchmark/reason-codes", response_model=list[ReasonCode])
def get_reason_codes() -> list[ReasonCode]:
    conn = store.get_connection()
    try:
        return [ReasonCode(**c) for c in bench.all_reason_codes(conn)]
    finally:
        conn.close()


@app.get("/benchmark/summary", response_model=BenchmarkSummary)
def get_benchmark_summary() -> BenchmarkSummary:
    """Coverage across the LIVE profile only — demo-provenance projects never count."""
    conn = store.get_connection()
    try:
        return BenchmarkSummary(**bench.summary(conn))
    finally:
        conn.close()


@app.get("/benchmark/{project_id}/matches", response_model=MatchProposal)
def get_benchmark_matches(project_id: int) -> MatchProposal:
    """The tiered match proposal (Tier 1 exact ref, Tier 2 embedding, Tier 3 unmatched).
    Read-only — nothing is written until the confirm gate."""
    conn = store.get_connection()
    try:
        _require_project(conn, project_id)
        pairs = matcher.match(bench.tender_items(conn, project_id), bench.actual_items(conn, project_id))
    finally:
        conn.close()

    def to_pair(p: dict) -> MatchPair:
        return MatchPair(
            tier=p["tier"], similarity=p["similarity"],
            tender=TenderItem(**p["tender"]) if p["tender"] else None,
            actual=ActualItem(**p["actual"]) if p["actual"] else None,
        )

    return MatchProposal(
        project_id=project_id,
        tier1=[to_pair(p) for p in pairs if p["tier"] == 1],
        tier2=[to_pair(p) for p in pairs if p["tier"] == 2],
        tier3=[to_pair(p) for p in pairs if p["tier"] == 3],
    )


@app.post("/benchmark/{project_id}/matches/confirm", response_model=list[VarianceRecord])
def post_confirm_matches(project_id: int, req: ConfirmMatchesRequest) -> list[VarianceRecord]:
    """The Layer-4 confirm gate — the ONLY writer of variance_records. Confirm-all for
    Tier 1 or individual confirm/repair for Tier 2/3 (the frontend sends the chosen pairs).
    Each confirmed pair's rate-primary variance is computed and upserted."""
    conn = store.get_connection()
    try:
        _require_project(conn, project_id)
        try:
            records = bench.confirm_matches(
                conn, project_id, [c.model_dump() for c in req.confirm], confirmed_by=req.confirmed_by,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return _variance_response(records)
    finally:
        conn.close()


@app.get("/benchmark/{project_id}/variance", response_model=list[VarianceRecord])
def get_benchmark_variance(project_id: int) -> list[VarianceRecord]:
    conn = store.get_connection()
    try:
        _require_project(conn, project_id)
        return _variance_response(bench.variance_records(conn, project_id))
    finally:
        conn.close()


@app.get("/benchmark/{project_id}/variance/reason-suggestions", response_model=VarianceReasonSuggestions)
def get_variance_reason_suggestions(project_id: int) -> VarianceReasonSuggestions:
    """EOS-derived reason candidates per variance record (Phase 2, Layer-2 suggestion only).

    Reads the project's attached EOS narrative and its variance table, and returns one
    candidate reason code + supporting narrative snippet per line the report explains. The
    reason POST below stays the SOLE writer — this endpoint never mutates a record. Empty
    (``eos_attached=false``) when no EOS narrative is attached: the honest empty state.
    DEMO reads the baked candidate fixture; no network. Sync ``def`` (an LLM read in live)."""
    conn = store.get_connection()
    try:
        _require_project(conn, project_id)
        eos = bench.get_eos(conn, project_id)
        records = bench.variance_records(conn, project_id)
    finally:
        conn.close()
    narrative = (eos or {}).get("narrative", "").strip()
    if not narrative:
        return VarianceReasonSuggestions(project_id=project_id, eos_attached=bool(eos), candidates=[])
    candidates = extract_reason_candidates(
        narrative, records, demo_fixture=EOS_REASON_FIXTURE if demo_mode() else None,
    )
    return VarianceReasonSuggestions(
        project_id=project_id, eos_attached=True,
        candidates=[ReasonCandidate(**c) for c in candidates],
    )


@app.post("/benchmark/{project_id}/variance/{record_id}/reason", response_model=VarianceRecord)
def post_variance_reason(project_id: int, record_id: int, req: ReasonRequest) -> VarianceRecord:
    """Set a variance record's reason — the human's code (validated against the ten-code
    vocabulary) is required. The candidate may come from the EOS narrative
    (``/variance/reason-suggestions``) or a deterministic hint, with its snippet passed as the
    note; either way this write is the SOLE writer and requires the human's confirmed code."""
    conn = store.get_connection()
    try:
        _require_project(conn, project_id)
        try:
            updated = bench.set_reason(
                conn, project_id, record_id, reason_code=req.reason_code, note=req.note, tagged_by=req.tagged_by,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail=f"No variance record {record_id} in project {project_id}.")
        return _variance_response([updated])[0]
    finally:
        conn.close()


# ===========================================================================
# Routing gate (Phase 1) — self-perform (left) vs sublet (right), per package.
#
# After ingest splits the tender, /route/analyze computes the Layer-1 coverage
# signal per package and drafts an AI recommendation (suggestion only, with a
# deterministic fallback), persisting the proposal with chosen_route null.
# /route/confirm is the Layer-4 gate — the only writer of chosen_route — and
# returns the sublet packages (for the existing shortlist path) and the
# self-perform packages (for the Phase-3 estimator).
# ===========================================================================
@app.post("/route/analyze", response_model=RouteProposal)
def post_route_analyze(req: AnalyzeRequest) -> RouteProposal:
    """Recommend a route per package (advisory) and persist the proposal."""
    run_ref = req.run_ref.strip() or tender_slug(req.scope.project_name)

    # The routable unit is the SECTION: a many-section package (GI=343) auto-splits into
    # per-section sub-packages (package_key trade:SECTION); a focused package stays whole.
    units = route_units(req.scope)

    conn = store.get_connection()
    try:
        packages = [
            {
                "package_key": u["package_key"], "trade": u["trade"], "scope_summary": u["scope_summary"],
                "signals": package_signal(conn, u["trade"], u["scope_summary"]),
            }
            for u in units
        ]
    finally:
        conn.close()

    recommended = recommend_routes(
        packages, demo_fixture=ROUTE_SUGGESTIONS_FIXTURE if demo_mode() else None,
    )

    notes: list[str] = []
    conn = store.get_connection()
    try:
        # Read the losers BEFORE the write, while they still exist. A confirmed route for a key
        # the new proposal still carries survives (write_proposal); one whose package no longer
        # exists cannot, and the operator has to be told which rather than discovering it as an
        # empty sourcing screen.
        orphaned = routing.orphaned_decisions(
            conn, run_ref, {p["package_key"] for p in recommended})
        if orphaned:
            notes.append(
                f"{len(orphaned)} confirmed route(s) no longer apply after this re-analysis "
                f"({', '.join(orphaned)}) — the packages they named are not in the new proposal. "
                f"Confirm the routing again for the packages that replaced them."
            )
        saved = routing.write_proposal(conn, run_ref, recommended)
        # Record the run as a unified project (Phase 4) — the identity that carries this
        # tender through the tracks. Thin umbrella, no cost data.
        uproject.get_or_create(conn, run_ref, name=req.scope.project_name,
                               provenance=("demo" if demo_mode() else "live"))
    finally:
        conn.close()
    # The section code/title ride back on the response (persisted identity is the package_key).
    section = {u["package_key"]: u["section"] for u in units}
    section_title = {u["package_key"]: u["section_title"] for u in units}
    return RouteProposal(run_ref=run_ref, notes=notes, packages=[
        RoutePackage(**r, section=section.get(r["package_key"]), section_title=section_title.get(r["package_key"], ""))
        for r in saved
    ])


@app.post("/route/confirm", response_model=RouteDecisionResult)
def post_route_confirm(req: ConfirmRoutesRequest) -> RouteDecisionResult:
    """The Layer-4 gate: record the human's route decisions (the sole writer of chosen_route)
    and return the sublet / self-perform splits. Auto-link on route (P4b): when the scope is
    supplied, each self-perform package seeds its estimate (idempotent) and the run is recorded
    as a unified project — so confirming lands the person in the right track (sourcing) or the
    left track (estimator) per package."""
    for d in req.decisions:
        if d.chosen_route not in ROUTES:
            raise HTTPException(status_code=400, detail=f"unknown route {d.chosen_route!r} (use one of {ROUTES})")
    conn = store.get_connection()
    try:
        saved = routing.confirm_decisions(
            conn, req.run_ref, {d.package_key: d.chosen_route for d in req.decisions}, decided_by=req.decided_by,
        )
        packages = [RoutePackage(**r) for r in saved]
        self_perform = [p.package_key for p in packages if p.chosen_route == SELF_PERFORM]
        sublet = [p.package_key for p in packages if p.chosen_route == SUBLET]
        estimate_ids: dict[str, int] = {}
        if req.scope is not None:
            uproject.get_or_create(conn, req.run_ref, name=req.scope.project_name,
                                   provenance=("demo" if demo_mode() else "live"))
            # Seed one estimate per self-perform unit — a section sub-package seeds its own
            # estimate (name = tender — section title), keyed by package_key so two sections
            # of one trade never collide. route_units is deterministic, so the keys match
            # exactly what /route/analyze proposed.
            units_by_key = {u["package_key"]: u for u in route_units(req.scope)}
            for key in self_perform:
                u = units_by_key.get(key)
                if u is not None:
                    label = f"{req.scope.project_name} — {u['section_title'] or u['section']}" if u.get("section") else ""
                    estimate_ids[key] = _seed_estimate(
                        conn, u["package"], run_ref=req.run_ref, project_name=req.scope.project_name,
                        package_key=key, label=label,
                    )["id"]
    finally:
        conn.close()
    return RouteDecisionResult(
        run_ref=req.run_ref, packages=packages, sublet_packages=sublet,
        self_perform_packages=self_perform, estimate_ids=estimate_ids,
    )


# ===========================================================================
# Estimator (Phase 3) — the LEFT track. Our own priced tender for a self-perform
# package. A DRAFT surface, separate from the confirmed benchmark corpus; the human
# prices every line and owns the offer. Seeded from a routed self-perform package
# (/estimate/from-package) or opened manually. One endpoint per step — no monolith.
# ===========================================================================
def _require_estimate(conn, estimate_id: int) -> dict:
    project = est.get_project(conn, estimate_id)
    if project is None:
        raise HTTPException(status_code=404, detail=f"No estimate {estimate_id}.")
    return project


@app.post("/estimate/projects", response_model=EstimateProject)
def post_estimate_project(req: EstimateProjectCreate) -> EstimateProject:
    conn = store.get_connection()
    try:
        return EstimateProject(**est.create_project(
            conn, name=req.name, trade=req.trade, client=req.client,
            contract_ref=req.contract_ref, notes=req.notes, source="manual",
        ))
    finally:
        conn.close()


@app.get("/estimate/projects", response_model=list[EstimateProject])
def get_estimate_projects() -> list[EstimateProject]:
    conn = store.get_connection()
    try:
        return [EstimateProject(**p) for p in est.list_projects(conn)]
    finally:
        conn.close()


@app.get("/estimate/projects/{estimate_id}", response_model=EstimateProject)
def get_estimate_project(estimate_id: int) -> EstimateProject:
    conn = store.get_connection()
    try:
        return EstimateProject(**_require_estimate(conn, estimate_id))
    finally:
        conn.close()


@app.patch("/estimate/projects/{estimate_id}", response_model=EstimateProject)
def patch_estimate_project(estimate_id: int, req: EstimateProjectUpdate) -> EstimateProject:
    """Update estimate fields; ``status='closed'`` closes it (stamps closed_at)."""
    conn = store.get_connection()
    try:
        _require_estimate(conn, estimate_id)
        try:
            updated = est.update_project(conn, estimate_id, req.model_dump(exclude_none=True))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return EstimateProject(**updated)
    finally:
        conn.close()


def _seed_estimate(conn, pkg, *, run_ref: str = "", project_name: str = "", client: str = "",
                   contract_ref: str = "", package_key: str | None = None, label: str = "") -> dict:
    """Seed (or return the existing) estimate for a self-perform package — its SoR items
    become the initial unpriced lines. Idempotent per (run_ref, package_key); the trade is
    canonicalised against the taxonomy (Layer 1). ``package_key`` (default = the trade)
    distinguishes per-section sub-packages of one trade; ``label`` overrides the estimate
    name (tender — section title). Shared by /estimate/from-package and the route-confirm
    auto-link (P4b)."""
    from rules_engine.taxonomy import normalize as normalize_trade  # Layer 1; local import keeps the graph flat

    trade = normalize_trade(pkg.trade) or pkg.trade
    pkey = package_key or pkg.trade
    existing = est.find_by_route(conn, run_ref, pkey) if run_ref else None
    if existing is not None:
        return existing
    name = (label or (f"{project_name} — {trade}" if project_name else trade)).strip(" —") or trade or "Estimate"
    project = est.create_project(
        conn, name=name, trade=trade, client=client, contract_ref=contract_ref,
        source=("routing" if run_ref else "from-package"), run_ref=run_ref, package_key=pkey,
        scope_of_works=pkg.scope_summary or "",
    )
    items = [{
        "item_ref": it.item_ref, "description": it.description or "", "unit": it.unit or "",
        "qty": it.qty, "rate": None, "section": trade,
    } for it in pkg.sor_items]
    if items:
        est.replace_items(conn, project["id"], items, source="scope-link")
    return est.get_project(conn, project["id"])


@app.post("/estimate/from-package", response_model=EstimateProject)
def post_estimate_from_package(req: FromPackageRequest) -> EstimateProject:
    """Seed an estimate from a routed self-perform package (or any TradeWorkPackage). The
    package's SoR items become the initial (unpriced) estimate lines — the human prices.
    Idempotent per (run_ref, package_key): a routed package opens one estimate, not a new one
    per click."""
    conn = store.get_connection()
    try:
        return EstimateProject(**_seed_estimate(
            conn, req.package, run_ref=req.run_ref, project_name=req.project_name,
            client=req.client, contract_ref=req.contract_ref,
        ))
    finally:
        conn.close()


@app.post("/estimate/{estimate_id}/draft", response_model=EstimateDraftResult)
def post_estimate_draft(estimate_id: int) -> EstimateDraftResult:
    """Draft the scope-of-works + a candidate item skeleton (Layer-2 assist, purpose
    ``estimate-draft``) from the estimate's trade + scope + current items. Refreshes the
    scope narrative and adds any commonly-needed items not already present — unpriced and
    unquantified (the person prices and quantifies). Never invents a quantity or a rate.
    DEMO reads the baked fixture; a deterministic fallback keeps the scope from the summary.
    Sync ``def`` (an LLM read in live)."""
    conn = store.get_connection()
    try:
        project = _require_estimate(conn, estimate_id)
        existing_refs = [i["item_ref"] for i in est.items_for(conn, estimate_id)]
        draft = draft_estimate(
            project["trade"], project["scope_of_works"], existing_refs,
            demo_fixture=ESTIMATE_DRAFT_FIXTURE if demo_mode() else None,
        )
        est.update_project(conn, estimate_id, {"scope_of_works": draft["scope_of_works"]})
        if draft["additional_items"]:
            est.add_items(conn, estimate_id, [{
                "item_ref": it["item_ref"], "description": it["description"], "unit": it["unit"],
                "qty": None, "rate": None, "section": draft["trade"],
            } for it in draft["additional_items"]], source="estimate-draft")
        return EstimateDraftResult(
            estimate=EstimateProject(**est.get_project(conn, estimate_id)),
            scope_of_works=draft["scope_of_works"],
            added_item_refs=[it["item_ref"] for it in draft["additional_items"]],
            trade_mapped=draft["trade_mapped"],
        )
    finally:
        conn.close()


@app.post("/estimate/{estimate_id}/check", response_model=EstimateCheckResult)
def post_estimate_check(estimate_id: int, req: EstimateCheckRequest) -> EstimateCheckResult:
    """Error / omission check (Phase 3) — reports, never auto-fixes. Layer-1 deterministic
    checks against the supplied tender requirements (omissions, unit mismatches, unpriced
    lines), the corpus-gated ``rubric_items`` (empty until an archive fills it), and a Layer-2
    read of the scope-of-works for scope gaps. DEMO reads the baked fixture. Sync ``def``."""
    conn = store.get_connection()
    try:
        project = _require_estimate(conn, estimate_id)
        items = est.items_for(conn, estimate_id)
        rubric = bench.rubric_items_for_trade(conn, project["trade"])
    finally:
        conn.close()
    result = check_estimate(
        items, [t.model_dump() for t in req.tender], rubric, project["scope_of_works"],
        demo_fixture=ESTIMATE_CHECK_FIXTURE if demo_mode() else None,
    )
    return EstimateCheckResult(
        estimate_id=estimate_id, tender_checked=result["tender_checked"], rubric_size=result["rubric_size"],
        findings=[EstimateFinding(**f) for f in result["findings"]],
    )


@app.get("/estimate/{estimate_id}/rate-suggestions", response_model=RateSuggestions)
def get_estimate_rate_suggestions(estimate_id: int) -> RateSuggestions:
    """Rate precedent per line from the benchmark corpus (Phase 3, corpus-gated). Tier-1 exact
    ``item_ref`` + Tier-2 embedding retrieval over the confirmed tender/variance archive; each
    precedent carries the historical rate band and any rate warnings (reason codes under which
    the ref historically moved on rate). ``corpus_empty=true`` is the honest live pre-archive
    state — no rate is ever fabricated. Deterministic (no LLM); the person prices."""
    conn = store.get_connection()
    try:
        _require_estimate(conn, estimate_id)
        items = est.items_for(conn, estimate_id)
        corpus = bench.corpus_rate_rows(conn)
    finally:
        conn.close()
    result = suggest_rates(items, corpus)
    return RateSuggestions(
        estimate_id=estimate_id, corpus_empty=result["corpus_empty"], corpus_size=result["corpus_size"],
        suggestions=[RatePrecedent(**s) for s in result["suggestions"]],
    )


@app.post("/estimate/{estimate_id}/to-benchmark", response_model=ToBenchmarkResult)
def post_estimate_to_benchmark(estimate_id: int) -> ToBenchmarkResult:
    """Capture an awarded estimate as a benchmark tender snapshot (Phase 4c — the compounding
    loop). Creates (or reuses) a benchmark project and copies the estimate's priced lines into
    its tender_items, so a self-performed job also feeds the benchmark corpus on completion.
    Idempotent for a routed estimate via its run_ref (re-capture reuses the linked benchmark
    project). Marks the estimate 'awarded'. The benchmark project's provenance follows the mode
    (demo captures never count in the live summary)."""
    conn = store.get_connection()
    try:
        estimate = _require_estimate(conn, estimate_id)
        pid = None
        if estimate["run_ref"]:
            up = uproject.get_or_create(conn, estimate["run_ref"], name=estimate["name"])
            if up["benchmark_project_id"] and bench.get_project(conn, up["benchmark_project_id"]):
                pid = up["benchmark_project_id"]
        if pid is None:
            created = bench.create_project(
                conn, name=estimate["name"], trade=estimate["trade"], client=estimate["client"],
                contract_ref=estimate["contract_ref"], source="estimate",
                provenance=("demo" if demo_mode() else "live"),
                notes=f"Captured from estimate #{estimate_id} (self-perform).",
            )
            pid = created["id"]
            if estimate["run_ref"]:
                uproject.link_benchmark(conn, estimate["run_ref"], pid)
        items = [{
            "item_ref": it["item_ref"], "description": it["description"], "unit": it["unit"],
            "qty": it["qty"], "rate": it["rate"], "amount": it["amount"], "section": it["section"],
        } for it in est.items_for(conn, estimate_id)]
        written = bench.replace_tender_items(conn, pid, items, source="estimate", source_doc=estimate["name"])
        est.update_project(conn, estimate_id, {"status": "awarded"})
        updated = est.get_project(conn, estimate_id)
    finally:
        conn.close()
    return ToBenchmarkResult(estimate=EstimateProject(**updated), benchmark_project_id=pid, tender_item_count=len(written))


@app.post("/estimate/{estimate_id}/letter", response_model=LetterOfOffer)
def post_estimate_letter(estimate_id: int) -> LetterOfOffer:
    """Draft a letter of offer (Layer-2 assist, purpose ``letter-of-offer``) — a covering body,
    inclusions, exclusions, and assumptions from the estimate's scope + priced schedule. The
    person owns and issues the final letter; nothing here invents a total or a rate. DEMO reads
    the baked fixture; a deterministic fallback keeps a usable letter. Sync ``def``."""
    conn = store.get_connection()
    try:
        project = _require_estimate(conn, estimate_id)
        items = est.items_for(conn, estimate_id)
    finally:
        conn.close()
    return LetterOfOffer(**draft_letter(project, items, demo_fixture=LETTER_FIXTURE if demo_mode() else None))


@app.get("/estimate/{estimate_id}/items", response_model=list[EstimateItem])
def get_estimate_items(estimate_id: int) -> list[EstimateItem]:
    conn = store.get_connection()
    try:
        _require_estimate(conn, estimate_id)
        return [EstimateItem(**it) for it in est.items_for(conn, estimate_id)]
    finally:
        conn.close()


@app.post("/estimate/{estimate_id}/items", response_model=list[EstimateItem])
def post_estimate_items(estimate_id: int, req: EstimateItemsRequest) -> list[EstimateItem]:
    """Append item lines to the estimate (manual add). Rows with no item_ref are skipped."""
    conn = store.get_connection()
    try:
        _require_estimate(conn, estimate_id)
        written = est.add_items(conn, estimate_id, [i.model_dump() for i in req.items], source="manual")
        return [EstimateItem(**it) for it in written]
    finally:
        conn.close()


@app.patch("/estimate/{estimate_id}/items/{item_id}", response_model=EstimateItem)
def patch_estimate_item(estimate_id: int, item_id: int, req: EstimateItemUpdate) -> EstimateItem:
    """Edit one line — the human prices (qty / rate / description / unit / section). The
    computable amount is recomputed; nothing is ever fabricated for a rate-only line."""
    conn = store.get_connection()
    try:
        _require_estimate(conn, estimate_id)
        updated = est.update_item(conn, estimate_id, item_id, req.model_dump(exclude_none=True))
        if updated is None:
            raise HTTPException(status_code=404, detail=f"No item {item_id} in estimate {estimate_id}.")
        return EstimateItem(**updated)
    finally:
        conn.close()


@app.delete("/estimate/{estimate_id}/items/{item_id}")
def delete_estimate_item(estimate_id: int, item_id: int) -> dict:
    conn = store.get_connection()
    try:
        _require_estimate(conn, estimate_id)
        if not est.delete_item(conn, estimate_id, item_id):
            raise HTTPException(status_code=404, detail=f"No item {item_id} in estimate {estimate_id}.")
        return {"deleted": item_id}
    finally:
        conn.close()


# ===========================================================================
# Unified project (Phase 4) — the run_ref-keyed spine that ties a tender across the
# tracks: routing decisions (left/right), the left-track estimates, and the benchmark
# link. A read-model assembled from the existing tables; it holds no cost data of its own.
# ===========================================================================
def _dashboard(conn, run_ref: str) -> ProjectDashboard:
    up = uproject.get_or_create(conn, run_ref)
    routes = routing.read_proposal(conn, run_ref)
    estimates = est.list_by_run(conn, run_ref)
    est_by_pkg: dict = {}
    for e in estimates:
        est_by_pkg.setdefault(e["package_key"], e)
    packages = []
    for r in routes:
        chosen = r["chosen_route"]
        track = "left" if chosen == SELF_PERFORM else "right" if chosen == SUBLET else "undecided"
        e = est_by_pkg.get(r["package_key"])
        packages.append(DashboardPackage(
            package_key=r["package_key"], trade=r["trade"], scope_summary=r["scope_summary"],
            recommended_route=r["recommended_route"], chosen_route=chosen, track=track,
            estimate_id=(e["id"] if e else None), decided_by=r["decided_by"],
        ))
    return ProjectDashboard(
        run_ref=run_ref, name=up["name"], provenance=up["provenance"], packages=packages,
        estimates=[EstimateProject(**e) for e in estimates], benchmark_project_id=up["benchmark_project_id"],
    )


@app.get("/project", response_model=list[ProjectSummary])
def get_unified_projects() -> list[ProjectSummary]:
    """Every unified project (analysis run) with its track split — the dashboard list."""
    conn = store.get_connection()
    try:
        out = []
        for up in uproject.list_projects(conn):
            routes = routing.read_proposal(conn, up["run_ref"])
            estimates = est.list_by_run(conn, up["run_ref"])
            out.append(ProjectSummary(
                run_ref=up["run_ref"], name=up["name"], provenance=up["provenance"],
                package_count=len(routes),
                self_perform_count=sum(1 for r in routes if r["chosen_route"] == SELF_PERFORM),
                sublet_count=sum(1 for r in routes if r["chosen_route"] == SUBLET),
                estimate_count=len(estimates), benchmark_project_id=up["benchmark_project_id"],
            ))
        return out
    finally:
        conn.close()


@app.get("/project/{run_ref}", response_model=ProjectDashboard)
def get_unified_project(run_ref: str) -> ProjectDashboard:
    """One project's dashboard: its packages (each track + status), the left-track estimates,
    and the benchmark link. Assembled from routing + estimates keyed by run_ref."""
    conn = store.get_connection()
    try:
        return _dashboard(conn, run_ref)
    finally:
        conn.close()
