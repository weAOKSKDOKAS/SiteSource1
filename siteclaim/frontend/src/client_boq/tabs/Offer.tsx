// The Offer tab — the letter that goes out, and the provenance of every line in it.
//
// Also not in the drawn frames. The rules it follows are the ones the rest of the product already
// lives by, and on this screen they matter more than anywhere else, because this is the document
// that leaves the building:
//
//  * AUTHORSHIP IS VISIBLE PER LINE. `LetterOfOffer` marks each appendix item `register` (a
//    confirmed departure, carried VERBATIM) or `draft` (an AI condition from the scope). One is a
//    decision already taken by a person; the other is a proposal. On a page that becomes a
//    contract those two must never look alike, so they do not.
//  * THE PRICE IS INJECTED, NEVER WRITTEN. `price`, `price_str` and the pricing schedule come
//    from the persisted estimate; the model writes the prose around them. That boundary is the
//    product's whole argument, and the screen states it rather than assuming it is obvious.
//  * NOTHING SENDS IT. There is no transmit path in this product at all — the letter is a draft
//    for a human to take away, and saying so plainly is more honest than a disabled Send button.

import { useEffect, useState } from "react";
import type { SetData } from "../App";
import { usePersisted } from "../chrome";
import { api, isNotYet, readFailure } from "../api";
import type {
  BridgeCombinedPricing,
  BridgeSubmissionState,
  FinalPricingState,
  LetterAppendixItem,
  LetterResponse,
} from "../types";
import { Button, Chip, OpenTab, SectionLabel, WaitingOn, cx, money } from "../ui";

/** `LetterMeta`'s built-in fallback. Matching it is how the screen knows the letterhead has never
 *  been set — the backend deliberately keeps a renderable default so a letter always assembles. */
const DEFAULT_COMPANY = "SiteSource Contracting Ltd";

export function OfferTab({
  data,
  onError,
  onRefresh,
}: {
  data: SetData;
  onError: (message: string) => void;
  onRefresh?: () => Promise<void> | void;
}) {
  const [letter, setLetter] = useState<LetterResponse | null>(null);
  const [letterFailed, setLetterFailed] = useState("");
  const [loading, setLoading] = useState(true);
  const [view, setView] = usePersisted<"structured" | "markdown">(
    `offerView.${data.setId}`, "structured");
  const [copied, setCopied] = useState(false);
  const finalPricing = data.submission?.final_pricing ?? null;

  useEffect(() => {
    let live = true;
    setLoading(true);
    setLetterFailed("");
    api
      .letter(data.setId)
      .then((r) => live && setLetter(r))
      // A 404 IS THE ESTIMATE NOT HAVING RUN; A 500 IS NOT. This was `.catch(() => null)`, and
      // every branch below reads `!letter` as tender state — so a failed read sent the estimator
      // to Price to run an estimate that may already have run, or told them the letter was never
      // persisted when nobody had managed to ask.
      .catch((e: unknown) => {
        if (!live) return;
        setLetter(null);
        if (!isNotYet(e)) setLetterFailed(readFailure(e));
      })
      .finally(() => live && setLoading(false));
    return () => {
      live = false;
    };
  }, [data.setId, data.hasEstimate]);

  // FIRST, because every branch under it reads `!letter` as a fact about the tender. A read that
  // did not happen is a fact about the server, and the two must not share a screen.
  if (letterFailed) {
    return (
      <WaitingOn title="The letter could not be read">
        {letterFailed}. That is a gap in what was read, not a tender with no letter — this screen
        is not telling you the estimate has not run, and it is not telling you nothing was
        persisted. Reload once the server is answering.
      </WaitingOn>
    );
  }

  // Two different states, and telling them apart is the whole point. "Nothing has been priced" is
  // a step you have not reached; "priced with the costing engine" is a gap in THIS screen, and
  // sending that estimator to Price — whose own next-action line then points back here — was a
  // closed loop with the way out on neither side.
  if (!letter && data.hasBill && finalPricing) {
    return (
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-[980px] p-[18px]">
          <FinalPricingPanel
            setId={data.setId}
            pricing={finalPricing}
            pricingError={data.submission?.final_pricing_error || undefined}
            onError={onError}
            onRefresh={onRefresh}
          />
          <div className="mt-4">
            <SubmitPanel
              data={data}
              doc={null}
              finalPricing={finalPricing}
              onError={onError}
              onRefresh={onRefresh}
            />
          </div>
        </div>
      </div>
    );
  }
  if (!data.hasEstimate && !letter && data.hasBill) {
    return (
      <WaitingOn title="This tender was priced with the costing engine">
        The letter is assembled by the earlier resource-schedule engine, from its figure, its
        pricing schedule and the departures the register confirmed. It cannot read a priced client
        bill yet, so there is nothing for it to assemble here. The priced bill itself is on Price —
        download the workbook, or run the estimate if this tender needs a letter.
      </WaitingOn>
    );
  }
  if (!data.hasEstimate && !letter) {
    return (
      <WaitingOn
        title="The offer waits on the price"
        action={<OpenTab setId={data.setId} tab="price">Open Price</OpenTab>}
      >
        The letter is assembled from the priced estimate — its figure, its pricing schedule, and the
        departures the register confirmed. Run the estimate on the Price tab and it appears here.
      </WaitingOn>
    );
  }
  if (loading) return <WaitingOn title="Reading the draft…">Loading the offer letter.</WaitingOn>;
  if (!letter) {
    return (
      <WaitingOn title="No letter for this tender">
        The estimate ran but no letter was persisted. Re-running the estimate assembles one.
      </WaitingOn>
    );
  }

  const doc = letter.letter;
  const fromRegister = doc.appendix.filter((a) => a.source === "register");
  const drafted = doc.appendix.filter((a) => a.source !== "register");

  const copy = async () => {
    try {
      await navigator.clipboard.writeText(doc.markdown);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : String(e));
    }
  };

  return (
    <div className="flex min-h-0 min-w-0 flex-1 overflow-hidden">
      <div className="min-h-0 flex-1 overflow-y-auto">
        <div className="mx-auto max-w-[760px] p-[18px]">
          {/* --- approval + submission: the last human gate before it goes out --- */}
          <FinalPricingPanel
            setId={data.setId}
            pricing={finalPricing}
            pricingError={data.submission?.final_pricing_error || undefined}
            onError={onError}
            onRefresh={onRefresh}
          />

          <div className="mt-4">
            <SubmitPanel
              data={data}
              doc={doc}
              finalPricing={finalPricing}
              onError={onError}
              onRefresh={onRefresh}
            />
          </div>

          {/* --- node 43: the WHOLE tender, both engines, gaps named --- */}
          <CombinedPanel setId={data.setId} />

          {/* --- the header: what this is, and what it is not --- */}
          <div className="mt-4 flex flex-wrap items-start gap-3">
            <div className="min-w-0 flex-1">
              <SectionLabel>LETTER OF OFFER · DRAFT</SectionLabel>
              <h1 className="mt-1 font-cb-serif text-[20px] font-semibold text-cb-ink-text">
                {doc.meta.project || data.name}
              </h1>
              <p className="mt-0.5 font-cb-sans text-[11px] text-cb-muted">
                to {doc.meta.client_name} · from {doc.meta.company_name}
              </p>
              {/* The letterhead is app-wide and set once. Saying it is still the default is more
                  use than silently sending a letter under a placeholder company. */}
              {doc.meta.company_name === DEFAULT_COMPANY && (
                <p className="mt-1 font-cb-sans text-[10.5px] text-cb-brass-text">
                  That is the built-in placeholder, not your firm.{" "}
                  <a
                    href="#/tender/settings"
                    className="underline underline-offset-2"
                  >
                    Set your company details
                  </a>{" "}
                  and re-run the estimate to stamp them on.
                </p>
              )}
            </div>
            <div className="text-right">
              <div className="font-cb-mono text-[10px] font-semibold tracking-cb-label text-cb-faint">
                THE PRICE
              </div>
              <div className="font-cb-mono text-[19px] font-semibold text-cb-ink-text">
                {doc.price_str || money(doc.price)}
              </div>
            </div>
          </div>

          <div className="mt-3 flex flex-wrap items-center gap-2">
            <div className="flex rounded-cb-btn border border-cb-border-strong">
              {(["structured", "markdown"] as const).map((v) => (
                <button
                  key={v}
                  type="button"
                  onClick={() => setView(v)}
                  className={cx(
                    "cb-press px-3 py-1 font-cb-sans text-[10.5px] font-medium first:rounded-l-cb-btn last:rounded-r-cb-btn",
                    view === v ? "bg-cb-ink text-white" : "bg-white text-cb-body",
                  )}
                >
                  {v === "structured" ? "By section" : "As markdown"}
                </button>
              ))}
            </div>
            <Button variant="outline" onClick={() => void copy()}>
              {copied ? "Copied" : "Copy the letter"}
            </Button>
            <a
              href={api.qualificationsUrl(data.setId)}
              className="cb-press rounded-cb-btn border border-cb-border-strong bg-white px-3 py-2 font-cb-sans text-[11px] font-medium text-cb-ink-text"
            >
              Letter of Qualifications
            </a>
            <a
              href={api.departureScheduleUrl(data.setId)}
              className="cb-press rounded-cb-btn border border-cb-border-strong bg-white px-3 py-2 font-cb-sans text-[11px] font-medium text-cb-ink-text"
            >
              Departure Schedule
            </a>
          </div>

          {/* The two companion documents are internal by default, and the reason is a real clause
              in both reference tenders. Stating it here is the difference between a working paper
              and something someone attaches to a bid by accident. */}
          <div className="mt-2 rounded-cb-card border border-cb-brass-line bg-cb-brass-tint px-3 py-2">
            <p className="font-cb-sans text-[10.5px] leading-[1.5] text-cb-brass-text">
              Those two open as <strong>internal working papers</strong>. Both reference tenders warn
              that qualifying a bid "may cause the tender to be disqualified", so the submission
              versions are opt-in and carry the tender's own clause as a warning. The safe route for
              a problem clause is a written query before the cut-off, not a qualification attached to
              the bid.
            </p>
          </div>

          {view === "markdown" ? (
            <pre className="mt-4 overflow-x-auto whitespace-pre-wrap rounded-cb-card border border-cb-border bg-cb-page p-4 font-cb-mono text-[10.5px] leading-[1.6] text-cb-ink-text">
              {doc.markdown}
            </pre>
          ) : (
            <div className="mt-4 flex flex-col gap-4">
              <Section label="INTRODUCTION" author="ai">
                <p className="font-cb-serif text-[12.5px] leading-[1.6] text-cb-ink-text">
                  {doc.intro}
                </p>
              </Section>

              {doc.pricing_schedule.length > 0 && (
                <Section label="PRICING SCHEDULE" author="injected">
                  <table className="w-full text-left">
                    <tbody>
                      {doc.pricing_schedule.map((row) => (
                        <tr key={row.item_id} className="border-b border-cb-divider last:border-0">
                          <td className="w-[56px] py-1.5 font-cb-mono text-[10px] text-cb-muted">
                            {row.item_id}
                          </td>
                          <td className="py-1.5 font-cb-sans text-[11px] text-cb-body">
                            {row.description}
                          </td>
                          <td className="py-1.5 text-right font-cb-mono text-[11px] font-semibold text-cb-ink-text">
                            {money(row.total)}
                          </td>
                        </tr>
                      ))}
                      <tr className="border-t-2 border-cb-border-strong">
                        <td />
                        <td className="pt-2 font-cb-sans text-[11px] font-semibold text-cb-ink-text">
                          Total
                        </td>
                        <td className="pt-2 text-right font-cb-mono text-[13px] font-semibold text-cb-ink-text">
                          {doc.price_str || money(doc.price)}
                        </td>
                      </tr>
                    </tbody>
                  </table>
                </Section>
              )}

              {doc.inclusions.length > 0 && (
                <Section label="INCLUSIONS" author="ai">
                  <Bullets items={doc.inclusions} />
                </Section>
              )}
              {doc.exclusions.length > 0 && (
                <Section label="EXCLUSIONS" author="ai">
                  <Bullets items={doc.exclusions} />
                </Section>
              )}

              {/* Appendix A is the one place the two authorships sit side by side, so it is the
                  one place the distinction is drawn hardest. */}
              <Section label={`APPENDIX A · ${doc.appendix.length} conditions`} author="mixed">
                {fromRegister.length > 0 && (
                  <>
                    <div className="mb-1 font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-navy">
                      FROM THE REGISTER · CONFIRMED, VERBATIM · {fromRegister.length}
                    </div>
                    <ul className="mb-3 flex flex-col gap-1.5">
                      {fromRegister.map((item, i) => (
                        <AppendixLine key={`r-${i}`} item={item} />
                      ))}
                    </ul>
                  </>
                )}
                {drafted.length > 0 && (
                  <>
                    <div className="mb-1 font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-brass-text">
                      DRAFTED FROM THE SCOPE · A PROPOSAL · {drafted.length}
                    </div>
                    <ul className="flex flex-col gap-1.5">
                      {drafted.map((item, i) => (
                        <AppendixLine key={`d-${i}`} item={item} />
                      ))}
                    </ul>
                  </>
                )}
                {!doc.appendix.length && (
                  <p className="font-cb-sans text-[11px] text-cb-muted">
                    No conditions — the register confirmed no departures and the scope proposed none.
                  </p>
                )}
              </Section>
            </div>
          )}

          <div className="mt-5 rounded-cb-card border border-cb-border bg-cb-panel px-4 py-3">
            <div className="font-cb-mono text-[10px] font-semibold tracking-cb-label text-cb-faint">
              REVERSIBLE UNTIL YOU SEND IT
            </div>
            <p className="mt-1 font-cb-sans text-[10.5px] leading-[1.55] text-cb-muted">
              SiteSource creates a Gmail draft only. Review the recipient, attachments and every
              condition in Gmail before you send it; sending remains your act. The client BQ is
              bound to the approved price revision and excludes internal cost and margin fields.
            </p>
          </div>
        </div>
      </div>
    </div>
  );
}

/** A section of the letter, labelled with who wrote it. `injected` is the important one: those
 *  figures came from the persisted estimate, not from a model. */
function Section({
  label,
  author,
  children,
}: {
  label: string;
  author: "ai" | "injected" | "mixed";
  children: React.ReactNode;
}) {
  const badge = {
    ai: { text: "AI DRAFTED", cls: "bg-cb-brass-tint text-cb-brass-text" },
    injected: { text: "INJECTED FROM THE ESTIMATE", cls: "bg-cb-info-fill text-cb-navy" },
    mixed: { text: "MIXED — SEE EACH LINE", cls: "bg-cb-panel text-cb-muted" },
  }[author];
  return (
    <section className="rounded-cb-card border border-cb-border bg-cb-page p-[14px]">
      <div className="mb-2 flex flex-wrap items-center gap-2">
        <SectionLabel>{label}</SectionLabel>
        <Chip className={cx("font-cb-mono text-[10px]", badge.cls)}>{badge.text}</Chip>
      </div>
      {children}
    </section>
  );
}

function Bullets({ items }: { items: string[] }) {
  return (
    <ul className="flex flex-col gap-1.5">
      {items.map((text, i) => (
        <li key={i} className="flex gap-2">
          <span className="mt-[6px] h-1 w-1 flex-none rounded-full bg-cb-brass" />
          <span className="font-cb-serif text-[11.5px] leading-[1.55] text-cb-body">{text}</span>
        </li>
      ))}
    </ul>
  );
}

function FinalPricingPanel({
  setId,
  pricing,
  pricingError,
  onError,
  onRefresh,
}: {
  setId: string;
  pricing: FinalPricingState | null;
  /** The backend's captured reason when final_pricing.state() itself failed. A read that FAILED
   *  is not a step that has not run — the same distinction the letter panel already makes — and
   *  rendering the "not reached yet" copy for a 500 pointed the operator at steps that were
   *  already done. */
  pricingError?: string;
  onError: (message: string) => void;
  onRefresh?: () => Promise<void> | void;
}) {
  const [building, setBuilding] = useState(false);
  if (!pricing) {
    if (pricingError) {
      return (
        <section className="rounded-cb-card border border-cb-bad bg-cb-bad-tint p-[14px]">
          <SectionLabel>FINAL BQ</SectionLabel>
          <p className="mt-1 font-cb-sans text-[11px] leading-[1.55] text-cb-bad-dark">
            The final BQ could not be read — this is the engine failing, not a missing step.
            Whatever is imported and confirmed is still there; retry once the fault below is
            addressed.
          </p>
          <p className="mt-2 font-cb-mono text-[10px] leading-[1.5] text-cb-bad-dark">
            {pricingError}
          </p>
        </section>
      );
    }
    return (
      <section className="rounded-cb-card border border-cb-amber bg-cb-negotiated/40 p-[14px]">
        <SectionLabel>FINAL BQ</SectionLabel>
        <p className="mt-1 font-cb-sans text-[11px] text-cb-ink-text">
          No authoritative combined BQ can be read yet. Import and price the client BQ, confirm
          every route, and award every sublet package.
        </p>
      </section>
    );
  }

  const { live, latest, stale } = pricing;
  const currentSaved = latest && !stale && latest.input_hash === live.input_hash ? latest : null;
  const build = async () => {
    setBuilding(true);
    try {
      await api.bridge.buildFinalPricing(setId);
      await onRefresh?.();
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : String(e));
    } finally {
      setBuilding(false);
    }
  };

  return (
    <section className="rounded-cb-card border border-cb-border-strong bg-cb-page p-[14px]">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            {/* The word "AUTHORITATIVE" is earned by readiness, not printed regardless of it — a
                total with blockers is a draft, and calling it authoritative is what let it be
                frozen and then refused at approval. */}
            <SectionLabel>
              {live.ready_for_approval ? "AUTHORITATIVE FINAL BQ" : "DRAFT — NOT READY FOR APPROVAL"}
            </SectionLabel>
            <Chip className={cx(
              "font-cb-mono text-[10px]",
              live.ready_for_approval
                ? "bg-cb-ok-tint text-cb-ok-dark"
                : "bg-cb-bad-tint text-cb-bad-dark",
            )}>
              {live.ready_for_approval ? "READY TO FREEZE" : `${live.blockers.length} BLOCKER(S)`}
            </Chip>
            {stale && (
              <Chip className="bg-cb-negotiated text-cb-amber font-cb-mono text-[10px]">
                SAVED REVISION IS STALE
              </Chip>
            )}
          </div>
          <p className="mt-1 max-w-[690px] font-cb-sans text-[10.5px] leading-[1.5] text-cb-muted">
            Every client BQ row appears once. Self-perform rows come from the build-up; sublet rows
            use the awarded unit rate on the client quantity. Comparison-only peer values never
            enter this total.
          </p>
        </div>
        <div className="text-right">
          <div className="font-cb-mono text-[10px] text-cb-faint">LIVE TENDER TOTAL</div>
          <div className="font-cb-mono text-[19px] font-semibold text-cb-ink-text">
            {live.currency} {money(live.tender_total)}
          </div>
        </div>
      </div>

      <div className="mt-3 grid grid-cols-2 gap-2 sm:grid-cols-4">
        {[
          ["Self-perform sell", live.self_perform_sell_total],
          ["Sublet sell", live.sublet_sell_total],
          ["Client-fixed", live.client_fixed_total],
          ["Known cost", live.known_cost_total],
        ].map(([label, value]) => (
          <div key={String(label)} className="rounded-cb-btn border border-cb-divider bg-cb-panel px-2.5 py-2">
            <div className="font-cb-mono text-[10px] text-cb-faint">{label}</div>
            <div className="mt-0.5 font-cb-mono text-[11px] font-semibold text-cb-ink-text">
              {money(Number(value ?? 0))}
            </div>
          </div>
        ))}
      </div>

      {live.blockers.map((message, index) => (
        <p key={index} className="mt-1.5 rounded-cb-btn border-l-[3px] border-l-cb-bad bg-cb-bad-tint/50 px-2.5 py-1 font-cb-sans text-[10.5px] leading-[1.5] text-cb-bad-dark">
          {message}
        </p>
      ))}
      {live.warnings.map((message, index) => (
        <p key={index} className="mt-1.5 rounded-cb-btn border-l-[3px] border-l-cb-amber bg-cb-negotiated/40 px-2.5 py-1 font-cb-sans text-[10.5px] leading-[1.5] text-cb-ink-text">
          {message}
        </p>
      ))}

      <div className="mt-3 max-h-[360px] overflow-auto rounded-cb-btn border border-cb-divider">
        <table className="w-full min-w-[820px] text-left">
          <thead className="sticky top-0 bg-cb-panel">
            <tr className="font-cb-mono text-[10px] uppercase tracking-cb-chip text-cb-faint">
              <th className="px-2 py-1.5">Ref</th>
              <th className="px-2 py-1.5">Description</th>
              <th className="px-2 py-1.5">Route / source</th>
              <th className="px-2 py-1.5 text-right">Qty</th>
              <th className="px-2 py-1.5 text-right">Rate</th>
              <th className="px-2 py-1.5 text-right">Amount</th>
            </tr>
          </thead>
          <tbody>
            {live.rows.map((row) => (
              <tr key={row.row_key} className={cx(
                "border-t border-cb-divider font-cb-sans text-[10.5px]",
                Boolean(row.blockers.length) && "bg-cb-bad-tint/30",
              )}>
                <td className="px-2 py-1.5 font-cb-mono text-cb-ink-text">{row.full_ref}</td>
                <td className="max-w-[360px] px-2 py-1.5 text-cb-body">{row.description}</td>
                <td className="px-2 py-1.5 text-cb-muted">
                  {row.route || "undecided"} · {row.firm_name || row.sell_source || row.cost_source || "—"}
                </td>
                <td className="px-2 py-1.5 text-right font-cb-mono">{row.qty ?? "—"} {row.unit}</td>
                <td className="px-2 py-1.5 text-right font-cb-mono">{row.rate_to_submit == null ? "—" : money(row.rate_to_submit)}</td>
                <td className="px-2 py-1.5 text-right font-cb-mono font-semibold">{row.amount == null ? "—" : money(row.amount)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <div className="mt-3 flex flex-wrap items-center gap-2">
        {/* Freeze is disabled while blockers stand: the backend refuses it with a 409 too, but a
            live button over a draft total invited the click the server then rejected. One flag now
            drives the banner, the label and this button. */}
        <Button
          variant="brass"
          onClick={() => void build()}
          disabled={building || !live.ready_for_approval}
          disabledReason={
            !live.ready_for_approval && !building
              ? `${live.blockers.length} blocker(s) must clear before this BQ can be frozen.`
              : undefined
          }
        >
          {building ? "Freezing…" : currentSaved ? `Rebuild ${currentSaved.revision_id}` : "Freeze this final BQ"}
        </Button>
        {currentSaved && (
          <>
            <a href={api.bridge.finalPricingWorkbookUrl(setId, currentSaved.revision_id, "client")}
               className="cb-press rounded-cb-btn border border-cb-border-strong bg-white px-3 py-2 font-cb-sans text-[11px] font-medium text-cb-ink-text">
              Client priced BQ
            </a>
            <a href={api.bridge.finalPricingWorkbookUrl(setId, currentSaved.revision_id, "internal")}
               className="cb-press rounded-cb-btn border border-cb-border-strong bg-white px-3 py-2 font-cb-sans text-[11px] font-medium text-cb-ink-text">
              Internal audit workbook
            </a>
            <a href={api.bridge.finalOfferUrl(setId, currentSaved.revision_id)}
               className="cb-press rounded-cb-btn border border-cb-border-strong bg-white px-3 py-2 font-cb-sans text-[11px] font-medium text-cb-ink-text">
              Offer draft
            </a>
            <span className="font-cb-mono text-[10px] text-cb-muted">
              {currentSaved.revision_id} · BQ rev {currentSaved.bq_rev}
            </span>
          </>
        )}
      </div>
    </section>
  );
}

// ---------------------------------------------------------------------------
// The back of the funnel: final approval, then submission (nodes 46–48).
// ---------------------------------------------------------------------------
// The same rules the rest of the product lives by, at the point they matter most — this is the
// screen where the tender actually leaves the building:
//   * THE VERDICT IS THE HUMAN'S. The machine assembles the letter and surfaces a checklist; a
//     person presses Approve or Revise. Nothing here is inferred.
//   * SUBMISSION IS IMPOSSIBLE WITHOUT AN APPROVE — a hard precondition the backend enforces (409),
//     restated on screen so the Submit control is not even offered before it.
//   * NOTHING IS FABRICATED. An unknown deadline says "deadline unknown", never an invented pass;
//     proof is what the operator types, never generated.

type Doc = LetterResponse["letter"];

/** One line of the final-review checklist. `navy` = a deterministic fact; `bad` = a failed check
 *  (the one authorship colour that stops a submission being sensible). */
function CheckLine({ ok, label, detail }: { ok: boolean; label: string; detail: string }) {
  return (
    <li className="flex items-start gap-2">
      <span
        className={cx(
          "mt-[1px] flex h-4 w-4 flex-none items-center justify-center rounded-full font-cb-mono text-[10px] font-semibold",
          ok ? "bg-cb-info-fill text-cb-navy" : "bg-cb-bad-tint text-cb-bad-dark",
        )}
        aria-hidden
      >
        {ok ? "✓" : "!"}
      </span>
      <span className="font-cb-sans text-[11px] leading-[1.5]">
        <span className={cx("font-semibold", ok ? "text-cb-ink-text" : "text-cb-bad-dark")}>
          {label}
        </span>
        <span className="text-cb-muted"> — {detail}</span>
      </span>
    </li>
  );
}

function SubmitPanel({
  data,
  doc,
  finalPricing,
  onError,
  onRefresh,
}: {
  data: SetData;
  doc: Doc | null;
  finalPricing: FinalPricingState | null;
  onError: (message: string) => void;
  onRefresh?: () => Promise<void> | void;
}) {
  const state: BridgeSubmissionState | null = data.submission;
  const approval = state?.approval ?? null;
  const submission = state?.submission ?? null;
  const isApproved = approval?.verdict === "approve" && Boolean(state?.approval_current);
  const currentRevision = finalPricing?.latest && !finalPricing.stale
    && finalPricing.latest.input_hash === finalPricing.live.input_hash
    ? finalPricing.latest
    : null;

  const [rationale, setRationale] = useState("");
  const [proof, setProof] = useState("");
  const [recipient, setRecipient] = useState("");
  const [draftSubject, setDraftSubject] = useState("");
  const [draftBody, setDraftBody] = useState("");
  const [draftNotice, setDraftNotice] = useState("");
  const [busy, setBusy] = useState<"" | "approve" | "revise" | "draft" | "submit">("");

  const reviewApproved = data.gates.review;

  // The final-review checklist, surfaced from what already exists. Deterministic reads — no model.
  const departures = doc?.appendix.filter((a) => a.source === "register").length ?? 0;
  const exclusions = doc?.exclusions.length ?? 0;
  const finalReady = Boolean(currentRevision?.ready_for_approval);
  const checks = [
    { ok: reviewApproved, label: "Review register approved",
      detail: reviewApproved
        ? "the departures were signed off"
        : "the register is NOT approved — these terms are unread (Register tab)" },
    // `data.scope` is the DRAFT; `data.gates.scope` is the approval. The step strip reads the gate
    // and this checklist read the draft, so one screen said frozen while the other said waiting —
    // and this is the one immediately above Submit.
    { ok: Boolean(data.gates.scope), label: "Scope frozen",
      detail: data.gates.scope
        ? "the scope of record is approved"
        : data.scope
          ? "additions are compiled but nobody has frozen them (Register · additions)"
          : "no scope of record yet (Register · additions)" },
    { ok: finalReady, label: "Final BQ revision ready",
      detail: finalReady
        ? `${currentRevision?.revision_id} · ${currentRevision?.currency} ${money(currentRevision?.tender_total ?? 0)}`
        : finalPricing?.live.blockers.length
          ? `${finalPricing.live.blockers.length} blocker(s) remain above`
          : "freeze the current item-by-item final BQ above" },
    // NOT hardcoded true any more. A tick beside "Confirmed departures & exclusions" on a letter
    // with zero of each said the same thing about a tender somebody worked through and one where
    // the register was never read, on the last checklist before Submit. Zero of both is a state to
    // look at, not one to tick.
    { ok: Boolean(doc) && (departures > 0 || exclusions > 0), label: "Confirmed departures & exclusions",
      detail: doc
        ? `${departures} confirmed departure(s), ${exclusions} exclusion(s) in the letter`
        : "use the reviewed register and final offer attachment; no legacy letter was assembled" },
  ];

  const run = async (
    kind: "approve" | "revise" | "draft" | "submit", fn: () => Promise<unknown>,
  ) => {
    setBusy(kind);
    try {
      await fn();
      await onRefresh?.();
      if (kind === "revise") setRationale("");
      if (kind === "submit") setProof("");
    } catch (e: unknown) {
      onError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy("");
    }
  };

  // --- SUBMITTED: show the frozen record, nothing more to do ---
  if (submission) {
    const onTime =
      submission.on_time == null
        ? { text: "deadline unknown", cls: "bg-cb-panel text-cb-muted" }
        : submission.on_time === 1
          ? { text: "ON TIME", cls: "bg-cb-ok-tint text-cb-ok-dark" }
          : { text: "AFTER THE DEADLINE", cls: "bg-cb-bad-tint text-cb-bad-dark" };
    return (
      <section className="rounded-cb-card border border-cb-ok bg-cb-ok-tint/40 p-[14px]">
        <div className="flex flex-wrap items-center gap-2">
          <SectionLabel>SUBMITTED</SectionLabel>
          <Chip className={cx("font-cb-mono text-[10px]", onTime.cls)}>{onTime.text}</Chip>
        </div>
        <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 font-cb-sans text-[11px]">
          <dt className="text-cb-faint">Submitted</dt>
          <dd className="text-cb-ink-text">
            {submission.submitted_at} · by {submission.submitted_by}
          </dd>
          <dt className="text-cb-faint">Approved</dt>
          <dd className="text-cb-ink-text">{submission.approval_ref || "—"}</dd>
          <dt className="text-cb-faint">Deadline</dt>
          <dd className="text-cb-ink-text">{submission.deadline || "unknown"}</dd>
          <dt className="text-cb-faint">Price submitted</dt>
          <dd className="font-cb-mono text-cb-ink-text">
            {submission.price_str || money(submission.price_snapshot ?? 0)}
          </dd>
          <dt className="text-cb-faint">Proof</dt>
          <dd className="text-cb-ink-text">{submission.proof || "— none recorded —"}</dd>
        </dl>
        <p className="mt-2 font-cb-sans text-[10px] leading-[1.5] text-cb-muted">
          This is the FROZEN letter as it went out. Editing the estimate now changes the draft
          above, never this record.
        </p>
      </section>
    );
  }

  // --- PRICED → NOT YET APPROVED → APPROVED (ready to submit) ---
  return (
    <section className="rounded-cb-card border border-cb-brass-line bg-cb-warm p-[14px]">
      <div className="flex flex-wrap items-center gap-2">
        <SectionLabel>FINAL APPROVAL &amp; SUBMISSION</SectionLabel>
        <Chip
          className={cx(
            "font-cb-mono text-[10px]",
            isApproved ? "bg-cb-ok-tint text-cb-ok-dark" : "bg-cb-panel text-cb-muted",
          )}
        >
          {isApproved ? "APPROVED" : approval?.verdict === "revise" ? "REVISE REQUESTED" : "NOT YET APPROVED"}
        </Chip>
      </div>

      <ul className="mt-2 flex flex-col gap-1.5">
        {checks.map((c) => (
          <CheckLine key={c.label} ok={c.ok} label={c.label} detail={c.detail} />
        ))}
      </ul>

      {/*
        DOES THE MONEY COME OUT THE OTHER SIDE EXACTLY ONCE?

        This is in front of the signature because it is the one thing the checks above cannot say.
        A basis nothing claims sits OUTSIDE the bill: every line can be priced, `unpriced` and
        `placeholders` can both be empty, and a third of the direct cost can still be missing —
        which is exactly what happened, to the tune of HK$3,038,117. Cost that reaches no rate is
        not saved; General Preambles ¶6 gives it away for the life of a remeasured contract.

        It WARNS and does not block. A basis nothing claims may genuinely not be required by this
        contract, and arithmetic cannot tell which — refusing a correct tender would make the
        product wrong more often than the estimator is. What it does instead is put the verdict
        under the button and freeze it onto the signature, so an approval given over an
        unconserved model is a fact on the record rather than a memory.
      */}
      {/* THREE STATES, not two. The sentence is non-empty on good news as well as bad, so branching
          on it would print a red alarm over "every basis balances" — a banner that cries wolf on
          every clean tender is a banner nobody reads on the one that is not. And a check that could
          not run is neither: it is amber, and it says so. */}
      {/* A FOURTH STATE, and it is the one that was invisible. `state` is null both when nothing has
          been approved yet AND when the read failed, so a 500 on the submission endpoint deleted all
          three banners below — including the amber one whose entire job is to say the check did not
          run. The warning about a missing check was itself removed by a missing read. Loudest of the
          four, because signing without knowing what the arithmetic said is worse than signing over
          an answer you can see. */}
      {data.failures.submission && (
        <div className="mt-2 rounded-cb-btn border-l-[3px] border-l-cb-bad bg-cb-bad-tint px-2.5 py-1.5">
          <div className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-bad-dark">
            NOT KNOWN — THE READ FAILED
          </div>
          <p className="font-cb-sans text-[11px] leading-[1.55] text-cb-bad-dark">
            This tender's approval state could not be read ({data.failures.submission}), so nothing
            below is known: not whether the cost comes out once, not whether the check ran, and not
            whether somebody has already approved this. Reload before you sign anything.
          </p>
        </div>
      )}
      {!data.failures.submission && state?.conservation_clean === false && (
        <div className="mt-2 rounded-cb-btn border-l-[3px] border-l-cb-bad bg-cb-bad-tint px-2.5 py-1.5">
          <div className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-bad-dark">
            THE COST DOES NOT COME OUT ONCE
          </div>
          <p className="font-cb-sans text-[11px] leading-[1.55] text-cb-bad-dark">
            {state.conservation}
          </p>
        </div>
      )}
      {!data.failures.submission && state?.conservation_clean === null && state?.conservation && (
        <div className="mt-2 rounded-cb-btn border-l-[3px] border-l-cb-amber bg-cb-negotiated/60 px-2.5 py-1.5">
          <div className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-amber">
            NOT CHECKED
          </div>
          <p className="font-cb-sans text-[11px] leading-[1.55] text-cb-ink-text">
            {state.conservation} You are signing without that check having run.
          </p>
        </div>
      )}

      {/* What the arithmetic said when somebody signed, which is not the same question as what it
          says now — and a model edited after approval is exactly where the two part company. */}
      {/* A verdict recorded before the column existed carries no sentence, and silence there would
          read as "it was fine when they signed". It was not checked; that is what is said. */}
      {approval && !approval.conservation && (
        <div className="mt-2 rounded-cb-btn border-l-[3px] border-l-cb-amber bg-cb-negotiated/60 px-2.5 py-1.5">
          <div className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-amber">
            AT THE MOMENT OF APPROVAL
          </div>
          <p className="font-cb-sans text-[11px] leading-[1.55] text-cb-ink-text">
            This verdict was recorded before the conservation check existed, so nothing is known
            about whether the cost came out once when it was signed.
          </p>
        </div>
      )}
      {approval?.conservation && approval.conservation !== state?.conservation && (
        <div className="mt-2 rounded-cb-btn border-l-[3px] border-l-cb-amber bg-cb-negotiated/60 px-2.5 py-1.5">
          <div className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-amber">
            AT THE MOMENT OF APPROVAL
          </div>
          <p className="font-cb-sans text-[11px] leading-[1.55] text-cb-ink-text">
            {approval.conservation}
          </p>
        </div>
      )}

      {approval?.verdict === "revise" && approval.rationale && (
        <div className="mt-2 rounded-cb-btn border-l-[3px] border-l-cb-amber bg-cb-negotiated/60 px-2.5 py-1.5">
          <div className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-amber">
            REVISE — WHAT TO CORRECT
          </div>
          <p className="font-cb-serif text-[11.5px] leading-[1.5] text-cb-ink-text">
            {approval.rationale}
          </p>
        </div>
      )}

      {!isApproved ? (
        <div className="mt-3">
          <textarea
            value={rationale}
            onChange={(e) => setRationale(e.target.value)}
            placeholder="If revising: what must be corrected before this goes out (required to Revise)"
            rows={2}
            className="w-full rounded-cb-btn border border-cb-border-strong bg-white px-2.5 py-1.5 text-[11px] leading-relaxed text-cb-ink-text"
          />
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <Button
              variant="brass"
              disabled={busy !== "" || !currentRevision?.ready_for_approval}
              onClick={() => void run("approve", () => api.bridge.finalApproval(
                data.setId, "approve", "", undefined, currentRevision?.revision_id ?? ""))}
            >
              {busy === "approve" ? "Recording…" : "Approve for submission"}
            </Button>
            <Button
              variant="amber"
              disabled={busy !== "" || !rationale.trim()}
              onClick={() =>
                void run("revise", () =>
                  api.bridge.finalApproval(data.setId, "revise", rationale.trim()))
              }
            >
              {busy === "revise" ? "Recording…" : "Request a revision"}
            </Button>
            <span className="font-cb-sans text-[10px] text-cb-muted">
              The verdict is yours — the machine only assembled the letter.
            </span>
          </div>
        </div>
      ) : (
        <div className="mt-3 rounded-cb-card border border-cb-border bg-cb-page p-3">
          <div className="font-cb-mono text-[10px] font-semibold tracking-cb-label text-cb-faint">
            CREATE THE CLIENT DRAFT · THEN RECORD WHAT WENT OUT
          </div>
          <p className="mt-1 font-cb-sans text-[10.5px] leading-[1.5] text-cb-muted">
            Gmail receives a draft only — never an automatic send. It carries the approved client
            priced BQ and offer, with no internal costs, firms or margin. After you review and send
            it in Gmail or the client portal, record the proof separately below.
          </p>
          <div className="mt-2 grid gap-2 sm:grid-cols-2">
            <input
              value={recipient}
              onChange={(e) => setRecipient(e.target.value)}
              placeholder="Client / main contractor email"
              className="w-full rounded-cb-btn border border-cb-border-strong bg-white px-2.5 py-1.5 font-cb-sans text-[11px] text-cb-ink-text"
            />
            <input
              value={draftSubject}
              onChange={(e) => setDraftSubject(e.target.value)}
              placeholder="Subject (leave blank for the safe default)"
              className="w-full rounded-cb-btn border border-cb-border-strong bg-white px-2.5 py-1.5 font-cb-sans text-[11px] text-cb-ink-text"
            />
          </div>
          <textarea
            value={draftBody}
            onChange={(e) => setDraftBody(e.target.value)}
            placeholder="Cover email (leave blank for the revision-bound default)"
            rows={3}
            className="mt-2 w-full rounded-cb-btn border border-cb-border-strong bg-white px-2.5 py-1.5 font-cb-sans text-[11px] leading-relaxed text-cb-ink-text"
          />
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <Button
              variant="brass"
              disabled={busy !== "" || !recipient.trim() || !currentRevision}
              onClick={() => void run("draft", async () => {
                const result = await api.bridge.createSubmissionDraft(
                  data.setId, currentRevision?.revision_id ?? "", recipient.trim(),
                  draftSubject.trim(), draftBody.trim());
                setDraftNotice(result.message || `Draft ${result.gmail_draft_id || "prepared"}`);
              })}
            >
              {busy === "draft" ? "Creating Gmail draft…" : "Create Gmail draft"}
            </Button>
            {draftNotice && (
              <span className="font-cb-sans text-[10px] text-cb-ok-dark">{draftNotice}</span>
            )}
          </div>
          {(state?.submission_drafts?.length ?? 0) > 0 && (
            <p className="mt-1 font-cb-mono text-[10px] text-cb-muted">
              Latest draft: {state?.submission_drafts[0]?.status} · revision {state?.submission_drafts[0]?.price_revision_id}
              {state?.submission_drafts[0]?.gmail_draft_id
                ? ` · Gmail ${state.submission_drafts[0].gmail_draft_id}` : ""}
            </p>
          )}

          <div className="my-3 border-t border-cb-divider" />
          <input
            value={proof}
            onChange={(e) => setProof(e.target.value)}
            placeholder="Submission proof — portal reference or filename (stored as typed)"
            className="mt-2 w-full rounded-cb-btn border border-cb-border-strong bg-white px-2.5 py-1.5 font-cb-mono text-[11px] text-cb-ink-text"
          />
          <div className="mt-2 flex items-center gap-2">
            <Button
              variant="dark"
              disabled={busy !== "" || !state?.approval_current}
              onClick={() => void run("submit", () => api.bridge.submit(data.setId, proof.trim()))}
            >
              {busy === "submit" ? "Submitting…" : "Record submission"}
            </Button>
            {!state?.deadline_known && (
              <span className="font-cb-sans text-[10px] text-cb-muted">
                Deadline unknown — the record will not claim on-time or late.
              </span>
            )}
          </div>
        </div>
      )}
    </section>
  );
}

// The combined tender total — self-perform priced bill + awarded sublet packages, every gap and
// double-count NAMED, fork 5's normalisation questions shown beside the figure so a raw
// composition can never read as a settled price. A pure read; nothing here rewrites the letter.
function CombinedPanel({ setId }: { setId: string }) {
  const [combined, setCombined] = useState<BridgeCombinedPricing | null>(null);

  useEffect(() => {
    let live = true;
    api.bridge
      .combinedPricing(setId)
      .then((c) => live && setCombined(c))
      .catch(() => live && setCombined(null));
    return () => {
      live = false;
    };
  }, [setId]);

  if (!combined) return null;
  const fmt = (v: number | null) => (v == null ? "—" : money(v));
  const healthy = !combined.gaps.length && !combined.double_counts.length;

  return (
    <section className="mt-4 rounded-cb-card border border-cb-border bg-cb-page p-[14px]">
      <div className="flex flex-wrap items-center gap-2">
        <SectionLabel>THE WHOLE TENDER · BOTH ENGINES</SectionLabel>
        <Chip
          className={cx(
            "font-cb-mono text-[10px]",
            healthy ? "bg-cb-info-fill text-cb-navy" : "bg-cb-bad-tint text-cb-bad-dark",
          )}
        >
          {healthy ? "EVERY PACKAGE PRICED ONCE" : `${combined.gaps.length + combined.double_counts.length} PROBLEM(S)`}
        </Chip>
      </div>

      <dl className="mt-2 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 font-cb-sans text-[11px]">
        <dt className="text-cb-faint">Self-perform (priced bill)</dt>
        <dd className="font-cb-mono text-cb-ink-text">{fmt(combined.self_perform_total)}</dd>
        <dt className="text-cb-faint">Sublet (awarded returns)</dt>
        <dd className="font-cb-mono text-cb-ink-text">{fmt(combined.sublet_total)}</dd>
        <dt className="text-cb-faint">Combined</dt>
        <dd className="font-cb-mono text-[13px] font-semibold text-cb-ink-text">
          {fmt(combined.combined_total)}
        </dd>
        {combined.displaced_estimate_total > 0 && (
          <>
            <dt className="text-cb-faint">Displaced estimate</dt>
            <dd className="font-cb-mono text-cb-muted">
              {fmt(combined.displaced_estimate_total)} — what the estimate said for the sublet
              items; shown beside the awards, never added to them
            </dd>
          </>
        )}
      </dl>

      {combined.gaps.map((g, i) => (
        <p key={`g-${i}`} className="mt-1.5 rounded-cb-btn border-l-[3px] border-l-cb-bad bg-cb-bad-tint/50 px-2.5 py-1 font-cb-sans text-[10.5px] leading-[1.5] text-cb-bad-dark">
          {g}
        </p>
      ))}
      {combined.double_counts.map((d, i) => (
        <p key={`d-${i}`} className="mt-1.5 rounded-cb-btn border-l-[3px] border-l-cb-bad bg-cb-bad-tint/50 px-2.5 py-1 font-cb-sans text-[10.5px] leading-[1.5] text-cb-bad-dark">
          {d}
        </p>
      ))}
      {combined.notes.map((n, i) => (
        <p key={`n-${i}`} className="mt-1.5 font-cb-sans text-[10.5px] leading-[1.5] text-cb-muted">
          {n}
        </p>
      ))}

      <div className="mt-2 rounded-cb-card border border-cb-brass-line bg-cb-brass-tint px-3 py-2">
        <div className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-brass-text">
          OPEN BEFORE THIS FIGURE GOES NEAR THE LETTER
        </div>
        <ul className="mt-1 flex flex-col gap-0.5">
          {combined.open_questions.map((q, i) => (
            <li key={i} className="font-cb-sans text-[10.5px] leading-[1.5] text-cb-brass-text">
              — {q}
            </li>
          ))}
        </ul>
      </div>
    </section>
  );
}

function AppendixLine({ item }: { item: LetterAppendixItem }) {
  const fromRegister = item.source === "register";
  return (
    <li
      className={cx(
        "flex gap-2 rounded-cb-btn border-l-[3px] px-2.5 py-1.5",
        fromRegister ? "border-l-cb-navy bg-cb-info/40" : "border-l-cb-brass bg-cb-selected/50",
      )}
    >
      <span className="font-cb-serif text-[11.5px] leading-[1.55] text-cb-ink-text">
        {item.text}
      </span>
    </li>
  );
}
