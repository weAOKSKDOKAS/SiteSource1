// The Sourcing tab — everything that happens to the packages we decided to SUBLET.
//
// Four steps behind one tab rather than four more tabs, because they were already a wizard with a
// stepper of their own: shortlist → dispatch → level → recommend.
//
// Three things this container is responsible for, each of them a rule rather than a convenience:
//
//  * ONLY SUBLET PACKAGES REACH HERE. The route decision is the filter, read from the bridge. A
//    self-perform package is priced in-house and has no business on a shortlist.
//  * THE TAB OWNS ITS FETCHING. In the wizard, StepDispatch fetched its own attachment plan,
//    breaking the presentational contract every other step kept. Here the container fetches and
//    the steps take props — the way every other cb tab works.
//  * THE SOURCING SCOPE IS A PROJECTION, NOT A FACT. It is derived client-side from the split plus
//    the decisions: sublet units re-keyed so `trade` becomes `package_key`, items filtered by
//    section, so a split tender sources each section as its own package with its own shortlist.
//    There is deliberately no endpoint for it.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import type { SetData } from "../App";
import { api } from "../api";
import type {
  AwaitingFirm,
  AwaitingPackage,
  BidReply,
  BridgeAward,
  BridgeRouteProposalRead,
  Coverage,
  DispatchSet,
  DocIndexState,
  GmailIntegrationStatus,
  LevelledBid,
  MisdirectedHint,
  Recommendation,
  ScopePackages,
  SectionPlan,
  ShortlistSet,
  TenderReplies,
} from "../types";
import { Button, ErrorNote, LoadingDots, OpenTab, WaitingOn, cx } from "../ui";
import { Dispatch, draftKey, splitDraftKey, type Draft } from "./sourcing/Dispatch";
import { Level } from "./sourcing/Level";
import { Recommend } from "./sourcing/Recommend";
import { Shortlist } from "./sourcing/Shortlist";

type StepId = "shortlist" | "dispatch" | "level" | "recommend";

const STEPS: { id: StepId; label: string }[] = [
  { id: "shortlist", label: "Shortlist" },
  { id: "dispatch", label: "Dispatch" },
  { id: "level", label: "Level & compare" },
  { id: "recommend", label: "Award" },
];

function tradeLabel(trade: string): string {
  return trade.replaceAll("_", " ").replace(/\b\w/g, (letter) => letter.toUpperCase());
}

/** The section a `package_key` NAMES: `trade:SECTION` → `"SECTION"`, a bare `trade` → `null`.
 *
 *  `route_units` builds the key as `` `${trade}:${sec.code}` ``, so a suffixed key always knows its
 *  own section and none of its readers ever has to infer it. Mirrors `decisions.section_of_key`. */
export function sectionOfKey(packageKey: string): string | null {
  const at = (packageKey ?? "").indexOf(":");
  if (at < 0) return null;
  const section = packageKey.slice(at + 1).trim();
  return section || null;
}

/** The sublet-only scope, re-keyed for sourcing.
 *
 *  Ported verbatim in behaviour from the wizard: a section sub-package carries its `package_key`
 *  as its trade (the sourcing key) and only its own section's items; a whole package is unchanged.
 *  That is what lets one tender run a separate shortlist, dispatch and award per section. */
export function sourcingScope(
  split: ScopePackages | null,
  proposal: BridgeRouteProposalRead | null,
  subletKeys: string[],
): ScopePackages | null {
  if (!split || !proposal) return null;
  const wanted = new Set(subletKeys);
  const packages = proposal.packages
    .filter((p) => wanted.has(p.package_key))
    .map((p) => {
      // EVERY package of this trade, not the first. `find` returned only the first match, and the
      // scope split can produce two packages that normalise to one trade — so a section unit whose
      // items lived in the second package resolved to an empty item list, and the package reached
      // the shortlist carrying nothing. `route_units` now merges them on the server; this mirrors
      // that on the read side so a stale or hand-built proposal cannot reintroduce it.
      const parents = split.packages.filter((x) => x.trade === p.trade);
      const all = parents.flatMap((x) => x.sor_items ?? []);
      // A key of shape `trade:SECTION` NAMES its section. Reading only `p.section` meant a stale
      // proposal row — one whose key the current split no longer produces, which the server used
      // to hand back with `section: null` — was scoped to the WHOLE trade: one firm asked to price
      // 145 lines under a caption reading "Section 1 … (30 items)", with those 30 lines also
      // inside `ground_investigation:2`. The server no longer produces that contradiction; this
      // keeps the read side from being the one place it can come back.
      const section = p.section ?? sectionOfKey(p.package_key);
      const items = section
        ? all.filter((it) => (it.section ?? "") === section)
        : all;
      return {
        trade: p.package_key,
        scope_summary: p.scope_summary,
        sor_items: items,
        source_refs: [...new Set(parents.flatMap((x) => x.source_refs ?? []))],
        sections: parents.flatMap((x) => x.sections ?? []),
      };
    });
  return { project_name: split.project_name, packages };
}

export function SourcingTab({
  data,
  demoMode,
  onError,
}: {
  data: SetData;
  demoMode: boolean;
  onError: (message: string) => void;
}) {
  const setId = data.setId;

  const [step, setStep] = useState<StepId>("shortlist");
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const [split, setSplit] = useState<ScopePackages | null>(null);
  const [proposal, setProposal] = useState<BridgeRouteProposalRead | null>(null);
  const [sublet, setSublet] = useState<string[]>([]);
  const [coverage, setCoverage] = useState<Coverage | null>(null);

  // The state the wizard held in App.tsx, lifted here so the tab owns its own.
  const [shortlist, setShortlist] = useState<ShortlistSet | null>(null);
  /** When the RESTORED shortlist was computed — "" for one just run in this session. Shown so an
   *  operator reading a list they did not run knows whether it predates a change to the split. */
  const [shortlistAt, setShortlistAt] = useState("");
  const [approvals, setApprovals] = useState<Record<string, string[]>>({});
  /** What the SERVER holds for this set, as read on mount. Kept beside `approvals` so a re-run of
   *  the shortlist can honour a package the operator has already decided on instead of resetting
   *  it to the default — including a package they emptied, which is a decision, not an absence. */
  const [storedApprovals, setStoredApprovals] = useState<Record<string, string[]> | null>(null);
  const [dispatch, setDispatch] = useState<DispatchSet | null>(null);
  const [drafts, setDrafts] = useState<Record<string, Draft>>({});

  // Lifted out of StepDispatch, which used to fetch this itself.
  const [plans, setPlans] = useState<SectionPlan[] | null>(null);
  const [plansError, setPlansError] = useState("");
  /** FIX C — what the enquiry's attachments will be assembled FROM, read when the tab opens.
   *  The last live failure was a split under one slug and drafts under another; nothing was
   *  broken, the index simply was not there, and the only symptom was the sent attachment. */
  const [docIndex, setDocIndex] = useState<DocIndexState | null>(null);
  const [docIndexError, setDocIndexError] = useState("");

  // Level & award.
  const [levelled, setLevelled] = useState<Record<string, LevelledBid[]> | null>(null);
  /** Fingerprints of the exact comparison currently displayed. Latest reply fingerprints live in
   *  `tenderReplies`; keeping these separate prevents a newly-polled fingerprint authorising an
   *  award made from an older comparison the person actually saw. */
  const [levelFingerprints, setLevelFingerprints] = useState<Record<string, string>>({});
  // The raw replies behind the editable rate matrix. The desk has no demo-case loader (the wizard
  // got these from one), so in DEMO the summary tables populate from the levelled sections while
  // the matrix stays empty; on the live path rates are corrected by re-uploading a return, which
  // is the real workflow anyway.
  const [replies, setReplies] = useState<BidReply[]>([]);
  const [levelStale, setLevelStale] = useState(false);
  const [tenderReplies, setTenderReplies] = useState<TenderReplies | null>(null);
  /** FIX 4 — the Gmail transport's own state. `polling_enabled` defaults FALSE on the server, so a
   *  default install is not watching for replies at all and this screen is otherwise
   *  indistinguishable from an inbox with nothing in it. The endpoint already returned every field
   *  needed; none of it was shown where the operator is actually waiting. */
  const [gmail, setGmail] = useState<GmailIntegrationStatus | null>(null);
  /** FIX 5 — the active-reply count at the last look, so an INCREASE can be noticed. Written and
   *  read only inside the poll's own setter, so it never triggers a render of its own. */
  const [, setReplyMark] = useState<number | null>(null);
  const [landed, setLanded] = useState(0);
  const [recommendations, setRecommendations] = useState<Record<string, Recommendation> | null>(null);
  const [awards, setAwards] = useState<Record<string, string>>({});
  const [staleAwards, setStaleAwards] = useState<BridgeAward[]>([]);
  /** Preserve the order of rapid ticks for one package. Two fire-and-forget PUTs could arrive in
   *  reverse order and restore the earlier selection on reload even though the screen showed the
   *  later one. Each package now has one small serial write lane. */
  const approvalSaves = useRef<Record<string, Promise<void>>>({});

  const applyLevelled = useCallback(
    (bids: LevelledBid[], fingerprints: Record<string, string> = {}) => {
    const grouped: Record<string, LevelledBid[]> = {};
    for (const bid of bids) (grouped[bid.trade] ??= []).push(bid);
    setLevelled(grouped);
    setLevelFingerprints(fingerprints);
    setLevelStale(false);
    // A changed comparison invalidates machine advice and this session's award display. The
    // persisted human award is retained as history; it is not silently deleted by a new return.
    setRecommendations(null);
    setAwards({});
  }, []);

  const applyAwardRows = useCallback((rows: BridgeAward[]) => {
    setAwards(Object.fromEntries(
      rows.filter((row) => row.current).map((row) => [row.package_key, row.firm_id]),
    ));
    setStaleAwards(rows.filter((row) => !row.current));
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    const [spl, prop, dec, cov, appr, reps, idxResult, sl, preparedResult, awardResult] = await Promise.all([
      api.bridge.split(setId).catch(() => null),
      api.bridge.proposal(setId).catch(() => null),
      api.bridge.decisions(setId).catch(() => null),
      api.sourcing.coverage().catch(() => null),
      // The selection this set already carries. Read before the shortlist runs, so a reload lands
      // on the same selection the operator left rather than back on the default.
      api.bridge.approvals(setId).catch(() => null),
      // What has actually been dispatched and what has landed. Read ON MOUNT, not only while the
      // reply poller is running: six replies sat on disk and Level & compare said "No dispatched
      // packages yet" because it had nothing but this session's own memory to build from.
      api.sourcing.tenderReplies(setId).catch(() => null),
      // The document index the dispatch gate will draft from — read here, not inside the step, so
      // the warning is on screen before anything is composed.
      api.bridge.docIndex(setId)
        .then((value) => ({ value, error: "" }))
        .catch((e: unknown) => ({
          value: null,
          error: e instanceof Error ? e.message : String(e),
        })),
      // THE CANDIDATE LIST. Persisting the ticks was useless without it: `shortlist` was React
      // state, so after a refresh the restored selection had nothing to land on and the operator
      // re-ran a 148-firm screen to get back where they already were.
      api.bridge.shortlist(setId).catch(() => null),
      api.sourcing.preparedDrafts(setId)
        .then((value) => ({ value, error: "" }))
        .catch((e: unknown) => ({
          value: null,
          error: e instanceof Error ? e.message : String(e),
        })),
      api.bridge.awards(setId).catch(() => null),
    ]);
    setSplit(spl?.scope ?? null);
    setProposal(prop);
    setSublet(dec?.sublet_packages ?? []);
    setCoverage(cov);
    const saved = appr?.approvals ?? null;
    const validApprovals = saved && sl?.shortlist
      ? Object.fromEntries(
          Object.entries(sl.shortlist.per_trade).map(([trade, candidates]) => {
            const valid = new Set(candidates.map((c) => c.firm.firm_id));
            return [trade, (saved[trade] ?? []).filter((firmId) => valid.has(firmId))];
          }),
        )
      : saved;
    setStoredApprovals(validApprovals);
    if (validApprovals) setApprovals(validApprovals);
    setTenderReplies(reps);
    if (reps) applyLevelled(reps.levelled ?? [], reps.comparison_fingerprints ?? {});
    applyAwardRows(awardResult?.awards ?? []);
    setDocIndex(idxResult.value);
    setDocIndexError(idxResult.error);
    if (sl?.shortlist) {
      setShortlist(sl.shortlist);
      setShortlistAt(sl.created_at || "");
    }
    if (preparedResult.value?.drafts.length) {
      setDrafts(Object.fromEntries(preparedResult.value.drafts.map((draft) => [
        draftKey(draft.trade, draft.firm_id),
        { subject: draft.subject, body: draft.body },
      ])));
    }
    if (preparedResult.error) {
      setError(`Reviewed enquiry drafts could not be restored: ${preparedResult.error}`);
    }
    setLoading(false);
  }, [setId, applyLevelled, applyAwardRows]);

  useEffect(() => {
    // This component can stay mounted while the shell opens another tender.  Clear every
    // tender-scoped result first; otherwise a tender with no shortlist inherits the previous
    // tender's candidates, selections and drafts because `load()` only fills fields that exist.
    setSplit(null);
    setProposal(null);
    setSublet([]);
    setShortlist(null);
    setShortlistAt("");
    setApprovals({});
    setStoredApprovals(null);
    setDispatch(null);
    setDrafts({});
    setPlans(null);
    setPlansError("");
    setDocIndex(null);
    setDocIndexError("");
    setLevelled(null);
    setLevelFingerprints({});
    setReplies([]);
    setTenderReplies(null);
    setRecommendations(null);
    setAwards({});
    setStaleAwards([]);
    void load();
  }, [load]);

  const scope = useMemo(
    () => sourcingScope(split, proposal, sublet),
    [split, proposal, sublet],
  );

  const run = async (fn: () => Promise<void>) => {
    setBusy(true);
    setError("");
    try {
      await fn();
    } catch (e: unknown) {
      const message = e instanceof Error ? e.message : String(e);
      setError(message);
      onError(message);
    } finally {
      setBusy(false);
    }
  };

  const runShortlist = () =>
    run(async () => {
      if (!scope) return;
      const result = await api.sourcing.shortlist(
        scope,
        demoMode ? undefined : { includePublic: true, k: 8 },
      );
      setShortlist(result);
      setShortlistAt("");
      // Store the CANDIDATES so a refresh does not throw the screen away. Fire and forget, and
      // silent on failure: a lost write costs the persistence this adds, nothing the operator is
      // doing right now — and the list they are looking at is already on screen.
      void api.bridge.saveShortlist(setId, result).catch(() => undefined);
      // Default the enquiry selection to the top clean firm per package. A default, not a
      // decision: every row still shows its flags and the person can change any of it.
      //
      // A package the operator has ALREADY decided keeps their decision — the default only fills
      // the ones nobody has touched. Presence in `storedApprovals` is the test, not truthiness: an
      // empty list means "none of them" and must not be overwritten with a suggestion. Stored
      // firms are filtered to this shortlist so a selection can never point at a firm not on screen.
      setApprovals(
        Object.fromEntries(
          Object.entries(result.per_trade).map(([trade, cands]) => {
            const stored = storedApprovals?.[trade];
            if (stored !== undefined) {
              const ids = new Set(cands.map((c) => c.firm.firm_id));
              return [trade, stored.filter((f) => ids.has(f))];
            }
            const first = cands.find((c) => !c.recommended_against) ?? cands[0];
            return [trade, first ? [first.firm.firm_id] : []];
          }),
        ),
      );
    });

  // The attachment plan follows the selection, and is fetched HERE rather than inside the step.
  useEffect(() => {
    if (demoMode || !scope || step !== "dispatch") return;
    let stale = false;
    setPlans(null);
    setPlansError("");
    api.sourcing
      .dispatchPlan(setId, scope, approvals, scope.project_name)
      .then((p) => !stale && setPlans(p))
      .catch((e: unknown) => !stale && setPlansError(e instanceof Error ? e.message : String(e)));
    return () => {
      stale = true;
    };
  }, [demoMode, scope, approvals, step]);

  // Selecting a firm is now recorded server-side. Persisting a selection is NOT approving a
  // dispatch: nothing is composed, drafted or sent here, and the operator still presses
  // Compose/Prepare on the Dispatch step. The gate has not moved — only the selection now survives
  // a reload. Only the toggled package is sent, so a click cannot rewrite a package off-screen.
  const toggleApprove = (trade: string, firmId: string) => {
    const ids = approvals[trade] ?? [];
    const next = ids.includes(firmId) ? ids.filter((f) => f !== firmId) : [...ids, firmId];
    setApprovals((cur) => ({ ...cur, [trade]: next }));
    setStoredApprovals((cur) => ({ ...(cur ?? {}), [trade]: next }));
    const lane = `${setId}\u0000${trade}`;
    const prior = approvalSaves.current[lane] ?? Promise.resolve();
    approvalSaves.current[lane] = prior
      .catch(() => undefined)
      .then(() => api.bridge.saveApprovals(setId, { [trade]: next }))
      .then(() => undefined)
      .catch((e: unknown) => {
        onError(`The shortlist selection could not be saved: ${e instanceof Error ? e.message : String(e)}`);
      });
  };

  const draftOverrides = (reviewed: Record<string, Draft>) =>
    Object.entries(reviewed)
      .map(([key, value]) => {
        const [trade, firm_id] = splitDraftKey(key);
        return { trade, firm_id, subject: value.subject, body: value.body };
      })
      .filter((d) => d.trade && d.firm_id);

  const dispatchBody = (send: boolean, reviewed: Record<string, Draft> = drafts) => ({
    set_id: setId,
    shortlist,
    approvals,
    scope,
    project_name: scope?.project_name ?? "",
    send,
    // The visible reviewed draft must be the one handed to Gmail.  This is sent on previews too so
    // reopening or adding one firm composes only the missing draft instead of starting over.
    draft_overrides: draftOverrides(reviewed),
    // This button writes the local outbox.  It must never become an SMTP send merely because SMTP
    // happens to be configured on the machine.
    ...(send ? { dry_run: true } : {}),
  });

  const composeDrafts = (reviewed: Record<string, Draft> = drafts) =>
    api.sourcing.dispatch(dispatchBody(false, reviewed));

  const sendDispatch = () =>
    run(async () => {
      setDispatch(await api.sourcing.dispatch(dispatchBody(true)));
    });

  const prepareDrafts = (
    overrides: { package_key: string; removed: string[]; whole: string[] }[],
    reviewed: Record<string, Draft>,
    planWarningsAcknowledged: boolean,
  ) =>
    api.sourcing.dispatchDrafts({
      ...dispatchBody(false, reviewed),
      attachment_overrides: overrides,
      plan_warnings_acknowledged: planWarningsAcknowledged,
    }).then((result) => {
      // Refresh the preflight after a real attempt so the counter or token error appears without a
      // page reload.
      void api.sourcing.gmailStatus().then(setGmail).catch(() => undefined);
      return result;
    });

  // --- level & award -------------------------------------------------------
  const refreshReplies = () =>
    void Promise.all([
      api.sourcing.tenderReplies(setId).catch(() => null),
      api.bridge.awards(setId).catch(() => null),
    ]).then(([next, awardResult]) => {
      setTenderReplies(next); // 404 = nothing has landed yet, which is a state
      // Award currency is evaluated against the active-reply fingerprints on every read. A reply
      // refresh therefore refreshes the award state too; an old selection can never stay looking
      // current after a replacement quote lands.
      if (awardResult) applyAwardRows(awardResult.awards ?? []);
    });

  // FIX 4 — the transport's own state, read once when the tab opens. Cheap (no network call on
  // the server side: token_state is checked without one) and it never fails the screen.
  useEffect(() => {
    if (demoMode) {
      setGmail(null);
      return;
    }
    void api.sourcing.gmailStatus().then(setGmail).catch(() => setGmail(null));
  }, [demoMode, step]);

  // FIX 5 — while Level & compare is VISIBLE and the server is actually polling, re-read the
  // tender's replies on the server's own cadence. `api.ts` said it outright: refreshed on demand,
  // no polling loop — so the poller could file a reply while this screen still showed "awaiting".
  //
  // Bounded deliberately: it stops on unmount and when the step is not visible, and there is no
  // always-on timer in the shell. Polling a screen nobody is looking at buys nothing.
  //
  // It NEVER calls runLevel(). A comparison must not silently recompute under someone
  // mid-decision — a new arrival is offered, and the re-level is theirs to press.
  const pollSeconds = Math.max(15, gmail?.poll_seconds ?? 120);
  const watching = (step === "level" || step === "recommend")
    && !demoMode
    && Boolean(gmail?.polling_enabled);
  useEffect(() => {
    if (!watching) return;
    let live = true;
    const tick = () => {
      void Promise.all([
        api.sourcing.tenderReplies(setId),
        api.bridge.awards(setId).catch(() => null),
      ])
        .then(([next, awardResult]) => {
          if (!live) return;
          setTenderReplies(next);
          if (awardResult) applyAwardRows(awardResult.awards ?? []);
          const n = next.replies.filter((r) => r.status === "active").length;
          setReplyMark((mark) => {
            if (mark !== null && n > mark) setLanded(n - mark);
            return n;
          });
        })
        .catch(() => undefined); // a 404 is "nothing yet", and a blip is not worth a banner
    };
    tick();
    const timer = window.setInterval(tick, pollSeconds * 1000);
    return () => {
      live = false;
      window.clearInterval(timer);
    };
  }, [watching, setId, pollSeconds, applyAwardRows]);

  const runLevel = () =>
    run(async () => {
      if (!demoMode) {
        const [next, awardResult] = await Promise.all([
          api.sourcing.tenderReplies(setId),
          api.bridge.awards(setId).catch(() => null),
        ]);
        setTenderReplies(next);
        applyLevelled(next.levelled ?? [], next.comparison_fingerprints ?? {});
        if (awardResult) applyAwardRows(awardResult.awards ?? []);
        setLanded(0);
        return;
      }
      // DEMO: the server registry is REAL even here — a return filed through Level upload (which
      // in DEMO files the fixture reply through the same one path live uses) has fingerprints,
      // and the award gate requires one. Server truth wins when it holds replies; the in-memory
      // fixture matrix remains the fallback for a demo that has filed nothing yet.
      const [res, next] = await Promise.all([
        api.sourcing.levelAll(replies, scope),
        api.sourcing.tenderReplies(setId).catch(() => null),
      ]);
      if (next && (next.reply_count ?? 0) > 0) {
        setTenderReplies(next);
        applyLevelled(next.levelled ?? [], next.comparison_fingerprints ?? {});
        return;
      }
      applyLevelled(res.sections.flatMap((s2) => s2.levelled));
    });

  const editRate = (firmId: string, itemRef: string, rate: number | null) => {
    setReplies((cur) =>
      cur.map((r) =>
        r.firm_id === firmId
          ? {
              ...r,
              line_items: r.line_items.map((l) => (l.item_ref === itemRef ? { ...l, rate } : l)),
            }
          : r,
      ),
    );
    setLevelStale(true); // the corrected totals no longer match the rates on screen
  };

  const uploadReturn = async (
    trade: string,
    firmId: string,
    files: File[],
  ): Promise<MisdirectedHint | null> => {
    const res = await api.sourcing.levelUpload(files, firmId, trade, setId);
    // A misdirected return is NOT filed — it comes back as a hint for the operator to confirm.
    if (res.misdirected) return res.misdirected;
    const next = await api.sourcing.tenderReplies(setId);
    setTenderReplies(next);
    applyLevelled(next.levelled ?? [], next.comparison_fingerprints ?? {});
    setLanded(0);
    refreshReplies();
    return null;
  };

  const withdrawReply = async (firmId: string, packageKey: string) => {
    await api.sourcing.withdrawReply(setId, firmId, packageKey);
    const next = await api.sourcing.tenderReplies(setId);
    setTenderReplies(next);
    applyLevelled(next.levelled ?? [], next.comparison_fingerprints ?? {});
    setLanded(0);
    refreshReplies();
  };

  /** Active reply/package fingerprints compared with the exact comparison on screen. A
   * replacement return can keep the active count unchanged, so counts alone cannot protect an
   * award from being made against unseen evidence. */
  const dirtyComparisonTrades = useMemo(() => {
    if (demoMode || !levelled || !tenderReplies) return [];
    const current = tenderReplies.comparison_fingerprints ?? {};
    const trades = new Set([...Object.keys(levelFingerprints), ...Object.keys(current)]);
    return [...trades].filter(
      (trade) => (levelFingerprints[trade] ?? "") !== (current[trade] ?? ""),
    );
  }, [demoMode, levelled, tenderReplies, levelFingerprints]);

  const runRecommend = () =>
    run(async () => {
      if (dirtyComparisonTrades.length > 0) {
        throw new Error("A return or package scope changed. Re-level before recommending an award.");
      }
      const flat = Object.values(levelled ?? {}).flat();
      const res = await api.sourcing.recommendAll(flat, {}, scope);
      setRecommendations(Object.fromEntries(res.sections.map((s2) => [s2.trade, s2.recommendation])));
    });

  // What was dispatched, and whether each firm's return has landed — by EITHER path (an active
  // reply aligned to the unit, or a manual upload that levelled into its section).
  //
  // Built from the SERVER's record of who was asked (`tenderReplies.dispatched`, the reply
  // registry written at dispatch time), not from `dispatch.bundles`. That was React state: it died
  // with the browser session, so six replies sitting on disk rendered as "No dispatched packages
  // yet" whenever the dispatch had happened in some other tab, yesterday, or on another machine.
  // A reply that exists must be visible regardless of what this session did.
  //
  // This session's bundles are still merged in where they exist, for the two things the registry
  // does not carry: the bundle `status`, and a freshly-composed bundle in the seconds before the
  // registry read catches up.
  const awaiting: AwaitingPackage[] = useMemo(() => {
    const byUnit = new Map<string, AwaitingPackage>();
    const seen = new Set<string>();

    const landed = (trade: string, firmId: string) =>
      (tenderReplies?.replies ?? []).some(
        (r) => r.trade === trade && r.firm_id === firmId && r.status === "active",
      ) || (levelled?.[trade] ?? []).some((l) => l.firm_id === firmId);

    const push = (trade: string, firm: AwaitingFirm) => {
      const key = `${trade}::${firm.firm_id}`;
      if (seen.has(key)) return; // the in-session bundle already covered this firm
      seen.add(key);
      const pkg = byUnit.get(trade) ?? { trade, firms: [] };
      pkg.firms.push(firm);
      byUnit.set(trade, pkg);
    };

    // In-session bundles first — they are the richer record while the tab is open.
    for (const b of dispatch?.bundles ?? []) {
      push(b.trade, {
        firm_id: b.firm_id,
        firm_name: b.firm_name,
        ref: (b.email_subject.match(/\[SiteSource Ref:\s*([^\]]+)\]/) ?? [])[1]?.trim() ?? "",
        received: landed(b.trade, b.firm_id),
        status: b.status,
      });
    }
    // Then everything the server says was dispatched. `status` is "recorded", NOT "sent": the
    // registry stores identity and no state, so what it can honestly say is that an enquiry was
    // recorded against this firm and package. Saying "sent" put a claim on screen that no stored
    // field supports — a composed-but-never-sent enquiry read as sent after one reload.
    for (const d of tenderReplies?.dispatched ?? []) {
      push(d.trade, {
        firm_id: d.firm_id,
        firm_name: d.firm_name,
        ref: d.ref,
        received: d.received || landed(d.trade, d.firm_id),
        status: d.state ?? "recorded",
      });
    }
    return [...byUnit.values()];
  }, [dispatch, tenderReplies, levelled]);

  const awaitingTrades = useMemo(
    () => Object.entries(recommendations ?? {}).filter(([, r]) => r.awaiting_valid_return).map(([t]) => t),
    [recommendations],
  );

  if (loading) {
    return (
      <div className="flex-1 overflow-y-auto p-6">
        <LoadingDots label="Reading the routing decision…" />
      </div>
    );
  }

  // No decision yet, or nothing sublet. Both open and explain rather than locking.
  if (!sublet.length) {
    return (
      <WaitingOn
        title={proposal?.packages.length ? "Nothing routed to sublet" : "Waits on the route"}
        action={<OpenTab setId={data.setId} tab="route">Open Route</OpenTab>}
      >
        {proposal?.packages.length
          ? "Every package on this tender is routed self-perform, so there is nobody to source. Change a route on the Route tab if that is wrong."
          : "Sourcing works from the packages routed to sublet. Propose and confirm the routing on the Route tab first — that decision is what says which packages arrive here."}
      </WaitingOn>
    );
  }

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
      {/* STALENESS, SAID WHERE THE STALE NUMBER IS SHOWN (F8). This screen works from the
          confirmed routing; the split can be re-run after that, and then a package here may no
          longer exist in the current split. The Route tab already refuses a stale confirm — but
          discovering that at the gate is exactly the failure the walkthrough ranks: the warning
          belongs on the card built from the stale data, with the way out on it. Same source as
          Route's own card (`proposal.stale_packages`), so the two screens cannot disagree. */}
      {(proposal?.stale_packages?.length ?? 0) > 0 && (
        <div className="flex flex-none items-center gap-2.5 border-b border-cb-brass-line bg-cb-selected px-4 py-2">
          <span className="font-cb-sans text-[11px] text-cb-body">
            The split has been re-run since this routing was confirmed —{" "}
            {proposal!.stale_packages.length === 1
              ? `package ${proposal!.stale_packages[0]} is`
              : `${proposal!.stale_packages.length} of these packages are`}{" "}
            no longer in the current split. Re-propose and re-confirm the routing before sourcing
            from it.
          </span>
          <span className="ml-auto flex-none">
            <OpenTab setId={data.setId} tab="route">Open Route</OpenTab>
          </span>
        </div>
      )}
      {/* The internal stepper. Like the tab strip above it, no step is disabled — a step that
          cannot run yet opens and says what it waits on. */}
      <nav className="flex flex-none items-center gap-1 border-b border-cb-divider bg-cb-panel px-4 py-1.5">
        {STEPS.map((s, i) => (
          <div key={s.id} className="flex items-center">
            {i > 0 && <span className="px-1 text-cb-border-strong">›</span>}
            <button
              type="button"
              onClick={() => setStep(s.id)}
              className={cx(
                "cb-press rounded-cb-btn px-2.5 py-1 font-cb-sans text-[11px]",
                step === s.id
                  ? "bg-white font-semibold text-cb-ink-text shadow-[inset_0_-2px_0_var(--color-cb-brass)]"
                  : "font-medium text-cb-muted hover:text-cb-body",
              )}
            >
              {s.label}
            </button>
          </div>
        ))}
        <span className="ml-auto font-cb-mono text-[10px] text-cb-faint">
          {sublet.length} sublet package{sublet.length === 1 ? "" : "s"}
        </span>
      </nav>

      <div className="flex-1 overflow-y-auto">
        <div className="mx-auto max-w-4xl space-y-4 p-6">
          {error && <ErrorNote message={error} onDismiss={() => setError("")} />}

          {dirtyComparisonTrades.length > 0 && (step === "level" || step === "recommend") && (
            <div className="flex flex-wrap items-center gap-2 rounded-cb-card border border-cb-amber bg-cb-selected px-3 py-2 text-[11px] leading-relaxed text-cb-body">
              <span>
                Re-level required for {dirtyComparisonTrades.map((trade) => tradeLabel(trade)).join(", ")}.
                A return or package scope changed after the displayed comparison was reviewed, so
                its recommendation and award controls are closed.
              </span>
              <Button className="ml-auto" variant="brass" onClick={runLevel} disabled={busy}>
                {busy ? "Re-levelling…" : "Re-level now"}
              </Button>
            </div>
          )}

          {step === "recommend" && staleAwards.length > 0 && (
            <div className="rounded-cb-card border border-cb-bad-line bg-cb-bad-tint px-3 py-2 text-[11px] leading-relaxed text-cb-bad-dark">
              {staleAwards.length} earlier award{staleAwards.length === 1 ? " is" : "s are"}
              stale because the active reply or package scope changed. Review the current
              comparison and award again; stale money is excluded from final pricing.
            </div>
          )}

          {step === "shortlist" ? (
            shortlist ? (
              <>
                {/* A RESTORED list, not one run in this session. Said out loud because the screen
                    is otherwise identical either way, and a list computed before the split changed
                    is a list worth re-running. */}
                {shortlistAt && (
                  <div className="flex flex-wrap items-center gap-2 text-[11px] text-cb-muted">
                    <span>
                      Screened {new Date(shortlistAt).toLocaleString()} — restored, not re-run.
                    </span>
                    <button
                      type="button"
                      className="font-medium text-cb-brass-text underline"
                      onClick={runShortlist}
                      disabled={busy}
                    >
                      {busy ? "Screening…" : "Screen again"}
                    </button>
                  </div>
                )}
                <Shortlist
                  shortlist={shortlist}
                  coverage={coverage}
                  approvals={approvals}
                  onToggleApprove={toggleApprove}
                />
              </>
            ) : (
              <div className="space-y-3">
                <p className="max-w-3xl text-[12px] leading-relaxed text-cb-muted">
                  {sublet.length} package{sublet.length === 1 ? "" : "s"} routed to sublet. The
                  shortlist cross-references each against the firm database — closeout history,
                  public risk flags and registered trades — and ranks deterministically.
                </p>
                <Button variant="brass" onClick={runShortlist} disabled={busy || !scope}>
                  {busy ? "Cross-referencing…" : "Run the shortlist"}
                </Button>
              </div>
            )
          ) : step === "dispatch" ? (
            shortlist ? (
              <>
              {/* FIX 9 — the priced-return document is not always the artifact the design intends.
                  The design sends the ORIGINAL Schedule of Rates sliced to this unit's section
                  pages, because a subcontractor returns what they were sent. On the real pack the
                  draft carried SoR_ground-investigation-4.xlsx instead — correctly, since the bill
                  arrived as a workbook and there was no PDF to slice — and nothing said so.
                  Stated here, BEFORE drafting, from the flag the plan already carries. */}
              {(plans ?? []).some((pl) =>
                (pl.attachments ?? []).some((a) => (a.flags ?? []).includes("substituted_priced_return")),
              ) && (
                <div className="mb-3 border border-cb-amber px-3 py-2">
                  <div className="font-cb-mono text-[10px] font-semibold tracking-cb-label text-cb-amber">
                    PRICED-RETURN DOCUMENT SUBSTITUTED
                  </div>
                  {(plans ?? []).flatMap((pl) =>
                    (pl.attachments ?? [])
                      .filter((a) => (a.flags ?? []).includes("substituted_priced_return"))
                      .map((a) => (
                        <p
                          key={`${pl.package_key}:${a.source_doc}`}
                          className="mt-1 font-cb-sans text-[11px] leading-[1.5] text-cb-amber"
                        >
                          <strong>{pl.package_key}</strong> — {a.reason}
                        </p>
                      )),
                  )}
                </div>
              )}
              <Dispatch
                key={setId}
                shortlist={shortlist}
                approvals={approvals}
                dispatch={dispatch}
                drafts={drafts}
                demoMode={demoMode}
                plans={plans}
                plansError={plansError}
                docIndex={docIndex}
                docIndexError={docIndexError}
                gmail={gmail}
                loading={busy}
                onToggleApprove={toggleApprove}
                onEditDraft={(trade, firmId, value) =>
                  setDrafts((cur) => ({ ...cur, [draftKey(trade, firmId)]: value }))
                }
                onComposeDrafts={composeDrafts}
                onPrepareDrafts={demoMode ? undefined : prepareDrafts}
                onSend={sendDispatch}
              />
              </>
            ) : (
              <WaitingOn title="Waits on the shortlist">
                Run the shortlist first — dispatch sends enquiries to the firms selected there.
              </WaitingOn>
            )
          ) : step === "level" ? (
            <>
              {/* FIX 4 — one status line, from the endpoint that already returned all of this.
                  `polling_enabled` defaults false, so a default install watches nothing and this
                  screen looks exactly like an empty inbox. Amber border and text when it is off,
                  because that is a condition to act on rather than a failure that happened. */}
              {gmail && !gmail.polling_enabled && (
                <p className="mb-3 border border-cb-amber px-3 py-2 font-cb-sans text-[11px] leading-[1.5] text-cb-amber">
                  Replies are <strong>not being watched</strong>. Returns have to be uploaded by
                  hand on each package below. Set <code>GMAIL_POLLING_ENABLED=true</code> in
                  backend/.env and restart to have them collected automatically.
                  {gmail.last_error ? ` Last transport error: ${gmail.last_error}` : ""}
                </p>
              )}
              {gmail?.polling_enabled && (
                <p className="mb-3 font-cb-sans text-[11px] leading-[1.5] text-cb-muted">
                  Watching for replies
                  {gmail.last_poll_at ? ` — last checked ${new Date(gmail.last_poll_at).toLocaleTimeString()}` : ""}
                  {` · ${gmail.replies_processed} processed, ${gmail.replies_unmatched} unmatched this run`}
                  {gmail.last_error ? ` · ${gmail.last_error}` : ""}
                </p>
              )}
              {/* FIX 5 — an arrival is ANNOUNCED, never acted on: re-levelling under someone
                  mid-decision would move numbers they are reading. */}
              {landed > 0 && (
                <p className="mb-3 flex items-center gap-2 border border-cb-amber px-3 py-2 font-cb-sans text-[11px] text-cb-amber">
                  {landed} new return{landed === 1 ? "" : "s"} landed — re-level to include{" "}
                  {landed === 1 ? "it" : "them"}.
                  <button
                    type="button"
                    onClick={runLevel}
                    disabled={busy}
                    className="cb-press ml-auto font-semibold underline disabled:opacity-50"
                  >
                    {busy ? "re-levelling…" : "re-level now"}
                  </button>
                  <button
                    type="button"
                    onClick={() => setLanded(0)}
                    className="cb-press underline"
                  >
                    dismiss
                  </button>
                </p>
              )}
            {levelled ? (
              <Level
                sections={levelled}
                replies={replies}
                stale={levelStale}
                xlsxUrl={api.sourcing.levelingXlsxUrl()}
                loading={busy}
                onEditRate={editRate}
                onRecompute={runLevel}
                live={!demoMode}
                awaiting={awaiting}
                onUploadReturn={uploadReturn}
                tenderReplies={tenderReplies}
                comparisonUrl={api.sourcing.tenderComparisonUrl(setId)}
                onRefreshReplies={refreshReplies}
                onWithdrawReply={withdrawReply}
              />
            ) : (
              <div className="space-y-3">
                <p className="max-w-3xl text-[12px] leading-relaxed text-cb-muted">
                  Level the priced returns: the rules engine recomputes every amount as qty × rate,
                  flags arithmetic errors, and treats a missing rate as a scope gap rather than a
                  cheap bid.
                </p>
                <Button variant="brass" onClick={runLevel} disabled={busy || !scope}>
                  {busy ? "Levelling…" : "Level the returns"}
                </Button>
              </div>
            )}
            </>
          ) : recommendations ? (
            <>
              <Recommend
                sections={recommendations}
                awards={awards}
                awaitingTrades={awaitingTrades}
                blockedTrades={dirtyComparisonTrades}
                onSetAward={(trade, firm) => {
                  void (async () => {
                    try {
                      if (dirtyComparisonTrades.includes(trade)) {
                        throw new Error("Re-level this package before awarding it.");
                      }
                      const record = await api.bridge.award(
                        data.setId,
                        trade,
                        firm.firm_id,
                        levelFingerprints[trade] ?? "",
                      );
                      setAwards((cur) => ({ ...cur, [trade]: record.firm_id }));
                      setStaleAwards((cur) => cur.filter((row) => row.package_key !== trade));
                    } catch (e) {
                      onError(e instanceof Error ? e.message : String(e));
                    }
                  })();
                }}
                onSkip={(trade) => {
                  void (async () => {
                    try {
                      await api.bridge.clearAward(data.setId, trade);
                      setAwards((cur) => ({ ...cur, [trade]: "" }));
                      setStaleAwards((cur) => cur.filter((row) => row.package_key !== trade));
                    } catch (e) {
                      onError(e instanceof Error ? e.message : String(e));
                    }
                  })();
                }}
              />
            </>
          ) : levelled ? (
            <div className="space-y-3">
              <p className="max-w-3xl text-[12px] leading-relaxed text-cb-muted">
                The engine ranks each package on the tender's common quantity and scope basis, read
                against the firm database — a fatal flag demotes a firm regardless of price. The
                final BQ still uses the awarded item rates, not the peer-valued comparison total.
                Claude narrates; you award.
              </p>
              <Button variant="brass" onClick={runRecommend} disabled={busy}>
                {busy ? "Ranking…" : "Recommend an award"}
              </Button>
            </div>
          ) : (
            <WaitingOn title="Waits on the levelling">
              Level the returns first — the ranking is computed from the corrected totals.
            </WaitingOn>
          )}
        </div>
      </div>
    </div>
  );
}
