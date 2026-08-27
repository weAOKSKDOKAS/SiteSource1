// WHERE THIS TENDER STANDS — computed from what is already loaded, with no model call at all.
//
// THE PROBLEM IT FIXES. Opening a tender landed you on Documents: for a real 206-part binder that
// is a wall of parts beside a column of page-render errors, and it tells you nothing about where
// the job is. The screen that was MEANT to tell you — the Brain — said "No briefing yet" until you
// spent an hour running a review, and then reported "0 findings · it proposed nothing" if the
// tender had not been read yet. So the one screen whose job is orientation was the one screen that
// could not orient you.
//
// THE SPLIT THIS RESTORES. The app knows a great deal about a tender the instant a binder lands:
// how many parts, which gates are shut, whether a bill is in, how many register lines still want a
// verdict. None of that needs a model — it is state, and it is already in `SetData` because the
// shell loads it for the step chips. What a MODEL adds is reading and judgement on top: what the
// terms mean, where two documents disagree, which of several open things matters most.
//
// So this board is the floor and the briefing is the ceiling. The floor is always there, instant,
// and free. That ordering is the same rule the rest of the product runs on — a measurement
// outranks a model proposal — applied to the screen that had it backwards.
//
// ABSENCE IS NAMED. A read that FAILED is not the same as a step that has not run, and both are
// different from a step with nothing in it. `data.failures` carries the first; this says so rather
// than reporting a confident zero about something nobody could load.

import type { SetData } from "./App";
import type { TabId } from "./chrome";
import { SectionLabel, cx } from "./ui";

type Tone = "done" | "open" | "waiting" | "unknown";

interface Row {
  label: string;
  tone: Tone;
  detail: string;
  tab: TabId;
}

const TONE_MARK: Record<Tone, string> = {
  done: "✓",
  open: "●",
  waiting: "·",
  unknown: "?",
};

const TONE_CLS: Record<Tone, string> = {
  done: "text-cb-ok-dark",
  open: "text-cb-brass-text",
  waiting: "text-cb-muted",
  unknown: "text-cb-bad-dark",
};

/** Human words for the recorded verdict — the board printed the raw enum ("recorded: no_bid"). */
const BID_LABEL: Record<string, string> = { bid: "BID", no_bid: "NO BID", clarify: "CLARIFY" };

/** One plain sentence for the top of the screen. Deliberately about the STAGE rather than a
 *  count — "where am I" is the question somebody opening a tender is actually asking. */
function headline(data: SetData): string {
  // The order IS nextFor's order, so the sentence at the top and the action underneath cannot name
  // two different stages. It runs through the bid decision (which the old headline skipped, so a
  // recorded NO BID was invisible and a tender awaiting its first decision read as "no bill yet").
  if (!data.gates.manifest) return "The split is proposed. Nobody has approved it yet.";
  if (!data.parts?.count) return "The split is approved, but no part came out of it.";
  if (!data.register) return "The parts are cut. The contract has not been reviewed yet.";
  if (!data.gates.review) return "The review has run. Its register still wants your verdicts.";
  if (data.bidVerdict === "no_bid") return "Recorded NO BID. Nothing downstream is waiting on you.";
  if (!data.bidVerdict) return "The terms are read. Bid or no-bid is the next decision.";
  if (Boolean(data.submission?.submission)) return "Submitted. What remains is the outcome.";
  if (!data.hasBill) return "The tender is on. No bill of quantities has been priced yet.";
  return "Everything upstream is approved. This tender is at the price.";
}

/** The gates and the stock, as facts. Every row names the screen that owns it. */
function rows(data: SetData): Row[] {
  const failed = (key: string) => data.failures[key];
  const partCount = data.parts?.count ?? 0;
  const unreadable = data.parts?.unreadable ?? 0;
  // Count from the SAME vocabulary the register writes. There is no `proposed` status — the
  // register's states are rule_flagged | candidate | uncovered | unresolved | citation_failed |
  // confirmed | dismissed | query — so reading `statuses.proposed` reported 0 undecided on every
  // tender, however many lines were still open (the "0 line(s) still want a verdict" bug). Decided
  // INCLUDES a query, exactly as Register.tsx does (a negotiated line is a decision); undecided is
  // everything else, so the two surfaces can never disagree again.
  const statuses = data.register?.status_counts ?? {};
  const total = Object.values(statuses).reduce((sum, n) => sum + n, 0);
  const decided = (statuses.confirmed ?? 0) + (statuses.dismissed ?? 0) + (statuses.query ?? 0);
  const undecided = total - decided;

  const out: Row[] = [];

  out.push({
    label: "The binder",
    // The tone has to consult the same failed() the detail does, or a read that 500'd shows a
    // green tick beside "the parts could not be read".
    tone: failed("parts") ? "unknown" : data.gates.manifest ? "done" : "open",
    tab: "documents",
    detail: failed("parts")
      ? `the parts could not be read (${failed("parts")}) — this is a gap in the read, not an empty tender`
      : data.gates.manifest
        ? `${partCount} part(s) cut and the split approved` +
          (unreadable ? ` · ${unreadable} could not be read` : "")
        : "the split is proposed and waiting for somebody to approve it",
  });

  out.push({
    label: "The review",
    tone: failed("register") ? "unknown" : !data.register ? "waiting"
      : data.gates.review ? "done" : "open",
    tab: "register",
    detail: failed("register")
      ? `the register could not be read (${failed("register")})`
      : !data.register
        ? "has not run — the contract has not been read against your positions"
        : data.gates.review
          ? `approved · ${decided} decided`
          : `${undecided} line(s) still want a verdict, ${decided} decided`,
  });

  out.push({
    label: "The bid decision",
    tone: failed("bid") ? "unknown"
      : data.bidVerdict ? "done" : data.register ? "open" : "waiting",
    tab: "bid",
    detail: failed("bid")
      ? `the bid decision could not be read (${failed("bid")})`
      : data.bidVerdict
        ? `recorded: ${BID_LABEL[data.bidVerdict] ?? data.bidVerdict}`
        : data.register
          ? "not recorded — the terms are read, so this is the first real decision"
          : "waits on the review, because deciding before reading the terms is guessing",
  });

  out.push({
    label: "The scope additions",
    // The gate is authoritative (from the set row), so the tone stays honest even if the scope
    // DRAFT read failed; the detail says so rather than claiming "not compiled".
    tone: data.gates.scope ? "done" : data.scope ? "open" : "waiting",
    tab: "register",
    detail: data.gates.scope
      ? "frozen — the register's confirmed positions are the offer's scope"
      : failed("scope")
        ? `the scope draft could not be read (${failed("scope")})`
        : data.scope
          ? "compiled and waiting to be frozen (Register · additions)"
          : "not compiled yet — open the additions in the register",
  });

  out.push({
    label: "The price",
    tone: data.hasBill ? "open" : "waiting",
    tab: "price",
    detail: data.hasBill
      ? "the client's bill is imported and the engine is pricing from it"
      : "no bill of quantities imported — the engine prices the client's own bill",
  });

  // The offer's real lifecycle: submitted → approved (and the approval still current) → a revision
  // was requested → waiting. Reading "approved" off the mere PRESENCE of an approval object called
  // a superseded approval current and a `revise` "approved and not yet submitted"; and the tone's
  // `hasBill ? "waiting" : "waiting"` was a dead branch. It now mirrors Offer.tsx's isApproved.
  const approvalVerdict = data.submission?.approval?.verdict;
  const approvedNow = approvalVerdict === "approve" && Boolean(data.submission?.approval_current);
  out.push({
    label: "The offer",
    tone: failed("submission") ? "unknown"
      : data.submission?.submission ? "done"
      : approvedNow || approvalVerdict === "revise" ? "open"
      : "waiting",
    tab: "offer",
    detail: failed("submission")
      ? `the approval state could not be read (${failed("submission")})`
      : data.submission?.submission
        ? "submitted"
        : approvedNow
          ? "approved and not yet submitted"
          : approvalVerdict === "approve"
            ? "the price changed after approval — re-approve the offer"
            : approvalVerdict === "revise"
              ? "a revision was requested — back with the estimator"
              : "waits on a price to put in it",
  });

  return out;
}

export function Standing({
  data,
  onGo,
}: {
  data: SetData;
  /** Navigation only — every row points at the screen that owns the act, and the act stays
   *  there. This board reports; it decides nothing, exactly like the briefing under it. */
  onGo: (tab: TabId) => void;
}) {
  const board = rows(data);

  return (
    <section className="flex flex-col gap-4">
      <p className="max-w-[62ch] font-cb-serif text-[17px] leading-[1.45] text-cb-ink-text">
        {headline(data)}
      </p>

      {/* The next-action lived here AND on the shell's NEXT strip above every tab — the same
          sentence and button twice, ~30px apart, on the Brain. The strip is universal, so the
          board keeps to what it is: the state, in rows. */}
      <div>
        <SectionLabel>WHERE IT STANDS — NO MODEL INVOLVED, THIS IS JUST THE STATE</SectionLabel>
        <div className="mt-2 overflow-hidden rounded-cb-card border border-cb-border">
          {board.map((row, i) => (
            <button
              key={row.label}
              type="button"
              onClick={() => onGo(row.tab)}
              className={cx(
                "cb-row flex w-full items-baseline gap-3 px-3 py-2.5 text-left",
                i > 0 && "border-t border-cb-divider",
              )}
            >
              <span
                aria-hidden
                className={cx("w-[12px] flex-none font-cb-mono text-[11px]", TONE_CLS[row.tone])}
              >
                {TONE_MARK[row.tone]}
              </span>
              <span className="w-[112px] flex-none font-cb-sans text-[12px] font-semibold text-cb-ink-text">
                {row.label}
              </span>
              <span className="min-w-0 flex-1 font-cb-sans text-[11.5px] leading-[1.5] text-cb-muted">
                {row.detail}
              </span>
            </button>
          ))}
        </div>
      </div>
    </section>
  );
}
