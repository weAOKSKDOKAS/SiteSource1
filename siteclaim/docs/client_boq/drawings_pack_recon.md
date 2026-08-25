# The drawings pack, read — CEDD ND/2025/04 (San Tin Technopole Phase 2 GI)

Grounding for anyone touching georef, the drawing-access reader, the station-schedule reader, or the
mobilisation strategy. It is the read of the **real** 20-page tender drawings PDF (the one the client
sends), done sheet by sheet with pixel-level probes, not a description of the demo fixture. Where a
finding is extrapolated rather than measured it says so — only 3 of the 16 location sheets were
georeference-probed and 3 were access-probed; the rest are catalogued from the same vision read but
not fitted.

The short version: **the pack registers cleanly and the reader's premise holds, but the drawings
support a mobilisation _triage_, not a mobilisation _plan_** — and the code already in the tree
(`boq/georef.py`, `boq/drawing_access.py`, `boq/mobilisation.py`) is built for exactly that line.
Every design rule those modules hold is one the real pack demanded; this doc records which finding
each rule answers, so the next person does not soften a rule that is load-bearing.

---

## 1. What the pack is

20 rendered pages, ~50 dpi at ISO A1 sheet size (1700 × 2200 px). Content is full-bleed A1
landscape reduced onto a portrait page and **rotated** — see §3.

| Page | Drawing | Kind | Scale |
| --- | --- | --- | --- |
| 1 | GI/000 | Key plan — the **only** map carrying hole IDs (`CE19-ABH###`, `CE19-NTP##`) | 1:5000 |
| 2–17 | GI/001 … /016 | 16 location sheets, "WORKING AREA OF GROUND INVESTIGATION", SHEET _n_ OF 16 | 1:1000 |
| 18 | GI/021 | Setting-out-point coordinate schedule, marked **SHEET 2 OF 2** (sheet 1 is not in the pack) | — |
| 19 | GI/100 | General notes, termination/testing/monitoring criteria, standpipe detail, **test-count table** | N.T.S. |
| 20 | GI/210 | **Proposed Site Investigation — Coordinate**: the borehole + trial-pit schedule (~240 rows) | — |

Location sheets index cleanly: **page = sheet number + 1**, `GI/00n` is `SHEET n OF 16`, no exception.

### The fact that dominates everything

The content splits three ways and **no single sheet holds two of the three**:

| | Identity (which hole) | Geometry (where, precisely) | Attributes (depth, level, rockhead) |
| --- | --- | --- | --- |
| Key plan GI/000 | ✅ ~280 IDs | ⚠️ 1.914 m/px → 2–4 m reading error | ❌ |
| Location sheets GI/001–016 | ❌ working-area numbers only (`234a`) | ✅ 0.383 m/px | ❌ |
| Schedules GI/021, GI/210 | ✅ `CE19-ABH##` | ✅ coordinates to 3 dp | ✅ |

Three label families that **do not share a namespace**: the key plan's `CE19-ABH###` / `CE19-NTP##`;
the location sheets' working-area labels (`201A–D`, `02a–d`, `N01a–d`, `NABH01a–d`); the schedules'
`CE19-ABH##` / `CE19-NTP##`. **The crosswalk between `02a` and `CE19-ABH02` is printed nowhere.** It
is an inference, not a read. (The `CE19-4BH02` form quoted in earlier briefings is a low-zoom misread
of `CE19-ABH02` — the character is the letter **A**, not the digit 4.)

**Consequence for us, and it is the whole reason the chain is coordinate-based:** a hole cannot be
placed on a location sheet by matching a label, because the sheet prints no hole label. It can only be
placed by its **coordinate** (from GI/210) projected through a **registered** sheet. That is precisely
what `mobilisation`/`drawing_access` do — they take the station's schedule coordinate, `georef` places
it, and the reader reads the window there. A pipeline that instead reported "GI/003 shows boreholes
230, 234, 249…" would be fabricating an identity claim the pack does not make.

---

## 2. Georeference verdict — **yes, and the arithmetic matches the code**

Three sheets were fitted; all three returned `can_register: true` with sub-pixel residuals (page 10's
residuals at six printed labels: max 0.10 m, five of six exactly 0.00 m). Isotropy holds to ≤0.1% on
every sheet measured. Grid interval is **200 m** on the 1:1000 sheets (proven by probing the
half-step positions and finding no tick), **not** the 1000 m of the key plan.

### The rotation, and why `boq/georef.py` already handles it

Every sheet sits under the PDF `/Rotate 90` convention: **in page pixels, +E is −y and +N is −x —
both axes negated** relative to the naive north-up assumption. The danger is not the rotation (a
rotated plot looks obviously wrong) but the **mirror** it becomes if ignored (a mirrored plot looks
plausible). But the rotation is exactly 90°, so E depends only on `y` and N only on `x`, with no cross
terms — two control points suffice.

The transform the probe fitted for page 2 (GI/001):

```
E = 826700 − 0.382775 × (y − 732)      # +E is −y
N = 840300 − 0.382775 × (x − 229)      # +N is −x
```

This is **exactly** `SheetRegistration(north="left")` in `boq/georef.py`, whose orientation row is
`("N", -1.0, "E", -1.0)` — page-x driven by northing with a negative sign (N falls as x rises),
page-y driven by easting with a negative sign (E falls as y rises). The rotated-sheet support added
for this work is not speculative; it reproduces the real pack's fitted transform. A north-up
`SheetRegistration` refuses these sheets (`across`/`down` come out negative → "wrong way round for a
north-up sheet"), which is the correct refusal.

### What `problems()` already catches, and the one thing it cannot

`SheetRegistration.problems()` refuses rather than approximates, and it catches every operator error
that is locally detectable:

- **degenerate marks** — two marks that share an easting/northing (or a page row/column);
- **wrong orientation** — marks whose signs disagree with the chosen `north` (`across`/`down` ≤ 0);
- **a mistyped mark** — the metres-across vs metres-down isotropy check (2% tolerance), the same
  check the probe used to confirm the sheets are isotropic to 0.1%.

The one thing no self-consistent registration can detect is a **globally consistent mirror** — marks
that are internally isotropic and correctly-signed but reflect the whole sheet. Catching that needs an
**external** truth: project a GI/021 corner coordinate through the fitted transform and check it lands
on the drawn rectangle. The recon calls this "the single highest-value unrun check", and it is a *new
capability* (it needs an operator-supplied published coordinate per sheet), not a fix to existing
code. It is the natural next step if this pack is ever run live end to end.

### The 'E'/'N' mislettering — a real trap on 4 of 16 sheets

GI/002, GI/003, GI/004 and GI/007 print their **northing** gridlines with an **'E'** suffix
(`839700 E`, `838700 E`, …); GI/001 and GI/008 print the same axis correctly as `N`. Verified at 5×
and 12× by two independent probes. The rescue — San Tin's eastings (824500–827400) and northings
(837900–840300) do not overlap, so magnitude disambiguates — is a **locality accident**, and the
recon is emphatic that it "must be a declared, asserted rule that fails loudly outside the expected
envelope, not a silent guess", because hard-coding San Tin's envelope would corrupt a different pack.

For **our** flow this is currently a human-entry, not a parser, concern: a person registers marks by
clicking grid intersections, and the horizontal line's value is entered as a northing regardless of
the printed letter. Were sheet-parsing ever automated, the suffix letter must **not** be trusted — key
on which pixel axis the value varies along and the sign of its change (over-determined by three ticks
per axis), and range-check the result against a declared envelope that fails loudly. Do not add a
silent San Tin range-check to `georef.py`.

---

## 3. Access / mobilisation verdict — a triage, not a plan

This is the section the drawing-access reader is built around, and it is why the reader **describes and
never concludes**.

### What the drawings genuinely support (and the reader reports)

- **Distance from a working area to the nearest annotated way**, scaled off the 200 m grid — reliable
  to a few metres at 0.38 m/px, quoted as ranges ("25–30 m") not points.
- **Flat vs sloping _at the working area_** — whether a contour crosses the rectangle. A genuine
  binary the drawing answers well.
- **Adjacency to hole-moving constraints** — graves (墳) recurring across whole hillsides, barracks,
  fish ponds, open-storage yards, septic tanks, dense `TS` squatter structures.
- **Named ways where printed** — SAN TIN HIGHWAY, FANLING HIGHWAY, CASTLE PEAK ROAD, KWU TUNG ROAD,
  KA LUNG ROAD, and more. The reader reports the printed name; where a name runs off the crop or is
  too faint (`FUNG WING C?? ROAD`, `...ANO VIALE`) the real probes **refused to guess it** — which is
  exactly the reader's rule "NEVER complete a name that runs off the edge".

### What the drawings cannot settle — and why the reader carries no field for any of it

- **Trafficability.** "Road"/"Track" are base-map annotations, not classifications — no width,
  surfacing, load, gradient, gate, or turning head anywhere in the pack. A drawn "Track" may be a farm
  rut. → the reader states **no access class**; `DrawnFeature` has no `access_class` field, the same
  absolute line `access.ClusterEvidence.proposed_class` (always `""`) holds. The class is worth real
  money and no document says which hole is which; the estimator classes, the reader only looks.
- **Gradient — permanently, from this pack.** The contour interval is printed on no sheet, and the
  spot heights are illegible (2–3 px grey) on all 16 location sheets, so no gradient is computable at
  any resolution without an external datum. → the reader reports contour **tightness** in words
  ("closely spaced = steep"), never a number; its rule "NEVER state a distance in metres, or any
  number" is not caution, it is the only honest option.
- **Vertical relationship to the road, overhead/buried services, land control, ground surface, rig
  class.** None are drawn. "Flat" means only "no contour crosses it".

### Three structural limits worth knowing before trusting a per-hole read

1. **Access is a multi-sheet join.** A hole near a sheet edge has its access drawn on the neighbour
   across a cut line; of 13 clusters probed, 5 were compromised this way, and one sheet (GI/009)
   showed no working area of its own at all. Our reader renders only the **home** sheet's window
   (`sheet_for` picks the first sheet containing the point; `render_crop` clamps a window that runs off
   the edge rather than failing), so an edge hole's evidence can be **understated** — the reader will
   report the part it can see, not invent the part it cannot. A future refinement is to note when a
   hole sits within, say, one window's width of a sheet edge.
2. **The frame forbids scaling** ("Do not scale this document…") and no offset dimension is printed —
   so every distance is scaled off the grid: defensible as engineering triage, indefensible as a
   contractual position. Any output that leaves the building should say so.
3. **The render is 50 dpi.** A higher-DPI re-render of the *same PDF* would recover every spot height
   and several unread road names — the cheapest available improvement, and it needs no site visit.

---

## 4. The schema lesson (why our model-facing types refuse a false claim)

The recon's sharpest general finding is not about the drawings, it is about **reading** them: the
catalogue's own boolean fields contradicted its own prose on 13 of 16 sheets — `shows_borehole_locations:
true` sat above a note saying, in capitals, that no hole is printed. "The schema asks a boolean
question the document answers with a distinction, and a boolean cannot carry a distinction. **The fix
is in the schema, not the model.**"

This is the same rule the client_boq model-facing types already hold, arrived at from the other side:

- `DrawnFeature` / `CropReading` carry **no** `access_class`, `distance_m`, `cost`, or `status` — the
  model structurally cannot conclude, only describe.
- `PlannedSplit` carries no `approved` flag and no confidence tier; `DepartureProposal` has no status
  field. A stage cannot open its own gate or promote its own confidence.
- `NullTolerant` (traps 12/16) turns a `null`/wrong-shape on a descriptive field into a blank, but a
  number or boolean still **refuses** — a blank that would be a *claim* is not tolerated.

And it is the rule the GI/210 schedule reader must hold when this pack is parsed for real, because the
same table is a minefield: **non-contiguous keys** (`ABH08 → ABH10 → ABH18…`, so a dense-range
assumption invents rows); a key with a **missing separator** (`CE19 ABH37`); cells that are `-` (a
stated absence) vs a **tick** (a stated presence) vs empty — none of them a number, and collapsing any
to `0` converts a blank into a claim (trap 12 measured this: 47 boreholes discarded); adjacent
**differently-named columns** on the borehole vs trial-pit schedules that a column-position read will
cross; and an **incomplete set** (GI/021 is "SHEET 2 OF 2", reaching only `NTP08`, while GI/210 lists
`NTP01–NTP21`).

---

## 5. Provenance defects in the pack as issued (tender queries, not reads)

Recorded so a future read does not treat them as its own error:

1. **Four of sixteen sheets carry the wrong title block** — GI/005, /012, /014, /016 print
   `CONTRACT NO. CE 19/2024 (CE)` with the older title and no contract-title row; the other twelve
   print `ND/2025/04`. Both are *printed*; which governs is a query.
2. **Two sheets (GI/012, /016) have unresolved plot stamps** (`$USER$ $DATE$ $FILE$` template
   literals) and render the title in the CAD stroke font — almost certainly plots from an un-updated
   seed file.
3. **The 'E'/'N' northing mislettering** (§2) on GI/002/003/004/007.
4. **GI/021 is "SHEET 2 OF 2"** and sheet 1 is neither in the pack nor identified.
5. **Cut-line letters are not globally unique** (`E-E` names two different boundaries hundreds of
   metres apart), and GI/002↔GI/003 label a shared edge two ways — possibly an L-shaped join, possibly
   an inconsistency; nothing printed settles it.

---

## 6. The highest-value next actions (if this pack is run live)

In priority order, none of which block what is built:

1. **Project a GI/021 corner coordinate through a fitted transform** and check it lands on the drawn
   rectangle — validates the georeference against an independently published coordinate (never yet
   done) *and* tests the `02a ↔ CE19-ABH02` crosswalk in one piece of arithmetic.
2. **Re-render the PDF at higher DPI** — recovers every spot height and several unread road names from
   the same file, for free.
3. **Parse GI/210** with the trap list in §4 explicit — non-contiguous keys, dash/tick/blank, twinned
   column names, incomplete set.
4. **Treat the sheet-label ↔ schedule-key crosswalk, the `NABH`/`NBH` spelling, and the governing
   contract number as typed human facts**, not reads — the pack prints none of them.

---

*Source: the 12-agent recon workflow over the 20-page pack (`653a0d52-DRG.pdf`). Catalogue = all 20
pages; georeference probe = pages 1, 2, 10; access probe = pages 2, 10, 16. Findings on the other 13
location sheets are extrapolated from the same vision read and are labelled as such in the raw result.
This doc is the distilled, decision-relevant subset; it does not replace reading a sheet before
registering it.*
