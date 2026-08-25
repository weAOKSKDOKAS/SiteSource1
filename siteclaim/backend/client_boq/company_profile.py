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
from urllib.parse import urljoin, urlparse

from pydantic import BaseModel, Field, field_validator

from client_boq import store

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
    client = llm.make_client()
    system = (
        "Read a construction contractor's PUBLIC company website and draft a capability profile. "
        "Use only services, equipment, certifications and regions explicitly supported by the "
        "page. Do not infer that the firm self-performs a trade merely because it has completed a "
        "project. delivery_preference must be self_perform, sublet, either, or not_offered. "
        "For every proposed capability, copy a short exact passage from the page into source_quote. "
        "A capability without an exact quote will be discarded. "
        "This is a proposal a human will review, never a routing decision. Return JSON matching "
        "the supplied WebsiteProfileDraft schema. Preserve the supplied commercial percentages."
    )
    prompt = (
        f"URL: {final_url}\nCurrent saved profile (preserve commercial settings):\n"
        f"{json.dumps((current or CompanyProfile()).model_dump(), ensure_ascii=False)}\n\n"
        f"Public page text:\n{page_text}\n\nDraft the profile."
    )
    draft = client.complete_json(
        system=system, user=prompt, target_model=WebsiteProfileDraft,
        purpose="company-profile",
    )
    snapshot_hash = hashlib.sha256(page_text.encode("utf-8")).hexdigest()
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    comparable_page = re.sub(r"\s+", " ", page_text).casefold()
    supported: list[CompanyCapability] = []
    for capability in draft.capabilities:
        quote = re.sub(r"\s+", " ", capability.source_quote or "").strip()
        if not quote or quote.casefold() not in comparable_page:
            continue
        supported.append(capability.model_copy(update={
            "source_url": final_url,
            "source_quote": quote,
            "source_snapshot_hash": snapshot_hash,
            "source_fetched_at": fetched_at,
        }))
    return draft.model_copy(update={
        "website_url": final_url,
        "source_url": final_url,
        "source_note": (
            "Drafted from the public page above. Only capabilities carrying an exact source quote "
            "were retained; review every row before saving."
        ),
        "capabilities": supported,
    })
