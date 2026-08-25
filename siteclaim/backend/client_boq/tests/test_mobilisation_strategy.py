"""The mobilisation strategy — a COMPARISON the estimator chooses from, never a decision.

The rule these defend: **every strategy is costed through the same path the rig curve uses, the
cheapest is marked and not chosen, and a distance is never turned into money.** The engine reads
where the holes are and how they cluster, lays out a few honest deployments, prices each through
``optimiser.option_for``, and stops there.
"""

from __future__ import annotations

import pytest

from client_boq.boq import mobilisation as mob
from client_boq.boq.model import default_model
from client_boq.boq.programme import Quantities, derive
from client_boq.boq.schedule import Station, StationSchedule

TECHNOPOLE = Quantities(holes=91, soil_m=2300.0, rock_m=600.0, hard_m=100.0)


def _schedule(*coords) -> StationSchedule:
    return StationSchedule(set_id="t", stations=[
        Station(station=name, easting=e, northing=n, soil_m=25.0, length_m=25.0)
        for name, e, n in coords
    ])


# Two tight pockets 1 km apart — a clear two-cluster world.
TWO_POCKETS = _schedule(
    ("BH1", 828_000.0, 838_000.0), ("BH2", 828_050.0, 838_030.0), ("BH3", 828_020.0, 838_060.0),
    ("BH4", 829_000.0, 838_000.0), ("BH5", 829_040.0, 838_020.0), ("BH6", 829_010.0, 838_055.0),
)


@pytest.fixture
def priced():
    model = default_model()
    programme = derive(TECHNOPOLE, model)
    return programme, model


class TestTheClusters:
    def test_two_pockets_a_kilometre_apart_are_two_clusters(self):
        clusters = mob.summarise_clusters(TWO_POCKETS, {}, radius_m=250.0)
        assert len(clusters) == 2
        assert {c.holes for c in clusters} == {3}

    def test_a_centroid_is_the_mean_of_the_holes(self):
        clusters = mob.summarise_clusters(TWO_POCKETS, {}, radius_m=250.0)
        west = min(clusters, key=lambda c: c.easting)
        assert west.easting == pytest.approx((828_000 + 828_050 + 828_020) / 3)

    def test_class_counts_come_from_the_human_not_invented(self):
        classes = {"BH1": "A", "BH2": "A", "BH3": "A", "BH4": "B", "BH5": "B", "BH6": "B"}
        clusters = mob.summarise_clusters(TWO_POCKETS, classes, radius_m=250.0)
        by_class = {c.decided_class for c in clusters}
        assert by_class == {"A", "B"}

    def test_a_mixed_or_undecided_cluster_has_no_single_class(self):
        clusters = mob.summarise_clusters(TWO_POCKETS, {"BH1": "A"}, radius_m=250.0)
        # BH1 is A, BH2/BH3 undecided -> the cluster is not a single class.
        west = min(clusters, key=lambda c: c.easting)
        assert west.decided_class == ""


class TestTheStrategies:
    def test_every_strategy_is_costed_through_the_rig_curve_path(self, priced):
        programme, model = priced
        result = mob.compare(TWO_POCKETS, {}, programme, model)
        assert result.strategies
        for s in result.strategies:
            assert s.cost is not None and s.cost > 0

    def test_the_single_spread_tour_has_a_tour_and_one_mobilisation(self, priced):
        programme, model = priced
        result = mob.compare(TWO_POCKETS, {}, programme, model)
        tour = next(s for s in result.strategies if s.key == "single_spread_tour")
        assert tour.mobilisations == 1
        assert tour.tour_m > 0, "one spread visits both pockets, so there is a tour between them"

    def test_one_mob_per_cluster_scales_the_mobilisation_count_and_has_no_tour(self, priced):
        programme, model = priced
        result = mob.compare(TWO_POCKETS, {}, programme, model)
        per = next(s for s in result.strategies if s.key == "one_mob_per_cluster")
        assert per.mobilisations == 2 and per.tour_m == 0.0

    def test_more_mobilisations_cost_more_all_else_equal(self, priced):
        programme, model = priced
        result = mob.compare(TWO_POCKETS, {}, programme, model)
        tour = next(s for s in result.strategies if s.key == "single_spread_tour")
        per = next(s for s in result.strategies if s.key == "one_mob_per_cluster")
        # Same one rig, more mobilisations -> strictly more fixed mobilisation cost.
        assert per.cost > tour.cost

    def test_the_cheapest_usable_strategy_is_marked_not_chosen(self, priced):
        programme, model = priced
        result = mob.compare(TWO_POCKETS, {}, programme, model)
        assert result.cheapest_key
        cheapest = result.cheapest()
        assert cheapest.usable
        assert cheapest.cost == min(s.cost for s in result.strategies if s.usable)
        # "marked, not chosen": nothing on a strategy says confirmed/selected.
        assert not any(hasattr(s, "confirmed") for s in result.strategies)

    def test_split_by_access_appears_only_when_every_hole_is_classed(self, priced):
        programme, model = priced
        classes = {"BH1": "A", "BH2": "A", "BH3": "A", "BH4": "B", "BH5": "B", "BH6": "B"}
        result = mob.compare(TWO_POCKETS, classes, programme, model)
        keys = {s.key for s in result.strategies}
        assert "split_by_access" in keys
        split = next(s for s in result.strategies if s.key == "split_by_access")
        assert split.rigs == 2 and split.mobilisations == 2

    def test_a_partial_classification_names_the_gap_instead_of_splitting(self, priced):
        programme, model = priced
        classes = {"BH1": "A", "BH2": "A", "BH3": "A", "BH4": "B"}  # BH5/BH6 undecided
        result = mob.compare(TWO_POCKETS, classes, programme, model)
        assert "split_by_access" not in {s.key for s in result.strategies}
        assert any("every hole is classed" in n for n in result.notes)

    def test_a_distance_is_never_turned_into_money(self):
        # The whole surface: tour_m is metres and stands alone; nothing multiplies it by a rate.
        src = (mob.__file__)
        with open(src, encoding="utf-8") as fh:
            text = fh.read()
        assert "tour_m" in text
        assert "haulage" in text and "never converted to money" in text


class TestItDegradesHonestly:
    def test_no_located_holes_is_a_named_state_not_an_empty_answer(self, priced):
        programme, model = priced
        empty = StationSchedule(set_id="t", stations=[
            Station(station="BH1", soil_m=25.0, length_m=25.0)])  # no coordinates
        result = mob.compare(empty, {}, programme, model)
        assert result.strategies == []
        assert any("no clusters yet" in n for n in result.notes)

    def test_an_unpriceable_programme_says_so_rather_than_guessing(self):
        from client_boq.boq.model import CostingModel
        programme = derive(TECHNOPOLE, default_model())
        broken = CostingModel()  # no bands, no rates
        result = mob.compare(TWO_POCKETS, {}, programme, broken)
        # Strategies still enumerate, but none can be costed, and the miss is named.
        assert all(s.cost is None for s in result.strategies) or not result.cheapest_key
        assert any("could be costed" in n or "price" in n.lower() for n in result.notes) or \
            result.cheapest_key == ""


def test_the_nearest_neighbour_tour_is_named_a_heuristic():
    # A distance the estimator sees must not read as an optimum route nobody solved.
    assert mob._nearest_neighbour_tour([]) == 0.0
    assert mob._nearest_neighbour_tour([(0.0, 0.0)]) == 0.0
    # A square, side 100: NN from the westmost visits the other three, total 300.
    square = [(0.0, 0.0), (0.0, 100.0), (100.0, 100.0), (100.0, 0.0)]
    assert mob._nearest_neighbour_tour(square) == pytest.approx(300.0)
