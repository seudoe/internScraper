"""
pipeline.py — Moderation pipeline integrated with scam_detector

Validates, deduplicates, runs scam detection and normalizes internships to the
canonical Internship schema defined in ifind/types/internship.ts.

Two entry points share the same stages (see docs/pipeline-diagram.md):
  push_to_pipeline()      scraper path: stores the results in 'internships.mod-unvectorised'
  evaluate_internships()  platform path (source "ifind"): returns the verdicts, stores nothing
"""

import os
import re
import hashlib
import json
import logging
import time
from collections import Counter
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Literal, TypedDict, Any, Dict

from pymongo.collection import Collection
from pymongo.errors import DuplicateKeyError

log = logging.getLogger("pipeline")


# ─── Python TypedDict definitions (matching ifind/types/internship.ts) ────────

class StipendDict(TypedDict, total=False):
    type: Literal["paid", "unpaid", "performance-based"]
    amount: Optional[float]
    currency: Optional[str]
    period: Optional[Literal["monthly", "weekly", "lump-sum"]]


class DurationDict(TypedDict, total=False):
    value: int
    unit: Literal["weeks", "months"]


class ExperienceRequiredDict(TypedDict, total=False):
    min: Optional[int]
    max: Optional[int]
    unit: Literal["months", "years"]


class LinkVerificationDict(TypedDict, total=False):
    reachable: Optional[bool]
    statusCode: Optional[int]
    redirectedTo: Optional[str]
    isScamSuspected: Optional[bool]
    isExpired: Optional[bool]
    scamSignals: List[str]
    checkedAt: Optional[str]
    nextCheckAt: Optional[str]


class RiskBreakdownDict(TypedDict, total=False):
    textRisk: Optional[float]
    companyRisk: Optional[float]
    urlRisk: Optional[float]
    stipendRisk: Optional[float]
    anomalyScore: Optional[float]


class ScamDetailsDict(TypedDict, total=False):
    score: float
    decision: Literal["clear", "review", "block"]
    confidence: float
    explanationSummary: str
    scamFlags: List[str]
    evaluatedAt: Optional[str]
    riskBreakdown: Optional[RiskBreakdownDict]


class ModerationDict(TypedDict, total=False):
    status: Literal["auto_approved", "pending_review", "auto_rejected", "manually_approved", "manually_rejected"]
    score: Optional[float]
    flags: List[str]
    source: Literal["web_scraping", "api", "user_contributed", "email_parsing", "rss", "community_bot", "manual", "employer"]
    reviewedBy: Optional[str]
    reviewedAt: Optional[str]
    rejectionReason: Optional[str]
    scamDetails: Optional[ScamDetailsDict]


InternshipSource = Literal["github", "internshala", "indeed", "naukri", "unstop", "freshersworld", "letsintern", "telegram", "web", "ifind"]


class AddressDict(TypedDict, total=False):
    city: Optional[str]
    state: Optional[str]
    country: Optional[str]


class InternshipDict(TypedDict, total=False):
    _id: Optional[str]
    _ix: int   # position in the input batch (internal; removed before storing)
    name: str
    company: str
    applyLink: str
    datePublished: str
    deadlineDate: Optional[str]
    address: List["AddressDict"]
    isRemote: bool
    stipend: StipendDict
    duration: DurationDict
    skills: List[str]
    degree: Optional[List[str]]
    field: Optional[List[str]]
    experienceRequired: Optional[ExperienceRequiredDict]
    openings: Optional[int]
    summary: str
    responsibilities: Optional[List[str]]
    perks: Optional[List[str]]
    tags: Optional[List[str]]
    source: InternshipSource
    isActive: bool
    bannedByCompany: Optional[bool]   # platform posts only: pulled because the company was banned (ifind companies.restriction.status)
    fingerprint: Optional[str]
    linkVerification: Optional[LinkVerificationDict]
    moderation: Optional[ModerationDict]
    createdAt: str
    updatedAt: str


# ─── Fingerprint ──────────────────────────────────────────────────────────────

def generate_fingerprint(company: str, name: str, city: str) -> str:
    raw = f"{company.lower().strip()}:{name.lower().strip()}:{(city or 'remote').lower().strip()}"
    return hashlib.sha256(raw.encode()).hexdigest()


# ─── Repeat sightings ─────────────────────────────────────────────────────────
#
# Scrapers run every few hours and hand over mostly the same listings each time. Only the first
# sighting of a duplicate or invalid listing is counted as such; after that it counts as "seen".
#   same apply link as the stored listing   -> the same listing again: seen
#   same fingerprint, different apply link  -> a duplicate, counted once per link
#   missing fields / bad URL                -> invalid, counted once

SEEN_COLLECTION = "scrape.seen"   # one small document per duplicate or invalid listing already counted

_TRACKING_PARAMS = frozenset({"gclid", "fbclid"})   # plus every utm_*


def link_key(link: Optional[str]) -> str:
    """
    An apply link reduced to what identifies the listing, so one that comes back with new tracking
    parameters is still recognised. Used only for comparing: the stored link is left as scraped.
    """
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    text = (link or "").strip()
    try:
        parts = urlsplit(text)
        host = (parts.hostname or "").removeprefix("www.")
    except ValueError:
        return text
    if parts.scheme.lower() not in ("http", "https") or not host:
        return text.lower()

    query = parse_qsl(parts.query, keep_blank_values=True)
    if host == "naukri.com" or host.endswith(".naukri.com"):
        query = []   # the job id is in the path; the query describes the search that found it
    elif (host == "indeed.com" or host.endswith(".indeed.com")) and any(k == "jk" for k, _ in query):
        query = [(k, v) for k, v in query if k == "jk"]
    else:
        query = [(k, v) for k, v in query if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS]
    return urlunsplit(("https", host, parts.path.rstrip("/"), urlencode(sorted(query)), parts.fragment))


def _first_sighting(db, kind: str, *identity: str) -> bool:
    """Record a duplicate or invalid listing. True only the first time (atomic: the identity is the _id)."""
    key = hashlib.sha256("\n".join((kind, *identity)).encode()).hexdigest()
    try:
        db[SEEN_COLLECTION].insert_one({"_id": key, "kind": kind, "firstSeenAt": datetime.now(timezone.utc)})
        return True
    except DuplicateKeyError:
        return False


def _count_repeat(fingerprint: str, link: str, stored_links: set, first_time, stats: dict) -> str:
    """Count a listing whose fingerprint is already taken as "duplicate" or "seen", and return which."""
    key = link_key(link)
    outcome = "seen"
    if key not in stored_links and (first_time is None or first_time("duplicate", fingerprint, key)):
        outcome = "duplicate"
    stats[outcome] = stats.get(outcome, 0) + 1
    return outcome


# ─── Deadlines ────────────────────────────────────────────────────────────────

_DEADLINE_KEYS = ("deadline_date", "deadline_text", "apply_by", "deadline")
_DATE_FORMATS = ("%d %b %y", "%d %b %Y", "%d %B %Y", "%b %d %Y", "%B %d %Y", "%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%d %b", "%b %d")
_REL_UNIT_DAYS = {"hour": 0, "day": 1, "week": 7, "month": 30}


def parse_deadline(item: dict, now: Optional[datetime] = None) -> Optional[str]:
    """
    Application deadline of a scraped item as an ISO string (date-only values are midnight), or None.

    Scrapers hand it over in different shapes: Internshala "28 May' 26" (`deadline_text`), letsintern "May 5, 2026"
    (`apply_by`), Unstop "5 days left" (`deadline`), or an already parsed ISO value (`deadline_date`). "N/A" and
    unparseable text give None, never a wrong date.
    """
    now = now or datetime.now()
    for key in _DEADLINE_KEYS:
        raw = item.get(key)
        if not raw or not isinstance(raw, str):
            continue
        text = raw.strip()
        if not text or text.lower() in {"n/a", "na", "none", "-", "not specified", "open"}:
            continue
        try:
            return datetime.fromisoformat(text).replace(tzinfo=None).isoformat()
        except ValueError:
            pass

        clean = re.sub(r"(\d)(st|nd|rd|th)\b", r"\1", text.replace("\u2019", " ").replace("'", " ").replace(",", " "), flags=re.I)
        clean = re.sub(r"\s+", " ", clean).strip()
        clean = re.sub(r"^(apply by|last date( to apply)?|deadline|closes( on)?)[: ]+", "", clean, flags=re.I)
        for fmt in _DATE_FORMATS:
            try:
                dt = datetime.strptime(clean, fmt)
            except ValueError:
                continue
            if dt.year == 1900:  # no year given: the next occurrence of that day
                dt = dt.replace(year=now.year)
                if dt.date() < now.date() - timedelta(days=30):
                    dt = dt.replace(year=now.year + 1)
            return dt.isoformat()

        low = text.lower()
        if "today" in low:
            return now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        if "tomorrow" in low:
            return (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
        m = re.search(r"(\d+)\s*(hour|day|week|month)s?", low)
        if m and re.search(r"left|remain|more|in\s+\d", low):
            days = int(m.group(1)) * _REL_UNIT_DAYS[m.group(2)]
            return (now + timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    return None


# ─── Normalizers ──────────────────────────────────────────────────────────────

def normalize_duration(raw) -> DurationDict:
    """Accept a dict with value+unit, a duration_string, or fall back to default."""
    if isinstance(raw, dict) and raw.get("value") and raw.get("unit"):
        unit = "weeks" if "week" in str(raw.get("unit")).lower() else "months"
        return {"value": int(raw["value"]), "unit": unit}

    if isinstance(raw, str) and raw:
        m = re.search(r"(\d+)\s*(week|month)", raw, re.IGNORECASE)
        if m:
            unit = "weeks" if "week" in m.group(2).lower() else "months"
            return {"value": int(m.group(1)), "unit": unit}

    return {"value": 3, "unit": "months"}


def normalize_stipend(raw) -> StipendDict:
    """Accept a structured dict or a plain string like '₹ 12,000 /month'."""
    if isinstance(raw, dict) and raw.get("type"):
        stype = str(raw.get("type")).lower().replace("_", "-")
        if stype not in ("paid", "unpaid", "performance-based"):
            stype = "paid" if raw.get("amount") else "unpaid"
        return {
            "type": stype,
            "amount": float(raw.get("amount")) if raw.get("amount") is not None else None,
            "currency": str(raw.get("currency") or "INR"),
            "period": raw.get("period") or None,
        }

    if isinstance(raw, str) and raw and raw.lower() not in ("n/a", "unpaid", "not disclosed"):
        text = raw.strip()

        if re.search(r"unpaid|volunteer|no stipend", text, re.IGNORECASE):
            return {"type": "unpaid", "amount": None, "currency": "INR", "period": None}

        if re.search(r"performance|incentive", text, re.IGNORECASE):
            return {"type": "performance-based", "amount": None, "currency": "INR", "period": None}

        currency = "INR"
        if "$" in text or "USD" in text:
            currency = "USD"
        elif "£" in text or "GBP" in text:
            currency = "GBP"
        elif "€" in text or "EUR" in text:
            currency = "EUR"

        clean = text.replace(",", "")
        amount_match = re.search(r"(\d+)", clean)
        amount = float(amount_match.group(1)) if amount_match else None

        period = None
        if re.search(r"/month|per month|monthly", text, re.IGNORECASE):
            period = "monthly"
        elif re.search(r"/week|per week|weekly", text, re.IGNORECASE):
            period = "weekly"
        elif re.search(r"lump.?sum|one.?time|total", text, re.IGNORECASE):
            period = "lump-sum"

        return {
            "type": "paid" if amount else "unpaid",
            "amount": amount,
            "currency": currency,
            "period": period,
        }

    return {"type": "unpaid", "amount": None, "currency": "INR", "period": None}


def normalize_location(item: dict) -> tuple[str, str, bool]:
    """Return (city, country, is_remote) from various scraper field layouts."""
    first_addr = next((a for a in (item.get("address") or []) if isinstance(a, dict) and a.get("city")), {}) if isinstance(item.get("address"), list) else {}
    city = (
        first_addr.get("city")
        or item.get("city")
        or item.get("location")
        or "remote"
    )
    if isinstance(city, str):
        city = city.strip()
    else:
        city = "remote"

    is_remote = bool(re.search(r"remote|wfh|work from home|online", city, re.IGNORECASE)) or item.get("isRemote") is True

    country = first_addr.get("country") or item.get("country") or ""
    if not country:
        if re.search(r"remote|wfh|online", city, re.IGNORECASE):
            country = ""
        elif re.search(
            r"mumbai|delhi|bangalore|bengaluru|hyderabad|pune|chennai|kolkata|"
            r"noida|gurgaon|india|jaipur|lucknow|chandigarh|indore|bhopal|kochi",
            city, re.IGNORECASE
        ):
            country = "india"
        else:
            country = ""

    return city, country, is_remote


def normalize_address(item: dict, city: str, country: str, is_remote: bool) -> list:
    """
    Return the `address` list: [{city, state, country}, ...].

    An item that already carries `address` (list of dicts, e.g. ifind employer posts or the Telegram bot)
    keeps every entry that has a city or state. Otherwise one entry is built from the flat
    city/state/country fields scrapers use (`city` and `country` come from normalize_location).
    Remote-only listings with no real location get an empty list.
    """
    raw = item.get("address")
    if isinstance(raw, list):
        out = []
        for a in raw:
            if not isinstance(a, dict):
                continue
            entry = {k: (str(a.get(k)).strip() or None) if a.get(k) else None for k in ("city", "state", "country")}
            if entry["city"] or entry["state"]:
                out.append(entry)
        return out

    if is_remote and not item.get("state"):
        return []
    state = item.get("state")
    entry = {
        "city": city or None,
        "state": str(state).strip() or None if state else None,
        "country": country or None,
    }
    return [entry] if entry["city"] or entry["state"] else []


def normalize_skills(raw) -> list:
    if isinstance(raw, list):
        return [str(s).strip() for s in raw if s]
    return []


def normalize_name(item: dict) -> str:
    """Scrapers use 'name' or 'title'."""
    return (item.get("name") or item.get("title") or "").strip()


def normalize_apply_link(item: dict) -> str:
    return (item.get("apply_link") or item.get("applyLink") or item.get("link") or "").strip()


def normalize_summary(item: dict) -> str:
    """Scrapers use 'summary', 'description', or 'responsibilities'."""
    s = item.get("summary") or item.get("description") or ""
    if not s and isinstance(item.get("responsibilities"), list):
        s = " ".join(item["responsibilities"][:3])
    return str(s).strip()


def normalize_link_verification(item: dict) -> LinkVerificationDict:
    """Preserve existing linkVerification / linkVerified or build non-null defaults."""
    raw = item.get("linkVerification") or item.get("linkVerified")
    now_iso = datetime.now(timezone.utc).isoformat()
    next_check_iso = (datetime.now(timezone.utc) + timedelta(days=7)).isoformat()

    if isinstance(raw, dict):
        return {
            "reachable": raw.get("reachable") if raw.get("reachable") is not None else True,
            "statusCode": raw.get("statusCode") if raw.get("statusCode") is not None else 200,
            "redirectedTo": raw.get("redirectedTo") or None,
            "isScamSuspected": raw.get("isScamSuspected") if raw.get("isScamSuspected") is not None else False,
            "isExpired": raw.get("isExpired") if raw.get("isExpired") is not None else False,
            "scamSignals": raw.get("scamSignals") if isinstance(raw.get("scamSignals"), list) else [],
            "checkedAt": raw.get("checkedAt") or now_iso,
            "nextCheckAt": raw.get("nextCheckAt") or next_check_iso,
        }

    return {
        "reachable": True,
        "statusCode": 200,
        "redirectedTo": None,
        "isScamSuspected": False,
        "isExpired": False,
        "scamSignals": [],
        "checkedAt": now_iso,
        "nextCheckAt": next_check_iso,
    }


def score_internship(name: str, company: str, apply_link: str, summary: str, skills: list) -> int:
    """
    Simplified scoring check. Max possible = 50.
    """
    score = 0
    if name and company and apply_link and summary:
        score += 25
    if len(skills) >= 1:
        score += 10
    if len(summary) >= 80:
        score += 10
    score += 5
    return score


# Top-level keys scam_detector.process_records adds; the useful parts are
# folded into doc["moderation"]["scamDetails"], so they must not leak into staging.
_DETECTOR_EXTRA_KEYS = (
    "scam_score", "decision", "confidence", "explanation_summary", "confidence_level",
    "triggered_rules", "top_contributing_features", "risk_breakdown",
    "hard_disqualifying_forced", "low_confidence_forced_review",
    "shared_infrastructure", "duplicate_cluster_network_size",
    "_ix", "city", "_freeMail",
)


_HIST_KEYS = [f"{i * 10}-{i * 10 + 10}" for i in range(10)]


def _new_detail() -> dict:
    return {
        "validated": 0,
        "rejectedMissingFields": 0,
        "rejectedBadUrl": 0,
        "detectorFailed": False,
        "detectorError": None,
        "detectorSeconds": None,
        "statusCounts": {"auto_approved": 0, "pending_review": 0, "auto_rejected": 0},
        "decisionCounts": {"clear": 0, "review": 0, "block": 0},
        "scoreHistogram": {k: 0 for k in _HIST_KEYS},   # scam-score buckets; averages are computed on read
        "lowConfidence": 0,
        "hardDisqualified": 0,
        "stipend": {"paid": 0, "unpaid": 0, "performanceBased": 0},
        "remote": 0,
        "noSkills": 0,
        "noDeadline": 0,
        "topTriggeredRules": {},
        "uniqueCompanies": 0,
    }


def _record_saved(detail, doc, meta, flag_counts, companies) -> None:
    detail["statusCounts"][meta["status"]] += 1
    detail["decisionCounts"][meta["decision"] if meta["decision"] in detail["decisionCounts"] else "review"] += 1
    detail["scoreHistogram"][_HIST_KEYS[min(max(int(meta["score"] // 10), 0), 9)]] += 1
    if meta["lowConfidence"]:
        detail["lowConfidence"] += 1
    if meta["hardDisqualified"]:
        detail["hardDisqualified"] += 1
    stype = (doc.get("stipend") or {}).get("type")
    key = {"paid": "paid", "unpaid": "unpaid", "performance-based": "performanceBased"}.get(stype)
    if key:
        detail["stipend"][key] += 1
    detail["remote"] += bool(doc.get("isRemote"))
    detail["noSkills"] += not doc.get("skills")
    detail["noDeadline"] += not doc.get("deadlineDate")
    flag_counts.update(meta["rules"])
    companies.add(str(doc.get("company", "")).lower())


# ─── Sources ──────────────────────────────────────────────────────────────────

# Where an internship is applied for: a job site we know ("internshala", ...), "telegram" (community bot), "web" (the
# apply link goes to a company's own site or any other site we do not recognise), or "ifind" (posted by an employer here).
INTERNSHIP_SOURCES = ("github", "internshala", "indeed", "naukri", "unstop", "freshersworld", "letsintern", "telegram", "web", "ifind")

# Apply-link host -> source. A scraper's listing whose link leaves for a company site is "web", whichever scraper found it.
HOST_TO_SOURCE = {
    "internshala.com": "internshala",
    "indeed.com": "indeed",
    "naukri.com": "naukri",
    "unstop.com": "unstop",
    "freshersworld.com": "freshersworld",
    "letsintern.com": "letsintern",
    "letsintern.in": "letsintern",
    "github.com": "github",
}


def source_for_link(link: Optional[str]) -> str:
    """The source an apply link belongs to: a known job site, else "web" (company site or anything unrecognised)."""
    from urllib.parse import urlparse

    host = (urlparse(link or "").hostname or "").lower()
    for domain, src in HOST_TO_SOURCE.items():
        if host == domain or host.endswith("." + domain):
            return src
    return "web"

STAGING_COLLECTION = "internships.mod-unvectorised"
LIVE_COLLECTION = "internships"
PLATFORM_COLLECTION = "internships.this-platform"   # employer-posted (source "ifind"); written by ifind, never staged here


def _check_source(source: str) -> str:
    if source not in INTERNSHIP_SOURCES:
        raise ValueError(f"Unknown source '{source}'. Expected one of: {', '.join(INTERNSHIP_SOURCES)}")
    return source


def _moderation_source(source: str) -> str:
    """moderation.source says how the listing arrived, not which site it came from."""
    if source == "ifind":
        return "employer"
    return "community_bot" if source == "telegram" else "web_scraping"


# ─── Pipeline stages (shared by push_to_pipeline and evaluate_internships) ────

def _prepare_candidates(items: list, source: str, stored_links, stats: dict, detail: dict, outcomes: dict,
                        first_time=None) -> list:
    """
    Stage 1: validate, de-duplicate and normalize raw items into canonical candidate docs.

    Each candidate carries `_ix` (its position in `items`) so a result can be matched back to its input.
    `stored_links(fingerprint) -> set of link keys` already stored under it; None skips de-duplication
    (employers may repost). Items are also de-duplicated against each other within the batch.
    `first_time(kind, *identity) -> bool` counts each duplicate or invalid listing once (see _first_sighting);
    None counts every occurrence.
    `outcomes[ix]` records why an item produced no candidate.
    """
    candidates: list[dict] = []
    accepted: dict[str, str] = {}   # fingerprint -> link key of the candidate taken from this batch

    def reject(ix: int, reason: str, counter: str, link: str, company: str, name: str) -> None:
        outcome = "rejected"
        if first_time and not first_time("invalid", source, link_key(link), company.lower(), name.lower()):
            outcome = "seen"
            stats["seen"] = stats.get("seen", 0) + 1
        else:
            stats["rejected"] += 1
            detail[counter] += 1
        outcomes[ix] = {"outcome": outcome, "reason": reason}

    for ix, item in enumerate(items):
        try:
            name       = normalize_name(item)
            company    = (item.get("company") or "").strip()
            apply_link = normalize_apply_link(item)
            summary    = normalize_summary(item)
            city, country, is_remote = normalize_location(item)
            address    = normalize_address(item, city, country, is_remote)
            skills     = normalize_skills(item.get("skills"))

            # ── Basic validation ──────────────────────────────────────────
            if not name or not company or not apply_link or not summary:
                log.debug("  ⚠  Skipping '%s' — missing required fields", name or "unnamed")
                reject(ix, "missing_required_fields", "rejectedMissingFields", apply_link, company, name)
                continue

            # Telegram posts that are applied for by email carry a mailto: link; every other source needs a URL
            if not (apply_link.startswith("http") or (source == "telegram" and apply_link.startswith("mailto:"))):
                log.debug("  ⚠  Skipping '%s' — invalid URL: %s", name, apply_link)
                reject(ix, "invalid_url", "rejectedBadUrl", apply_link, company, name)
                continue

            # ── Deduplication ─────────────────────────────────────────────
            # Fingerprint uses the first address's city (same value the flat `city` field used to hold)
            fingerprint = generate_fingerprint(company, name, (address[0].get("city") if address else None) or city)
            if stored_links:
                taken = stored_links(fingerprint)
                if fingerprint in accepted:
                    taken = taken | {accepted[fingerprint]}
                if taken:
                    outcome = _count_repeat(fingerprint, apply_link, taken, first_time, stats)
                    log.debug("  ⏭  %s: '%s' @ %s", outcome.capitalize(), name, company)
                    outcomes[ix] = {"outcome": outcome, "reason": outcome, "fingerprint": fingerprint}
                    continue

            # ── Normalize sub-fields ──────────────────────────────────────
            stipend  = normalize_stipend(item.get("stipend") or item.get("stipend_text") or "")
            duration = normalize_duration(item.get("duration") or item.get("duration_string") or "")

            deadline_date_str: Optional[str] = parse_deadline(item)

            raw_degree = item.get("degree")
            degree = (
                raw_degree if isinstance(raw_degree, list)
                else [raw_degree] if raw_degree
                else None
            )
            raw_field = item.get("field")
            field = (
                raw_field if isinstance(raw_field, list)
                else [raw_field] if raw_field
                else None
            )

            now_iso = datetime.now(timezone.utc).isoformat()

            # Construct InternshipDict matching canonical TS schema
            candidate_doc: InternshipDict = {
                "_ix":                ix,
                "name":               name,
                "company":            company,
                "applyLink":          apply_link,
                "summary":            summary,
                "address":            address,
                "city":               city or None,   # detector input only; dropped by _assemble_moderation
                "isRemote":           is_remote,
                "skills":             skills,
                "degree":             degree,
                "field":              field,
                "responsibilities":   (
                    item["responsibilities"]
                    if isinstance(item.get("responsibilities"), list)
                    else None
                ),
                "perks":              item.get("perks") if isinstance(item.get("perks"), list) else None,
                "tags":               item.get("tags") if isinstance(item.get("tags"), list) else None,
                "openings":           item.get("openings") or None,
                "source":             source if source in ("telegram", "ifind") else source_for_link(apply_link),
                "isActive":           True,
                "datePublished":      now_iso,
                "deadlineDate":       deadline_date_str,
                "stipend":            stipend,
                "duration":           duration,
                "experienceRequired": {"unit": "months"},
                "fingerprint":        fingerprint,
                "linkVerification":   normalize_link_verification(item),
                "createdAt":           now_iso,
                "updatedAt":           now_iso,
            }

            candidates.append(candidate_doc)
            accepted[fingerprint] = link_key(apply_link)

        except Exception as e:
            log.error("  💥 Error processing '%s': %s", item.get("name") or item.get("title", "?"), e)
            stats["errors"] += 1
            outcomes[ix] = {"outcome": "error", "reason": f"{type(e).__name__}: {e}"[:200]}

    return candidates


FREE_MAIL_DOMAINS = frozenset({
    "gmail.com", "googlemail.com", "yahoo.com", "yahoo.in", "yahoo.co.in", "outlook.com", "hotmail.com", "live.com",
    "rediffmail.com", "icloud.com", "proton.me", "protonmail.com", "aol.com", "zoho.com", "ymail.com",
})


def mailto_domain(link: str) -> str:
    """Domain of a mailto: link ("mailto:hr@foxo.club?subject=x" -> "foxo.club"), "" when it has none."""
    addr = link[len("mailto:"):].split("?")[0].strip()
    return addr.rsplit("@", 1)[1].lower() if "@" in addr else ""


def _hide_mailto(candidates: list) -> dict:
    """
    The URL features of the scam detector expect a web link. For a mailto: apply link, score the email's
    domain as https://<domain> instead (so it is still compared with the company name) and restore the
    mailto: afterwards. Returns {_ix: original link}.
    """
    originals: dict = {}
    for c in candidates:
        link = c.get("applyLink") or ""
        if link.startswith("mailto:"):
            originals[c["_ix"]] = link
            c["applyLink"] = f"https://{mailto_domain(link) or 'invalid.invalid'}"
    return originals


def _restore_mailto(docs: list, originals: dict) -> None:
    for d in docs:
        link = originals.get(d.get("_ix"))
        if link:
            d["applyLink"] = link
            if mailto_domain(link) in FREE_MAIL_DOMAINS:
                d["_freeMail"] = True


def _score_candidates(candidates: list, detail: dict) -> list:
    """Stage 2: scam_detector. Fails closed: if it breaks, nothing is auto-approved."""
    originals = _hide_mailto(candidates)
    try:
        scored = _run_detector(candidates, detail)
    finally:
        _restore_mailto(candidates, originals)
    _restore_mailto(scored, originals)
    return scored


def _run_detector(candidates: list, detail: dict) -> list:
    try:
        from scam_detector.pipeline import process_records
        t0 = time.monotonic()
        scored = process_records(candidates)
        detail["detectorSeconds"] = round(time.monotonic() - t0, 2)
        # Keep results matched to inputs even if the detector rebuilt the dicts
        if len(scored) == len(candidates):
            for s, c in zip(scored, candidates):
                s.setdefault("_ix", c["_ix"])
        return scored
    except Exception as exc:
        detail["detectorFailed"] = True
        detail["detectorError"] = str(exc)[:300]
        # Fail closed: an unscored posting must never be auto-approved.
        log.warning("Scam detector processing failed (%s) — routing all to manual review", exc)
        return [
            {
                **c,
                "scam_score": 50.0,
                "decision": "review",
                "confidence": 0.0,
                "explanation_summary": "Scam detector unavailable; manual review required.",
            }
            for c in candidates
        ]


def _assemble_moderation(doc: dict, source: str) -> dict:
    """
    Stage 3: fold the detector output into doc["moderation"] and drop detector-only keys.
    Returns {status, decision, score, rules, lowConfidence, hardDisqualified} for stats and results.
    """
    scam_score = float(doc.get("scam_score", 0.0))
    decision = doc.get("decision", "review")  # "clear" | "review" | "block"
    confidence = float(doc.get("confidence", 1.0))
    summary_exp = str(doc.get("explanation_summary", ""))

    raw_flags = []
    if isinstance(doc.get("moderation"), dict):
        raw_flags = doc["moderation"].get("flags") or []

    free_mail = bool(doc.get("_freeMail"))
    if free_mail:
        raw_flags = [*raw_flags, "free_email_domain"]

    scam_details: ScamDetailsDict = {
        "score":              scam_score,
        "decision":           decision if decision in ("clear", "review", "block") else "review",
        "confidence":         confidence,
        "explanationSummary": summary_exp,
        "scamFlags":          raw_flags,
        "evaluatedAt":        datetime.now(timezone.utc).isoformat(),
        "riskBreakdown":      {"anomalyScore": (doc.get("risk_breakdown") or {}).get("anomaly_score")},
    }

    mod_status = {"clear": "auto_approved", "block": "auto_rejected"}.get(decision, "pending_review")
    # A free-mail apply address can't be tied to the company: a moderator must look, never auto-approve
    if free_mail and mod_status == "auto_approved":
        mod_status = "pending_review"

    doc["moderation"] = {
        "status":          mod_status,
        "score":           scam_score,
        "flags":           raw_flags,
        "source":          _moderation_source(source),
        "reviewedBy":      None,
        "reviewedAt":      datetime.now(timezone.utc).isoformat(),
        "rejectionReason": summary_exp if decision == "block" else None,
        "scamDetails":     scam_details,
    }

    # Read before the pop below
    rules = [str(r) for r in (doc.get("triggered_rules") or [])]
    meta = {
        "status": mod_status, "decision": decision, "score": scam_score, "rules": rules,
        "lowConfidence": bool(doc.get("low_confidence_forced_review")),
        "hardDisqualified": bool(doc.get("hard_disqualifying_forced")),
    }
    for k in _DETECTOR_EXTRA_KEYS:
        doc.pop(k, None)
    return meta


# ─── Pipeline entry points ────────────────────────────────────────────────────

def push_to_pipeline(
    items: list,
    source: str,
    col: Collection,
    label: str = "",
    count_once: bool = True,
) -> dict:
    """
    Scraper path. Process raw scraped internships through validation, de-duplication,
    scam detection and normalization into the canonical Internship schema, storing the
    ones that pass in collection 'internships.mod-unvectorised'.

    `source` is the scraper id (github, internshala, ...), stored on every document.

    Returns stats dict: {saved, duplicate, rejected, errors, seen, detail}. `seen` are listings that
    were already stored or already counted (see "Repeat sightings"). With count_once=False every
    occurrence of a duplicate or invalid listing is counted and nothing is recorded in 'scrape.seen'.
    `detail` is the per-batch breakdown stored in `scrape.runs` (see _new_detail).
    """
    _check_source(source)
    if source == "ifind":
        raise ValueError("'ifind' internships live in ifind's own collection and are never staged; use evaluate_internships()")

    stats = {"saved": 0, "duplicate": 0, "rejected": 0, "errors": 0, "seen": 0}
    detail = stats["detail"] = _new_detail()
    companies: set = set()
    flag_counts: Counter = Counter()

    # Ensure collection points to 'internships.mod-unvectorised'
    if col.name != STAGING_COLLECTION:
        col = col.database[STAGING_COLLECTION]
    db = col.database

    def stored_links(fp: str) -> set:
        # Approved listings leave staging, so also check the live collection, and employer-posted
        # internships (so a scraped copy of an employer's posting is not listed twice).
        return {
            link_key(doc.get("applyLink"))
            for collection in (col, db[LIVE_COLLECTION], db[PLATFORM_COLLECTION])
            for doc in collection.find({"fingerprint": fp}, {"applyLink": 1})
        }

    first_time = (lambda kind, *identity: _first_sighting(db, kind, *identity)) if count_once else None

    outcomes: dict = {}
    valid_candidates = _prepare_candidates(items, source, stored_links, stats, detail, outcomes, first_time)
    if not valid_candidates:
        return stats
    detail["validated"] = len(valid_candidates)

    scored_candidates = _score_candidates(valid_candidates, detail)

    # ── Final Moderation assembly & insertion into MongoDB ──────────────────
    for doc in scored_candidates:
        try:
            meta = _assemble_moderation(doc, source)
            doc.pop("_ix", None)

            col.insert_one(doc)
            _record_saved(detail, doc, meta, flag_counts, companies)
            log.info("  ✅ [%s] scam_score:%.1f — '%s' @ %s", meta["status"], meta["score"], doc["name"], doc["company"])
            stats["saved"] += 1

        except DuplicateKeyError:
            # Another run stored this fingerprint after we checked: a repeat, not an error
            _count_repeat(doc["fingerprint"], doc["applyLink"], stored_links(doc["fingerprint"]), first_time, stats)

        except Exception as e:
            log.error("  💥 Error inserting '%s': %s", doc.get("name", "?"), e)
            stats["errors"] += 1

    detail["uniqueCompanies"] = len(companies)
    detail["topTriggeredRules"] = dict(flag_counts.most_common(15))
    return stats


def evaluate_internships(items: list, source: str = "ifind", with_documents: bool = False) -> dict:
    """
    Platform path (e.g. employer-posted internships). Runs the same validation, normalization and
    scam detection as the scraper path, but stores nothing and does no de-duplication: the caller
    owns the document and decides what to do with the verdict.

    Returns {source, count, summary, detectorFailed, results}; `results[i]` matches `items[i]`:
      outcome  "scored" | "rejected" | "error"
      reason   why an item was not scored (missing_required_fields, invalid_url, ...)
      moderationStatus  auto_approved | pending_review | auto_rejected (only when scored)
      score, decision, confidence, flags, rejectionReason, scamDetails, fingerprint
      triggeredRules, lowConfidence, hardDisqualified   how the verdict was reached
      document          (only with_documents=True) the normalized internship exactly as the pipeline would store it
    """
    _check_source(source)
    stats = {"saved": 0, "duplicate": 0, "rejected": 0, "errors": 0}   # no de-duplication here, so no "seen"
    detail = _new_detail()
    outcomes: dict = {}

    candidates = _prepare_candidates(items, source, None, stats, detail, outcomes)
    scored = _score_candidates(candidates, detail) if candidates else []

    results: list = [None] * len(items)
    for doc in scored:
        ix = doc.get("_ix")
        if ix is None:
            continue
        try:
            meta = _assemble_moderation(doc, source)
            mod = doc["moderation"]
            results[ix] = {
                "outcome": "scored",
                "reason": None,
                "moderationStatus": meta["status"],
                "score": meta["score"],
                "decision": meta["decision"],
                "confidence": mod["scamDetails"]["confidence"],
                "flags": mod["flags"],
                "rejectionReason": mod["rejectionReason"],
                "scamDetails": mod["scamDetails"],
                "fingerprint": doc.get("fingerprint"),
                "triggeredRules": meta["rules"],
                "lowConfidence": meta["lowConfidence"],
                "hardDisqualified": meta["hardDisqualified"],
            }
            if with_documents:
                # default=str: the detector may leave numpy scalars / datetimes behind
                results[ix]["document"] = json.loads(json.dumps({k: v for k, v in doc.items() if k != "_ix"}, default=str))
        except Exception as e:
            log.error("  💥 Error assembling result for '%s': %s", doc.get("name", "?"), e)
            outcomes[ix] = {"outcome": "error", "reason": f"{type(e).__name__}: {e}"[:200]}

    for ix, item in enumerate(items):
        base = {"index": ix, "id": item.get("id") or item.get("_id") or item.get("platformId")}
        results[ix] = {**base, **(results[ix] or outcomes.get(ix) or {"outcome": "error", "reason": "not processed"})}
        r = results[ix]
        # An employer post is only auto-approved for a verified company. The caller must say so with
        # companyVerified: true; anything else (missing included) is treated as unverified.
        if source == "ifind" and r["outcome"] == "scored" and r["moderationStatus"] == "auto_approved" and item.get("companyVerified") is not True:
            r["moderationStatus"] = "pending_review"
            r["flags"] = [*(r.get("flags") or []), "unverified_company"]
            if r.get("scamDetails"):
                r["scamDetails"] = {**r["scamDetails"], "scamFlags": r["flags"]}

    summary = {"auto_approved": 0, "pending_review": 0, "auto_rejected": 0, "rejected": 0, "errors": 0}
    for r in results:
        if r["outcome"] == "scored":
            summary[r["moderationStatus"]] += 1
        elif r["outcome"] == "rejected":
            summary["rejected"] += 1
        else:
            summary["errors"] += 1

    return {
        "source": source,
        "count": len(items),
        "summary": summary,
        "detectorFailed": detail["detectorFailed"],
        "detectorError": detail["detectorError"],
        "detectorSeconds": detail["detectorSeconds"],
        "results": results,
    }


# ─── Platform path: record the verdict and hand auto-approved posts to the vectoriser ───

_platform_col = None


def _platform_collection():
    """'internships.this-platform' (written by ifind). None when MONGODB_URI is not configured."""
    global _platform_col
    if _platform_col is None:
        uri = os.environ.get("MONGODB_URI")
        if not uri:
            return None
        import pymongo
        client = pymongo.MongoClient(uri, serverSelectionTimeoutMS=10000)
        _platform_col = client[os.environ.get("MONGODB_DB_NAME", "ifind")][PLATFORM_COLLECTION]
    return _platform_col


def _trigger_platform_vectorizer(ids: list) -> bool:
    """POST {VECTORISER_URL}/vectorize-platform: vectorize in place, add to the graph, run every student through it."""
    from core.services import vectoriser_url
    url = vectoriser_url()
    if not url or not ids:
        return False
    try:
        import requests
        res = requests.post(f"{url}/vectorize-platform", json={"ids": ids, "background": True}, timeout=60)
        res.raise_for_status()
        log.info("🧭 Vectorizer triggered for %d auto-approved employer post(s)", len(ids))
        return True
    except Exception as exc:
        log.warning("Vectorizer trigger failed (%s): the ifind admin refresh will pick the posts up", exc)
        return False


def apply_platform_verdicts(result: dict) -> dict:
    """
    For source "ifind": write each scored verdict onto its document in 'internships.this-platform' (only while it
    is still pending_review, so a moderator's decision is never overwritten), then send the auto-approved ones
    to the vectoriser in the background. Adds `persisted` / `vectorizerTriggered` to each result.
    ifind still saves the same verdict on its own copy; writing it here first means the vectoriser, which only
    processes approved documents, never races ifind's save.
    """
    import threading
    from bson import ObjectId

    col = _platform_collection()
    approved: list = []
    for r in result.get("results", []):
        r["persisted"] = False
        r["vectorizerTriggered"] = False
        rid = r.get("id")
        if col is None or r.get("outcome") != "scored" or not rid or not ObjectId.is_valid(str(rid)):
            continue
        try:
            upd = col.update_one(
                {"_id": ObjectId(str(rid)), "moderation.status": "pending_review"},
                {"$set": {
                    "moderation.status": r["moderationStatus"],
                    "moderation.source": "employer",
                    "moderation.score": r["score"],
                    "moderation.flags": r["flags"],
                    "moderation.rejectionReason": r["rejectionReason"] if r["moderationStatus"] == "auto_rejected" else None,
                    "moderation.scamDetails": r["scamDetails"],
                }},
            )
            r["persisted"] = bool(upd.modified_count)
            if r["persisted"] and r["moderationStatus"] == "auto_approved":
                approved.append(str(rid))
        except Exception as exc:
            log.warning("Could not record the verdict for %s: %s", rid, exc)

    if approved:
        threading.Thread(target=_trigger_platform_vectorizer, args=(approved,), daemon=True).start()
        for r in result["results"]:
            r["vectorizerTriggered"] = str(r.get("id")) in approved
    return result
