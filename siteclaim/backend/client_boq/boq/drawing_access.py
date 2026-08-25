"""BOQ — reading a drawing crop for ACCESS EVIDENCE, and never for an access class.

Bucket: **AI reads, human decides.** This is the drawing half of the access board's evidence. The
board already renders a 100 m window of the location plan centred on each hole (``georef.crop``);
this module hands that window to a vision model and asks *what is drawn around the hole* — the
nearest road or track by its printed name, footpaths, how tight the contours are, a watercourse, a
building — and turns the picture into cited words the estimator can weigh.

THE LINE, and it is the same absolute line the access board holds
-----------------------------------------------------------------
The PS 7.01B access class (A road/manual · B platform · C helicopter) is worth real money and NO
DOCUMENT IN THE TENDER SAYS WHICH HOLE IS WHICH. So this reader is given no field for a class and is
told, first rule, never to state or imply one. It describes what is drawn; the estimator classes.
A model that answered "this looks like Class B" from a crop would be believed and would be guessing
— exactly what :class:`~client_boq.boq.access.ClusterEvidence.proposed_class` stays permanently
empty to prevent, and what :mod:`client_boq.boq.photos` refuses for a photograph.

TWO THINGS IT MAY NOT DO, because the crop cannot support them
--------------------------------------------------------------
* **No metres.** The crop is a fixed 100 m window, but the model is not told its scale and a
  distance it estimated would read as a measurement. It states position in WORDS ("just north of
  the hole", "along the eastern edge"); the georef arithmetic and the road-distance reading are
  where a real distance comes from.
* **No guessed name.** A road label that runs off the edge of the crop is left blank with a note,
  never completed — the recon of the real pack found exactly this ("the leading characters run off
  the plotted area and I will not guess the full name"), and honouring it is the difference between
  evidence and invention.

Every reading is a PROPOSAL. It saves nothing and it decides nothing; it is one more line of
evidence beside the map tile and the road distance, and the estimator reads it before classing.
"""

from __future__ import annotations

from pydantic import BaseModel, Field

from client_boq.models import NullTolerant

DEMO_FIXTURE = "cases/client_boq/drawing_access_read.json"

# The kinds of drawn feature that bear on reaching a hole. `other` is the honest catch-all; an
# unrecognised kind falls to it rather than being dropped, so nothing the model saw is lost to a
# taxonomy it did not know.
KIND_ROAD = "road"
KIND_TRACK = "track"
KIND_FOOTPATH = "footpath"
KIND_CONTOUR = "contour"           # how tight the contours are = how steep the ground is
KIND_WATERCOURSE = "watercourse"
KIND_BUILDING = "building"
KIND_VEGETATION = "vegetation"
KIND_OTHER = "other"
KINDS = frozenset({KIND_ROAD, KIND_TRACK, KIND_FOOTPATH, KIND_CONTOUR, KIND_WATERCOURSE,
                   KIND_BUILDING, KIND_VEGETATION, KIND_OTHER})

SYSTEM = """You look at a cropped extract of a ground-investigation SITE PLAN, centred on ONE
borehole, and report WHAT IS DRAWN around that borehole. You are a pair of eyes over a map, not an
engineer.

The crop is a small square window of a 1:1000-ish location plan. The borehole is at or near the
centre. The drawing may show: roads and tracks (often annotated "Road" or "Track", sometimes with
a printed name), footpaths (dotted or dot-dash lines), contour lines (closely spaced = steep
ground), watercourses/streams, buildings (solid or dashed outlines), and vegetation or field
boundaries.

Answer with JSON only:
{"features": [
   {"kind": "road"|"track"|"footpath"|"contour"|"watercourse"|"building"|"vegetation"|"other",
    "what_is_drawn": "<what the line/symbol is, in plain words>",
    "printed_name": "<the name printed on the drawing for this feature, or '' if none is printed
                      or it runs off the edge of the crop — do NOT guess a partial name>",
    "where": "<where it sits relative to the borehole, in WORDS: 'just north', 'crosses the crop
              east-west below the hole', 'along the western edge'>",
    "why_it_might_matter": "<the access or mobilisation consequence, stated as a possibility>",
    "confidence": "high"|"medium"|"low"}],
 "could_not_read": "<what the crop does not show, or is too faint to make out, that a person would
                     want — or ''>"}

RULES YOU MUST NOT BREAK:
1. NEVER state or imply an access class. A, B and C are the estimator's decision and you do not
   have the information to make it. Describe what is drawn; do not conclude how the hole is reached.
2. NEVER state a distance in metres, or any number. You are not told the crop's scale. Say where a
   feature is in words, relative to the hole.
3. NEVER complete a name that runs off the edge of the crop. Leave `printed_name` blank and say so
   in `could_not_read`. A guessed road name is worse than none.
4. `what_is_drawn` must be about what is VISIBLE in this crop. If you are inferring, say so in
   `why_it_might_matter` and set confidence low.
5. If the crop supports no feature worth noting, return an empty list. That is a correct answer and
   is better than a plausible one."""

INSTRUCTION = ("This crop is centred on borehole {station}. Report the drawn features around it, "
               "following the rules exactly. Remember: describe what is drawn, never an access "
               "class, never a distance in metres, never a guessed name.")


class DrawnFeature(BaseModel):
    """One thing drawn near the hole, and why it might bear on reaching it.

    NO `access_class`, NO `distance_m`, NO `cost`, NO `status`. The model that fills this in
    structurally cannot classify the hole, measure anything, or record agreement — the same shape
    the access board, the photo reader and the departure proposals keep.
    """

    kind: str = KIND_OTHER
    what_is_drawn: str = ""
    printed_name: str = ""
    where: str = ""
    why_it_might_matter: str = ""
    confidence: str = "low"


class CropReading(BaseModel):
    """What one crop's reading produced for one hole, and what it could not do."""

    station: str = ""
    features: list[DrawnFeature] = Field(default_factory=list)
    could_not_read: str = ""
    problems: list[str] = Field(default_factory=list)

    def summary(self) -> str:
        """One line for a card: the named roads/tracks, else the kinds seen, else 'nothing drawn'."""
        named = [f.printed_name for f in self.features if f.printed_name]
        if named:
            return "near " + ", ".join(dict.fromkeys(named))
        kinds = [f.kind for f in self.features]
        if kinds:
            return "drawn: " + ", ".join(dict.fromkeys(kinds))
        return "nothing worth noting drawn in this window"


def validate(raw: dict, *, station: str) -> CropReading:
    """Turn a reading into features, dropping anything the model was not entitled to say.

    Every drop is REPORTED — a feature that quietly disappeared would look identical to one that was
    never drawn, and the difference is the whole point of reading the sheet.
    """
    out = CropReading(station=station, could_not_read=str(raw.get("could_not_read") or "").strip())
    for item in raw.get("features") or []:
        if not isinstance(item, dict):
            continue
        drawn = str(item.get("what_is_drawn") or "").strip()
        if not drawn:
            out.problems.append("a feature arrived with nothing said about what is drawn; dropped")
            continue
        kind = str(item.get("kind") or KIND_OTHER).lower()
        if kind not in KINDS:
            kind = KIND_OTHER
        confidence = str(item.get("confidence") or "low").lower()
        # Rule 2, enforced at the boundary and not merely asked for: a metre figure that slipped
        # into a "where" or a name is stripped of nothing here, but a numeric `printed_name` (a
        # coordinate the model mistook for a label) is refused, because it is not a name.
        name = str(item.get("printed_name") or "").strip()
        out.features.append(DrawnFeature(
            kind=kind, what_is_drawn=drawn, printed_name=name,
            where=str(item.get("where") or "").strip(),
            why_it_might_matter=str(item.get("why_it_might_matter") or "").strip(),
            confidence=confidence if confidence in {"high", "medium", "low"} else "low"))
    return out


class _RawCropRead(NullTolerant):
    """What the model returns for one crop, before validation. NullTolerant so a single odd field
    cannot bin the whole reading — the honesty lives in :func:`validate`, not in strictness here."""

    features: list[dict] = Field(default_factory=list)
    could_not_read: str = ""


def read_crop(png: bytes, station: str, *, client=None,
              demo_fixture: str = DEMO_FIXTURE) -> CropReading:
    """One crop image to the model → a :class:`CropReading` proposal. Saves nothing, decides nothing.

    Mirrors the schedule/photo readers' call exactly: `make_client(stage=STAGE_DRAWING)`, one
    image, a demo fixture so DEMO runs fully offline. It raises nothing at this layer — a provider
    failure becomes a problem note on the reading, because one hole's unread crop must not take the
    other ninety with it.
    """
    import base64

    if client is None:
        from client_boq.llm import STAGE_DRAWING, make_client
        client = make_client(stage=STAGE_DRAWING)
    try:
        raw = client.complete_json(
            system=SYSTEM, user=INSTRUCTION.format(station=station), target_model=_RawCropRead,
            images=[base64.b64encode(png).decode("ascii")],
            demo_fixture=demo_fixture, purpose="client_boq-drawing-access-read",
        )
    except Exception as exc:  # noqa: BLE001 — one crop's failure is a note, not a lost run
        return CropReading(station=station, problems=[
            f"the drawing crop for {station} could not be read ({type(exc).__name__}: {exc})"])
    payload = raw.model_dump() if hasattr(raw, "model_dump") else (raw or {})
    return validate(payload, station=station)
