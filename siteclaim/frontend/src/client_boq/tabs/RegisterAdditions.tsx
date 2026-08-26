// Additions — the scope of record, folded INTO the register.
//
// This used to be a separate Scope tab. It is the same freeze gate, in the place the decision is
// actually made: once the register is closed, its confirmed departures ARE the additions — the
// words that go into the offer letter verbatim — so they compile here on their own rather than
// being re-mapped by hand. Two rules still do all the work, unchanged:
//
//  * The confirmed departures and applied addenda carry themselves in (the register already
//    decided them). An OPEN QUERY comes in as a FALLBACK: a machine's priced guess standing where
//    the client's answer should be, and it is NOT priced until a person accepts it.
//  * Freezing refuses while any fallback is unaccepted — that is the whole point of the gate, and
//    it is what unlocks the estimate. The button names the reason instead of catching a 409.

import { useCallback, useEffect, useState } from "react";
import { api, runJob } from "../api";
import type { JobState, ScopeItem, ScopeSection, ScopeSourcesResponse } from "../types";
import { Button, Chip, SectionLabel, cx } from "../ui";

type CompiledScope = ScopeSourcesResponse & { draft_error?: string; draft_pending?: boolean };

const SECTIONS: { id: ScopeSection; label: string }[] = [
  { id: "qualifications", label: "QUALIFICATIONS & EXCLUSIONS" },
  { id: "fallbacks", label: "OPEN-QUERY PRICING FALLBACKS" },
  { id: "logistics", label: "LOGISTICS & EXECUTION BOUNDARIES" },
];

export function RegisterAdditions({
  setId,
  frozen,
  onError,
  onFrozen,
  onProgress,
}: {
  setId: string;
  /** The estimate scope gate (`gates.scope`) — true once these additions are frozen. */
  frozen: boolean;
  onError: (message: string) => void;
  onFrozen: () => Promise<void> | void;
  /** Surfaces the letter-seed draft job to the shell strip while it runs (LIVE only). */
  onProgress?: (job: JobState | null) => void;
}) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<CompiledScope | null>(null);
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState<string | null>(null);
  const [draft, setDraft] = useState("");

  const compile = useCallback(async () => {
    setBusy(true);
    try {
      let result = await api.compileScope(setId);
      // LIVE: the letter-seed draft is a single model call, and the backend keeps it OFF this POST
      // by signalling `draft_pending`. Run it as a job (progress shows in the strip), then compile
      // again — the mapping deliberately waited for the draft so the RFI seed text lands.
      if (result.draft_pending) {
        await runJob(() => api.runScope(setId), (jobId) => api.estimateStatus(jobId), onProgress);
        result = await api.compileScope(setId);
      }
      setData(result);
    } catch (e) {
      onError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }, [setId, onError, onProgress]);

  // Compile on first expand — never on mount, because in LIVE it ensures the AI scope draft and we
  // do not want that firing every time the register is looked at.
  useEffect(() => {
    if (open && data === null) void compile();
  }, [open, data, compile]);

  const run = async (fn: () => Promise<unknown>) => {
    setBusy(true);
    try {
      await fn();
      setEditing(null);
      await compile();
    } catch (e) {
      onError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const freeze = async () => {
    setBusy(true);
    try {
      await api.approveScope(setId, true);
      await onFrozen();
      await compile();
    } catch (e) {
      onError(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  };

  const items = data?.items ?? [];
  const blocking = data?.blocking ?? [];
  const reason = blocking.length
    ? `${blocking.length} open-query fallback${blocking.length === 1 ? "" : "s"} still need accepting: `
      + blocking.map((b) => b.title).join(", ")
    : "";

  return (
    <div className="flex-none border-b border-cb-border bg-cb-page">
      <button
        type="button"
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-3 px-4 py-2.5 text-left"
      >
        <span className="font-cb-mono text-[10px] font-semibold tracking-cb-chip text-cb-faint">
          {open ? "▾" : "▸"} ADDITIONS · SCOPE OF RECORD
        </span>
        {frozen ? (
          <Chip className="bg-cb-ok-tint text-cb-ok-dark">✓ FROZEN</Chip>
        ) : data ? (
          <span className="font-cb-mono text-[10px] text-cb-muted">
            {items.length} line(s)
            {blocking.length > 0 && (
              <span className="text-cb-amber"> · {blocking.length} fallback(s) to accept</span>
            )}
          </span>
        ) : (
          <span className="font-cb-sans text-[10px] text-cb-muted">
            compiled from the register — the offer letter's scope basis
          </span>
        )}
        <span className="ml-auto font-cb-sans text-[10px] text-cb-faint">
          {open ? "hide" : frozen ? "review" : "open"}
        </span>
      </button>

      {open && (
        <div className="border-t border-cb-border px-4 pb-3 pt-2">
          {busy && !data && (
            <p className="py-3 font-cb-sans text-[10.5px] text-cb-muted">
              Compiling the additions from the register…
            </p>
          )}
          {data?.draft_error && (
            <p className="mb-2 font-cb-sans text-[10px] leading-[1.5] text-cb-bad-dark">
              The AI scope summary that seeds the letter prose could not be drafted
              ({data.draft_error}) — the additions below are the deterministic ones; freezing waits
              on the draft.
            </p>
          )}
          {data && items.length === 0 && (
            <p className="py-2 font-cb-sans text-[10.5px] leading-[1.55] text-cb-muted">
              No additions yet — confirm a departure in the register (or leave a query open) and it
              appears here. Every line here is written into the offer letter word for word.
            </p>
          )}

          {SECTIONS.map((section) => {
            const rows = items.filter((i) => i.section === section.id);
            if (!rows.length) return null;
            return (
              <div key={section.id} className="mb-2.5">
                <SectionLabel className="mb-1">{section.label}</SectionLabel>
                {rows.map((item) => (
                  <AdditionLine
                    key={item.item_id}
                    item={item}
                    frozen={frozen}
                    busy={busy}
                    editing={editing === item.item_id}
                    draft={draft}
                    onEdit={() => {
                      setEditing(item.item_id);
                      setDraft(item.text);
                    }}
                    onDraft={setDraft}
                    onCancel={() => setEditing(null)}
                    onSave={(accept) =>
                      run(() =>
                        api.updateScopeItem(setId, item.item_id, {
                          text: draft,
                          ...(accept ? { accept: true } : {}),
                        }),
                      )
                    }
                    onAccept={() =>
                      run(() => api.updateScopeItem(setId, item.item_id, { accept: true }))
                    }
                  />
                ))}
              </div>
            );
          })}

          {data && !frozen && (
            <div className="mt-2 flex flex-wrap items-center justify-end gap-2">
              {reason && (
                <p className="max-w-[420px] text-right font-cb-sans text-[10px] leading-[1.4] text-cb-amber">
                  {reason}
                </p>
              )}
              <Button
                variant="brass"
                disabled={busy || blocking.length > 0 || items.length === 0}
                disabledReason={
                  items.length === 0
                    ? "There is nothing to freeze yet."
                    : blocking.length > 0
                      ? reason
                      : undefined
                }
                onClick={() => void freeze()}
              >
                Freeze additions &amp; unlock the estimate
              </Button>
            </div>
          )}
          {frozen && (
            <p className="mt-1 font-cb-sans text-[10px] leading-[1.45] text-cb-muted">
              These words are frozen as the basis of the price. Changing a verdict in the register
              re-opens the register and drops the estimate built on it.
            </p>
          )}
        </div>
      )}
    </div>
  );
}

function AdditionLine({
  item,
  frozen,
  busy,
  editing,
  draft,
  onEdit,
  onDraft,
  onCancel,
  onSave,
  onAccept,
}: {
  item: ScopeItem;
  frozen: boolean;
  busy: boolean;
  editing: boolean;
  draft: string;
  onEdit: () => void;
  onDraft: (v: string) => void;
  onCancel: () => void;
  onSave: (accept: boolean) => void;
  onAccept: () => void;
}) {
  const unaccepted = item.is_fallback && !item.accepted;
  return (
    <div
      className={cx(
        "mb-1 rounded-cb-card border-l-2 bg-cb-surface px-3 py-2",
        unaccepted ? "border-cb-amber" : "border-cb-ok",
      )}
    >
      <div className="flex items-center gap-2">
        <span
          className={cx(
            "rounded-cb-chip px-1 py-0.5 font-cb-mono text-[10px] font-semibold tracking-cb-chip",
            item.badge === "user" ? "bg-cb-selected text-cb-brass-text" : "bg-cb-surface text-cb-faint",
          )}
        >
          {item.badge === "user" ? "YOURS" : "AI"}
        </span>
        <span className="font-cb-sans text-[10px] font-semibold text-cb-ink-text">{item.title}</span>
        {unaccepted && (
          <span className="ml-auto font-cb-mono text-[10px] font-semibold text-cb-amber">
            NOT YOURS UNTIL YOU ACCEPT
          </span>
        )}
      </div>
      {editing ? (
        <div className="mt-1">
          <textarea
            rows={2}
            value={draft}
            onChange={(e) => onDraft(e.target.value)}
            className="w-full resize-y rounded-cb-chip border border-cb-border-strong bg-white px-2 py-1.5 font-cb-sans text-[10.5px] leading-[1.5] text-cb-ink-text"
          />
          <div className="mt-1 flex justify-end gap-1.5">
            <Button variant="ghost" className="text-[10px]" onClick={onCancel}>
              Cancel
            </Button>
            {item.is_fallback && (
              <Button variant="outline" className="text-[10px] px-2 py-1" disabled={busy}
                      onClick={() => onSave(true)}>
                Save &amp; accept
              </Button>
            )}
            <Button variant="brass" className="text-[10px] px-2 py-1" disabled={busy}
                    onClick={() => onSave(false)}>
              Save
            </Button>
          </div>
        </div>
      ) : (
        <>
          {item.text ? (
            <p className="mt-0.5 font-cb-sans text-[10px] leading-[1.5] text-cb-body">{item.text}</p>
          ) : (
            <p className="mt-0.5 font-cb-sans text-[10px] italic leading-[1.5] text-cb-muted">
              no words yet — edit to state the position
            </p>
          )}
          {!frozen && (
            <div className="mt-1 flex justify-end gap-2">
              <button
                type="button"
                onClick={onEdit}
                className="cb-press font-cb-sans text-[10px] text-cb-brass-text underline underline-offset-2"
              >
                edit
              </button>
              {unaccepted && (
                <button
                  type="button"
                  onClick={onAccept}
                  disabled={busy}
                  className="cb-press font-cb-sans text-[10px] font-semibold text-cb-ok-dark underline underline-offset-2"
                >
                  accept as priced assumption
                </button>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
}
