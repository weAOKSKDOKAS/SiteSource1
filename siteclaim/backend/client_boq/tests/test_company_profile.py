"""The website reader must not bin a whole draft over a shape the model chose.

THE LIVE FAILURE, on the Company-capabilities screen in LIVE mode:

    11 validation errors for WebsiteProfileDraft
    plant_equipment.0  Input should be a valid string  [input_value={'name': 'Technically adv...}]
    ...
    capabilities.0.trade  Field required  [input_value={'name': 'Drilling servic...}]
    ...

The model answered `plant_equipment` with a list of {name, description} objects and keyed each
capability on `name` rather than `trade`. `WebsiteProfileDraft` extends the strict STORAGE model
`CompanyProfile`, whose `trade`-required and preference-valid validators RAISED during the parse —
so an entire 79-source draft was discarded over a shape. Same defect as traps 12/16, one step on: a
list of OBJECTS where a list of strings was asked for, and a nested row keyed by the wrong name.

The fix parses a tolerant `_RawWebsiteDraft` and converts it deterministically, dropping and
REPORTING what it cannot map — never binning the draft. These tests pin the exact payload shapes.
"""

from __future__ import annotations

import pytest

from client_boq import company_profile as cp
from client_boq.company_profile import CompanyProfile


# The shapes are copied from the live error, verbatim in structure.
LIVE_PAYLOAD = {
    "overview": "A drilling and ground investigation contractor.",
    "service_regions": ["Hong Kong", {"name": "Kowloon", "description": "and the New Territories"}],
    "plant_equipment": [
        {"name": "Technically advanced rigs", "description": "and skilled operators"},
        {"name": "Drilling rigs", "description": "rolling stock and crane wagon."},
        {"name": "Jack-up platform", "description": "for waters up to 10m deep."},
        {"name": "Down-the-hole hammer", "description": "for varying ground conditions."},
    ],
    "certifications": ["ISO 9001 certified"],
    "exclusions": [],
    "capabilities": [
        {"name": "Drilling services", "description": "advanced rigs and skilled operators.",
         "source_quote": "advanced rigs and skilled operators"},
        {"name": "Piling", "description": "bored and driven piling.",
         "source_quote": "bored and driven piling"},
        {"name": "Something Unmappable XYZ", "description": "not a trade",
         "source_quote": "something unmappable"},
    ],
}

PAGE_TEXT = (
    "We provide drilling services with advanced rigs and skilled operators. "
    "We also carry out bored and driven piling across Hong Kong. "
    "Something unmappable that the taxonomy will not place."
)


class _StubClient:
    """Returns the raw payload the way a live provider would — validated through the tolerant target
    so the tolerance itself is exercised, then handed back for conversion."""

    def __init__(self, payload):
        self.payload = payload

    def complete_json(self, *, target_model, **_kwargs):
        return target_model.model_validate(self.payload)


@pytest.fixture
def stubbed(monkeypatch):
    monkeypatch.setattr(cp, "read_public_website", lambda url: ("https://example.com/", PAGE_TEXT))
    monkeypatch.setattr("client_boq.llm.make_client", lambda *a, **k: _StubClient(LIVE_PAYLOAD))


class TestTheLivePayloadNoLongerBinsTheDraft:
    def test_the_draft_survives_the_object_shaped_lists(self, stubbed):
        draft = cp.draft_from_website("https://example.com/")
        # plant_equipment: four {name, description} objects become four strings, nothing lost.
        assert draft.plant_equipment == [
            "Technically advanced rigs — and skilled operators",
            "Drilling rigs — rolling stock and crane wagon.",
            "Jack-up platform — for waters up to 10m deep.",
            "Down-the-hole hammer — for varying ground conditions.",
        ]
        # a mixed string/object list is normalised too.
        assert draft.service_regions == ["Hong Kong", "Kowloon — and the New Territories"]

    def test_capabilities_keyed_on_name_map_to_trades_and_are_kept(self, stubbed):
        draft = cp.draft_from_website("https://example.com/")
        trades = {c.trade for c in draft.capabilities}
        assert "ground_investigation" in trades and "foundation_substructure" in trades

    def test_the_unmappable_capability_is_dropped_and_SAID_not_silently(self, stubbed):
        draft = cp.draft_from_website("https://example.com/")
        assert all(c.trade for c in draft.capabilities)
        assert any("does not map to the SiteSource trade taxonomy" in p for p in draft.problems)

    def test_every_kept_capability_carries_its_source_provenance(self, stubbed):
        draft = cp.draft_from_website("https://example.com/")
        for capability in draft.capabilities:
            assert capability.source_url == "https://example.com/"
            assert capability.source_quote
            assert capability.source_snapshot_hash and capability.source_fetched_at

    def test_the_saved_draft_round_trips_through_the_strict_store_model(self, stubbed):
        # The whole point: the tolerant parse produces something the STRICT model accepts, so it can
        # be saved. A person could then save it without a second validation error.
        draft = cp.draft_from_website("https://example.com/")
        reloaded = CompanyProfile.model_validate_json(draft.model_dump_json())
        assert len(reloaded.capabilities) == len(draft.capabilities)


class TestCommercialSettingsAreNeverTheModelsToSet:
    def test_percentages_come_from_the_saved_profile_not_the_web_read(self, monkeypatch):
        monkeypatch.setattr(cp, "read_public_website",
                            lambda url: ("https://example.com/", PAGE_TEXT))
        # The model tries to set a margin; the reader must ignore it and keep the saved value.
        payload = dict(LIVE_PAYLOAD, sublet_margin_pct=99.0)
        monkeypatch.setattr("client_boq.llm.make_client", lambda *a, **k: _StubClient(payload))
        current = CompanyProfile(sublet_overhead_pct=8.0, sublet_risk_pct=3.0, sublet_margin_pct=12.0)
        draft = cp.draft_from_website("https://example.com/", current)
        assert draft.sublet_margin_pct == 12.0
        assert draft.sublet_overhead_pct == 8.0 and draft.sublet_risk_pct == 3.0


class TestQuoteDiscipline:
    def test_a_capability_that_quotes_nothing_on_the_page_is_dropped(self, monkeypatch):
        monkeypatch.setattr(cp, "read_public_website",
                            lambda url: ("https://example.com/", "A page about ground investigation."))
        payload = {"capabilities": [
            {"trade": "ground investigation", "source_quote": "a phrase that is not on the page"},
        ]}
        monkeypatch.setattr("client_boq.llm.make_client", lambda *a, **k: _StubClient(payload))
        draft = cp.draft_from_website("https://example.com/")
        assert draft.capabilities == []
        assert any("cited no exact passage" in p for p in draft.problems)


class TestTheHelpersInIsolation:
    def test_as_strings_keeps_a_plain_string_and_flattens_an_object(self):
        assert cp._as_strings(["a", {"name": "b", "description": "c"}]) == ["a", "b — c"]

    def test_as_strings_never_drops_an_object_with_unrecognised_keys(self):
        # A shape we do not know still keeps its text — dropping would be the silent bin.
        assert cp._as_strings([{"foo": "kept text", "bar": 7}]) == ["kept text 7"]

    def test_as_strings_tolerates_a_bare_string_or_none(self):
        assert cp._as_strings("solo") == ["solo"]
        assert cp._as_strings(None) == []

    def test_a_capability_accepts_trade_or_name_and_the_specific_wins(self):
        both = cp._capability_from_raw({"trade": "electrical", "name": "Drilling services"})
        assert both is not None and both.trade == "electrical"

    def test_a_capability_with_an_unknown_service_is_none_not_an_exception(self):
        assert cp._capability_from_raw({"name": "Something Unmappable XYZ"}) is None

    def test_an_invalid_delivery_preference_degrades_rather_than_raising(self):
        cap = cp._capability_from_raw({"trade": "electrical", "delivery_preference": "maybe"})
        assert cap is not None and cap.delivery_preference == "either"
