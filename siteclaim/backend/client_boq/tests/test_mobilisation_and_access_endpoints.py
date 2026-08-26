"""The two endpoints that reach the drawing→mobilisation work: the strategy comparison and the
drawing access read. Both are proposals; both name their waiting states instead of answering empty.
"""

from __future__ import annotations

import io

import pytest
from fastapi.testclient import TestClient

BASE = "/client-boq"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SITESOURCE_WORKDIR", str(tmp_path / "ws"))
    from api import app

    return TestClient(app)


def _schedule(client, set_id, stations):
    body = {"set_id": set_id, "schedule": {"stations": stations}}
    assert client.post(f"{BASE}/site/schedule", json=body).status_code == 200


TWO_POCKETS = [
    {"station": "BH1", "easting": 828000.0, "northing": 838000.0, "soil_m": 25.0},
    {"station": "BH2", "easting": 828050.0, "northing": 838030.0, "soil_m": 25.0},
    {"station": "BH3", "easting": 829000.0, "northing": 838000.0, "soil_m": 25.0},
]


class TestMobilisationEndpoint:
    def test_no_schedule_is_a_named_wait_not_an_empty_answer(self, client):
        body = client.get(f"{BASE}/costing/no-such-set/mobilisation").json()
        assert body["strategies"] == []
        assert "station schedule has not been read" in body["waiting_on"]

    def test_a_waiting_state_still_answers_with_the_full_shape(self, client):
        """A waiting return that carried only three keys crashed the Costing tab — the screen
        destructures `notes` and reads `.length` before its strategies guard. The type is the
        contract: every branch answers with every field the full path does."""
        body = client.get(f"{BASE}/costing/no-such-set/mobilisation").json()
        for field in ("clusters", "strategies", "cheapest_key", "radius_m", "notes", "cheapest"):
            assert field in body, f"the waiting state dropped {field!r}"
        assert body["notes"] == [] and body["cheapest"] is None

    def test_a_schedule_but_no_bill_says_it_needs_the_bill(self, client):
        _schedule(client, "mob-nobill", TWO_POCKETS)
        body = client.get(f"{BASE}/costing/mob-nobill/mobilisation").json()
        assert body["strategies"] == []
        assert "no priced bill" in body["waiting_on"]
        assert body["notes"] == [] and body["cheapest"] is None, "full shape on this branch too"

    def test_with_a_bill_it_returns_costed_strategies_and_a_marked_cheapest(self, client):
        from client_boq.tests._bqfixture import build_bill_workbook

        pytest.importorskip("openpyxl")
        set_id = "mob-full"
        _schedule(client, set_id, TWO_POCKETS)
        path = build_bill_workbook(client_tmp(client) / "bq.xlsx", 0)
        with open(path, "rb") as fh:
            imported = client.post(f"{BASE}/boq/import", data={"set_id": set_id},
                                   files={"file": ("bq.xlsx", fh.read(),
                                                   "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")})
        assert imported.status_code == 200, imported.text
        body = client.get(f"{BASE}/costing/{set_id}/mobilisation").json()
        assert body["strategies"], body
        assert all(s["cost"] is not None for s in body["strategies"])
        assert body["cheapest_key"]
        assert body["cheapest"]["key"] == body["cheapest_key"]
        # Two pockets -> a per-cluster strategy exists and costs more than the single tour.
        keys = {s["key"] for s in body["strategies"]}
        assert {"single_spread_tour", "one_mob_per_cluster"} <= keys


class TestAccessReadEndpoint:
    def test_no_schedule_waits_on_the_take_off(self, client):
        body = client.post(f"{BASE}/site/no-set/access/read").json()
        assert body["readings"] == []
        assert "station schedule has not been read" in body["waiting_on"]

    def test_a_take_off_but_no_registered_sheet_says_to_register_one(self, client):
        _schedule(client, "acc-noreg", TWO_POCKETS)
        body = client.post(f"{BASE}/site/acc-noreg/access/read").json()
        assert body["readings"] == []
        assert "no drawing sheet is registered" in body["waiting_on"]


def client_tmp(client):
    # The workspace tmp dir the client fixture set, so a built workbook lands somewhere writable.
    import os
    import pathlib

    return pathlib.Path(os.environ["SITESOURCE_WORKDIR"]).parent
