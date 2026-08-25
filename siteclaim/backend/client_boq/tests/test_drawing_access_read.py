"""Reading a drawing crop for ACCESS EVIDENCE — cited features, and never an access class.

The rule these defend: **the reader describes what is drawn near a hole and structurally cannot
say how the hole is reached.** It is the same absolute line the access board holds and the photo
reader holds — a class from a picture would be believed, and it would be a guess.
"""

from __future__ import annotations

import io
import json
import pathlib

import pytest

from client_boq.boq import drawing_access as da


class _StubClient:
    """Returns a baked reading, the way DEMO returns a fixture — no network, no model."""

    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def complete_json(self, **kwargs):
        self.calls += 1
        return da._RawCropRead(**self.payload)


DEMO = json.loads(
    (pathlib.Path(__file__).resolve().parents[2]
     / "fixtures" / "cases" / "client_boq" / "drawing_access_read.json").read_text(encoding="utf-8"))


class TestTheTypeCannotConclude:
    def test_a_drawn_feature_has_no_class_no_distance_no_cost(self):
        fields = set(da.DrawnFeature.model_fields)
        for forbidden in ("access_class", "klass", "distance_m", "metres", "cost", "status",
                          "confirmed"):
            assert forbidden not in fields, f"{forbidden} would let the model conclude"

    def test_the_reading_type_carries_no_verdict_either(self):
        fields = set(da.CropReading.model_fields)
        assert "access_class" not in fields and "confirmed" not in fields

    def test_the_prompt_forbids_a_class_a_metre_and_a_guessed_name(self):
        s = da.SYSTEM
        assert "NEVER state or imply an access class" in s
        assert "NEVER state a distance in metres" in s
        assert "NEVER complete a name that runs off the edge" in s


class TestValidate:
    def test_the_demo_reading_keeps_its_named_road_and_its_gap(self):
        read = da.validate(DEMO, station="CE19-4BH02")
        assert read.station == "CE19-4BH02"
        names = [f.printed_name for f in read.features if f.printed_name]
        assert "KA LUNG ROAD" in names
        assert "runs off the edge" in read.could_not_read

    def test_a_feature_with_nothing_drawn_is_dropped_and_reported(self):
        read = da.validate({"features": [{"kind": "road"}, {"what_is_drawn": "a stream"}]},
                          station="BH1")
        assert len(read.features) == 1 and read.features[0].what_is_drawn == "a stream"
        assert any("nothing said about what is drawn" in p for p in read.problems)

    def test_an_unknown_kind_falls_to_other_rather_than_vanishing(self):
        read = da.validate({"features": [{"kind": "pylon", "what_is_drawn": "a pylon"}]},
                          station="BH1")
        assert read.features[0].kind == da.KIND_OTHER

    def test_an_empty_reading_is_a_valid_answer(self):
        read = da.validate({"features": [], "could_not_read": ""}, station="BH1")
        assert read.features == [] and read.problems == []

    def test_a_bad_confidence_word_degrades_to_low(self):
        read = da.validate(
            {"features": [{"what_is_drawn": "a road", "confidence": "certain"}]}, station="BH1")
        assert read.features[0].confidence == "low"


class TestReadCrop:
    def test_it_returns_a_proposal_from_a_stub_without_touching_the_network(self):
        stub = _StubClient(DEMO)
        read = da.read_crop(b"not-a-real-png", "CE19-4BH02", client=stub)
        assert stub.calls == 1
        assert read.station == "CE19-4BH02"
        assert any(f.printed_name == "KA LUNG ROAD" for f in read.features)

    def test_a_provider_failure_is_a_note_not_a_raised_run(self):
        class _Boom:
            def complete_json(self, **_kw):
                raise RuntimeError("provider down")

        read = da.read_crop(b"x", "BH7", client=_Boom())
        assert read.features == []
        assert any("could not be read" in p and "BH7" in p for p in read.problems)


class TestTheSummaryLine:
    def test_named_roads_come_first(self):
        read = da.validate(DEMO, station="BH1")
        assert read.summary().startswith("near KA LUNG ROAD")

    def test_nothing_drawn_says_so(self):
        assert "nothing worth noting" in da.CropReading(station="BH1").summary()


class TestRenderCropPixels:
    """render_crop turns a georef CropBox (page fractions) straight into the picture the reader
    reads. Proven on a synthetic page so the pixel path — clip rect, clamping — is exercised without
    a live model."""

    def _pdf(self):
        fitz = pytest.importorskip("fitz")
        doc = fitz.open()
        page = doc.new_page(width=1000, height=800)  # 1000x800 pt
        page.draw_rect(fitz.Rect(400, 300, 600, 500))  # a box in the middle
        data = doc.tobytes()
        doc.close()
        return data

    def test_a_centre_window_renders_to_png_of_the_right_region(self):
        from PIL import Image  # noqa: F401  (pillow is a test dep via openpyxl chain)
        from client_boq.ingest import pdfops

        png = pdfops.render_crop(self._pdf(), 1, (0.4, 0.375, 0.6, 0.625))
        assert png and png[:8] == b"\x89PNG\r\n\x1a\n"
        img = Image.open(io.BytesIO(png))
        # 0.2 of 1000 pt wide, 0.25 of 800 pt tall -> a 200x200 pt window, square-ish.
        assert img.width > 100 and img.height > 100

    def test_a_box_off_the_page_clamps_rather_than_failing(self):
        from client_boq.ingest import pdfops

        # A window centred at the top-left corner runs off the page; it should still render the
        # part that is on the page.
        png = pdfops.render_crop(self._pdf(), 1, (-0.1, -0.1, 0.1, 0.1))
        assert png and png[:8] == b"\x89PNG\r\n\x1a\n"

    def test_an_inverted_or_empty_box_is_none_not_a_crash(self):
        from client_boq.ingest import pdfops

        assert pdfops.render_crop(self._pdf(), 1, (0.6, 0.6, 0.4, 0.4)) is None

    def test_a_missing_page_is_none(self):
        from client_boq.ingest import pdfops

        assert pdfops.render_crop(self._pdf(), 9, (0.1, 0.1, 0.2, 0.2)) is None
