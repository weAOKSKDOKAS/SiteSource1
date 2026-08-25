"""BOQ — the mobilisation strategy, as a COMPARISON the estimator chooses from.

Bucket: **Deterministic.** No model call anywhere in this module. It reads where the holes are
(the confirmed take-off), how they cluster, and what access class each carries, and it lays out a
few honest ways to deploy the drilling spreads — each one COSTED through the same
:func:`optimiser.option_for` the rig-count curve already uses, so the figures are comparable to the
numbers the estimator is already looking at.

WHAT "MOBILISATION" MEANS HERE, and the two things it decides
-------------------------------------------------------------
A mobilisation is one set-up-and-take-down of a drilling spread. The count matters two ways:

* **money that scales with it** — each mobilisation is a fixed cost (Bill 1), so k mobilisations
  cost k times one. The rig-count curve already prices "one mobilisation per rig"; this module
  prices the *spatial* choice the curve cannot see: whether one spread tours every cluster on one
  mobilisation, or each pocket of holes is mobilised to separately.
* **the moves between holes** — SMM ¶2.03/2.06 prices moving a rig from hole to hole, split by
  access class. A spread that tours a cluster makes short moves; a spread mobilised per cluster
  makes none between them. The tour distance is reported so the estimator can see the trade,
  **in metres, never converted to money** — the drawing cannot price haulage, and inventing a
  rate here is exactly the kind of number this product refuses to fabricate.

THE LINE THIS MODULE HOLDS
--------------------------
It PROPOSES and it never decides. Every strategy is a candidate with its cost and its spatial
rationale on it; the cheapest is marked, not chosen. Confirming one is the estimator's act, and it
flows through the existing :class:`ProgrammeChoice` (a strategy is a rig count and a mobilisation
count with a reason) — there is deliberately no second place a rig/mobilisation decision is
written. And the nearest-neighbour tour is named as the heuristic it is, so a distance is never
read as an optimum route nobody computed.
"""

from __future__ import annotations

import math
from typing import Optional

from pydantic import BaseModel, Field

from client_boq.boq import optimiser as boq_optimiser
from client_boq.boq.groups import CLASSES, HoleGroup, cluster
from client_boq.boq.model import CostingModel
from client_boq.boq.programme import Programme
from client_boq.boq.schedule import StationSchedule


class ClusterSummary(BaseModel):
    """One pocket of holes, and what is known about deploying to it — no verdict."""

    label: str
    stations: list[str] = Field(default_factory=list)
    holes: int = 0
    easting: float = 0.0            # centroid, for the tour arithmetic
    northing: float = 0.0
    #: Access classes a HUMAN has decided for the holes here, counted. "" is the undecided share.
    #: Read, never written — the same rule the access board holds.
    class_counts: dict[str, int] = Field(default_factory=dict)

    @property
    def decided_class(self) -> str:
        """The single class this cluster carries, or '' when it is mixed or undecided."""
        real = {c: n for c, n in self.class_counts.items() if c in CLASSES and n}
        undecided = self.class_counts.get("", 0)
        if undecided or len(real) != 1:
            return ""
        return next(iter(real))


class MobStrategy(BaseModel):
    """One way to deploy the spreads across the clusters, priced and explained."""

    key: str
    label: str
    rigs: int
    mobilisations: int
    #: The comparable figure — :func:`optimiser.option_for` over (rigs, mobilisations), the same
    #: cost path the rig curve uses. ``None`` when the programme cannot be priced.
    cost: Optional[float] = None
    #: Straight-line nearest-neighbour tour across the clusters ONE spread visits, in metres. 0
    #: when each cluster is mobilised separately (no spread tours between them). A HEURISTIC route,
    #: labelled so — never an optimum nobody solved for.
    tour_m: float = 0.0
    rationale: str = ""
    #: Why this strategy cannot be costed or does not apply, if so. Kept visible, never dropped.
    problems: list[str] = Field(default_factory=list)

    @property
    def usable(self) -> bool:
        return self.cost is not None and not self.problems


class MobComparison(BaseModel):
    """Every candidate strategy, the cheapest usable one, and what the comparison could not do."""

    clusters: list[ClusterSummary] = Field(default_factory=list)
    strategies: list[MobStrategy] = Field(default_factory=list)
    cheapest_key: str = ""
    radius_m: float = 0.0
    notes: list[str] = Field(default_factory=list)

    def cheapest(self) -> Optional[MobStrategy]:
        return next((s for s in self.strategies if s.key == self.cheapest_key), None)


def _centroid(schedule: StationSchedule, names: list[str]) -> tuple[float, float, int]:
    pts = [(s.easting, s.northing) for s in schedule.stations
           if s.station in names and s.easting is not None and s.northing is not None]
    if not pts:
        return 0.0, 0.0, 0
    return (sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts), len(pts))


def _nearest_neighbour_tour(points: list[tuple[float, float]]) -> float:
    """Total length of a nearest-neighbour walk over the points, in metres. A HEURISTIC.

    Nearest-neighbour is not the shortest tour and does not claim to be; it is a cheap, stable
    order that gives the estimator a sense of how spread out the work is. One or zero points is a
    zero-length tour. Started from the westmost point so the answer does not depend on input order.
    """
    remaining = list(points)
    if len(remaining) < 2:
        return 0.0
    here = min(remaining, key=lambda p: (p[0], p[1]))
    remaining.remove(here)
    total = 0.0
    while remaining:
        nxt = min(remaining, key=lambda p: math.dist(here, p))
        total += math.dist(here, nxt)
        here = nxt
        remaining.remove(nxt)
    return total


def summarise_clusters(schedule: StationSchedule, station_classes: dict[str, str],
                       *, radius_m: float = 250.0) -> list[ClusterSummary]:
    """Proximity clusters of the take-off, each with its centroid and the human's class counts."""
    groups: list[HoleGroup] = cluster(schedule, radius_m=radius_m)
    out: list[ClusterSummary] = []
    for group in groups:
        e, n, holes = _centroid(schedule, group.stations)
        counts: dict[str, int] = {}
        for name in group.stations:
            klass = (station_classes.get(name) or "")
            counts[klass] = counts.get(klass, 0) + 1
        out.append(ClusterSummary(label=group.label, stations=list(group.stations),
                                  holes=holes or len(group.stations),
                                  easting=e, northing=n, class_counts=counts))
    return out


def _cost(programme: Programme, model: CostingModel, rigs: int, mobilisations: int) -> Optional[float]:
    try:
        option = boq_optimiser.option_for(programme, model, max(1, rigs), max(0, mobilisations))
    except Exception:  # a half-configured model cannot price a strategy; the caller shows why
        return None
    # A strategy that prices at nothing has NOT been priced — an unrated model returns zero without
    # raising, and a zero read as "the cheapest strategy" is this codebase's recurring failure.
    return option.total_cost if option.total_cost > 0 else None


def compare(schedule: StationSchedule, station_classes: dict[str, str],
            programme: Programme, model: CostingModel, *,
            radius_m: float = 250.0) -> MobComparison:
    """Lay out the candidate mobilisation strategies, each costed through the rig-curve's own path.

    A PROPOSAL surface. The cheapest usable strategy is marked; confirming any of them is the
    estimator's, through the ProgrammeChoice the costing screen already carries.
    """
    clusters = summarise_clusters(schedule, station_classes, radius_m=radius_m)
    result = MobComparison(clusters=clusters, radius_m=radius_m)

    if not clusters:
        result.notes.append(
            "no clusters yet: the take-off has no located holes to group, so there is no spatial "
            "strategy to compare — confirm the station schedule first")
        return result

    centroids = [(c.easting, c.northing) for c in clusters
                 if not (c.easting == 0.0 and c.northing == 0.0)]
    if not centroids:
        result.notes.append(
            "no clusters yet: the take-off has no located holes to group, so there is no spatial "
            "strategy to compare — confirm the station schedule with coordinates first")
        return result
    tour_all = _nearest_neighbour_tour(centroids)
    k = len(clusters)
    floor = max(1, programme.rigs_required)

    strategies: list[MobStrategy] = []

    # 1. One spread, one mobilisation, touring every cluster.
    strategies.append(MobStrategy(
        key="single_spread_tour", label="One spread, one mobilisation",
        rigs=1, mobilisations=1, cost=_cost(programme, model, 1, 1), tour_m=tour_all,
        rationale=(f"a single spread mobilises once and works all {k} cluster(s), a "
                   f"{tour_all:,.0f} m nearest-neighbour tour between them. Fewest mobilisations, "
                   f"longest on site.")))

    # 2. One mobilisation per cluster (a separate set-up at each pocket, no tour between them).
    if k > 1:
        strategies.append(MobStrategy(
            key="one_mob_per_cluster", label="One mobilisation per cluster",
            rigs=1, mobilisations=k, cost=_cost(programme, model, 1, k), tour_m=0.0,
            rationale=(f"a spread is mobilised separately to each of the {k} cluster(s): no move "
                       f"between pockets, but {k} mobilisations instead of one.")))

    # 3. The optimiser's cheapest feasible rig count (concurrent spreads).
    if floor >= 1:
        strategies.append(MobStrategy(
            key="cheapest_rig_count", label=f"{floor} concurrent spread(s) (rig-curve floor)",
            rigs=floor, mobilisations=floor, cost=_cost(programme, model, floor, floor),
            tour_m=tour_all if floor == 1 else 0.0,
            rationale=(f"{floor} spread(s) run at once — the fewest that fit the contract period. "
                       f"Duration falls to work-days ÷ {floor}; {floor} mobilisation(s).")))

    # 4. Split by access class: one spread for the road-access clusters, one for the platform ones.
    #    Only when every hole is classed and both classes are actually present, because the split
    #    is meaningless — and misleading — while the classification is incomplete.
    by_class: dict[str, list[ClusterSummary]] = {}
    unclassed = [c.label for c in clusters if not c.decided_class]
    for c in clusters:
        by_class.setdefault(c.decided_class, []).append(c)
    real_classes = {k2: v for k2, v in by_class.items() if k2 in CLASSES}
    # Classes present anywhere among DECIDED holes (hole-level, not cluster-level) — this is what
    # tells us a split is plausibly relevant even while some holes are still unclassed.
    decided_anywhere = {
        klass for c in clusters for klass in c.class_counts if klass in CLASSES}
    if not unclassed and len(real_classes) >= 2:
        sets = len(real_classes)
        tour_within = sum(
            _nearest_neighbour_tour([(c.easting, c.northing) for c in group])
            for group in real_classes.values())
        strategies.append(MobStrategy(
            key="split_by_access", label=f"Split by access class ({sets} spreads)",
            rigs=sets, mobilisations=sets, cost=_cost(programme, model, sets, sets),
            tour_m=tour_within,
            rationale=(f"one spread per access class ({', '.join(sorted(real_classes))}), so a "
                       f"platform rig is not idled by road-access holes and vice versa. "
                       f"{sets} mobilisations.")))
    elif len(decided_anywhere) >= 2 and unclassed:
        result.notes.append(
            f"a split-by-access strategy is available once every hole is classed — {len(unclassed)} "
            f"cluster(s) still carry an undecided class: {', '.join(unclassed[:6])}"
            + ("…" if len(unclassed) > 6 else ""))

    result.strategies = strategies
    usable = [s for s in strategies if s.usable]
    if usable:
        result.cheapest_key = min(usable, key=lambda s: (s.cost, s.mobilisations)).key
    else:
        result.notes.append(
            "no strategy could be costed: the programme does not price yet (check the production "
            "band, the rig-day rate and the confirmed take-off)")
    return result
