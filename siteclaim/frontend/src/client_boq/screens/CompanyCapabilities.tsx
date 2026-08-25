// The approved description of what the company delivers itself.  Routing reads only what is
// saved here; a website read is a draft and never changes a tender until a person saves it.

import { useEffect, useState } from "react";
import { api, readFailure } from "../api";
import type {
  CompanyCapabilityProfile,
  CompanyProfile,
  DeliveryPreference,
} from "../types";
import { Button, Card, SectionLabel, cx } from "../ui";

const EMPTY: CompanyProfile = {
  website_url: "",
  overview: "",
  service_regions: [],
  plant_equipment: [],
  certifications: [],
  exclusions: [],
  capabilities: [],
  sublet_overhead_pct: null,
  sublet_risk_pct: null,
  sublet_margin_pct: null,
  currency: "HKD",
  tax_basis: "",
  sublet_mobilisation_basis: "",
  sublet_preliminaries_basis: "",
  problems: [],
};

const PREFERENCES: { value: DeliveryPreference; label: string; detail: string }[] = [
  { value: "self_perform", label: "Self-perform", detail: "Our own plant and crew normally deliver it." },
  { value: "sublet", label: "Sublet", detail: "We normally buy this package from a specialist." },
  { value: "either", label: "Either", detail: "Capacity, programme and market returns decide." },
  { value: "not_offered", label: "Not offered", detail: "Do not assume we can deliver it in-house." },
];

const lines = (value: string) =>
  value.split(/\r?\n|,/).map((v) => v.trim()).filter(Boolean);
const joined = (value: string[]) => value.join("\n");

export function CompanyCapabilities({
  demoMode,
  onError,
}: {
  demoMode: boolean;
  onError: (message: string) => void;
}) {
  const [profile, setProfile] = useState<CompanyProfile>(EMPTY);
  const [loading, setLoading] = useState(true);
  const [busy, setBusy] = useState(false);
  const [saved, setSaved] = useState(false);
  const [drafted, setDrafted] = useState(false);

  useEffect(() => {
    api.companyProfile()
      .then(setProfile)
      .catch((e) => onError(readFailure(e)))
      .finally(() => setLoading(false));
  }, [onError]);

  const save = async () => {
    setBusy(true);
    setSaved(false);
    try {
      setProfile(await api.saveCompanyProfile(profile));
      setSaved(true);
      setDrafted(false);
    } catch (e) {
      onError(readFailure(e));
    } finally {
      setBusy(false);
    }
  };

  const analyse = async () => {
    if (!profile.website_url.trim()) return;
    setBusy(true);
    try {
      const draft = await api.draftCompanyProfile(profile.website_url);
      // The commercial chain belongs to the estimator, not to website copy. Keep the saved values.
      setProfile({
        ...draft,
        sublet_overhead_pct: profile.sublet_overhead_pct,
        sublet_risk_pct: profile.sublet_risk_pct,
        sublet_margin_pct: profile.sublet_margin_pct,
        currency: profile.currency,
        tax_basis: profile.tax_basis,
        sublet_mobilisation_basis: profile.sublet_mobilisation_basis,
        sublet_preliminaries_basis: profile.sublet_preliminaries_basis,
      });
      setDrafted(true);
      setSaved(false);
    } catch (e) {
      onError(readFailure(e));
    } finally {
      setBusy(false);
    }
  };

  const patchCapability = (index: number, patch: Partial<CompanyCapabilityProfile>) =>
    setProfile((current) => ({
      ...current,
      capabilities: current.capabilities.map((cap, i) => i === index ? { ...cap, ...patch } : cap),
    }));

  const field = "w-full rounded-cb-btn border border-cb-border bg-cb-warm px-2.5 py-1.5 font-cb-sans text-[11px] text-cb-ink-text";
  if (loading) return <div className="p-[18px] text-[11px] text-cb-muted">Loading company knowledge…</div>;

  return (
    <div className="min-h-0 flex-1 overflow-y-auto">
      <div className="mx-auto max-w-[900px] p-[18px]">
        <h1 className="font-cb-serif text-[20px] font-semibold text-cb-ink-text">Company capabilities</h1>
        <p className="mt-1 max-w-[720px] font-cb-sans text-[11px] leading-[1.6] text-cb-muted">
          This is the company side of the routing decision. The AI compares these approved
          capabilities with the tender scope and Criteria Library, then proposes self-perform or
          sublet. The final route remains your choice.
        </p>
        {profile.problems.length > 0 && (
          <div className="mt-3 rounded-cb-card border border-cb-bad-line bg-cb-bad-tint px-3 py-2 text-[10.5px] text-cb-bad-dark">
            {profile.problems.join(" ")} Save a reviewed profile before relying on routing.
          </div>
        )}

        <Card className="mt-4">
          <SectionLabel>Company website · optional evidence</SectionLabel>
          <div className="mt-2 flex gap-2">
            <input
              value={profile.website_url}
              onChange={(e) => setProfile({ ...profile, website_url: e.target.value })}
              placeholder="https://your-company.example"
              className={cx(field, "flex-1 font-cb-mono")}
            />
            <Button variant="outline" disabled={busy || demoMode || !profile.website_url.trim()} onClick={() => void analyse()}>
              {busy ? "Reading…" : "Draft from website"}
            </Button>
          </div>
          <p className="mt-1.5 font-cb-sans text-[10px] leading-[1.5] text-cb-faint">
            {demoMode
              ? "DEMO opens no network. Add the profile manually, or switch to LIVE to read the public page."
              : "The page produces a draft only. Nothing becomes routing evidence until you review and Save."}
          </p>
          {drafted && (
            <p className="mt-2 rounded-cb-card border border-cb-brass-line bg-cb-brass-tint px-3 py-2 text-[10.5px] text-cb-brass-text">
              Website draft loaded — review every row below, then Save to approve it for future routing.
            </p>
          )}
        </Card>

        <section className="mt-5">
          <SectionLabel>What the company does</SectionLabel>
          <textarea
            value={profile.overview}
            onChange={(e) => setProfile({ ...profile, overview: e.target.value })}
            rows={4}
            placeholder="Plain-language summary of your core work, delivery model and limits."
            className={cx(field, "mt-2 resize-y")}
          />
          <div className="mt-3 grid grid-cols-2 gap-3">
            {([
              ["service_regions", "Service regions"],
              ["plant_equipment", "Plant & equipment"],
              ["certifications", "Licences & certifications"],
              ["exclusions", "Work we do not undertake"],
            ] as const).map(([key, label]) => (
              <label key={key}>
                <SectionLabel>{label}</SectionLabel>
                <textarea
                  value={joined(profile[key])}
                  onChange={(e) => setProfile({ ...profile, [key]: lines(e.target.value) })}
                  rows={4}
                  placeholder="One per line"
                  className={cx(field, "mt-1 resize-y")}
                />
              </label>
            ))}
          </div>
        </section>

        <section className="mt-6">
          <div className="flex items-center justify-between">
            <div>
              <SectionLabel>Delivery by trade</SectionLabel>
              <p className="mt-1 text-[10.5px] text-cb-muted">One clear row per trade. Unknown is safer than an invented capability.</p>
            </div>
            <Button
              variant="outline"
              onClick={() => setProfile({
                ...profile,
                capabilities: [...profile.capabilities, {
                  trade: "", label: "", delivery_preference: "either", evidence: "",
                  equipment: [], capacity_notes: "", enabled: true, source_url: "",
                  source_quote: "", source_snapshot_hash: "", source_fetched_at: "",
                }],
              })}
            >
              + Add capability
            </Button>
          </div>
          <div className="mt-2 space-y-2">
            {profile.capabilities.map((cap, index) => (
              <Card key={`${index}-${cap.trade}`} className={cx(!cap.enabled && "opacity-60")}>
                <div className="grid grid-cols-[1fr_1fr_auto] gap-2">
                  <input
                    value={cap.trade}
                    onChange={(e) => patchCapability(index, { trade: e.target.value })}
                    placeholder="trade key, e.g. ground_investigation"
                    className={cx(field, "font-cb-mono")}
                  />
                  <input
                    value={cap.label}
                    onChange={(e) => patchCapability(index, { label: e.target.value })}
                    placeholder="Display name"
                    className={field}
                  />
                  <div className="flex items-center gap-2">
                    <label className="text-[10px] text-cb-muted">
                      <input
                        type="checkbox"
                        checked={cap.enabled}
                        onChange={(e) => patchCapability(index, { enabled: e.target.checked })}
                        className="mr-1 accent-[var(--color-cb-brass)]"
                      />
                      active
                    </label>
                    <button
                      type="button"
                      className="px-1 text-[10px] text-cb-bad-dark underline"
                      onClick={() => setProfile({ ...profile, capabilities: profile.capabilities.filter((_, i) => i !== index) })}
                    >
                      remove
                    </button>
                  </div>
                </div>
                <div className="mt-2 grid grid-cols-4 gap-1.5">
                  {PREFERENCES.map((choice) => (
                    <label
                      key={choice.value}
                      title={choice.detail}
                      className={cx(
                        "cursor-pointer rounded-cb-btn border px-2 py-1.5 text-[10px]",
                        cap.delivery_preference === choice.value
                          ? "border-cb-brass bg-cb-selected font-semibold text-cb-ink-text"
                          : "border-cb-border bg-white text-cb-muted",
                      )}
                    >
                      <input
                        type="radio"
                        name={`preference-${index}`}
                        checked={cap.delivery_preference === choice.value}
                        onChange={() => patchCapability(index, { delivery_preference: choice.value })}
                        className="mr-1.5 accent-[var(--color-cb-brass)]"
                      />
                      {choice.label}
                    </label>
                  ))}
                </div>
                <div className="mt-2 grid grid-cols-2 gap-2">
                  <textarea
                    value={cap.evidence}
                    onChange={(e) => patchCapability(index, { evidence: e.target.value })}
                    rows={2}
                    placeholder="Evidence: owned plant, crews, completed work, licence…"
                    className={field}
                  />
                  <textarea
                    value={cap.capacity_notes}
                    onChange={(e) => patchCapability(index, { capacity_notes: e.target.value })}
                    rows={2}
                    placeholder="Capacity and constraints"
                    className={field}
                  />
                </div>
                <label className="mt-2 block">
                  <SectionLabel>Plant used for this trade</SectionLabel>
                  <input
                    value={cap.equipment.join(", ")}
                    onChange={(e) => patchCapability(index, { equipment: lines(e.target.value) })}
                    placeholder="drill rigs, cranes, pumps…"
                    className={cx(field, "mt-1")}
                  />
                </label>
                {cap.source_quote && (
                  <p className="mt-2 border-l-2 border-cb-brass pl-2 text-[10px] leading-[1.45] text-cb-muted">
                    Website evidence: “{cap.source_quote}”
                  </p>
                )}
              </Card>
            ))}
            {!profile.capabilities.length && (
              <p className="rounded-cb-card border border-dashed border-cb-border px-3 py-4 text-[11px] text-cb-muted">
                No capabilities recorded yet. Routing will say the company position is unknown.
              </p>
            )}
          </div>
        </section>

        <section className="mt-6 border-t border-cb-border pt-5">
          <SectionLabel>Sublet commercial chain</SectionLabel>
          <p className="mt-1 text-[10.5px] leading-[1.5] text-cb-muted">
            Applied once to an awarded subcontract cost when SiteSource builds the final client BQ.
          </p>
          <div className="mt-2 grid grid-cols-3 gap-3">
            {([
              ["sublet_overhead_pct", "Overhead %"],
              ["sublet_risk_pct", "Risk %"],
              ["sublet_margin_pct", "Margin on selling price %"],
            ] as const).map(([key, label]) => (
              <label key={key}>
                <SectionLabel>{label}</SectionLabel>
                <input
                  type="number"
                  min={0}
                  max={99.99}
                  step="0.1"
                  value={profile[key] ?? ""}
                  placeholder="required before final pricing"
                  onChange={(e) => setProfile({
                    ...profile,
                    [key]: e.target.value === "" ? null : Number(e.target.value),
                  })}
                  className={cx(field, "mt-1 font-cb-mono")}
                />
              </label>
            ))}
          </div>
          <div className="mt-3 grid grid-cols-3 gap-3">
            <label>
              <SectionLabel>Currency</SectionLabel>
              <input
                value={profile.currency}
                onChange={(e) => setProfile({ ...profile, currency: e.target.value.toUpperCase() })}
                className={cx(field, "mt-1 font-cb-mono")}
              />
            </label>
            <label>
              <SectionLabel>Sub quotes tax basis</SectionLabel>
              <select
                value={profile.tax_basis}
                onChange={(e) => setProfile({ ...profile, tax_basis: e.target.value })}
                className={cx(field, "mt-1")}
              >
                <option value="">Choose before final pricing</option>
                <option value="exclusive">Exclusive of tax</option>
                <option value="inclusive">Inclusive of tax</option>
              </select>
            </label>
            <label>
              <SectionLabel>Sub mobilisation</SectionLabel>
              <select
                value={profile.sublet_mobilisation_basis}
                onChange={(e) => setProfile({ ...profile, sublet_mobilisation_basis: e.target.value })}
                className={cx(field, "mt-1")}
              >
                <option value="">Choose before final pricing</option>
                <option value="included_in_subcontract">Included in subcontract rates</option>
                <option value="main_contractor_only">Carried by main contractor only</option>
                <option value="itemised_per_package">Itemised per package</option>
              </select>
            </label>
          </div>
          <label className="mt-3 block max-w-[280px]">
            <SectionLabel>Sub preliminaries</SectionLabel>
            <select
              value={profile.sublet_preliminaries_basis}
              onChange={(e) => setProfile({ ...profile, sublet_preliminaries_basis: e.target.value })}
              className={cx(field, "mt-1")}
            >
              <option value="">Choose before final pricing</option>
              <option value="included_in_subcontract">Included in subcontract rates</option>
              <option value="main_contractor_only">Carried by main contractor only</option>
              <option value="allocated">Allocated to packages</option>
            </select>
          </label>
        </section>

        <div className="mt-5 flex items-center gap-3">
          <Button variant="brass" onClick={() => void save()} disabled={busy}>Save approved profile</Button>
          {saved && <span className="font-cb-mono text-[10px] font-semibold text-cb-ok-dark">SAVED — ROUTING NOW USES THIS</span>}
        </div>
      </div>
    </div>
  );
}
