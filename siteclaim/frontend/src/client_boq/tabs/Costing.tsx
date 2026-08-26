// Costing — the bill in, the priced bill and a live Excel model out.
//
// The screen is laid out in the order somebody actually reads it: what the engine concluded about
// the programme (and whether it trusts itself), then the rates, then the assumptions behind them.
// The workbook download is the deliverable, and it is a MODEL rather than a report — the estimator
// changes a blue cell on 01 Inputs and every rate recalculates in Excel with the app switched off.
//
// Nothing here blocks. The register warns and the checks warn; the sweep is the app's only hard stop.

import { useCallback, useEffect, useState } from "react";
import { api, isNotYet, readFailure } from "../api";
import { BillPicker } from "../BillPicker";
import { Ask } from "../costing/Ask";
import { Conditions } from "../costing/Conditions";
import { Outstanding } from "../Outstanding";
import type {
  AssumptionRow,
  CostingCheck,
  CostingResponse,
  MobilisationResponse,
  MobStrategy,
  PricedRow,
  StoredProgrammeChoice,
  WhatIfApplyResponse,
  WhatIfResponse,
} from "../types";
import { Button, SectionLabel, WaitingOn, cx, formatNorm, money } from "../ui";

const VERDICTS = ["Accepted", "Revised", "Rejected"];

export function Costing({
  setId,
  onError,
}: {
  setId: string;
  onError: (msg: string) => void;
}) {
  const [data, setData] = useState<CostingResponse | null>(null);
  const [loading, setLoading] = useState(true);
  // The engine failing is NOT the same state as no bill having been imported, and this screen used
  // to render them identically: any throw set `data` to null, so a 500 out of the costing run
  // produced "No bill of quantities yet" with a bill picker under it — a screen actively inviting
  // an estimator to re-import a bill that is already there. `GET /costing` re-runs the whole
  // engine on every read (propose, derive, spread, build, price, assumptions), so there is plenty
  // to throw. The message is kept so the screen can say which of the two happened.
  const [failure, setFailure] = useState("");
  // A strategy the estimator asked to carry up into the programme control — its rig and
  // mobilisation counts, and a nonce so picking the same strategy twice still re-applies. It
  // PREFILLS the confirm control; it never confirms. The person still writes why and presses the
  // button, because opening the programme gate is theirs and this panel only proposes.
  const [prefill, setPrefill] = useState<{ rigs: number; mobilisations: number; nonce: number } | null>(
    null,
  );

  const load = useCallback(async () => {
    try {
      setData(await api.costing(setId));
      setFailure("");
    } catch (e) {
      // A set with no bill yet is a state, not a failure — the empty view says what is missing.
      setData(null);
      const message = e instanceof Error ? e.message : String(e);
      if (message.includes("No bill of quantities")) {
        setFailure("");
      } else {
        setFailure(message);
        onError(message);
      }
    } finally {
      setLoading(false);
    }
  }, [setId, onError]);

  useEffect(() => {
    void load();
  }, [load]);

  if (loading) {
    return <WaitingOn title="Running the costing model…">Reading the bill.</WaitingOn>;
  }
  if (!data && failure) {
    // The bill may well be imported and priced. Saying so, and offering the retry rather than the
    // importer, is the difference between a transient fault and a lost afternoon.
    return (
      <div className="flex h-full w-full items-start justify-center overflow-y-auto p-8">
        <div className="w-full max-w-2xl">
          <div className="font-cb-serif text-[17px] font-semibold text-cb-ink-text">
            The costing run did not finish
          </div>
          <p className="mt-2 font-cb-sans text-[11.5px] leading-[1.6] text-cb-muted">
            This is the engine failing, not a missing bill — whatever was imported is still
            imported, and nothing has been lost. The whole model is recomputed on every read, so a
            retry is free and often enough.
          </p>
          <p className="mt-2 font-cb-mono text-[10.5px] leading-[1.55] text-cb-bad-dark">{failure}</p>
          <div className="mt-4">
            <Button variant="dark" onClick={() => void load()}>Try again</Button>
          </div>
        </div>
      </div>
    );
  }
  if (!data) {
    // Not a dead end. This screen used to say "import the client's workbook on the Documents step"
    // — and Documents said "pick one on the Price step". Two screens pointing at each other, and
    // the button on neither. The choice belongs wherever you hit the wall.
    return (
      <div className="flex h-full w-full items-start justify-center overflow-y-auto p-8">
        <div className="w-full max-w-2xl">
          <div className="font-cb-serif text-[17px] font-semibold text-cb-ink-text">
            No bill of quantities yet
          </div>
          <p className="mt-2 font-cb-sans text-[11.5px] leading-[1.6] text-cb-muted">
            The costing engine prices the client's own bill: it reads the drillhole count and the
            soil, rock and hard-material metres out of it, and everything else follows.
          </p>
          <div className="mt-4">
            <BillPicker setId={setId} onImported={load} onError={onError} />
          </div>
        </div>
      </div>
    );
  }

  const { programme, priced, register, spread, buildup } = data;

  return (
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-[1080px] p-[18px]">
        <header className="flex flex-wrap items-baseline gap-x-4 gap-y-1">
          <h1 className="font-cb-serif text-[20px] font-semibold text-cb-ink-text">
            Costing model
          </h1>
          <span className="font-cb-mono text-[10px] text-cb-muted">
            rev {data.rev} · {data.model.name}
            {data.using_own_model ? " · edited on this tender" : " · from the library"}
          </span>
          <a
            href={api.costingWorkbookUrl(setId)}
            className="cb-press ml-auto rounded-cb-btn bg-cb-brass px-4 py-2 font-cb-sans text-[11px] font-semibold text-cb-on-brass"
          >
            Download the workbook (.xlsx)
          </a>
        </header>
        <p className="mt-1 max-w-[680px] font-cb-sans text-[11px] leading-[1.6] text-cb-muted">
          Eight sheets with their formulas intact — a working model, not a report. Change a blue cell
          on <span className="font-cb-mono text-[10px]">01 Inputs</span> and every rate moves, in
          Excel, with this app switched off.
        </p>

        {data.mapping_problems.length > 0 && (
          <Banner tone="warn">
            {data.mapping_problems.map((p) => (
              <p key={p}>{p}</p>
            ))}
          </Banner>
        )}

        {/* The model's own diagnosis, on the tender that prices with it. A markup step whose
            input is missing contributes 0% without raising — a chain quietly selling at cost
            looked identical to a correct one here while the library editor showed the problem. */}
        {(data.model_problems ?? []).length > 0 && (
          <Banner tone="warn">
            <p className="font-semibold">The costing model in force has problems.</p>
            {(data.model_problems ?? []).map((p) => (
              <p key={p}>• {p}</p>
            ))}
          </Banner>
        )}

        {!data.site_readiness.ready && data.site_readiness.blockers.length > 0 && (
          <Banner tone="warn">
            <p className="font-semibold">Site/maps costing is not ready for a final offer.</p>
            {data.site_readiness.blockers.map((problem) => (
              <p key={problem}>• {problem}</p>
            ))}
          </Banner>
        )}

        {!data.priced.sweep_clean && (
          <Banner tone="warn">
            <p className="font-semibold">
              The unbilled-cost sweep is routed but has not reached these rates.
            </p>
            {data.priced.sweep_problems.map((problem) => (
              <p key={problem}>• {problem}</p>
            ))}
            <p>
              Spread {money(data.priced.sweep_spread_applied)} of {money(data.priced.sweep_spread_requested)};
              loadings {money(data.priced.sweep_loading_applied)} of {money(data.priced.sweep_loading_requested)}.
            </p>
          </Banner>
        )}

        {/* ---- what the engine concluded, and whether it trusts itself ---- */}
        <section className="mt-5">
          <SectionLabel>THE PROGRAMME</SectionLabel>
          <div className="mt-2 grid gap-3 [grid-template-columns:repeat(auto-fit,minmax(158px,1fr))]">
            <Figure
              label="rock fraction"
              value={`${(programme.rock_fraction * 100).toFixed(1)}%`}
              note={programme.band ? programme.band.label : "no band"}
            />
            <Figure
              label="work-days (P50)"
              value={programme.work_days.toLocaleString("en-US", { maximumFractionDigits: 0 })}
              note={`${programme.work_days_source === "site_groups" ? "checked Site groups" : "BQ productivity band"} · P10 ${programme.work_days_p10.toFixed(0)} · P90 ${programme.work_days_p90.toFixed(0)}`}
              strong
            />
            <Figure
              label="selected rigs"
              value={String(programme.selected_rigs)}
              note={`floor ${programme.rigs_required} · ${programme.rigs_exact.toFixed(2)} exact · ${spread.gfts_required} GFT(s)`}
            />
            <Figure
              label="mobilisations"
              value={String(programme.selected_mobilisations)}
              note={`${programme.selected_duration_work_days.toFixed(1)} work-days · ${programme.selected_duration_calendar_days.toFixed(1)} calendar-days`}
            />
            <Figure
              label="site teams"
              value={String(spread.site_teams)}
              note={`${spread.site_count} site(s) × ${spread.site_team_per_site} — not per rig`}
            />
            <Figure
              label="standing time"
              value={programme.standing_hours.toLocaleString("en-US", { maximumFractionDigits: 0 })}
              note="hours"
            />
            <Figure
              label="cost per rig-day"
              value={money(spread.cost_per_rig_day)}
              note={`site team ${money(spread.cost_per_contract_day)} · GFT ${money(spread.cost_per_gft_day)}`}
            />
            <Figure
              label="selling factor"
              value={`×${buildup.selling_factor.toFixed(4)}`}
              note={buildup.markup_steps.map((s) => s.label.toLowerCase()).join(" · ")}
            />
          </div>

          <ProgrammeDecision
            data={data}
            setId={setId}
            prefill={prefill}
            onChanged={load}
            onError={onError}
          />

          <Mobilisation
            setId={setId}
            onPrefill={(rigs, mobilisations) =>
              setPrefill({ rigs, mobilisations, nonce: Date.now() })
            }
          />

          <div className="mt-3 space-y-1.5">
            {data.checks.map((check) => (
              <CheckLine key={check.key} check={check} />
            ))}
          </div>
        </section>

        <ClassSplit data={data} setId={setId} onChanged={load} onError={onError} />

        <WhatIf setId={setId} onApplied={load} onError={onError} />

        {/* ---- the rates ---- */}
        <section className="mt-6">
          <SectionLabel>
            THE PRICED BILL · {money(priced.total)}
            {/* The total is the one number somebody reads and remembers, so if part of it was
                invented that has to travel WITH it rather than sit in a panel further down. */}
            {priced.provisional && (
              <span className="ml-2 font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-bad-dark">
                PROVISIONAL — {money(priced.placeholder_total)} OF THIS WAS CHOSEN BY NOBODY
              </span>
            )}
            {priced.unpriced.length > 0 && ` · ${priced.unpriced.length} unpriced`}
          </SectionLabel>
          <div className="mt-2 overflow-x-auto rounded-cb-card border border-cb-border bg-cb-page">
            <table className="w-full text-left">
              <thead>
                <tr className="border-b border-cb-border">
                  {["REF", "DESCRIPTION", "QTY", "UNIT", "COST BASIS", "RATE TO SUBMIT", "AMOUNT"].map(
                    (head, i) => (
                      <th
                        key={head}
                        className={cx(
                          "px-3 py-2 font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-faint",
                          i >= 2 && "text-right",
                        )}
                      >
                        {head}
                      </th>
                    ),
                  )}
                </tr>
              </thead>
              <tbody>
                {priced.rows.map((row) => (
                  <PriceRow
                    key={row.full_ref}
                    row={row}
                    onSubmit={async (rate) => {
                      try {
                        await api.setSubmittedRate(setId, row.full_ref, rate);
                        await load();
                      } catch (e) {
                        onError(e instanceof Error ? e.message : String(e));
                      }
                    }}
                  />
                ))}
              </tbody>
            </table>
          </div>
          <p className="mt-1.5 font-cb-sans text-[10px] leading-[1.55] text-cb-faint">
            The rounded figure is a proposal. RATE TO SUBMIT is yours — type over it and the amount
            follows what you actually tender, not what the app suggested.
          </p>
        </section>

        {/*
          DOES THE MONEY COME OUT THE OTHER SIDE EXACTLY ONCE?

          Above `Outstanding`, and unconditionally, because `Outstanding` returns null when nothing
          needs work — and "nothing needs work" is exactly the state this catches. A cost basis
          nothing claims is not a bill line: every row can be priced, `unpriced` and `placeholders`
          can both be empty, and HK$3,038,117 of direct cost can still reach no rate. The endpoint
          has returned this block since the guard was written and no screen read it, so the warning
          existed everywhere except where the price is built.

          Cost that reaches no rate is not saved. General Preambles ¶6 gives it away for the life of
          a remeasured contract.
        */}
        {!data.conservation.clean && (
          <section className="mt-4 rounded-cb-card border border-cb-bad-line bg-cb-bad-tint p-[14px]">
            <SectionLabel className="text-cb-bad-dark">
              THE COST DOES NOT COME OUT ONCE
            </SectionLabel>
            <p className="mt-1 font-cb-sans text-[11.5px] leading-[1.6] text-cb-bad-dark">
              {data.conservation.headline}
            </p>
            {data.conservation.problems.map((problem) => (
              <p
                key={problem}
                className="mt-1.5 font-cb-sans text-[10.5px] leading-[1.55] text-cb-body"
              >
                {problem}
              </p>
            ))}
            <p className="mt-2 font-cb-sans text-[10px] leading-[1.55] text-cb-faint">
              Nothing here is repaired for you. Whether a basis belongs in a preliminaries item, is
              spread across the rates, or is work this contract does not require are three different
              answers worth different money, and only you know which.
            </p>
          </section>
        )}

        <Outstanding data={data} setId={setId} onChanged={load} onError={onError} />

        {/* ---- the assumptions ---- */}
        <section className="mt-6">
          <SectionLabel>
            THE ASSUMPTIONS REGISTER · {register.summary} ·{" "}
            <span className={register.gate === "CLEARED" ? "text-cb-ok-dark" : "text-cb-amber"}>
              {register.gate}
            </span>
          </SectionLabel>
          <div className="mt-2 rounded-cb-card border border-cb-border bg-cb-page">
            {register.rows.map((row) => (
              <AssumptionLine
                key={row.key}
                row={row}
                onValue={async (value) => {
                  try {
                    await api.setAssumptionValue(setId, row.key, value);
                    await load();
                  } catch (e) {
                    onError(e instanceof Error ? e.message : String(e));
                  }
                }}
                onVerdict={async (status) => {
                  try {
                    await api.setAssumptionVerdict(setId, row.key, status);
                    await load();
                  } catch (e) {
                    onError(e instanceof Error ? e.message : String(e));
                  }
                }}
              />
            ))}
          </div>
          <p className="mt-1.5 max-w-[680px] font-cb-sans text-[10px] leading-[1.55] text-cb-faint">
            The register warns; it does not block. But the workbook prints NOT CLEARED until every
            row has a verdict, so a model nobody has reviewed cannot pass for one that somebody has.
            A row whose number is underlined can be typed over — it writes the model input the row
            is about, and everything derived from it recomputes.
          </p>
        </section>

        <Ask setId={setId} onError={onError} onRecorded={load} />

        <Conditions setId={setId} onChanged={load} onError={onError} />
      </div>
    </div>
  );
}

function isStoredProgrammeChoice(
  value: CostingResponse["programme_choice"]["stored"],
): value is StoredProgrammeChoice {
  return Boolean(value && typeof value === "object" && "rigs" in value && "basis" in value);
}

function ProgrammeDecision({
  data,
  setId,
  prefill,
  onChanged,
  onError,
}: {
  data: CostingResponse;
  setId: string;
  /** Rig/mobilisation counts a mobilisation strategy asked to carry into this control. Applied to
   *  the inputs only — the basis and the confirm press stay the estimator's. */
  prefill?: { rigs: number; mobilisations: number; nonce: number } | null;
  onChanged: () => Promise<void>;
  onError: (msg: string) => void;
}) {
  const stored = isStoredProgrammeChoice(data.programme_choice.stored)
    ? data.programme_choice.stored
    : null;
  const initialSource = stored?.work_days_source ?? "band";
  const initialCurve = data.programme_sources[initialSource]?.optimiser ?? data.optimiser;
  const initialRigs = stored?.rigs ?? initialCurve.proposal_n ?? Math.max(1, initialCurve.floor_n);
  const [source, setSource] = useState<"band" | "site_groups">(initialSource);
  const [rigs, setRigs] = useState(initialRigs);
  const [mobilisations, setMobilisations] = useState(stored?.mobilisations ?? initialRigs);
  const [basis, setBasis] = useState(stored?.basis ?? "");
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    const nextStored = isStoredProgrammeChoice(data.programme_choice.stored)
      ? data.programme_choice.stored
      : null;
    const nextSource = nextStored?.work_days_source ?? "band";
    const nextCurve = data.programme_sources[nextSource]?.optimiser ?? data.optimiser;
    const nextRigs = nextStored?.rigs ?? nextCurve.proposal_n ?? Math.max(1, nextCurve.floor_n);
    setSource(nextSource);
    setRigs(nextRigs);
    setMobilisations(nextStored?.mobilisations ?? nextRigs);
    setBasis(nextStored?.basis ?? "");
  }, [data]);

  // A mobilisation strategy carried up. Keyed on the nonce so re-picking the same strategy
  // re-applies, and it touches only the numbers — never the basis, never the confirm.
  useEffect(() => {
    if (!prefill) return;
    setRigs(prefill.rigs);
    setMobilisations(prefill.mobilisations);
  }, [prefill?.nonce]);

  const sourceView = data.programme_sources[source];
  const curve = sourceView?.optimiser ?? data.optimiser;
  const programme = sourceView?.programme ?? data.programme;
  const option = curve.options.find((row) => row.n === rigs) ?? null;
  const adjustedOptionCost = option
    ? option.total_cost - option.mob_cost + curve.mob_per_rig * mobilisations
    : null;
  const siteAvailable = Boolean(
    data.programme_sources.site_groups?.available_for_confirmation,
  );
  const cannotConfirm =
    !sourceView?.available_for_confirmation
      ? "Complete and confirm the current Site/map production groups first."
      : !option?.feasible
        ? option?.note || "This rig count does not fit the contract period."
        : basis.trim().length < 3
          ? "Record why this programme is appropriate."
          : "";

  const chooseSource = (next: "band" | "site_groups") => {
    setSource(next);
    const nextCurve = data.programme_sources[next]?.optimiser;
    const nextRigs = nextCurve?.proposal_n ?? Math.max(1, nextCurve?.floor_n ?? 1);
    setRigs(nextRigs);
    setMobilisations(nextRigs);
  };

  return (
    <div className="mt-3 rounded-cb-card border border-cb-border bg-cb-page p-3">
      <div className="flex flex-wrap items-start gap-3">
        <div className="min-w-[220px] flex-1">
          <div className="font-cb-sans text-[12px] font-semibold text-cb-ink-text">
            Execution programme — human confirmation
          </div>
          <p className="mt-0.5 max-w-2xl font-cb-sans text-[10.5px] leading-[1.55] text-cb-muted">
            Compare the BQ productivity band with the checked Site groups, then choose the rigs and
            actual mobilisations. This choice drives duration, Site team and GFT days,
            mobilisation build-up, item rates, and the final BQ.
          </p>
        </div>
        <span
          className={cx(
            "rounded-cb-chip px-2 py-1 font-cb-mono text-[10px] font-semibold",
            data.programme_choice.current
              ? "bg-cb-ok-tint text-cb-ok-dark"
              : "bg-cb-selected text-cb-amber",
          )}
        >
          {data.programme_choice.current ? "CONFIRMED · CURRENT" : "PROVISIONAL"}
        </span>
      </div>

      {!data.programme_choice.current && data.programme_choice.blockers.length > 0 && (
        <div className="mt-2 rounded-cb-card bg-cb-selected px-3 py-2 text-[10.5px] leading-[1.5] text-cb-body">
          {data.programme_choice.blockers.map((message) => (
            <p key={message}>• {message}</p>
          ))}
        </div>
      )}

      <div className="mt-3 grid gap-3 md:grid-cols-[1.25fr_0.65fr_0.65fr]">
        <label className="font-cb-sans text-[10px] font-semibold text-cb-muted">
          PRODUCTIVE-DAY BASIS
          <select
            value={source}
            onChange={(event) => chooseSource(event.target.value as "band" | "site_groups")}
            className="mt-1 w-full rounded-cb-chip border border-cb-border-strong bg-white px-2 py-2 text-[11px] font-normal text-cb-ink-text"
          >
            <option value="band">BQ productivity band · {data.programme.band_work_days.toFixed(1)} rig-days</option>
            <option value="site_groups" disabled={!siteAvailable}>
              {siteAvailable
                ? `Checked Site groups · ${data.programme_sources.site_groups?.programme.work_days.toFixed(1)} rig-days`
                : "Checked Site groups · not ready"}
            </option>
          </select>
        </label>
        <label className="font-cb-sans text-[10px] font-semibold text-cb-muted">
          RIGS
          <select
            value={rigs}
            onChange={(event) => setRigs(Number(event.target.value))}
            className="mt-1 w-full rounded-cb-chip border border-cb-border-strong bg-white px-2 py-2 text-[11px] font-normal text-cb-ink-text"
          >
            {curve.options.map((row) => (
              <option key={row.n} value={row.n} disabled={!row.feasible}>
                {row.n} · {row.duration_work_days.toFixed(1)} days{row.proposed ? " · proposed" : ""}
              </option>
            ))}
          </select>
        </label>
        <label className="font-cb-sans text-[10px] font-semibold text-cb-muted">
          MOBILISATIONS
          <input
            type="number"
            min={0}
            max={100}
            value={mobilisations}
            onChange={(event) => setMobilisations(Math.max(0, Number(event.target.value) || 0))}
            className="mt-1 w-full rounded-cb-chip border border-cb-border-strong bg-white px-2 py-2 text-[11px] font-normal text-cb-ink-text"
          />
        </label>
      </div>

      <div className="mt-3 grid gap-2 [grid-template-columns:repeat(auto-fit,minmax(145px,1fr))]">
        <Figure label="productive rig-days" value={programme.work_days.toFixed(1)} note={source === "site_groups" ? "from checked groups" : "from BQ band"} />
        <Figure label="duration" value={`${(option?.duration_work_days ?? 0).toFixed(1)} days`} note={`${(option?.duration_calendar_days ?? 0).toFixed(1)} calendar-days`} />
        <Figure label="GFTs" value={String(option?.gfts ?? 0)} note={`1 per ${curve.gft_ratio} rigs`} />
        <Figure label="option cost" value={money(adjustedOptionCost ?? 0)} note={`${mobilisations} mobilisation(s)`} />
      </div>

      <label className="mt-3 block font-cb-sans text-[10px] font-semibold text-cb-muted">
        WHY THIS PROGRAMME
        <textarea
          rows={2}
          value={basis}
          onChange={(event) => setBasis(event.target.value)}
          placeholder="Example: three concurrent spreads fit the contract and reflect the confirmed hillside/access groups."
          className="mt-1 w-full resize-y rounded-cb-chip border border-cb-border-strong bg-white px-2 py-2 text-[11px] font-normal leading-[1.5] text-cb-ink-text"
        />
      </label>

      <div className="mt-3 flex flex-wrap items-center gap-2">
        <Button
          variant="brass"
          disabled={saving}
          disabledReason={cannotConfirm}
          onClick={async () => {
            setSaving(true);
            try {
              await api.setProgrammeChoice(setId, {
                rigs,
                mobilisations,
                work_days_source: source,
                basis: basis.trim(),
              });
              await onChanged();
            } catch (error) {
              onError(error instanceof Error ? error.message : String(error));
            } finally {
              setSaving(false);
            }
          }}
        >
          {saving ? "Confirming…" : data.programme_choice.current ? "Update programme" : "Confirm programme"}
        </Button>
        {stored && (
          <Button
            variant="ghost"
            disabled={saving}
            onClick={async () => {
              setSaving(true);
              try {
                await api.clearProgrammeChoice(setId);
                await onChanged();
              } catch (error) {
                onError(error instanceof Error ? error.message : String(error));
              } finally {
                setSaving(false);
              }
            }}
          >
            Clear confirmation
          </Button>
        )}
        {stored?.confirmed_by && (
          <span className="font-cb-mono text-[10px] text-cb-faint">
            {stored.confirmed_by} · {new Date(stored.confirmed_at).toLocaleString()}
          </span>
        )}
      </div>
    </div>
  );
}

function Figure({
  label,
  value,
  note,
  strong,
}: {
  label: string;
  value: string;
  note?: string;
  strong?: boolean;
}) {
  return (
    <div className="rounded-cb-card border border-cb-border bg-cb-page px-3 py-2">
      <div className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-faint">
        {label.toUpperCase()}
      </div>
      <div
        className={cx(
          "mt-0.5 font-cb-mono font-semibold text-cb-ink-text",
          strong ? "text-[19px]" : "text-[15px]",
        )}
      >
        {value}
      </div>
      {note && <div className="font-cb-sans text-[10px] text-cb-muted">{note}</div>}
    </div>
  );
}

/** The mobilisation strategy comparison — a few honest ways to deploy the spreads, each priced
 *  through the rig curve's own path. It PROPOSES: the cheapest usable one is badged, and "copy to
 *  programme" carries a strategy's numbers up into the confirm control without confirming anything.
 *  The drawing-access read on the Site step is what informs the class split behind these; here the
 *  estimator sees what each choice costs. Advisory, so a fault or a wait is a quiet line, never a
 *  blocker. */
function Mobilisation({
  setId,
  onPrefill,
}: {
  setId: string;
  onPrefill: (rigs: number, mobilisations: number) => void;
}) {
  const [data, setData] = useState<MobilisationResponse | null>(null);
  const [failed, setFailed] = useState("");

  useEffect(() => {
    let live = true;
    setData(null);
    setFailed("");
    api
      .mobilisation(setId)
      .then((r) => live && setData(r))
      // The endpoint answers 200 with `waiting_on`, so a throw here is a real fault, not a state.
      .catch((e) => live && setFailed(isNotYet(e) ? "" : readFailure(e)));
    return () => {
      live = false;
    };
  }, [setId]);

  if (failed) {
    return (
      <p className="mt-3 font-cb-sans text-[10.5px] leading-[1.5] text-cb-muted">
        The mobilisation comparison could not be read ({failed}). The programme control above is
        unaffected.
      </p>
    );
  }
  if (!data) return null;

  // Defensive against an older backend answering a waiting state with a thin payload — the type
  // says these are always present, but this screen white-screened once on exactly that gap, and a
  // wire is not a compiler (trap 15's lesson from the other direction).
  const strategies = data.strategies ?? [];
  const clusters = data.clusters ?? [];
  const notes = data.notes ?? [];
  const cheapest_key = data.cheapest_key ?? "";
  const holes = clusters.reduce((sum, c) => sum + c.holes, 0);

  return (
    <div className="mt-4 rounded-cb-card border border-cb-border bg-cb-page p-3">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <div className="font-cb-sans text-[12px] font-semibold text-cb-ink-text">
          Mobilisation strategy — a comparison, not a decision
        </div>
        {clusters.length > 0 && (
          <span className="font-cb-mono text-[10px] text-cb-faint">
            {clusters.length} cluster(s) · {holes} located hole(s) · {data.radius_m.toFixed(0)} m radius
          </span>
        )}
      </div>
      <p className="mt-0.5 max-w-2xl font-cb-sans text-[10.5px] leading-[1.55] text-cb-muted">
        Each way of deploying the drilling spreads, priced through the same rig curve the programme
        uses above. The cheapest usable one is marked — adopting any of them is your act: copy its
        numbers into the programme control above, say why, and confirm.
      </p>

      {strategies.length === 0 ? (
        <p className="mt-2 font-cb-sans text-[10.5px] leading-[1.5] text-cb-body">
          {data.waiting_on ??
            notes[0] ??
            "No spatial strategy to compare yet — the take-off has no located holes to cluster."}
        </p>
      ) : (
        <div className="mt-3 grid gap-2 [grid-template-columns:repeat(auto-fit,minmax(240px,1fr))]">
          {strategies.map((s) => (
            <StrategyCard
              key={s.key}
              strategy={s}
              cheapest={s.key === cheapest_key}
              onCopy={() => onPrefill(s.rigs, s.mobilisations)}
            />
          ))}
        </div>
      )}

      {notes.length > 0 && strategies.length > 0 && (
        <div className="mt-2 space-y-1">
          {notes.map((note) => (
            <p key={note} className="font-cb-sans text-[10px] leading-[1.5] text-cb-muted">
              • {note}
            </p>
          ))}
        </div>
      )}
    </div>
  );
}

function StrategyCard({
  strategy,
  cheapest,
  onCopy,
}: {
  strategy: MobStrategy;
  cheapest: boolean;
  onCopy: () => void;
}) {
  const usable = strategy.cost !== null && strategy.problems.length === 0;
  return (
    <div
      className={cx(
        "flex flex-col gap-1.5 rounded-cb-card border p-2.5",
        cheapest ? "border-cb-ok bg-cb-ok-tint" : "border-cb-border bg-cb-surface",
      )}
    >
      <div className="flex items-baseline justify-between gap-2">
        <span className="font-cb-sans text-[11px] font-semibold text-cb-ink-text">
          {strategy.label}
        </span>
        {cheapest && (
          <span className="rounded-cb-chip bg-cb-ok px-1.5 py-0.5 font-cb-mono text-[10px] font-semibold tracking-cb-chip text-white">
            CHEAPEST
          </span>
        )}
      </div>
      <div className="font-cb-mono text-[15px] font-semibold text-cb-ink-text">
        {strategy.cost === null ? "— not priced" : money(strategy.cost)}
      </div>
      <div className="font-cb-mono text-[10px] text-cb-muted">
        {strategy.rigs} rig(s) · {strategy.mobilisations} mobilisation(s)
        {strategy.tour_m > 0 && (
          <>
            {" · "}
            <span title="A nearest-neighbour tour — a heuristic, in metres, never converted to money.">
              {strategy.tour_m.toLocaleString("en-US", { maximumFractionDigits: 0 })} m tour
            </span>
          </>
        )}
      </div>
      <p className="font-cb-sans text-[10px] leading-[1.5] text-cb-body">{strategy.rationale}</p>
      {strategy.problems.map((problem) => (
        <p key={problem} className="font-cb-sans text-[10px] leading-[1.5] text-cb-bad-dark">
          {problem}
        </p>
      ))}
      <div className="mt-0.5">
        <Button
          variant="ghost"
          className="text-[10px]"
          disabled={!usable}
          disabledReason={
            strategy.cost === null
              ? "This strategy could not be priced, so there is nothing to carry up."
              : strategy.problems[0] ?? ""
          }
          onClick={onCopy}
        >
          Copy to programme ↑
        </Button>
      </div>
    </div>
  );
}

function CheckLine({ check }: { check: CostingCheck }) {
  const tone =
    check.verdict === "stop"
      ? "border-cb-bad bg-cb-bad-tint text-cb-bad-dark"
      : check.verdict === "marginal"
        ? "border-cb-brass-line bg-cb-negotiated text-cb-brass-text"
        : "border-cb-border bg-cb-surface text-cb-muted";
  return (
    <div className={cx("rounded-cb-card border px-3 py-1.5", tone)}>
      <span className="font-cb-mono text-[10px] font-semibold tracking-cb-chip">
        {check.verdict === "stop" ? "DO NOT PRICE" : check.verdict.toUpperCase()}
      </span>
      <p className="font-cb-sans text-[10.5px] leading-[1.5]">{check.message}</p>
    </div>
  );
}

function PriceRow({ row, onSubmit }: { row: PricedRow; onSubmit: (rate: number | null) => void }) {
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const numeric = draft.trim() !== "" && !Number.isNaN(Number(draft));
  const cell = "px-3 py-1.5 font-cb-mono text-[10px]";

  return (
    <tr
      className={cx(
        "cb-row border-b border-cb-divider last:border-0",
        row.source === "unpriced" && "bg-cb-bad-tint",
        // A stand-in carries a number, so it cannot rely on being blank to look unfinished. The
        // stripe is what stops it reading as a priced line at a glance.
        row.source === "placeholder" && "bg-cb-bad-tint/50",
      )}
    >
      <td className={cx(cell, "font-semibold text-cb-ink-text")}>{row.full_ref}</td>
      <td className="px-3 py-1.5">
        <span className="font-cb-sans text-[10.5px] text-cb-body">{row.description}</span>
        {row.note && (
          <div className="font-cb-sans text-[10px] leading-[1.45] text-cb-bad-dark">{row.note}</div>
        )}
        {/* The arithmetic behind a proposed rate. A number an estimator cannot check is a number
            they have to redo, which is the one thing this product cannot afford to make them do. */}
        {row.working && (
          <div className="font-cb-mono text-[10px] leading-[1.5] text-cb-muted">{row.working}</div>
        )}
      </td>
      <td className={cx(cell, "text-right text-cb-muted")}>
        {row.lump ? "-" : row.qty?.toLocaleString("en-US")}
      </td>
      <td className={cx(cell, "text-right text-cb-faint")}>{row.unit}</td>
      <td className={cx(cell, "text-right text-cb-muted")}>
        {row.cost_basis === null ? "—" : formatNorm(Number(row.cost_basis.toFixed(2)))}
      </td>
      <td className="px-3 py-1.5 text-right">
        {/* An outstanding line used to render NO RATE as dead text, so the app named a decision and
            gave nowhere to make it — and `price()` discarded a submitted rate on such a line before
            it ever read it. Both halves are fixed; this is the input, and NO RATE is now the
            placeholder inside it rather than a label instead of it. */}
        {editing ? (
          <span className="inline-flex items-center gap-1">
            <input
              autoFocus
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && numeric) {
                  onSubmit(Number(draft));
                  setEditing(false);
                }
                if (e.key === "Escape") setEditing(false);
              }}
              className={cx(
                "w-[84px] rounded-cb-chip border bg-cb-warm px-1.5 py-0.5 text-right font-cb-mono text-[10px]",
                numeric ? "border-cb-border" : "border-cb-bad",
              )}
            />
            <button
              type="button"
              onClick={() => setEditing(false)}
              className="cb-press font-cb-mono text-[10px] text-cb-muted"
            >
              ×
            </button>
          </span>
        ) : (
          <button
            type="button"
            title={
              row.overridden
                ? `Yours. The proposal was ${row.rate_rounded?.toLocaleString("en-US")}.`
                : "Click to type your own rate"
            }
            onClick={() => {
              setDraft(String(row.rate_to_submit ?? ""));
              setEditing(true);
            }}
            className={cx(
              "cb-press font-cb-mono text-[11px] font-semibold",
              row.source === "unpriced"
                ? "text-cb-bad-dark underline decoration-dotted underline-offset-2"
                : row.overridden
                  ? "text-cb-brass-text underline underline-offset-2"
                  : "text-cb-ink-text",
            )}
          >
            {row.source === "unpriced"
              ? "NO RATE"
              : row.rate_to_submit === null
                ? "—"
                : row.rate_to_submit.toLocaleString("en-US")}
          </button>
        )}
        {row.overridden && (
          <button
            type="button"
            onClick={() => onSubmit(null)}
            title="Put the proposal back"
            className="cb-press ml-1 font-cb-mono text-[10px] text-cb-faint"
          >
            ↺
          </button>
        )}
      </td>
      <td className={cx(cell, "text-right font-semibold text-cb-ink-text")}>
        {row.amount === null ? "—" : money(row.amount)}
      </td>
    </tr>
  );
}

function AssumptionLine({
  row,
  onVerdict,
  onValue,
}: {
  row: AssumptionRow;
  onVerdict: (status: string) => void;
  /** Type over the NUMBER the row is about. Absent when the row names no model path. */
  onValue: (value: number) => Promise<void>;
}) {
  const [open, setOpen] = useState(false);
  const [editing, setEditing] = useState(false);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  const numeric = draft.trim() !== "" && !Number.isNaN(Number(draft));

  // What is typed is what is READ — a percentage row shows 22 and stores 0.22, and the conversion
  // happens in one place so the box and the label can never disagree about which it is.
  const commit = async () => {
    if (!numeric) return;
    setBusy(true);
    try {
      await onValue(row.edit_percent ? Number(draft) / 100 : Number(draft));
      setEditing(false);
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="border-b border-cb-divider px-3 py-2 last:border-0">
      <div className="flex flex-wrap items-baseline gap-2">
        <button
          type="button"
          onClick={() => setOpen((v) => !v)}
          className="cb-press min-w-0 flex-1 text-left font-cb-sans text-[11px] text-cb-body"
        >
          {row.label}
          {row.derived && (
            <span
              title="Read from the bill or worked out from it — shown so you can see what the model concluded, not so it can be adjusted."
              className="ml-1.5 font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-navy"
            >
              DERIVED
            </span>
          )}
        </button>
        {editing ? (
          <span className="flex flex-none items-baseline gap-1">
            <input
              autoFocus
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter") void commit();
                if (e.key === "Escape") setEditing(false);
              }}
              className={cx(
                "w-[84px] rounded-cb-chip border bg-cb-warm px-1.5 py-[1px] text-right font-cb-mono text-[10px] text-cb-ink-text",
                numeric ? "border-cb-brass-line" : "border-cb-bad",
              )}
            />
            {row.edit_percent && <span className="font-cb-mono text-[10px] text-cb-faint">%</span>}
            <button
              type="button"
              disabled={busy || !numeric}
              onClick={() => void commit()}
              className="cb-press font-cb-mono text-[10px] font-semibold text-cb-brass-text disabled:text-cb-disabled"
            >
              SET
            </button>
          </span>
        ) : row.edit_path ? (
          <button
            type="button"
            title={`Type over this and the whole model recomputes — it writes ${row.edit_path}.`}
            onClick={() => {
              setDraft(String(row.edit_percent ? "" : ""));
              setEditing(true);
            }}
            className="cb-press flex-none border-b border-dashed border-cb-brass-line font-cb-mono text-[10px] font-semibold text-cb-ink-text"
          >
            {row.value}
          </button>
        ) : (
          <span className="flex-none font-cb-mono text-[10px] font-semibold text-cb-ink-text">
            {row.value}
          </span>
        )}
        <span
          className={cx(
            "flex-none rounded-cb-chip px-1.5 py-[1px] font-cb-mono text-[10px] font-semibold tracking-cb-chip",
            row.confidence === "Low"
              ? "bg-cb-brass-tint text-cb-brass-text"
              : "text-cb-faint",
          )}
        >
          {row.confidence.toUpperCase()}
        </span>
        <span className="flex flex-none gap-1">
          {VERDICTS.map((verdict) => (
            <button
              key={verdict}
              type="button"
              onClick={() => onVerdict(row.status === verdict ? "" : verdict)}
              className={cx(
                "cb-press rounded-cb-chip border px-1.5 py-[1px] font-cb-mono text-[10px] font-semibold",
                row.status === verdict
                  ? "border-cb-ok bg-cb-ok-tint text-cb-ok-dark"
                  : "border-cb-border bg-white text-cb-muted",
              )}
            >
              {verdict.slice(0, 3).toUpperCase()}
            </button>
          ))}
        </span>
      </div>
      {open && (
        <p className="mt-1 max-w-[760px] font-cb-serif text-[11px] leading-[1.55] text-cb-body">
          {row.basis}
          {row.edit_path && (
            <span className="ml-2 font-cb-mono text-[10px] text-cb-faint">
              writes {row.edit_path} — the programme, the rig curve and every rate follow
            </span>
          )}
          {row.reviewed_by && (
            <span className="ml-2 font-cb-mono text-[10px] text-cb-faint">
              {row.status} · {row.reviewed_by}
            </span>
          )}
        </p>
      )}
    </div>
  );
}

/** The one-click switch onto the per-class rig-move bases.
 *
 *  SMM S02 ¶2.06 measures moves "in different Classes of site" as different items, and the bill
 *  does (2.2a × 80, 2.2b × 11) — but the default proposal pools them into one per-move figure,
 *  which is the pinned, honest default until somebody decides otherwise. This is that decision:
 *  it points the two items at the DERIVED class bases through the ordinary override channel, at
 *  which point the set-up days partition by the billed counts and the platform builds typed on
 *  the Site groups land inside the Class B rate (¶2.08(h)) instead of sitting flagged on checks. */
function ClassSplit({
  data,
  setId,
  onChanged,
  onError,
}: {
  data: CostingResponse;
  setId: string;
  onChanged: () => Promise<void>;
  onError: (msg: string) => void;
}) {
  const [busy, setBusy] = useState(false);
  const byRef = new Map(data.priced.rows.map((row) => [row.full_ref, row]));
  const entries = Object.entries(data.class_refs).filter(([, ref]) => byRef.has(ref));
  if (entries.length < 2) return null; // one pooled move item — there is no split to offer

  const splitOn = entries.some(
    ([cls, ref]) => byRef.get(ref)!.basis_key === `setup_move_${cls.toLowerCase()}`,
  );

  const setSplit = async (on: boolean) => {
    setBusy(true);
    try {
      for (const [cls, ref] of entries) {
        await api.setItemBasis(setId, ref,
          on ? { basis_key: `setup_move_${cls.toLowerCase()}` } : {});
      }
      await onChanged();
    } catch (e) {
      onError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  return (
    <section className="mt-6">
      <SectionLabel>RIG MOVES BY CLASS OF SITE</SectionLabel>
      <div className="mt-2 rounded-cb-card border border-cb-border bg-cb-page px-3 py-2.5">
        <p className="font-cb-sans text-[10.5px] leading-[1.6] text-cb-body">
          The bill prices the moves per class (
          {entries.map(([cls, ref]) => `${ref} × ${data.class_counts[cls] ?? "?"} Class ${cls}`)
            .join(" · ")}
          ).{" "}
          {splitOn ? (
            <>
              They are priced <strong>per class</strong>: the set-up days partition by those
              counts
              {data.platform_cost_b > 0 && (
                <>
                  , and {money(data.platform_cost_b)} of platform builds sits inside the Class B
                  rate — SMM S02 ¶2.08(h) puts access scaffolding in the moving-rigs coverage
                </>
              )}
              .
            </>
          ) : (
            <>
              Both currently share one pooled per-move figure — the honest default until you
              decide otherwise.
              {data.platform_cost_b > 0 && (
                <>
                  {" "}{money(data.platform_cost_b)} of platform builds typed on the Site groups
                  is waiting for the Class B rate to carry it (SMM S02 ¶2.08(h)) and is flagged
                  until something does.
                </>
              )}
            </>
          )}
        </p>
        <div className="mt-2">
          {splitOn ? (
            <Button disabled={busy} onClick={() => void setSplit(false)}>
              Back to one pooled rate
            </Button>
          ) : (
            <Button variant="brass" disabled={busy} onClick={() => void setSplit(true)}>
              Price the moves per class of site
            </Button>
          )}
        </div>
      </div>
    </section>
  );
}

/** TYPE THE CHANGE, SEE THE DIFF, THEN ACCEPT IT.
 *
 *  Say what you want to assume in your own words. A model proposes WHICH input of the costing
 *  model that moves and to what — it cannot name an input the model does not have, and it has no
 *  field in which to say anything was decided. Then the DETERMINISTIC engine, the same one every
 *  other screen prices through, recalculates and this shows the difference: the total, the
 *  programme, and which rates actually moved.
 *
 *  Nothing is written until you accept, and accepting is the ordinary path — the change is
 *  recorded as a condition and you confirm the mapping, which is the only thing that writes. */
function WhatIf({
  setId,
  onApplied,
  onError,
}: {
  setId: string;
  onApplied: () => Promise<void> | void;
  onError: (msg: string) => void;
}) {
  const [instruction, setInstruction] = useState("");
  const [preview, setPreview] = useState<WhatIfResponse | null>(null);
  const [busy, setBusy] = useState(false);
  const [applied, setApplied] = useState<WhatIfApplyResponse | null>(null);

  const run = async () => {
    if (!instruction.trim()) return;
    setBusy(true);
    setApplied(null);
    try {
      setPreview(await api.whatIf(setId, { instruction: instruction.trim() }));
    } catch (e) {
      onError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  // Applying is one act. You have read the diff above — the total, the programme and every rate
  // that moved — and this press IS the confirmation of it. Propose-and-confirm is intact: no model
  // reaches the apply endpoint, it takes the path and number on screen, and it writes through the
  // register's own writers, so the trail reads exactly like a mapping confirmed line by line.
  const send = async (path: string, value: number, note: string) => {
    setBusy(true);
    try {
      const res = await api.whatIfApply(setId, {
        path, value, instruction: note, basis: preview?.proposal.basis ?? "",
      });
      setApplied(res);
      await onApplied();
    } catch (e) {
      onError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const apply = () => {
    if (!preview?.applies || preview.proposal.value === null) return;
    void send(preview.proposal.path, preview.proposal.value, instruction.trim());
  };

  // Undo is the same call with the old number — which is what makes applying in one press safe.
  // `was` is the value as it read before, so this is a re-application, not a special path.
  const undo = () => {
    if (!applied) return;
    const back = Number(applied.was);
    if (!Number.isFinite(back)) {
      onError(
        `The previous value read "${applied.was}", which is not a number this box can send back. ` +
        `Nothing has been undone — set it by hand on the register row ${applied.condition_id}.`,
      );
      return;
    }
    void send(applied.path, back, `put ${applied.path} back to ${applied.was}`);
  };

  return (
    <section className="mt-6">
      <SectionLabel>WHAT IF — TYPE A CHANGE, SEE WHAT IT DOES</SectionLabel>
      <p className="mt-1 max-w-[680px] font-cb-sans text-[10.5px] leading-[1.55] text-cb-muted">
        Say what you want to assume, in your own words. It works out which input of the costing
        model that moves, then the engine re-prices the whole bill and shows you the difference
        before anything is written.
      </p>
      <div className="mt-2 flex items-start gap-2">
        <input
          value={instruction}
          onChange={(e) => setInstruction(e.target.value)}
          onKeyDown={(e) => {
            if (e.key === "Enter") void run();
          }}
          placeholder="e.g. assume we run three rigs · the hillside needs a platform · margin goes to 12%"
          className="flex-1 rounded-cb-btn border border-cb-border bg-cb-warm px-2.5 py-1.5 font-cb-sans text-[11.5px] text-cb-ink-text placeholder:text-cb-faint"
        />
        <Button variant="brass" disabled={busy || !instruction.trim()} onClick={() => void run()}>
          {busy ? "Pricing…" : "Price it"}
        </Button>
      </div>

      {preview && !preview.applies && (
        <p className="mt-2 rounded-cb-chip bg-cb-panel px-2 py-1.5 font-cb-sans text-[10px] leading-[1.5] text-cb-muted">
          {preview.proposal.cannot_map || preview.waiting_on}
          {preview.proposal.checked.map((line) => (
            <span key={line} className="mt-1 block text-cb-bad-dark">{line}</span>
          ))}
        </p>
      )}

      {preview?.applies && preview.before && preview.after && preview.delta && (
        <div className="mt-2 rounded-cb-card border border-cb-border bg-cb-page px-3 py-2.5">
          <p className="font-cb-mono text-[10px] text-cb-ink-text">
            {preview.proposal.path} : {preview.was} → {preview.proposal.value}
            <span className="ml-2 text-cb-faint">({preview.proposal.confidence} confidence)</span>
          </p>
          {preview.proposal.basis && (
            <p className="mt-0.5 font-cb-sans text-[10px] leading-[1.5] text-cb-muted">
              {preview.proposal.basis}
            </p>
          )}

          <div className="mt-2 grid gap-2 [grid-template-columns:repeat(auto-fit,minmax(150px,1fr))]">
            {(["total", "work_days", "rigs_required", "standing_hours"] as const).map((key) => (
              <div key={key} className="rounded-cb-chip bg-cb-panel px-2 py-1.5">
                <div className="font-cb-mono text-[10px] tracking-cb-chip text-cb-faint">
                  {key.replace(/_/g, " ").toUpperCase()}
                </div>
                <div className="font-cb-mono text-[11px] text-cb-ink-text">
                  {formatNorm(preview.before![key])} → {formatNorm(preview.after![key])}
                </div>
                <div
                  className={cx(
                    "font-cb-mono text-[10px] font-semibold",
                    preview.delta![key] > 0 ? "text-cb-bad-dark" : preview.delta![key] < 0
                      ? "text-cb-ok-dark" : "text-cb-faint",
                  )}
                >
                  {preview.delta![key] > 0 ? "+" : ""}{formatNorm(preview.delta![key])}
                </div>
              </div>
            ))}
          </div>

          {(preview.moved?.length ?? 0) > 0 && (
            <div className="mt-2">
              <div className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-faint">
                RATES THAT MOVE — {preview.moved_count} OF THEM
              </div>
              {preview.moved!.map((m) => (
                <div key={m.full_ref} className="mt-0.5 flex items-baseline gap-2">
                  <span className="w-[52px] flex-none font-cb-mono text-[10px] text-cb-ink-text">
                    {m.full_ref}
                  </span>
                  <span className="flex-1 truncate font-cb-sans text-[10px] text-cb-muted">
                    {m.description}
                  </span>
                  <span className="flex-none font-cb-mono text-[10px] text-cb-ink-text">
                    {money(m.was)} → {money(m.now)}
                  </span>
                </div>
              ))}
            </div>
          )}

          <div className="mt-2.5 flex flex-wrap items-center gap-2 border-t border-cb-divider pt-2">
            {applied ? (
              <>
                <span className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-ok-dark">
                  APPLIED · {applied.condition_id.toUpperCase()}
                </span>
                <Button disabled={busy} onClick={undo}>
                  {busy ? "Working…" : `Put it back to ${applied.was}`}
                </Button>
                <span className="font-cb-sans text-[10px] leading-[1.4] text-cb-muted">
                  {applied.note}
                </span>
              </>
            ) : (
              <>
                <Button variant="brass" disabled={busy} onClick={apply}>
                  {busy ? "Applying…" : "Apply this"}
                </Button>
                <span className="font-cb-sans text-[10px] leading-[1.4] text-cb-muted">
                  {preview.note}
                </span>
              </>
            )}
          </div>
        </div>
      )}
    </section>
  );
}

function Banner({ tone, children }: { tone: "warn"; children: React.ReactNode }) {
  return (
    <div
      className={cx(
        "mt-3 rounded-cb-card border px-3 py-2 font-cb-sans text-[10.5px] leading-[1.55]",
        tone === "warn" && "border-cb-brass-line bg-cb-brass-tint text-cb-brass-text",
      )}
    >
      {children}
    </div>
  );
}
