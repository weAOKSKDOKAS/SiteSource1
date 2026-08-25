// Drawing access evidence — the AI's read of what is DRAWN around each hole, and never a class.
//
// This is the drawing half of the access board's evidence. The Holes grid already shows a 100 m
// crop of the location plan under each hole; this panel hands that same window to a vision model
// and asks WHAT IS DRAWN near the hole — the nearest road or track by its printed name, footpaths,
// how tight the contours are, a watercourse — and turns the picture into cited words beside the
// map tile. It NEVER states an access class: A/B/C is worth real money and no document in the
// tender says which hole is which, so the estimator classes and the reader only looks. The same
// absolute line the access board and the photo reader hold.

import { useState } from "react";
import { api, readFailure } from "../api";
import type { CropReading, DrawingAccessResponse, DrawnFeature } from "../types";
import { Button, cx } from "../ui";

const KIND_LABEL: Record<string, string> = {
  road: "road",
  track: "track",
  footpath: "footpath",
  contour: "contours",
  watercourse: "watercourse",
  building: "building",
  vegetation: "vegetation",
  other: "feature",
};

const CONFIDENCE_TONE: Record<string, string> = {
  high: "bg-cb-ok-tint text-cb-ok-dark",
  medium: "bg-cb-selected text-cb-amber",
  low: "bg-cb-surface text-cb-muted",
};

export function DrawingAccess({
  setId,
  onSelect,
}: {
  setId: string;
  /** Click a reading to land on that hole's tile in the grid — reuses the map→tile handoff. */
  onSelect: (station: string) => void;
}) {
  const [data, setData] = useState<DrawingAccessResponse | null>(null);
  const [running, setRunning] = useState(false);
  const [error, setError] = useState("");

  const run = async () => {
    setRunning(true);
    setError("");
    try {
      setData(await api.readDrawingAccess(setId));
    } catch (e) {
      setError(readFailure(e));
    } finally {
      setRunning(false);
    }
  };

  return (
    <section className="border-b border-cb-border bg-cb-surface px-4 py-3">
      <div className="flex flex-wrap items-start gap-x-3 gap-y-1.5">
        <div className="min-w-[240px] flex-1">
          <div className="font-cb-sans text-[12px] font-semibold text-cb-ink-text">
            Read the drawings for access evidence
          </div>
          <p className="mt-0.5 max-w-2xl font-cb-sans text-[10.5px] leading-[1.55] text-cb-muted">
            The AI looks at the plan window around each located hole and reports what is drawn — the
            nearest road or track by name, footpaths, how steep the ground is. It describes; it never
            says how a hole is reached. The access class above each tile stays yours.
          </p>
        </div>
        <Button variant="brass" disabled={running} onClick={run}>
          {running ? "Reading every hole…" : data ? "Read again" : "Read the drawings"}
        </Button>
      </div>

      {error && (
        <p className="mt-2 font-cb-sans text-[10.5px] leading-[1.5] text-cb-bad-dark">
          The drawings could not be read ({error}). Nothing was saved; try again.
        </p>
      )}

      {data && <Result data={data} onSelect={onSelect} />}
    </section>
  );
}

function Result({
  data,
  onSelect,
}: {
  data: DrawingAccessResponse;
  onSelect: (station: string) => void;
}) {
  if (data.waiting_on) {
    return (
      <p className="mt-2 font-cb-sans text-[10.5px] leading-[1.5] text-cb-body">{data.waiting_on}</p>
    );
  }
  if (data.readings.length === 0 && data.unread.length === 0) {
    return (
      <p className="mt-2 font-cb-sans text-[10.5px] leading-[1.5] text-cb-body">
        No hole landed on a registered sheet to read.
      </p>
    );
  }
  return (
    <div className="mt-2.5">
      {data.headline && (
        <p className="font-cb-mono text-[10px] text-cb-faint">{data.headline}</p>
      )}
      <div className="mt-2 grid gap-2 [grid-template-columns:repeat(auto-fill,minmax(260px,1fr))]">
        {data.readings.map((reading) => (
          <ReadingCard key={reading.station} reading={reading} onSelect={onSelect} />
        ))}
      </div>
      {data.unread.length > 0 && (
        <div className="mt-2 rounded-cb-card bg-cb-page px-3 py-2">
          <div className="font-cb-mono text-[9px] font-semibold tracking-cb-chip text-cb-faint">
            NOT READ
          </div>
          {data.unread.map((line) => (
            <p key={line} className="font-cb-sans text-[10px] leading-[1.5] text-cb-muted">
              • {line}
            </p>
          ))}
        </div>
      )}
    </div>
  );
}

function ReadingCard({
  reading,
  onSelect,
}: {
  reading: CropReading;
  onSelect: (station: string) => void;
}) {
  return (
    <div className="flex flex-col gap-1.5 rounded-cb-card border border-cb-border bg-cb-page p-2.5">
      <button
        type="button"
        onClick={() => onSelect(reading.station)}
        className="cb-press flex items-baseline justify-between gap-2 text-left"
      >
        <span className="font-cb-mono text-[10px] font-semibold text-cb-brass-text underline underline-offset-2">
          {reading.station}
        </span>
        {reading.sheet && (
          <span className="font-cb-mono text-[9px] text-cb-faint">{reading.sheet}</span>
        )}
      </button>
      <p className="font-cb-sans text-[10px] leading-[1.45] text-cb-body">{reading.summary}</p>
      {reading.features.map((feature, i) => (
        <FeatureLine key={i} feature={feature} />
      ))}
      {reading.could_not_read && (
        <p className="font-cb-sans text-[9.5px] italic leading-[1.45] text-cb-muted">
          Could not read: {reading.could_not_read}
        </p>
      )}
      {reading.problems.map((problem) => (
        <p key={problem} className="font-cb-sans text-[9.5px] leading-[1.45] text-cb-bad-dark">
          {problem}
        </p>
      ))}
    </div>
  );
}

function FeatureLine({ feature }: { feature: DrawnFeature }) {
  const kind = KIND_LABEL[feature.kind] ?? feature.kind;
  return (
    <div className="rounded-cb-chip bg-cb-surface px-2 py-1.5">
      <div className="flex items-center gap-1.5">
        <span className="font-cb-mono text-[9px] font-semibold tracking-cb-chip text-cb-faint">
          {kind.toUpperCase()}
        </span>
        {feature.printed_name && (
          <span className="font-cb-sans text-[10px] font-semibold text-cb-ink-text">
            {feature.printed_name}
          </span>
        )}
        <span
          className={cx(
            "ml-auto rounded-cb-chip px-1 py-0.5 font-cb-mono text-[8.5px] font-semibold",
            CONFIDENCE_TONE[feature.confidence] ?? CONFIDENCE_TONE.low,
          )}
        >
          {feature.confidence}
        </span>
      </div>
      <p className="mt-0.5 font-cb-sans text-[10px] leading-[1.45] text-cb-body">
        {feature.what_is_drawn}
      </p>
      {feature.where && (
        <p className="font-cb-sans text-[9.5px] leading-[1.4] text-cb-muted">{feature.where}</p>
      )}
      {feature.why_it_might_matter && (
        <p className="mt-0.5 font-cb-sans text-[9.5px] leading-[1.4] text-cb-muted">
          {feature.why_it_might_matter}
        </p>
      )}
    </div>
  );
}
