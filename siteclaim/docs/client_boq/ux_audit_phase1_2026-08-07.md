# SiteSource UX Audit: Phase 1

**Audited:** 7 August 2026

**Product surface:** `http://localhost:5173/#/tender`

**Worked tender:** ND 2025 04 San Tin Technopole

**Viewport:** 1280 × 720 desktop

**Scope:** Audit only. No tender verdict, dispatch, award, or application code was changed.

## Executive assessment

SiteSource already has the right product idea: evidence should stay beside a decision, machine work should remain attributable, and a blocked step should explain itself. The Register, document viewer, background-job strip, and levelling model show that idea working well.

The main usability problem is not density by itself. It is that **the interface sometimes says a decision is safe, complete, or recorded when the underlying state does not support that claim**. Dispatch can understate a real send action, Award says “recorded” while keeping the verdict only in React memory, server failures can turn into ordinary “not run” states, and authorship colours are inverted on two core screens. Those are trust defects, so they should be fixed before a visual redesign makes the same states more persuasive.

The current flow also exposes the machinery the brief wants to hide. An estimator faces eight peer tender tabs, three Route stages, four Sourcing steps, two Price engines, and several admin destinations. The new Bid / no-bid decision is absent. The five human moments score **8/20 overall** in the test at the end of this audit.

The right next move is therefore:

1. Stabilise decision truth, persistence, transport, and authorship.
2. Establish one shared workflow-state model that distinguishes `loading`, `not_run`, `blocked`, `ready`, `error`, and `complete`.
3. Redesign the shell around the five human decisions, while leaving the evidence and human gates intact.

## Method and evidence boundary

The audit combined two sources of evidence:

- A browser walkthrough of the running app, including the tender desk, all tender tabs, all Sourcing steps, persistent desk screens, overlays, blocked paths, and a real backend-loss state.
- A read-only trace of the React/TypeScript components, state transitions, API calls, and relevant FastAPI endpoints.

The first running backend was processing 206 document parts. It exited during the walkthrough. That exposed an important real state: the shell raised `Failed to fetch`, Site stayed on “Reading the take-off…”, and Route/Sourcing converted missing reads into ordinary empty or blocked states. I then restarted the documented offline DEMO backend to finish the read-only inventory. I did not run reviews, confirm gates, send enquiries, level returns, or award a firm.

Screenshot IDs below refer to the browser captures attached to this Codex task. They are evidence references, not repository files.

| Ref | Capture |
|---|---|
| S01 | Tender desk and the San Tin tender card |
| S02 | Documents: three-pane binder, manifest, part card, rendered page |
| S03 | Register: not-run arrival state |
| S04 | Scope: blocked on Register |
| S05 | Site: persistent loading plus global fetch failure |
| S06 | Route: false empty state after the backend failure |
| S07 | Sourcing: false “waits on route” state after the backend failure |
| S08 | Price: Costing/Estimate split and repeated no-BQ messages |
| S09 | Offer: waits on price; selected tab is outside the visible strip |
| S10 | Route: bill selection consumes the first viewport before the real route decision |
| S11 | Sourcing Shortlist |
| S12 | Dispatch: stale document index with the review action still enabled |
| S13 | Enquiry approval modal |
| S14 | Level & compare: runnable empty state |
| S16 | Criteria library |
| S17 | Pricing & rates |
| S18 | Outputs & norms |
| S19 | AI model settings |
| S20 | Subcontractor register |
| S21 | Benchmarks empty state |
| S22 | Projects summary |
| S23 | Team & access |
| S24 | Letter templates placeholder; Standard positions and Audit log use the same pattern |
| S25 | Clients placeholder |
| S26 | Archived empty state |
| S27 | Awaiting client empty state |
| S28 | Command search for “route” returns no navigation result |
| S29 | Attribution picker |

## 1. Current information architecture

```text
Global bar
├─ Sidebar toggle
├─ Current-tab rail toggle
├─ Search
├─ Back / forward
├─ Current screen or tender
├─ DEMO / job / error strips
└─ Current profile

Left desk
├─ + New tender
├─ WORK
│  ├─ Tender desk
│  ├─ Archived
│  └─ Awaiting client
├─ CUSTOMISE
│  ├─ Criteria library
│  ├─ Pricing & rates
│  ├─ Outputs & norms
│  ├─ AI model
│  ├─ Letter templates [placeholder]
│  └─ Standard positions [placeholder]
├─ MANAGE
│  ├─ Subcontractors
│  ├─ Benchmarks
│  └─ Projects
├─ ORGANISATION
│  ├─ Team & access
│  ├─ Clients [placeholder]
│  └─ Audit log [placeholder]
└─ Current named profile

Tender
├─ Documents
├─ Register
│  ├─ RFI panel
│  └─ Addendum history panel
├─ Scope
├─ Site                         [costing-owned]
│  ├─ Schedule
│  ├─ Holes
│  └─ Groups
├─ Route
│  ├─ Confirm priced bill
│  ├─ Split bill into packages
│  └─ Confirm self-perform / sublet
├─ Sourcing
│  ├─ Shortlist
│  ├─ Dispatch
│  ├─ Level & compare
│  └─ Award
├─ Price                        [costing-owned]
│  ├─ Costing
│  └─ Estimate (old)
└─ Offer
```

Source: `frontend/src/client_boq/nav/NavSidebar.tsx:38-67`, `frontend/src/client_boq/chrome.tsx:11-36`, `frontend/src/client_boq/tabs/Sourcing.tsx:45-52`.

Every tender tab remains clickable. This is a good choice because a blocked page can explain itself. The weakness is that eight peers still read as eight user steps, and the nested stages have no durable deep links or browser history. Reloading Sourcing always returns to Shortlist.

## 2. Screen inventory

### Tender flow

| Surface | Purpose and audience | What the current screen communicates | Evidence |
|---|---|---|---|
| Tender desk | Triage tenders by owner, closing date, blocked state, and next decision. Estimator or procurement lead. | Good shelf metaphor and tailored empty states. The San Tin card had 206 parts, no close date, a Register gate message, and no clear owner after `wen` was selected. `Mine` therefore showed 0. | S01, S26, S27 |
| Documents | Confirm what arrived, how it was split, and which source page supports each interpretation. Estimator/document reviewer. | The evidence workspace is strong, but 206 parts plus three independent panes create heavy scroll and horizontal overflow. The screen mixes manifest approval, part interpretation, page reading, and bill choice. | S02 |
| Register | Review departures, citations, negotiated positions, and human verdicts. Contract reviewer/estimator. | Best current decision screen. The not-run arrival is clear. In the full state, failed citations prevent confirmation and page proof is adjacent. The gate can still close with undecided findings. | S03; source trace |
| Scope | Turn confirmed register positions into the priced scope. Estimator/contracts lead. | The blocked message explains the dependency, but gives no direct action back to Register. Loading and an empty scope are not distinct. | S04 |
| Site | Review take-off stations, holes, and groups. Costing engineer. | Correctly outside sourcing logic, but placed as a peer lifecycle step. A failed schedule request leaves the page saying “Reading the take-off…” indefinitely. | S05 |
| Route | Confirm the bill, create packages, and decide self-perform versus sublet. Estimator/procurement lead. | The real human decision is stage 3, below a long eight-document bill picker and split machinery. The top strip could say Done while an error version said no parts existed. | S06, S10 |
| Sourcing: Shortlist | Screen firms and choose enquiry recipients. Procurement lead. | Public-register provenance is valuable, but 24 nearly identical unassessed rows dominate the page. “Top pick” can mean alphabetical-first when there is no closeout evidence. | S11 |
| Sourcing: Dispatch | Verify recipients, drafts, and attachment set before an enquiry leaves. Procurement lead. | A stale index warned that 168 of 171 documents were indexed, yet `Review & edit enquiries` stayed enabled. The final modal showed two selected firms while its action said it would write three enquiries. | S12, S13 |
| Sourcing: Level & compare | Normalize returns, expose arithmetic corrections, gaps, exclusions, and stale comparisons. Estimator/procurement lead. | The detailed component is one of the strongest evidence models in the product, but the observed arrival offered `Level the returns` with no dispatched or returned context. The live data path cannot currently rehydrate a comparison reliably. | S14; source trace |
| Sourcing: Award | Compare deterministic rank and model rationale, then record the human award. Procurement lead. | The blocked message says it waits on levelling. The complete-state UI is semantically clear, but an award or skip lives only in component memory despite being labelled “recorded.” | DOM Award-01; source trace |
| Price: Costing | Price the client's bill. Costing estimator. | Explicitly says it needs no gate, while the top Price status says it waits on Scope. The empty page repeated “No bill of quantities” twice. | S08 |
| Price: Estimate (old) | Retiring schedule-based estimate. Costing estimator. | A second engine inside the same user-facing step increases conceptual load and exposes implementation history. | S08 |
| Offer | Inspect the generated letter and provenance of its sections. Estimator/commercial lead. | Blocked copy is clear, but horizontal tab overflow left the selected Offer tab outside the visible strip. | S09 |

### Desk, configuration, and shared surfaces

| Surface | Purpose and audience | Audit note | Evidence |
|---|---|---|---|
| Criteria library | Maintain acceptable contract positions and deterministic thresholds. Contracts/commercial admin. | Strong distinction between editable positions and read-only code rules. The seeded content references Australian concepts such as SOPA, WHS, “Principal,” and a Civil Liability Act in a Hong Kong product. | S16 |
| Pricing & rates | Maintain rates used by future estimates. Estimating admin. | Dense but orderly; mono is used effectively for IDs and figures. No tailored zero-rate-book state. | S17 |
| Outputs & norms | Maintain company productivity and resource assumptions. Costing admin. | Clear explanation that changes affect future estimates only. This is a good quiet desk surface. | S18 |
| AI model / company details | Select providers/models and letterhead data. Technical/commercial admin. | Clear DEMO caveat. Elsewhere, model-authored content is still hard-coded as `CLAUDE`, so this setting can make displayed provenance false. | S19 |
| Letter templates | Intended template administration. | Honest placeholder, but it occupies permanent navigation like a working tool. | S24 |
| Standard positions | Intended house-position administration. | Honest placeholder; points back to Criteria. Same prominence problem as Letter templates. | S24 pattern |
| Subcontractors | Search 1,407 registered firms and inspect public risk evidence. Procurement lead. | Strong product asset and provenance story. Some closed drawers remain mounted with focusable controls. | S20 |
| Benchmarks | Compare tender and outturn, then confirm item matches. Commercial analyst. | Sound future workflow and a tailored empty state. | S21 |
| Projects | Cross-track status summary. Operations/estimating lead. | The observed row said 8 packages but 0 self-perform and 0 sublet while Route said 5 and 3. | S22 |
| Team & access | Choose named attribution profiles. | The copy correctly admits there is no authentication and anyone can assume any name. The label “access” still overstates the control provided. | S23, S29 |
| Clients | Intended client register. | Honest placeholder in permanent navigation. | S25 |
| Audit log | Intended cross-tender decision timeline. | Honest placeholder. Its absence matters because accountability is a core product promise. | S24 pattern |
| Archived / Awaiting client | Filtered tender shelves. | Clear, specific empty states. | S26, S27 |
| Command search | Search tenders, team, criteria, and intended open-set parts. | Searching `route` returned nothing. It is not a help/tour or navigation search, and open-set parts are always passed as `null`. | S28 |
| Profile picker | Select who receives attribution. | Plain and honest, but attribution is not authentication; later APIs still discard or replace the chosen person. | S29 |

## 3. Interaction and state inventory

| Surface | Primary action | Secondary actions | Empty / loading / error / gate | Authorship and decision clarity |
|---|---|---|---|---|
| Tender desk | Open the tender needing a decision | Start tender, upload folder, filter, sort, confirm close date | Tailored archived/awaiting states; desk failures can become an empty list | Owner is visible, but the observed tender remained unowned after profile selection |
| Documents | Approve manifest | Re-split, edit bounds, reopen, interpret/retry part, choose bill, download ZIP | No ingest, no parts, unread, uninterpreted, coverage gaps | **Incorrect in part cards:** AI uses navy and USER uses brass |
| Register | Give row verdicts, then close register | Filter, sort, prove citation, edit position, query client | Not run, running, manifest wait, citation failure, omission/mismatch warnings | Best implementation of rule/model/failed-check origin; stored decider is not rendered and UI says “you” |
| Scope | Approve frozen scope | Map/unmap, edit, accept model fallbacks | Waits on Register, not drafted, empty, active fallback, locked | **Incorrect:** AI/user colour inversion repeats here |
| Site | Save human site classifications/groups | Review schedule, holes, bounds | Loading, no take-off, unassigned holes, no groups; failure can remain loading forever | Named station classification is preserved well |
| Route | Confirm self-perform/sublet | Confirm bill, run split, re-propose, inspect evidence | Loading, no bill, no parts, split running, stale proposal, open-query warning | Model, rule, and human records exist, but proposed selections look already decided and persisted actor becomes `operator` |
| Shortlist | Confirm which firms should receive an enquiry | Screen again, focus package, inspect evidence | Waits on Route, no sublet packages, no shortlist, no closeout evidence | No explicit shortlist gate; the top clean firm is preselected and toggles persist immediately |
| Dispatch | Approve what will go to whom | Edit text, alter firm selection, review package documents | No selection, plan loading/error, missing/stale index, compose failure, partial transport result | Generated draft lacks brass authorship; final action can send real email despite “prepare/write” copy |
| Level | Recompute levelled comparison | Upload/replace/withdraw reply, inspect history, download | No dispatch, awaiting reply, no active reply, stale comparison, misdirected return, upload errors | Strong rule authorship; live hydration/data handoff is incomplete |
| Award | Record award/override/skip | Inspect recommendation and ranking | Waits on levelling, no valid return, zero coverage excluded | Display roles are strong; verdict is not persisted |
| Price | Price bill or run old estimate | Import bill, adjust rates/assumptions, download | Loading, no bill, provisional/unpriced flags, waits on gates | Deterministic checks are visible; outer status contradicts default Costing |
| Offer | Review generated offer | Toggle view, copy, download schedules | Waits on price, loading, no letter, placeholder company | Strong separation of model prose, deterministic figures, and confirmed register terms |

### Gate reality

The shared frontend gate type contains only `manifest`, `review`, and `scope`. Later status is inferred from whether some data happens to exist.

| Human gate promised by the brief | Current reality |
|---|---|
| Manifest | Persisted first-class gate |
| Register | Persisted first-class gate; can close with undecided rows |
| Scope | Persisted first-class gate; model fallbacks genuinely block it |
| Route | Persisted decision, but not in shared gate state; selected actor is not sent |
| Shortlist | Selection persists immediately; no distinct confirm moment; empty selection does not round-trip reliably |
| Specification map | Backend human gate exists but frontend does not expose it |
| Dispatch | No durable completed-gate state; copy understates a possible SMTP send |
| Award | UI-only state; disappears on reload |

Source: `frontend/src/client_boq/types.ts:7-11`, `frontend/src/client_boq/api.ts:602-708`, `backend/bridge/router.py:294-356`.

## 4. Ranked friction log

### P0: trust and irreversible-action defects

#### 1. Dispatch understates what its final action can do

The modal says confirming “prepares” or “writes” enquiries in an outbox. The frontend calls Dispatch with `send: true`; the live backend can call `send_bundles`, which performs SMTP when configured. An estimator cannot tell whether the button creates a reviewable draft or sends an external email. This is the highest-risk defect because it concerns an irreversible external action.

**Observed compounding issues:** the stale 168/171 document index did not disable review, the modal showed two selected firms while the action said three enquiries, and the generated email included raw `Ground Investigation:2` and a long internal SiteSource reference.

**Evidence:** `tabs/Sourcing.tsx:296-317`, `backend/api.py:1010-1021`, `pipeline/stage_03_dispatch/mailer.py:163-182`; S12-S13.

**Advice:** split this into two explicit actions with separate consequences: `Save reviewed enquiries` and `Send 2 enquiries now`. The send gate must state the actual recipient count, attachment readiness, sender, deadline, transport, and actor/time. It must be disabled by stale index, plan failure, missing spec-map confirmation, or zero recipients.

#### 2. Award claims persistence it does not have

`awards` is local React state. Award, override, and skip only call `setAwards`, yet the UI says the choice is “recorded.” Refreshing loses a legally consequential human verdict.

**Evidence:** `tabs/Sourcing.tsx:168-169,695-702`, `tabs/sourcing/Recommend.tsx:446-455`; there is no award mutation in `api.ts`.

**Advice:** add a persisted award entity with actor, timestamp, winning firm, override rationale, comparison version, and skip reason before using `recorded`.

#### 3. The live levelling data path cannot reliably produce or restore the comparison

Raw replies start as an empty array. Upload returns a levelled result, but the caller discards it and immediately levels the still-empty local array. The backend returns zero sections for empty replies. Reply reads contain metadata, not the line items needed to restore the matrix after a reload.

**Evidence:** `tabs/Sourcing.tsx:150-169,377-408`, `types.ts:1460-1475,1557-1560`, `backend/api.py:1270-1290`.

**Advice:** treat the levelled comparison as a persisted/versioned artifact. Hydrate it by package and comparison version, then award against that exact version.

#### 4. Errors frequently masquerade as legitimate workflow states

Optional reads catch every failure as `null`. During the live failure, Route said no parts existed and Sourcing said it waited on Route even though Documents still showed 206 parts and the top strip said Route was done. Site combined a global `Failed to fetch` banner with an indefinite loading message.

**Evidence:** S05-S07; `App.tsx:740-784`, `tabs/Route.tsx:171-193,325-340`, `tabs/Sourcing.tsx:171-205`, `tabs/Site.tsx:65-83,109-120`.

**Advice:** use an explicit state union. Only an expected 404 may become `not_run`; network, 401/403, 409, and 5xx states must remain distinct and actionable.

#### 5. The authorship triad is contradicted by core screens

Documents and Scope render AI with navy and USER with brass, reversing the brief's meaning. Route can label the same fallback recommendation both brass `Recommended` and navy `rule-based`. Shared settings allow Anthropic, OpenAI, or DeepSeek, but the authorship component and recommendation copy can still say `CLAUDE`.

**Evidence:** `tabs/Documents.tsx:1004-1022`, `tabs/Scope.tsx:532-550`, `tabs/Route.tsx:589-598`, `ui.tsx:43-47`, `screens/Settings.tsx:190-210`.

**Advice:** centralize all authorship rendering through one typed component. Store origin as `rule | model | human | failed_check`, plus the actual provider/model separately. Never let a screen choose trust colours locally.

#### 6. Named attribution degrades or disappears

Bill and route endpoints expect `confirmed_by` or `decided_by`, but the frontend sends neither, so decisions default to the literal `operator`. Register storage has a `decided_by`, but the frontend type omits it and the UI hard-codes “CONFIRMED BY YOU.” The product's core promise is accountability, so this is not a cosmetic omission.

**Evidence:** `bridge/router.py:21-36,54-60,270-285`, `api.ts:611-669`, `client_boq/router.py:2140-2144`, `Register.tsx:1239-1245`.

**Advice:** make actor identity part of every decision request and response, then display stored actor/time rather than the current profile.

#### 7. Promised human gates are missing from the user flow

There is no explicit Confirm shortlist moment. The backend's specification-map gate is invisible in the frontend. Dispatch has no durable gate record. These gaps mean the UI does not implement the brief's own non-negotiable sequence.

**Evidence:** `tabs/Sourcing.tsx:281-294`, `api.ts:602-708`, `bridge/router.py:294-356`.

**Advice:** add shortlist, spec-map, dispatch, and award to a shared workflow/gate model. Keep each gate inspectable and independently attributable.

#### 8. The default criteria library is not jurisdictionally credible for Hong Kong

The live Criteria screen refers to SOPA, WHS, a “Principal,” and contracting out of a Civil Liability Act. Those are recognizably Australian defaults inside a Hong Kong tender product. Even a perfect layout cannot earn trust with the wrong legal vocabulary.

**Evidence:** S16.

**Advice:** replace or explicitly namespace the library by jurisdiction and contract family. Never silently mix a jurisdictional template into a live review.

### P1: decision-flow and orientation friction

#### 9. Bid / no-bid is absent

There is no route, tab, type, state, actor, rationale, or outcome for the new front-of-funnel decision. Tender outcomes only cover live, submitted, won, and lost.

**Evidence:** `chrome.tsx:11-36`, `types.ts:16-31`.

#### 10. Machine proposals visually arrive as human selections

Route prechecks the proposed bill and fills each self-perform/sublet toggle from the recommendation. Shortlist preselects the top clean firm. The product says AI proposes and a human decides, but a dark checked control reads as already decided.

**Evidence:** `tabs/Route.tsx:173-191,629-643`, `tabs/Sourcing.tsx:231-264`.

**Advice:** use a three-state decision control: `undecided`, `accept proposal`, or `change`. The model's suggestion should sit beside the empty human control, not inside it.

#### 11. Eight top tabs and nested stages expose the engine

The estimator sees eight tender tabs, then three Route stages, four Sourcing steps, and two Price engines. Site is a peer lifecycle step even though it does not gate sourcing. The result is a 14-stage mental model under a thin visual layer.

**Evidence:** IA map; S02, S10-S14.

**Advice:** make the outer navigation the five decisions. Put document interpretation, bill choice, package splitting, Site, and old Estimate in supporting workspaces or evidence drawers.

#### 12. Status is not one source of truth

The strip reported `Route ✓ DONE` and `Sourcing OPEN` while Route and Sourcing showed blocked/empty versions during failure. Price says it waits on Scope while the default Costing screen says it needs no gate. Projects showed 8 packages and 0/0 routes while Route showed 5 self-perform and 3 sublet. Folder cards omit Route and all Sourcing work from progress.

**Evidence:** S06-S09, S22; `chrome.tsx:111-141`, `home/FolderCard.tsx:16-25,82-104`.

#### 13. Consequence + disabledReason is not yet systemic

The codebase has 77 `disabled=` occurrences but only two `disabledReason=` uses. Those two put the reason in a title tooltip rather than replacing the dead action with visible explanation. Important blocked pages often name the dependency but offer no direct route to the unlock action.

**Evidence:** `ui.tsx:222-261`, `tabs/Scope.tsx:290-301`, `tabs/Route.tsx:421-429`.

**Advice:** every blocked action should visibly answer: `Why unavailable?`, `What changes it?`, and `Go there`. Do not rely on hover, especially on disabled controls.

#### 14. Decisions are duplicated

Documents and Route both own priced-bill choice. Shortlist and Dispatch both own firm selection. Duplication makes it unclear which screen is authoritative and whether a later edit invalidates prior work.

**Evidence:** `tabs/Documents.tsx:636-644`, `tabs/Route.tsx:347-435`, `tabs/sourcing/Shortlist.tsx:192-210`, `tabs/sourcing/Dispatch.tsx:534-560`.

#### 15. Search is not guidance

The header has no contextual help. Command search does not navigate to Route or explain it, and App always passes open-set parts as `null`. The avatar's question mark before profile selection can also be mistaken for help.

**Evidence:** S28-S29; `search/CommandSearch.tsx:19-32,72-84`, `App.tsx:639-647`.

#### 16. “Team & access” overstates the product boundary

Anyone can assume any profile, and some decision calls ignore that profile anyway. The page is commendably honest, but “access” suggests permission control that does not exist.

**Evidence:** S23, S29.

### P2: layout, accessibility, and polish

#### 17. Core work does not fit a 1280-pixel desktop

The top strip clips Price and Offer and does not scroll the selected tab into view. Documents has a left rail, manifest/context pane, document viewer, and multiple independent horizontal scrollbars. Shortlist and Dispatch controls clip on the right. Route's bill selector fills the first viewport, leaving the actual route decision below the fold.

**Evidence:** S02, S09-S13.

#### 18. Essential metadata is too small and faint

`cb-faint` is about 2.64:1 against the panel surface, while it is used at 7.5-10px for references and status. The brass focus outline is about 2.5:1 against light surfaces. Both are below common accessibility targets.

**Evidence:** `tokens.css:32,41-42,166-171`.

#### 19. Keyboard and modal behavior is incomplete

Register rows, document cards, and levelling rows are clickable non-controls without keyboard handlers. Modal lacks dialog semantics, focus trap, initial focus, and focus restoration. Closed drawers can leave focusable children mounted. Job/error changes are not consistently announced.

**Evidence:** `Register.tsx:1105-1115`, `Documents.tsx:775-881`, `sourcing/Level.tsx:809-849`, `ui.tsx:711-754,789-827`.

#### 20. The design system already drifts from its own rules

Argument text sometimes uses sans, loading dots stagger, drawers take 300ms rather than the specified 200-220ms, and Dispatch references a missing `bg-cb-bad-soft` token.

**Evidence:** `tokens.css:69-75,95-112`, `ui.tsx:590-600,795-810`, `sourcing/Dispatch.tsx:79-85`.

## 5. What already works and should survive

1. **Register is the reference decision surface.** `IT SAYS`, `WE ACCEPT`, authorship, citation proof, and the verdict control are kept together. A failed citation cannot be confirmed.
2. **Blocked tabs remain inspectable.** Opening a blocked step is better than a disabled dead end. The next design should retain this behavior and add direct unlock actions.
3. **The document viewer preserves evidence.** Page highlights, measured page positions, typed zoom, search, and image-only honesty suit professional review.
4. **Manifest bounds are honest.** Gaps and overlaps are visible, and saving a better split is separate from approving it.
5. **Background jobs describe uncertainty well.** Queued and running are distinct; known progress is determinate; unknown progress is not faked; work survives navigation.
6. **Route's evidence drawer has the right conceptual split.** Recommendation, deterministic signal, and persisted human decision are separate, even though the list control needs refinement.
7. **Levelling uses the right accounting semantics.** Claimed, recomputed, normalized, excluded, missing, and arithmetic-corrected amounts are not collapsed into one false total.
8. **The warm-paper system fits long sessions.** Warm surfaces, quiet borders, tight radii, serif argument text, sans controls, and mono references suit a desk tool.
9. **Admin screens explain consequence.** Rates and norms state that changes affect future runs and do not rewrite prior estimates.
10. **Empty and placeholder states are honest.** Archived, Awaiting client, and not-yet-designed screens do not invent data or functionality.

## 6. The five-decision test

Each moment receives one point for arrival, evidence, human control, and clear next/blocking consequence.

| Decision moment | Arrival | Evidence | Human control | Next / blocked consequence | Score |
|---|---|---|---|---|---:|
| Bid / no-bid | Missing | Missing | Missing | Missing | **0/4** |
| Confirm the pack | Split across Documents and Register | Excellent page and citation proof | Real manifest/register gates | Hand-off is weakened by soft/hard gate mismatch and status drift | **3/4** |
| Confirm what to sublet | Buried as Route stage 3 | Strong package and market rationale | Real persisted decision, but proposals look preselected | Top status and Projects can disagree | **2/4** |
| Send enquiries | Sourcing substep 2 | Drafts and some package evidence are present | Recipient choice is duplicated; spec-map gate is absent | Copy does not reliably distinguish prepare from send | **1.5/4** |
| Level and award | Two more Sourcing substeps | Levelling model is excellent when data exists | Award control is not durable | Live comparison hydration and award persistence are incomplete | **1.5/4** |
| **Total** |  |  |  |  | **8/20** |

## 7. Advice before Phase 2

### First, make these promises true

- Separate draft/save from external send and make the send consequence explicit.
- Persist award, override, and skip with actor/time and comparison version.
- Repair levelling hydration and preserve returned line items across reloads.
- Expose and persist shortlist, specification-map, dispatch, and award gates.
- Pass the selected actor through every decision path and render the stored actor.
- Stop converting arbitrary fetch failures into `not run` or empty states.
- Restore the authorship triad everywhere and remove provider-specific hard-coding.
- Replace the Australian criteria defaults with an explicit Hong Kong library or a jurisdiction selector.

### Then redesign around five calm arrivals

1. **Bid decision:** recommendation, six factors, evidence, `Bid`, `Clarify`, or `No bid`, and a recorded rationale.
2. **Confirm pack:** one arrival that contains document classification and register departures; Documents remains the evidence workspace, not a separate journey stage.
3. **Confirm delivery route:** package cards with an empty human choice beside a clearly attributed proposal. Bill parsing and package-split machinery sit under `How this was built`.
4. **Approve enquiries:** recipients, exact attachments, draft authorship, deadline, sender, and send mode in one gate. Shortlist is editable evidence inside the moment.
5. **Level and award:** comparison and award on one decision surface, with the winning control adjacent to corrected totals and exclusions.

Site and Costing should remain available as a parallel in-house workstream, visually consistent but not presented as sourcing lifecycle gates. `Estimate (old)` should move behind a legacy/advanced entry until retired.

### Make Consequence a real shared component

The component should accept:

```ts
type Consequence = {
  state: "blocked" | "warning" | "ready" | "complete" | "error";
  reason: string;
  unlockAction?: { label: string; href: string };
  consequence?: string;
  source?: { kind: "rule" | "model" | "failed_check"; label: string };
};
```

A disabled control should not be the only carrier of this information. The reason must remain visible, keyboard-readable, and usable on touch.

## 8. Explicit data/API requests for later phases

These are separate requests, not assumed changes to the current API contract:

1. Bid/no-bid factors, recommendation, human verdict, rationale, actor/time, clarification status, and decision history.
2. A unified workflow-state response covering manifest, register, scope, route, shortlist, spec map, dispatch, levelling, award, price, and offer, with distinct loading/not-run/blocked/error/complete states.
3. Persisted shortlist confirmation, including a durable explicit `none selected` state.
4. Frontend access to the existing specification-map proposal and confirmation endpoints.
5. Separate Dispatch operations for `save reviewed enquiries`, `prepare drafts`, and `send now`, plus per-recipient result, actor/time, and attachment version.
6. Persisted levelled-comparison artifacts with version and full line items.
7. Persisted award/override/skip records tied to a comparison version.
8. A single actor mechanism used by all gate and decision endpoints.
9. Actual model/provider metadata for every model-authored artifact.
10. Jurisdiction and contract-family metadata for criteria libraries.

## Key implementation references

- Workflow shell: `frontend/src/client_boq/chrome.tsx:11-220`
- Tender loading and nullable reads: `frontend/src/client_boq/App.tsx:740-887`
- Authorship component: `frontend/src/client_boq/ui.tsx:13-76`
- Shared button/disabled reason: `frontend/src/client_boq/ui.tsx:222-263`
- Documents authorship inversion: `frontend/src/client_boq/tabs/Documents.tsx:1004-1022`
- Scope authorship inversion and gate: `frontend/src/client_boq/tabs/Scope.tsx:153-168,258-303,532-550`
- Register gate and decision rendering: `frontend/src/client_boq/tabs/Register.tsx:892-927,1098-1307`
- Route state, preselection, and decision: `frontend/src/client_boq/tabs/Route.tsx:171-193,347-741`
- Sourcing state and actions: `frontend/src/client_boq/tabs/Sourcing.tsx:119-408,484-716`
- Dispatch review/send UI: `frontend/src/client_boq/tabs/sourcing/Dispatch.tsx:431-703`
- Level comparison: `frontend/src/client_boq/tabs/sourcing/Level.tsx:132-334,487-980`
- Award UI: `frontend/src/client_boq/tabs/sourcing/Recommend.tsx:92-182,385-460`
- Frontend bridge API: `frontend/src/client_boq/api.ts:602-786`
- Bridge route/spec-map endpoints: `backend/bridge/router.py:21-60,270-356`
- Live dispatch transport: `backend/api.py:1010-1021`, `backend/pipeline/stage_03_dispatch/mailer.py:163-182`

## Phase boundary

This document completes Phase 1. It intentionally does not propose final mockups, tokens, or production components. Phase 2 should begin after the trust-integrity items above are accepted as design constraints, so the redesign simplifies a truthful workflow rather than decorating inconsistent state.
