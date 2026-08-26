"""Company capability library — what SiteSource is allowed to assume we can deliver.

This is global reference data, like criteria and rates.  The optional website reader drafts a
profile; saving it is always a human action.  Routing consumes the saved profile, never a live web
page, so a website change cannot silently re-route a tender in progress.
"""

from __future__ import annotations

import ipaddress
import hashlib
import json
import re
import socket
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urljoin, urlparse

from pydantic import BaseModel, Field, field_validator

from client_boq import store
from client_boq.models import NullTolerant

SETTING_KEY = "company.profile.v1"
PREFERENCES = ("self_perform", "sublet", "either", "not_offered")
MAX_WEB_BYTES = 1_000_000
MAX_WEB_TEXT = 24_000


class CompanyCapability(BaseModel):
    trade: str
    label: str = ""
    delivery_preference: str = "either"
    evidence: str = ""
    equipment: list[str] = Field(default_factory=list)
    capacity_notes: str = ""
    enabled: bool = True
    source_url: str = ""
    source_quote: str = ""
    source_snapshot_hash: str = ""
    source_fetched_at: str = ""

    @field_validator("delivery_preference")
    @classmethod
    def _valid_preference(cls, value: str) -> str:
        value = (value or "").strip().lower()
        if value not in PREFERENCES:
            raise ValueError(f"delivery_preference must be one of {PREFERENCES}")
        return value

    @field_validator("trade")
    @classmethod
    def _trade_required(cls, value: str) -> str:
        value = canonical_trade(value)
        if not value:
            raise ValueError(
                "a capability needs a trade from the SiteSource trade taxonomy; this value "
                "could not be mapped"
            )
        return value


class CompanyProfile(BaseModel):
    website_url: str = ""
    overview: str = ""
    service_regions: list[str] = Field(default_factory=list)
    plant_equipment: list[str] = Field(default_factory=list)
    certifications: list[str] = Field(default_factory=list)
    exclusions: list[str] = Field(default_factory=list)
    capabilities: list[CompanyCapability] = Field(default_factory=list)
    # Unknown until an estimator enters them. Plausible defaults are dangerous here: these values
    # will become money in a client's BQ, so an untouched screen must block rather than price.
    sublet_overhead_pct: float | None = None
    sublet_risk_pct: float | None = None
    sublet_margin_pct: float | None = None
    currency: str = "HKD"
    tax_basis: str = ""
    sublet_mobilisation_basis: str = ""
    sublet_preliminaries_basis: str = ""
    problems: list[str] = Field(default_factory=list)

    @field_validator("sublet_overhead_pct", "sublet_risk_pct", "sublet_margin_pct")
    @classmethod
    def _valid_pct(cls, value: float | None) -> float | None:
        if value is None:
            return None
        value = float(value)
        if value < 0 or value >= 100:
            raise ValueError("commercial percentages must be at least 0 and below 100")
        return value

    @field_validator("website_url")
    @classmethod
    def _normalise_url(cls, value: str) -> str:
        value = (value or "").strip()
        if value and urlparse(value).scheme.lower() != "https":
            raise ValueError("website_url must start with https://")
        return value


class WebsiteProfileDraft(CompanyProfile):
    source_url: str = ""
    source_note: str = ""


# The website reader's PARSE TARGET, deliberately loose — the strict CompanyProfile above is the
# STORAGE model, and using it as the model's output type was the bug the Company-capabilities screen
# showed live: the model returned `plant_equipment` as a list of {name, description} objects and each
# capability keyed on `name` rather than `trade`, and CompanyProfile's `trade`-required /
# preference-valid validators RAISED during the parse — binning an entire 79-source draft over a
# shape the model chose. This is the same defect NullTolerant was written for (traps 12/16), one step
# further: not a null or a string↔list, but a list of OBJECTS where a list of strings was asked for,
# and a nested row keyed by the wrong name. The rule is unchanged — a repair may join or wrap, never
# invent — so the tolerance lives in ONE deterministic conversion (`_capability_from_raw`,
# `_as_strings`) that DROPS and REPORTS what it cannot map, exactly like `_RawCropRead → validate()`.
# Every list field is a bare `list` so object elements pass the parse; the strings are extracted, and
# the trade is mapped to the taxonomy, afterwards.
class _RawWebsiteDraft(NullTolerant):
    website_url: str = ""
    overview: str = ""
    service_regions: list = Field(default_factory=list)
    plant_equipment: list = Field(default_factory=list)
    certifications: list = Field(default_factory=list)
    exclusions: list = Field(default_factory=list)
    capabilities: list = Field(default_factory=list)
    source_note: str = ""

    @field_validator("service_regions", "plant_equipment", "certifications", "exclusions",
                     "capabilities", mode="before")
    @classmethod
    def _listish(cls, value):
        """Anything the model gives for a list field becomes a list, so the parse never fails on the
        shape — the element coercion happens deterministically afterwards. None → [], a bare item →
        [item]. NullTolerant only wraps a bare string into a *typed* list; a bare `list` field it
        leaves alone, so this carries the same guarantee for the object-bearing lists here."""
        if value is None:
            return []
        if isinstance(value, (list, tuple)):
            return list(value)
        return [value]


# Keys a model reaches for when it answers a "list of strings" field with a list of objects. The
# order is the sentence order: the thing, then what is said about it. Nothing is invented — every
# character returned was written by the model — which is the test that lets this coercion in.
_NAME_KEYS = ("name", "label", "title", "item", "trade", "type", "value", "equipment")
_DETAIL_KEYS = ("description", "detail", "details", "notes", "note", "summary", "capacity",
                "specification", "spec")


def _flatten_to_text(value: object) -> str:
    """One list element the model wrote — a string, or an object it chose to wrap it in — as text."""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    if isinstance(value, dict):
        head = next((str(value[k]).strip() for k in _NAME_KEYS
                     if str(value.get(k) or "").strip()), "")
        tail = next((str(value[k]).strip() for k in _DETAIL_KEYS
                     if str(value.get(k) or "").strip()), "")
        if head and tail and tail != head:
            return f"{head} — {tail}"
        if head or tail:
            return head or tail
        # An object with no recognised key: keep every scalar value it holds rather than drop it —
        # dropping would be the silent bin this whole change exists to prevent.
        return " ".join(
            str(v).strip() for v in value.values()
            if isinstance(v, (str, int, float)) and not isinstance(v, bool) and str(v).strip())
    return ""


def _as_strings(items: object) -> list[str]:
    """A model's 'list of short strings' field, whatever shape it actually arrived in, as strings."""
    if isinstance(items, str):
        items = [items] if items.strip() else []
    if not isinstance(items, (list, tuple)):
        return []
    out: list[str] = []
    for item in items:
        text = _flatten_to_text(item)
        if text:
            out.append(text)
    return out


def _capability_from_raw(raw: object) -> Optional[CompanyCapability]:
    """One proposed capability, however the model shaped it, mapped onto the strict row — or None.

    Returns None (the caller reports it) rather than raising when the named service does not map to
    the SiteSource trade taxonomy: an unmappable row must not take the other rows down with it, and a
    trade the reader cannot place is added by hand, not invented here. The model routinely keys the
    row on `name` instead of `trade` — both are accepted, and the more specific wins.
    """
    if isinstance(raw, str):
        raw = {"trade": raw}
    if not isinstance(raw, dict):
        return None
    trade_word = str(raw.get("trade") or raw.get("name") or raw.get("label") or "").strip()
    mapped = canonical_trade(trade_word)
    if not mapped:
        return None
    preference = str(raw.get("delivery_preference") or "either").strip().lower()
    if preference not in PREFERENCES:
        preference = "either"
    label = str(raw.get("label") or raw.get("name") or "").strip()
    evidence = _flatten_to_text(raw.get("evidence")) or _flatten_to_text(raw.get("description"))
    return CompanyCapability(
        trade=mapped,
        label=label,
        delivery_preference=preference,
        evidence=evidence,
        equipment=_as_strings(raw.get("equipment")),
        capacity_notes=str(raw.get("capacity_notes") or raw.get("capacity") or "").strip(),
        source_quote=str(raw.get("source_quote") or "").strip(),
    )


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._ignored = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"}:
            self._ignored += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style", "noscript", "svg"} and self._ignored:
            self._ignored -= 1

    def handle_data(self, data: str) -> None:
        if not self._ignored and data.strip():
            self.parts.append(data.strip())


def canonical_trade(value: str) -> str:
    from rules_engine.taxonomy import normalize, parent_trade

    mapped = normalize((value or "").split(":", 1)[0])
    return parent_trade(mapped) if mapped else ""


def load_profile_on(conn) -> CompanyProfile:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='client_boq_settings'"
    ).fetchone()
    if not exists:
        return CompanyProfile()
    raw = store.get_setting(conn, SETTING_KEY, "")
    if not raw:
        return CompanyProfile()
    try:
        return CompanyProfile.model_validate_json(raw)
    except (ValueError, TypeError) as exc:
        # Corrupt company knowledge is named. Routing sees UNKNOWN plus this problem, never a
        # silently empty profile that looks like a deliberate business position.
        return CompanyProfile(problems=[f"the stored company profile is invalid: {exc}"])


def load_profile() -> CompanyProfile:
    conn = store.get_conn()
    try:
        return load_profile_on(conn)
    finally:
        conn.close()


def save_profile(profile: CompanyProfile, actor: str = "operator") -> CompanyProfile:
    # One row per trade.  Duplicate capability rows make an explicit preference ambiguous.
    seen: set[str] = set()
    for cap in profile.capabilities:
        if cap.trade in seen:
            raise ValueError(f"company capability {cap.trade!r} appears more than once")
        seen.add(cap.trade)
    profile = profile.model_copy(update={"problems": []})
    conn = store.get_conn()
    try:
        store.set_setting(conn, SETTING_KEY, profile.model_dump_json(), actor)
    finally:
        conn.close()
    return profile


def capability_for(profile: CompanyProfile, trade: str) -> CompanyCapability | None:
    wanted = canonical_trade((trade or "").split(":", 1)[0])
    return next((c for c in profile.capabilities if c.enabled and c.trade == wanted), None)


def selling_factor(profile: CompanyProfile) -> float | None:
    """Sublet cost -> submitted price, matching the costing workbook's commercial chain."""
    if any(v is None for v in (
        profile.sublet_overhead_pct, profile.sublet_risk_pct, profile.sublet_margin_pct,
    )):
        return None
    overhead_risk = (1 + profile.sublet_overhead_pct / 100) * (1 + profile.sublet_risk_pct / 100)
    margin_divisor = 1 - profile.sublet_margin_pct / 100
    return round(overhead_risk / margin_divisor, 8)


def _public_host(url: str) -> set[str]:
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("the company website must be an https:// URL with a host")
    if parsed.username or parsed.password:
        raise ValueError("the company website URL must not contain credentials")
    if parsed.port not in {None, 443}:
        raise ValueError("the company website URL must use the standard HTTPS port")
    try:
        addresses = {row[4][0] for row in socket.getaddrinfo(parsed.hostname, parsed.port or 443)}
    except OSError as exc:
        raise ValueError(f"the company website host could not be resolved: {exc}") from exc
    for address in addresses:
        ip = ipaddress.ip_address(address)
        if not ip.is_global:
            raise ValueError("the company website resolves to a private or reserved address")
    return addresses


def read_public_website(url: str) -> tuple[str, str]:
    """Fetch a small public HTML page with SSRF, redirect, type and size guards."""
    import httpx

    current = (url or "").strip()
    for _ in range(4):
        addresses = _public_host(current)
        with httpx.Client(timeout=12.0, follow_redirects=False, trust_env=False, headers={
            "User-Agent": "SiteSource company-profile reader/1.0",
        }) as client:
            with client.stream("GET", current) as response:
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = response.headers.get("location", "")
                    if not location:
                        raise ValueError("the company website redirected without a destination")
                    current = urljoin(current, location)
                    continue
                response.raise_for_status()
                content_type = response.headers.get("content-type", "").lower()
                if "text/html" not in content_type and "text/plain" not in content_type:
                    raise ValueError(f"the company website returned {content_type or 'an unknown type'}, not HTML")
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > MAX_WEB_BYTES:
                        raise ValueError("the company website page is larger than the 1 MB reading limit")
                    chunks.append(chunk)
                body = b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")
        if _public_host(current) != addresses:
            raise ValueError("the company website address changed while it was being read")
        parser = _TextExtractor()
        parser.feed(body)
        text = re.sub(r"\s+", " ", " ".join(parser.parts)).strip()[:MAX_WEB_TEXT]
        if not text:
            raise ValueError("the company website page contained no readable text")
        return current, text
    raise ValueError("the company website redirected too many times")


def draft_from_website(url: str, current: CompanyProfile | None = None) -> WebsiteProfileDraft:
    from client_boq import llm

    final_url, page_text = read_public_website(url)
    base = current or CompanyProfile()
    client = llm.make_client()
    # The prompt prints the exact shape it is parsed into — a list field is shown as an array of
    # SHORT STRINGS, a capability as an object with named keys — because a prompt is half the
    # contract: the live failure that motivated this reader's rewrite came from a model doing
    # exactly as a looser instruction implied and wrapping each item in an object.
    system = (
        "Read a construction contractor's PUBLIC company website and draft a capability profile. "
        "Use only services, equipment, certifications and regions explicitly supported by the "
        "page. Do not infer that the firm self-performs a trade merely because it has completed a "
        "project. This is a proposal a human will review, never a routing decision.\n\n"
        "Return JSON of exactly this shape:\n"
        "{\n"
        '  "overview": "one or two plain sentences",\n'
        '  "service_regions": ["short string", "short string"],\n'
        '  "plant_equipment": ["short string", "short string"],\n'
        '  "certifications": ["short string"],\n'
        '  "exclusions": ["short string"],\n'
        '  "capabilities": [\n'
        '    {"trade": "the service name", "label": "short label", '
        '"delivery_preference": "self_perform|sublet|either|not_offered", '
        '"evidence": "why the page supports this", "equipment": ["short string"], '
        '"capacity_notes": "short string", "source_quote": "an EXACT passage copied from the page"}\n'
        "  ]\n"
        "}\n"
        "Every list is an array of SHORT STRINGS, not of objects. For every capability, copy a short "
        "exact passage from the page into source_quote — a capability without an exact quote is "
        "discarded. Do not set any commercial percentage; those are the estimator's."
    )
    prompt = (
        f"URL: {final_url}\nCurrent saved profile (for context; commercial settings are kept as "
        f"they are):\n{json.dumps(base.model_dump(), ensure_ascii=False)}\n\n"
        f"Public page text:\n{page_text}\n\nDraft the profile."
    )
    raw = client.complete_json(
        system=system, user=prompt, target_model=_RawWebsiteDraft,
        purpose="company-profile",
    )
    snapshot_hash = hashlib.sha256(page_text.encode("utf-8")).hexdigest()
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    comparable_page = re.sub(r"\s+", " ", page_text).casefold()

    # Convert-drop-report: no capability failure bins the draft, and every drop is named so the
    # screen shows a gap rather than a silent shortfall.
    supported: list[CompanyCapability] = []
    seen: set[str] = set()
    dropped_unmapped = 0
    dropped_unquoted = 0
    dropped_duplicate = 0
    for raw_cap in raw.capabilities:
        capability = _capability_from_raw(raw_cap)
        if capability is None:
            dropped_unmapped += 1
            continue
        quote = re.sub(r"\s+", " ", capability.source_quote or "").strip()
        if not quote or quote.casefold() not in comparable_page:
            dropped_unquoted += 1
            continue
        if capability.trade in seen:
            dropped_duplicate += 1
            continue
        seen.add(capability.trade)
        supported.append(capability.model_copy(update={
            "source_url": final_url,
            "source_quote": quote,
            "source_snapshot_hash": snapshot_hash,
            "source_fetched_at": fetched_at,
        }))

    problems: list[str] = []
    if dropped_unmapped:
        problems.append(
            f"{dropped_unmapped} proposed capability(ies) named a service that does not map to the "
            "SiteSource trade taxonomy and were dropped — add them by hand if they apply.")
    if dropped_unquoted:
        problems.append(
            f"{dropped_unquoted} proposed capability(ies) cited no exact passage from the page and "
            "were dropped.")
    if dropped_duplicate:
        problems.append(
            f"{dropped_duplicate} proposed capability(ies) repeated a trade already listed and were "
            "dropped — one row per trade.")

    return WebsiteProfileDraft(
        website_url=final_url,
        overview=raw.overview,
        service_regions=_as_strings(raw.service_regions),
        plant_equipment=_as_strings(raw.plant_equipment),
        certifications=_as_strings(raw.certifications),
        exclusions=_as_strings(raw.exclusions),
        capabilities=supported,
        # The reader proposes capabilities, never money: the commercial settings are carried over
        # from the saved profile untouched, so a website read can never move a percentage that will
        # become a number in a client's bill.
        sublet_overhead_pct=base.sublet_overhead_pct,
        sublet_risk_pct=base.sublet_risk_pct,
        sublet_margin_pct=base.sublet_margin_pct,
        currency=base.currency,
        tax_basis=base.tax_basis,
        sublet_mobilisation_basis=base.sublet_mobilisation_basis,
        sublet_preliminaries_basis=base.sublet_preliminaries_basis,
        source_url=final_url,
        source_note=(
            "Drafted from the public page above. Only capabilities carrying an exact source quote "
            "were retained; review every row before saving."
        ),
        problems=problems,
    )
