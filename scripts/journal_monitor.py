from __future__ import annotations

import argparse
from calendar import monthrange
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import random
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable
from xml.etree import ElementTree

import requests
import yaml
from bs4 import BeautifulSoup

from collectors.oup import _extract_issue_identity as parse_oup_issue_identity
from collectors.chicago import _parse_issue_page as parse_chicago_issue_page

from collectors.econometric_society import parse_latest_econometrica_issue_signal
from collectors.wiley import parse_latest_issue_signal
from scripts.b8_rights_qualified import METADATA_B8_IDS, MODE as B8_PUBLIC_MODE
from collectors.issue_rights_hold import rights_hold_reason, DEBT


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config" / "journals.yml"
DEFAULT_STATE_PATH = ROOT / "data" / "monitoring" / "state.json"
DEFAULT_RESULT_PATH = ROOT / "output" / "journal-monitor-result.json"
DEFAULT_PUBLIC_STATUS_PATH = ROOT / "public" / "api" / "v1" / "monitoring.json"
CURRENT_ISSUE_ROOT = ROOT / "public" / "api" / "v1" / "journals"
CROSSREF_API = "https://api.crossref.org"
USER_AGENT = (
    "AcademicDoorJournalMonitor/1.0 "
    "(non-profit metadata monitor; https://academic-door.github.io/journals/)"
)
DOI_PATTERN = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)
STRUCTURAL_TITLE = re.compile(
    r"front\s*matter|back\s*matter|editorial\s*board|table\s*of\s*contents|"
    r"issue\s+information|turnaround\s+times|recent\s+referees|"
    r"^announc(?:e|ement|ing)|^correction\b|^erratum\b",
    re.IGNORECASE,
)
ALERT_THRESHOLD = 3
DEEP_RETRY_HOURS = 6
ENTITLEMENT_RETRY_HOURS = 24
TRANSLATION_RETRY_HOURS = 2
AWAITING_OFFICIAL_RETRY_CAP_HOURS = 24
AWAITING_OFFICIAL_ESCALATION_DAYS = 7
VOLUME_ONLY_HINT_PILOT = {"jeem", "jie", "energy"}
VOLUME_ONLY_HINT_MAX_DOIS = 20


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def normalize_doi(value: str) -> str:
    return value.strip().lower().removeprefix("https://doi.org/").rstrip(".,;)")


def issue_fingerprint(issue: dict[str, Any] | None) -> str:
    if not issue:
        return ""
    dois = sorted(
        normalize_doi(str(article.get("doi", "")))
        for article in issue.get("articles", [])
        if article.get("doi")
    )
    material = "|".join(
        [
            str(issue.get("volume", "")),
            str(issue.get("issue", "")),
            *dois,
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _date_parts(item: dict[str, Any], key: str) -> tuple[int, int, int] | None:
    values = item.get(key, {}).get("date-parts", [])
    if not values or not values[0]:
        return None
    parts = list(values[0]) + [1, 1]
    try:
        return int(parts[0]), int(parts[1]), int(parts[2])
    except (TypeError, ValueError):
        return None


def item_publication_date(item: dict[str, Any]) -> date | None:
    for key in ("published-print", "published", "issued", "published-online"):
        parts = _date_parts(item, key)
        if parts:
            try:
                return date(*parts)
            except ValueError:
                continue
    return None


def _numeric(value: str) -> int | None:
    match = re.search(r"\d+", value or "")
    return int(match.group(0)) if match else None


def _baseline_date(issue: dict[str, Any]) -> date | None:
    text = str(issue.get("publication_date", ""))
    for fmt in ("%B %Y", "%Y-%m-%d", "%Y-%m", "%Y"):
        try:
            parsed = datetime.strptime(text, fmt)
            return parsed.date().replace(day=1)
        except ValueError:
            continue
    return None


def _publication_cutoff(today: date, lead_months: int) -> date:
    if lead_months <= 0:
        return today
    offset = today.month - 1 + lead_months
    year = today.year + offset // 12
    month = offset % 12 + 1
    return date(year, month, monthrange(year, month)[1])


def _lead_months(config: dict[str, Any]) -> int:
    if "publication_lead_months" in config:
        return max(0, int(config["publication_lead_months"]))
    return 1 if config.get("collector") == "elsevier" else 0


def _is_candidate_group(
    volume: str,
    issue_label: str,
    publication: date | None,
    baseline: dict[str, Any],
) -> bool:
    baseline_volume = str(baseline.get("volume", ""))
    baseline_issue = str(baseline.get("issue", ""))
    if volume == baseline_volume and issue_label == baseline_issue:
        return True
    volume_number = _numeric(volume)
    baseline_volume_number = _numeric(baseline_volume)
    if (
        volume_number is not None
        and baseline_volume_number is not None
        and volume_number > baseline_volume_number
    ):
        return True
    if volume == baseline_volume:
        issue_number = _numeric(issue_label)
        baseline_issue_number = _numeric(baseline_issue)
        if (
            issue_number is not None
            and baseline_issue_number is not None
        ):
            return issue_number > baseline_issue_number
    baseline_publication = _baseline_date(baseline)
    return bool(
        publication
        and baseline_publication
        and publication > baseline_publication
        and (volume != baseline_volume or issue_label != baseline_issue)
    )


@dataclass(frozen=True)
class Candidate:
    issue_key: str
    volume: str
    issue: str
    publication_date: str
    dois: tuple[str, ...]
    unseen_dois: tuple[str, ...]
    fingerprint: str


def select_candidate(
    items: list[dict[str, Any]],
    baseline: dict[str, Any],
    *,
    today: date | None = None,
    publication_lead_months: int = 0,
) -> Candidate | None:
    # Crossref commonly deposits complete future issues weeks in advance. They
    # are useful metadata, but they are not evidence that the official current
    # issue has changed, so detection never looks beyond today.
    current = today or datetime.now(timezone.utc).date()
    cutoff = _publication_cutoff(current, publication_lead_months)
    baseline_dois = {
        normalize_doi(str(article.get("doi", "")))
        for article in baseline.get("articles", [])
        if article.get("doi")
    }
    excluded_dois = {
        normalize_doi(str(item.get("doi", "")))
        for item in baseline.get("quality", {}).get("excluded_items", [])
        if item.get("doi")
    }
    excluded_titles = {
        " ".join(str(item.get("title_en", "")).casefold().split())
        for item in baseline.get("quality", {}).get("excluded_items", [])
        if item.get("title_en")
    }
    grouped: dict[tuple[str, str], list[tuple[dict[str, Any], date | None]]] = {}
    for item in items:
        if str(item.get("type", "journal-article")) != "journal-article":
            continue
        title = " ".join(str(value) for value in item.get("title", []))
        doi = normalize_doi(str(item.get("DOI", "")))
        if not doi:
            continue
        normalized_title = " ".join(title.casefold().split())
        if (
            STRUCTURAL_TITLE.search(title)
            or doi in excluded_dois
            or normalized_title in excluded_titles
        ):
            continue
        publication = item_publication_date(item)
        if publication and publication > cutoff:
            continue
        key = (str(item.get("volume", "")).strip(), str(item.get("issue", "")).strip())
        # Online-first deposits without an assigned volume/issue are article
        # alerts, not proof that a new journal issue is publicly current.
        if not key[0] and not key[1]:
            continue
        grouped.setdefault(key, []).append((item, publication))

    candidates: list[tuple[tuple[date, int, int], Candidate]] = []
    for (volume, issue_label), records in grouped.items():
        publications = [published for _item, published in records if published]
        publication = max(publications) if publications else None
        if not _is_candidate_group(volume, issue_label, publication, baseline):
            continue
        dois = sorted(
            {
                normalize_doi(str(item.get("DOI", "")))
                for item, _published in records
                if item.get("DOI")
            }
        )
        unseen = sorted(set(dois) - baseline_dois)
        if not unseen:
            continue
        issue_key = f"{volume}:{issue_label}"
        fingerprint = hashlib.sha256(
            "|".join([issue_key, *dois]).encode("utf-8")
        ).hexdigest()
        candidate = Candidate(
            issue_key=issue_key,
            volume=volume,
            issue=issue_label,
            publication_date=publication.isoformat() if publication else "",
            dois=tuple(dois),
            unseen_dois=tuple(unseen),
            fingerprint=fingerprint,
        )
        score = (
            publication or date.min,
            _numeric(volume) or -1,
            _numeric(issue_label) or -1,
        )
        candidates.append((score, candidate))
    return max(candidates, key=lambda item: item[0])[1] if candidates else None


def volume_only_metadata_hint(
    items: list[dict[str, Any]], baseline: dict[str, Any], config: dict[str, Any],
    *, checked_at: str,
) -> dict[str, Any] | None:
    """Report unassigned Crossref records as hints, never issue confirmation.

    Restrict the pilot to volume-only Elsevier baselines already labeled C.
    The absence of an issue in Crossref cannot prove membership, article type,
    publisher order, rights, or justify triggering a deep publication.
    """
    journal_id = str(config.get("id") or "").lower()
    volume = str(baseline.get("volume") or "").strip()
    if (journal_id not in VOLUME_ONLY_HINT_PILOT
            or config.get("collector") != "elsevier"
            or str(baseline.get("issue") or "").strip().casefold() != "c"
            or not volume):
        return None
    archived = {
        normalize_doi(str(row.get("doi") or ""))
        for row in baseline.get("articles", [])
        if isinstance(row, dict)
    }
    excluded = (baseline.get("quality") or {}).get("excluded_items") or []
    excluded_dois = {
        normalize_doi(str(row.get("doi") or ""))
        for row in excluded if isinstance(row, dict)
    }
    excluded_titles = {
        " ".join(str(row.get("title_en") or "").casefold().split())
        for row in excluded if isinstance(row, dict) and row.get("title_en")
    }
    unseen = set()
    for row in items:
        if (not isinstance(row, dict)
                or str(row.get("type", "journal-article")) != "journal-article"
                or str(row.get("volume") or "").strip() != volume
                or str(row.get("issue") or "").strip()):
            continue
        title_values = row.get("title") or []
        if not isinstance(title_values, list):
            continue
        title = " ".join(str(value) for value in title_values)
        doi = normalize_doi(str(row.get("DOI") or ""))
        if (not DOI_PATTERN.fullmatch(doi) or doi in archived or doi in excluded_dois
                or STRUCTURAL_TITLE.search(title)
                or " ".join(title.casefold().split()) in excluded_titles):
            continue
        unseen.add(doi)
    if not unseen:
        return None
    ordered = sorted(unseen)
    return {
        "scope": "crossref_same_volume_missing_issue_unverified",
        "checked_at": checked_at,
        "volume": volume,
        "count": len(ordered),
        "sample_dois": ordered[:VOLUME_ONLY_HINT_MAX_DOIS],
        "sample_truncated": len(ordered) > VOLUME_ONLY_HINT_MAX_DOIS,
    }


def _request_with_retry(
    session: requests.Session,
    url: str,
    *,
    params: dict[str, str] | None = None,
    attempts: int = 3,
    timeout: int = 45,
) -> requests.Response:
    last_error: Exception | None = None
    for attempt in range(attempts):
        try:
            response = session.get(url, params=params, timeout=timeout)
            response.raise_for_status()
            return response
        except requests.RequestException as error:
            last_error = error
            if attempt + 1 < attempts:
                retry_after = getattr(error.response, "headers", {}).get(
                    "Retry-After", ""
                )
                try:
                    delay = min(float(retry_after), 30.0)
                except (TypeError, ValueError):
                    delay = (2**attempt) + random.uniform(0.1, 0.8)
                time.sleep(delay)
    raise RuntimeError(f"metadata request failed after {attempts} attempts: {last_error}") from last_error


def fetch_crossref_items(
    config: dict[str, Any],
    baseline: dict[str, Any],
    *,
    session: requests.Session | None = None,
) -> list[dict[str, Any]]:
    client = session or requests.Session()
    client.headers.update({"User-Agent": USER_AGENT, "Accept": "application/json"})
    baseline_date = _baseline_date(baseline)
    start_year = (baseline_date.year - 1) if baseline_date else datetime.now().year - 1
    until = _publication_cutoff(
        datetime.now(timezone.utc).date(),
        _lead_months(config),
    )
    response = _request_with_retry(
        client,
        f"{CROSSREF_API}/journals/{config['issn']}/works",
        params={
            "filter": (
                f"from-pub-date:{start_year}-01-01,"
                f"until-pub-date:{until.isoformat()},type:journal-article"
            ),
            "sort": "published",
            "order": "desc",
            "rows": "100",
        },
    )
    payload = response.json()
    items = payload.get("message", {}).get("items", [])
    if not isinstance(items, list):
        raise RuntimeError("Crossref returned an invalid item list")
    records = [item for item in items if isinstance(item, dict)]
    if config.get("index_recent_updates"):
        # A DOI added to an existing issue can retain an old publication date
        # and fall outside the first 100 works sorted by "published". Crossref
        # updates its index timestamp when metadata is reindexed. This small,
        # opt-in pilot adds a second *discovery-only* view, not publisher roster
        # authority, and leaves the original published-date probe intact.
        indexed_since = (
            datetime.now(timezone.utc).date() - timedelta(days=21)
        ).isoformat()
        try:
            indexed_response = _request_with_retry(
                client,
                f"{CROSSREF_API}/journals/{config['issn']}/works",
                params={
                    "filter": (
                        f"from-index-date:{indexed_since},"
                        f"until-index-date:{datetime.now(timezone.utc).date().isoformat()},"
                        f"from-pub-date:{start_year}-01-01,"
                        f"until-pub-date:{until.isoformat()},type:journal-article"
                    ),
                    "sort": "indexed",
                    "order": "desc",
                    "rows": "100",
                },
                attempts=2,
                timeout=30,
            )
            recent = indexed_response.json().get("message", {}).get("items", [])
            if not isinstance(recent, list):
                raise ValueError("Crossref indexed probe returned an invalid item list")
            seen = {normalize_doi(str(item.get("DOI", ""))) for item in records}
            for item in recent:
                if not isinstance(item, dict):
                    continue
                doi = normalize_doi(str(item.get("DOI", "")))
                if doi and doi not in seen:
                    records.append(item)
                    seen.add(doi)
        except (requests.RequestException, RuntimeError, ValueError) as error:
            # A supplemental metadata signal must not turn a working journal
            # monitor into a failing publication path. Keep the base evidence.
            print(
                f"Crossref indexed discovery unavailable for "
                f"{config.get('id', 'unknown')}: {type(error).__name__}",
                file=sys.stderr,
            )
    return records


def fetch_rss_dois(
    rss_url: str,
    *,
    session: requests.Session | None = None,
) -> set[str]:
    if not rss_url:
        return set()
    client = session or requests.Session()
    client.headers.update({"User-Agent": USER_AGENT, "Accept": "application/rss+xml"})
    response = _request_with_retry(client, rss_url, attempts=2, timeout=30)
    root = ElementTree.fromstring(response.content)
    text = " ".join(value.strip() for value in root.itertext() if value.strip())
    return {normalize_doi(match.group(0)) for match in DOI_PATTERN.finditer(text)}




def _publisher_probe_failure_details(error: Exception) -> dict[str, Any]:
    """Classify a blocked publisher header probe without exposing exception text.

    The metadata request wrapper preserves its typed requests exception as the
    cause. Public monitoring gets only a bounded reason/status code; response
    bodies, exception messages, request headers and credentials are never stored.
    Neither this diagnostic nor its presence confers official roster authority.
    """
    cause: BaseException = error
    for _ in range(4):
        underlying = cause.__cause__
        if underlying is None:
            break
        cause = underlying
    if isinstance(cause, requests.HTTPError):
        status = getattr(cause.response, "status_code", None)
        if not isinstance(status, int) or not 400 <= status <= 599:
            return {"failure_reason": "http_error"}
        if status in {401, 403}:
            reason = "http_access_denied"
        elif status == 429:
            reason = "http_rate_limited"
        elif status >= 500:
            reason = "http_publisher_unavailable"
        else:
            reason = "http_other_error"
        return {"failure_reason": reason, "http_status": status}
    if isinstance(cause, requests.Timeout):
        return {"failure_reason": "timeout"}
    if isinstance(cause, requests.TooManyRedirects):
        return {"failure_reason": "redirect_failure"}
    if isinstance(cause, requests.ConnectionError):
        return {"failure_reason": "connection_error"}
    if isinstance(cause, requests.RequestException):
        return {"failure_reason": "request_failure"}
    if isinstance(error, ValueError):
        return {"failure_reason": "publisher_header_validation"}
    return {"failure_reason": "unclassified"}


def fetch_official_issue_signal(
    config: dict[str, Any],
    *,
    session: requests.Session | None = None,
) -> dict[str, Any] | None:
    """Fetch configured first-party issue-existence evidence, fail closed."""

    source_type = str(config.get("announcement_source", "")).strip()
    supported = {"wiley_recent_issues", "econometric_society_volume",
                 "oup_current_issue", "chicago_current_issue"}
    if source_type not in supported:
        return None
    source_url = str(config.get("announcement_url", "")).strip()
    if not source_url:
        return None
    if source_type in {"oup_current_issue", "chicago_current_issue"}:
        # A first-party current-issue header proves issue existence, NOT a
        # full article roster. Keep this strictly limited to three verified
        # journal/host/path pairs; no arbitrary redirect is trusted.
        allowlist = {
            "ej": ("oup_current_issue", "https://academic.oup.com/ej/issue"),
            "rfs": ("oup_current_issue", "https://academic.oup.com/rfs/issue"),
            "jle": ("chicago_current_issue",
                    "https://www.journals.uchicago.edu/toc/jole/current"),
        }
        if allowlist.get(str(config.get("id", "")).lower()) != (source_type, source_url):
            raise ValueError("unapproved first-party current-issue signal")
    client = session or requests.Session()
    client.headers.update({"User-Agent": USER_AGENT, "Accept": "text/html"})
    response = _request_with_retry(client, source_url, attempts=2, timeout=30)
    if source_type == "wiley_recent_issues":
        return parse_latest_issue_signal(response.content, source_url)
    if source_type == "econometric_society_volume":
        return parse_latest_econometrica_issue_signal(response.content, source_url)
    effective_url = str(getattr(response, "url", source_url))
    if effective_url != source_url:
        # /issue and /current may canonicalize to a dated publisher issue.
        # Only accept same-host, issue-shaped, HTTPS canonical redirects.
        from urllib.parse import urlparse
        redirected = urlparse(effective_url)
        allowed = (
            (source_type == "oup_current_issue"
             and redirected.hostname == "academic.oup.com"
             and re.fullmatch(r"/(ej|rfs)/issue/\d+/\d+/?", redirected.path)
             and redirected.path.split("/")[1] == str(config["id"]).lower())
            or
            (source_type == "chicago_current_issue"
             and redirected.hostname == "www.journals.uchicago.edu"
             and re.fullmatch(r"/toc/jole/\d+/\d+/?", redirected.path))
        )
        if redirected.scheme != "https" or not allowed or redirected.query or redirected.fragment:
            raise ValueError("current issue redirected outside pinned publisher path")
    if source_type == "oup_current_issue":
        volume, issue, publication_date = parse_oup_issue_identity(
            BeautifulSoup(response.content, "html.parser")
        )
    else:
        official = parse_chicago_issue_page(response.content, source_url)
        volume, issue, publication_date = (
            official["volume"], official["issue"], official["publication_date"]
        )
    if not volume or not issue or not publication_date:
        return None
    return {
        "volume": volume,
        "issue": issue,
        "publication_date": publication_date,
        "source_kind": "official_current_issue",
        "source_url": source_url,
    }


def _trusted_issue_signal(signal: dict[str, Any] | None) -> bool:
    if not signal:
        return False
    source_kind = str(signal.get("source_kind", "")).strip()
    source_url = str(signal.get("source_url", "")).strip()
    if source_kind == "official_archive":
        return source_url.startswith("https://onlinelibrary.wiley.com/")
    if source_kind == "official_current_issue":
        return source_url in {
            "https://academic.oup.com/ej/issue",
            "https://academic.oup.com/rfs/issue",
            "https://www.journals.uchicago.edu/toc/jole/current",
        }
    if source_kind == "association_announcement":
        return source_url.startswith(
            "https://www.econometricsociety.org/publications/econometrica"
        )
    return False


def _issue_signal_matches_candidate(
    candidate: Candidate | None,
    signal: dict[str, Any] | None,
) -> bool:
    if not candidate or not _trusted_issue_signal(signal):
        return False
    assert signal is not None
    return (
        candidate.volume.strip() == str(signal.get("volume", "")).strip()
        and candidate.issue.strip() == str(signal.get("issue", "")).strip()
    )


def _issue_signal_is_newer_than_baseline(
    signal: dict[str, Any] | None,
    baseline: dict[str, Any],
) -> bool:
    if not _trusted_issue_signal(signal):
        return False
    assert signal is not None
    if not str(signal.get("publication_date", "")).strip():
        return False
    signal_volume = _numeric(str(signal.get("volume", "")))
    signal_issue = _numeric(str(signal.get("issue", "")))
    baseline_volume = _numeric(str(baseline.get("volume", "")))
    baseline_issue = _numeric(str(baseline.get("issue", "")))
    if None in (signal_volume, signal_issue, baseline_volume, baseline_issue):
        return False
    if signal_volume != baseline_volume:
        return signal_volume > baseline_volume
    return signal_issue > baseline_issue


def _issue_signal_is_newer_than_candidate(
    signal: dict[str, Any] | None,
    candidate: Candidate | None,
) -> bool:
    if candidate is None:
        return True
    if not _trusted_issue_signal(signal):
        return False
    assert signal is not None
    signal_volume = _numeric(str(signal.get("volume", "")))
    signal_issue = _numeric(str(signal.get("issue", "")))
    candidate_volume = _numeric(candidate.volume)
    candidate_issue = _numeric(candidate.issue)
    if None in (
        signal_volume,
        signal_issue,
        candidate_volume,
        candidate_issue,
    ):
        return False
    if signal_volume != candidate_volume:
        return signal_volume > candidate_volume
    return signal_issue > candidate_issue


def _first_party_issue_candidate(
    baseline: dict[str, Any],
    current: Candidate | None,
    signal: dict[str, Any] | None,
) -> Candidate | None:
    """Detect an independently observed publisher issue Crossref missed.

    This is an *issue-identity-only* candidate: no DOI, article roster, or
    translation is invented. A deep update must independently fetch and
    validate the complete publisher roster and all normal READY gates.
    """
    if not _issue_signal_is_newer_than_baseline(signal, baseline):
        return current
    if not _issue_signal_is_newer_than_candidate(signal, current):
        return current
    assert signal is not None
    if signal.get("source_kind") != "official_current_issue":
        return current
    date_value = str(signal.get("publication_date", "")).strip()
    try:
        period = (
            datetime.strptime(date_value, "%B %Y")
            if re.fullmatch(r"[A-Za-z]+\s+20\d{2}", date_value)
            else datetime.strptime(date_value, "%Y-%m")
        )
    except ValueError:
        return current
    today = datetime.now(timezone.utc)
    if (period.year, period.month) > (today.year, today.month):
        return current
    volume, issue = str(signal["volume"]), str(signal["issue"])
    identity = f"{volume}:{issue}"
    fingerprint = hashlib.sha256(
        f"official_current_issue|{signal['source_url']}|{identity}".encode("utf-8")
    ).hexdigest()
    return Candidate(
        issue_key=identity, volume=volume, issue=issue,
        publication_date=date_value, dois=(), unseen_dois=(),
        fingerprint=fingerprint,
    )


def _independent_issue_signal_announcement(
    journal_id: str,
    baseline: dict[str, Any],
    candidate: Candidate | None,
    signal: dict[str, Any] | None,
    observed_at: str,
) -> dict[str, Any] | None:
    if not _issue_signal_is_newer_than_baseline(signal, baseline):
        return None
    if not _issue_signal_is_newer_than_candidate(signal, candidate):
        return None
    assert signal is not None
    volume = str(signal.get("volume", "")).strip()
    issue = str(signal.get("issue", "")).strip()
    publication_date = str(signal.get("publication_date", "")).strip()
    source_kind = str(signal.get("source_kind", "")).strip()
    token = lambda value: re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    volume_token = token(volume)
    issue_token = token(issue)
    if not volume_token or not issue_token:
        return None
    return {
        "schema_version": "1.0",
        "journal_id": journal_id,
        "issue_id": f"{journal_id}-{volume_token}-{issue_token}",
        "volume": volume,
        "issue": issue,
        "issue_label": f"Vol. {volume} · No. {issue}",
        "publication_date": publication_date,
        "publication_state": "announced",
        "source_authority": "first_party",
        "source_kind": source_kind,
        "source_url": str(signal["source_url"]),
        "observed_at": observed_at,
    }


def _official_issue_signal_announcement(
    journal_id: str,
    candidate: Candidate | None,
    signal: dict[str, Any] | None,
    observed_at: str,
) -> dict[str, Any] | None:
    if not _issue_signal_matches_candidate(candidate, signal):
        return None
    assert candidate is not None and signal is not None
    volume = candidate.volume.strip()
    issue = candidate.issue.strip()
    publication_date = str(signal.get("publication_date", "")).strip()
    if not volume or not issue or not publication_date:
        return None
    token = lambda value: re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    volume_token = token(volume)
    issue_token = token(issue)
    if not volume_token or not issue_token:
        return None
    return {
        "schema_version": "1.0",
        "journal_id": journal_id,
        "issue_id": f"{journal_id}-{volume_token}-{issue_token}",
        "volume": volume,
        "issue": issue,
        "issue_label": f"Vol. {volume} · No. {issue}",
        "publication_date": publication_date,
        "publication_state": "announced",
        "source_authority": "first_party",
        "source_kind": str(signal["source_kind"]),
        "source_url": str(signal["source_url"]),
        "observed_at": observed_at,
    }

def _association_issue_signal_announcement(
    journal_id: str,
    candidate: Candidate | None,
    signal: dict[str, Any] | None,
    observed_at: str,
) -> dict[str, Any] | None:
    if not _issue_signal_matches_candidate(candidate, signal):
        return None
    if not signal or str(signal.get("source_kind", "")) != "association_announcement":
        return None
    assert candidate is not None
    volume = candidate.volume.strip()
    issue = candidate.issue.strip()
    publication_date = str(signal.get("publication_date", "")).strip()
    if not volume or not issue or not publication_date:
        return None
    token = lambda value: re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    volume_token = token(volume)
    issue_token = token(issue)
    if not volume_token or not issue_token:
        return None
    return {
        "schema_version": "1.0",
        "journal_id": journal_id,
        "issue_id": f"{journal_id}-{volume_token}-{issue_token}",
        "volume": volume,
        "issue": issue,
        "issue_label": f"Vol. {volume} · No. {issue}",
        "publication_date": publication_date,
        "publication_state": "announced",
        "source_authority": "first_party",
        "source_kind": "association_announcement",
        "source_url": str(signal["source_url"]),
        "observed_at": observed_at,
    }


def _candidate_payload(candidate: Candidate) -> dict[str, Any]:
    return {
        "issue_key": candidate.issue_key,
        "volume": candidate.volume,
        "issue": candidate.issue,
        "publication_date": candidate.publication_date,
        "fingerprint": candidate.fingerprint,
        "doi_count": len(candidate.dois),
        "unseen_dois": list(candidate.unseen_dois),
    }


def _official_rss_announcement(
    journal_id: str,
    candidate: Candidate | None,
    source_url: str,
    observed_at: str,
) -> dict[str, Any] | None:
    """Build issue-existence evidence only from first-party RSS corroboration."""

    if not candidate or not source_url or not candidate.publication_date:
        return None
    volume = candidate.volume.strip()
    issue = candidate.issue.strip()
    if not volume or not issue:
        return None
    token = lambda value: re.sub(r"[^a-z0-9]+", "-", value.casefold()).strip("-")
    volume_token = token(volume)
    issue_token = token(issue)
    if not volume_token or not issue_token:
        return None
    return {
        "schema_version": "1.0",
        "journal_id": journal_id,
        "issue_id": f"{journal_id}-{volume_token}-{issue_token}",
        "volume": volume,
        "issue": issue,
        "issue_label": f"Vol. {volume} · No. {issue}",
        "publication_date": candidate.publication_date,
        "publication_state": "announced",
        "source_authority": "first_party",
        "source_kind": "official_rss",
        "source_url": source_url,
        "observed_at": observed_at,
    }


def evaluate_observation(
    candidate: Candidate | None,
    baseline: dict[str, Any],
    previous_entry: dict[str, Any],
    *,
    rss_dois: set[str] | None = None,
    official_issue_match: bool = False,
    official_issue_kind: str = "official_archive",
    association_issue_match: bool = False,
) -> tuple[str, dict[str, Any]]:
    if candidate is None:
        return "unchanged", {
            "candidate": None,
            "candidate_seen_count": 0,
            "evidence": ["crossref"],
        }
    previous_candidate = previous_entry.get("candidate") or {}
    seen_count = (
        int(previous_entry.get("candidate_seen_count", 0)) + 1
        if previous_candidate.get("fingerprint") == candidate.fingerprint
        else 1
    )
    evidence = ["crossref"]
    if rss_dois and set(candidate.unseen_dois) & rss_dois:
        evidence.append("official_rss")
    if official_issue_match:
        evidence.append(official_issue_kind)
    if association_issue_match:
        evidence.append("association_announcement")

    same_issue = candidate.issue_key == (
        f"{baseline.get('volume', '')}:{baseline.get('issue', '')}"
    )
    baseline_volume = _numeric(str(baseline.get("volume", "")))
    candidate_volume = _numeric(candidate.volume)
    clearly_new_issue = bool(
        candidate_volume is not None
        and baseline_volume is not None
        and candidate_volume > baseline_volume
    )
    confirmed = (
        "official_rss" in evidence
        or "official_archive" in evidence
        or "official_current_issue" in evidence
        or "association_announcement" in evidence
        or same_issue
        or clearly_new_issue
        or seen_count >= 2
    )
    return ("confirmed" if confirmed else "candidate"), {
        "candidate": _candidate_payload(candidate),
        "candidate_seen_count": seen_count,
        "evidence": evidence,
    }


def _current_issue_path(config: dict[str, Any]) -> Path:
    return CURRENT_ISSUE_ROOT / config["id"] / "issues" / "current.json"


def _baseline_with_same_issue_exclusions(
    config: dict[str, Any],
    baseline: dict[str, Any],
) -> dict[str, Any]:
    """Carry publisher-confirmed non-research exclusions into light detection.

    A ready snapshot can come from a metadata transport that omits front matter,
    referee lists, announcements, and similar official issue items. When a
    same-volume/same-issue detected snapshot has already classified those items,
    Crossref must not keep retriggering them as "new papers".
    """

    detected = read_json(
        CURRENT_ISSUE_ROOT / config["id"] / "issues" / "detected.json"
    )
    if not detected:
        return baseline
    if (
        str(detected.get("volume", "")).casefold()
        != str(baseline.get("volume", "")).casefold()
        or str(detected.get("issue", "")).casefold()
        != str(baseline.get("issue", "")).casefold()
    ):
        return baseline
    detected_excluded = detected.get("quality", {}).get("excluded_items", [])
    if not detected_excluded:
        return baseline

    augmented = json.loads(json.dumps(baseline))
    quality = augmented.setdefault("quality", {})
    existing = list(quality.get("excluded_items", []))
    seen = {
        (
            normalize_doi(str(item.get("doi", ""))),
            " ".join(str(item.get("title_en", "")).casefold().split()),
        )
        for item in existing
        if isinstance(item, dict)
    }
    for item in detected_excluded:
        if not isinstance(item, dict):
            continue
        identity = (
            normalize_doi(str(item.get("doi", ""))),
            " ".join(str(item.get("title_en", "")).casefold().split()),
        )
        if identity not in seen:
            existing.append(item)
            seen.add(identity)
    quality["excluded_items"] = existing
    return augmented


def _stamp_authority_observation(
    entry: dict[str, Any],
    previous: dict[str, Any],
) -> None:
    """Persist the first first-party observation for the current issue identity.

    This timestamp is monotonic for one issue. Repeated monitoring refreshes do
    not touch it, which makes future detection-to-ready latency measurable
    without substituting probe/check/commit timestamps.
    """

    announcement = entry.get("announcement")
    if not isinstance(announcement, dict):
        return
    if str(announcement.get("source_authority", "")) != "first_party":
        return
    issue_id = str(announcement.get("issue_id", "")).strip()
    observed_at = str(announcement.get("observed_at", "")).strip()
    if not issue_id or not observed_at:
        return
    previous_issue_id = str(previous.get("authority_observed_issue_id", "")).strip()
    previous_observed_at = str(previous.get("authority_observed_at", "")).strip()
    entry["authority_observed_issue_id"] = issue_id
    entry["authority_observed_at"] = (
        previous_observed_at
        if previous_issue_id == issue_id and previous_observed_at
        else observed_at
    )


def detect_all(
    journal_configs: dict[str, dict[str, Any]],
    state: dict[str, Any],
    *,
    crossref_fetcher: Callable[[dict[str, Any], dict[str, Any]], list[dict[str, Any]]] = fetch_crossref_items,
    rss_fetcher: Callable[[str], set[str]] = fetch_rss_dois,
    issue_signal_fetcher: Callable[[dict[str, Any]], dict[str, Any] | None] = fetch_official_issue_signal,
) -> tuple[dict[str, Any], dict[str, Any]]:
    previous_entries = state.get("journals", {})
    next_entries: dict[str, Any] = {}
    confirmed: list[str] = []
    pending: list[str] = []
    unchanged: list[str] = []
    failed: list[str] = []
    newly_alerting: list[str] = []
    recovered: list[str] = []
    checked_at = now_iso()

    prepared: list[
        tuple[str, dict[str, Any], dict[str, Any], dict[str, Any] | None]
    ] = []
    for key, config in journal_configs.items():
        if not config.get("enabled"):
            continue
        previous = previous_entries.get(key, {})
        baseline = read_json(_current_issue_path(config))
        if baseline is not None:
            baseline = _baseline_with_same_issue_exclusions(config, baseline)
        prepared.append((key, config, previous, baseline))

    probe_results: dict[str, tuple[list[dict[str, Any]] | None, Exception | None]] = {}
    fetchable = [item for item in prepared if item[3] is not None]
    if fetchable:
        with ThreadPoolExecutor(max_workers=min(2, len(fetchable))) as executor:
            future_to_key = {
                executor.submit(crossref_fetcher, config, baseline): key
                for key, config, _previous, baseline in fetchable
                if baseline is not None
            }
            for future in as_completed(future_to_key):
                key = future_to_key[future]
                try:
                    probe_results[key] = (future.result(), None)
                except Exception as error:
                    probe_results[key] = (None, error)
        # A proxy or Crossref edge can drop the first concurrent connections.
        # Give only failed journals one quiet sequential second chance.
        for key, config, _previous, baseline in fetchable:
            _items, probe_error = probe_results.get(key, (None, None))
            if not probe_error or baseline is None:
                continue
            try:
                time.sleep(random.uniform(0.2, 0.7))
                probe_results[key] = (crossref_fetcher(config, baseline), None)
            except Exception as error:
                probe_results[key] = (None, error)

    for key, config, previous, baseline in prepared:
        previous_failures = int(previous.get("failure_count", 0))
        if not baseline:
            failure_count = previous_failures + 1
            entry = {
                **previous,
                "journal_id": config["id"],
                "status": "failed",
                "last_checked_at": checked_at,
                "failure_count": failure_count,
                "last_error": "last-known-good issue is missing",
            }
            failed.append(key)
        else:
            try:
                items, probe_error = probe_results.get(
                    key,
                    (None, RuntimeError("Crossref probe produced no result")),
                )
                if probe_error:
                    raise probe_error
                assert items is not None
                candidate = select_candidate(
                    items,
                    baseline,
                    publication_lead_months=_lead_months(config),
                )
                rss_dois: set[str] = set()
                if candidate and config.get("rss_url"):
                    try:
                        rss_dois = rss_fetcher(str(config["rss_url"]))
                    except Exception:
                        # RSS is corroborating evidence only; Crossref detection continues.
                        rss_dois = set()
                issue_signal: dict[str, Any] | None = None
                official_issue_match = False
                association_issue_match = False
                current_header_source = str(config.get("announcement_source", "")) in {
                    "oup_current_issue", "chicago_current_issue"
                }
                # Publisher access failures are not "publisher is unchanged".
                # Keep first-party *header* verification separate from Crossref
                # discovery and from official full-roster / reuse-rights gates.
                source_verification: dict[str, Any] | None = (
                    {
                        "status": "verification_blocked",
                        "checked_at": checked_at,
                        "source_url": str(config.get("announcement_url", "")),
                        "scope": "issue_header_only_not_full_roster",
                    }
                    if current_header_source else None
                )
                if config.get("announcement_source"):
                    try:
                        issue_signal = issue_signal_fetcher(config)
                        if source_verification is not None:
                            if (
                                _trusted_issue_signal(issue_signal)
                                and str((issue_signal or {}).get("source_kind", ""))
                                == "official_current_issue"
                                and str(issue_signal.get("volume", ""))
                                and str(issue_signal.get("issue", ""))
                                and str(issue_signal.get("publication_date", ""))
                            ):
                                source_verification["status"] = "issue_header_observed"
                                source_verification["publisher_issue_id"] = (
                                    f"{config['id']}-"
                                    f"{issue_signal['volume']}-{issue_signal['issue']}"
                                ).lower()
                            else:
                                source_verification["failure_class"] = "header_unavailable"
                        candidate = _first_party_issue_candidate(
                            baseline, candidate, issue_signal
                        )
                        if candidate:
                            issue_signal_matches = _issue_signal_matches_candidate(
                                candidate, issue_signal
                            )
                            signal_kind = str((issue_signal or {}).get("source_kind", ""))
                            official_issue_match = (
                                issue_signal_matches
                                and signal_kind in {"official_archive", "official_current_issue"}
                            )
                            association_issue_match = (
                                issue_signal_matches
                                and signal_kind == "association_announcement"
                            )
                    except Exception as error:
                        # Source blocking does not break Crossref discovery or
                        # manufacture official authority; preserve a *bounded*
                        # diagnostic (exception class only, never private data).
                        if source_verification is not None:
                            source_verification["failure_class"] = type(error).__name__
                            source_verification.update(_publisher_probe_failure_details(error))
                        issue_signal = None
                        official_issue_match = False
                        association_issue_match = False
                status, observation = evaluate_observation(
                    candidate,
                    baseline,
                    previous,
                    rss_dois=rss_dois,
                    official_issue_match=official_issue_match,
                    official_issue_kind=str((issue_signal or {}).get("source_kind") or "official_archive"),
                    association_issue_match=association_issue_match,
                )
                independent_announcement = _independent_issue_signal_announcement(
                    config["id"], baseline, candidate, issue_signal, checked_at
                )
                if independent_announcement:
                    signal_kind = str(independent_announcement["source_kind"])
                    if signal_kind not in observation["evidence"]:
                        observation["evidence"].append(signal_kind)
                previous_candidate = previous.get("candidate") or {}
                observed_candidate = observation.get("candidate") or {}
                same_deep_candidate = bool(
                    observed_candidate
                    and previous_candidate.get("fingerprint")
                    == observed_candidate.get("fingerprint")
                )
                entry = {
                    **previous,
                    **observation,
                    "journal_id": config["id"],
                    "status": status,
                    "last_checked_at": checked_at,
                    "current_fingerprint": issue_fingerprint(baseline),
                    "current_issue_id": baseline.get("issue_id", ""),
                    "failure_count": 0,
                    "deep_failure_count": (
                        int(previous.get("deep_failure_count", 0))
                        if same_deep_candidate
                        else 0
                    ),
                    "last_error": (
                        str(previous.get("last_error", ""))
                        if same_deep_candidate
                        else ""
                    ),
                    "next_deep_retry_at": (
                        str(previous.get("next_deep_retry_at", ""))
                        if same_deep_candidate
                        else ""
                    ),
                    # A volume-only metadata hint is diagnostic only and is
                    # deliberately not fed to evaluate_observation/deep update.
                    "volume_only_metadata_hint": volume_only_metadata_hint(
                        items, baseline, config, checked_at=checked_at
                    ),
                }
                if source_verification is not None:
                    entry["publisher_current_issue_signal"] = source_verification
                if independent_announcement:
                    entry["announcement"] = independent_announcement
                if "official_rss" in observation.get("evidence", []):
                    announcement = _official_rss_announcement(
                        config["id"],
                        candidate,
                        str(config.get("rss_url", "")),
                        checked_at,
                    )
                    if announcement:
                        entry["announcement"] = announcement
                if ("official_archive" in observation.get("evidence", [])
                        or "official_current_issue" in observation.get("evidence", [])):
                    announcement = _official_issue_signal_announcement(
                        config["id"],
                        candidate,
                        issue_signal,
                        checked_at,
                    )
                    if announcement:
                        entry["announcement"] = announcement
                if "association_announcement" in observation.get("evidence", []):
                    announcement = _association_issue_signal_announcement(
                        config["id"],
                        candidate,
                        issue_signal,
                        checked_at,
                    )
                    if announcement:
                        entry["announcement"] = announcement
                _stamp_authority_observation(entry, previous)
                if _awaiting_status(previous, same_deep_candidate):
                    # A light probe re-confirming the same Crossref candidate
                    # does not change the fact that we are still waiting for
                    # the official publisher roster.
                    entry["status"] = "awaiting_official"
                if status == "confirmed":
                    confirmed.append(key)
                elif status == "candidate":
                    pending.append(key)
                else:
                    unchanged.append(key)
                if previous_failures >= ALERT_THRESHOLD:
                    recovered.append(key)
                if (
                    int(previous.get("deep_failure_count", 0)) >= ALERT_THRESHOLD
                    and not same_deep_candidate
                    and key not in recovered
                ):
                    recovered.append(key)
            except Exception as error:
                failure_count = previous_failures + 1
                entry = {
                    **previous,
                    "journal_id": config["id"],
                    "status": "failed",
                    "last_checked_at": checked_at,
                    "failure_count": failure_count,
                    "last_error": f"{type(error).__name__}: {error}",
                }
                failed.append(key)
        if (
            int(entry.get("failure_count", 0)) == ALERT_THRESHOLD
            and previous_failures < ALERT_THRESHOLD
        ):
            newly_alerting.append(key)
        next_entries[key] = entry

    next_state = {
        "schema_version": "1.0",
        "updated_at": checked_at,
        "journals": next_entries,
    }
    result = {
        "schema_version": "1.0",
        "checked_at": checked_at,
        "confirmed_journals": confirmed,
        "pending_journals": pending,
        "unchanged_journals": unchanged,
        "failed_journals": failed,
        "alerts": {
            "newly_alerting": newly_alerting,
            "recovered": recovered,
        },
    }
    return next_state, result


def _is_awaiting_official(error_text: str) -> bool:
    """A Crossref-confirmed candidate whose publisher roster is not live yet.

    The architecture refuses to publish provisional Crossref rosters, so the
    deep update correctly waits for the official issue page. This is not an
    operational failure: the journal is simply awaiting publisher
    confirmation.
    """

    return (
        "provisional Crossref roster requires official confirmation"
        in error_text
    )


def _is_awaiting_upstream(error_text: str) -> bool:
    """An upstream/source or enrichment gap that is not an operational failure.

    The deep update is blocked because the authoritative source is not yet
    ready (source lag / publication-ready authority) or because the source
    article metadata (e.g. an English abstract) is not yet available for a
    just-published item. Existing monitored data is preserved
    (``preserved_previous``); the journal is waiting on upstream/source
    readiness, not failing the product. This mirrors ``_is_awaiting_official``.
    """

    if not error_text:
        return False
    if "provisional Crossref roster requires official confirmation" in error_text:
        return True
    return any(
        marker in error_text
        for marker in (
            "SourceLagError:",
            "abstract_en_incomplete",
            "missing abstracts",
            "source authority is not publication-ready",
            "RePEc candidate is outside the configured publication horizon",
        )
    )


def _awaiting_backoff_hours(awaiting_count: int) -> int:
    """Exponential backoff for publisher confirmation, capped at 24 hours."""

    return min(2 ** max(0, int(awaiting_count) - 1), AWAITING_OFFICIAL_RETRY_CAP_HOURS)


def _awaiting_status(previous: dict[str, Any], same_deep_candidate: bool) -> bool:
    """Keep an awaiting_official journal awaiting while its candidate is stable."""

    return (
        previous.get("status") == "awaiting_official"
        and bool(same_deep_candidate)
    )


def run_deep_updates(
    confirmed: list[str],
    state: dict[str, Any],
    result: dict[str, Any],
    *,
    translate: bool,
    force_journals: set[str] | None = None,
) -> int:
    update_results: list[dict[str, Any]] = []
    failure_total = 0
    forced = force_journals or set()
    for key in confirmed:
        entry = state["journals"][key]
        candidate = entry.get("candidate") or {}
        hold = rights_hold_reason({"journal_id": key, "volume": candidate.get("volume")})
        if hold and candidate:
            # Do not clear existing numeric debt or treat a withheld issue as recovered.
            entry["last_error"] = hold
            entry["status"] = "rights_review_pending"
            entry["numeric_translation_debt_dois"] = list(DEBT.get(key.casefold(), ()))
            update_results.append({"journal": key, "result": "rights_review_pending", "error": hold})
            continue
        # These accepted B8 titles publish only independently reviewed
        # metadata-first projections. A Crossref candidate is a discovery
        # signal, NOT a per-DOI reuse grant or an accepted ordered TOC.
        # Never spend translation calls or stage new public text for such a
        # candidate through the legacy full-content updater.
        if key.casefold() in METADATA_B8_IDS and entry.get("candidate"):
            accepted = read_json(
                CURRENT_ISSUE_ROOT / key.casefold() / "issues" / "current.json"
            ) or {}
            if (
                accepted.get("journal_id") != key.casefold()
                or accepted.get("public_mode") != B8_PUBLIC_MODE
                or accepted.get("publication_state") != "ready"
                or (accepted.get("public_content") or {}).get("mode") != B8_PUBLIC_MODE
            ):
                # Missing/invalid accepted release must stay a hard failure;
                # it is not a pretext for suppressing a real safety problem.
                entry["status"] = "rights_contract_invalid"
                entry["last_error"] = "B8 accepted metadata projection missing or invalid"
                entry["deep_failure_count"] = max(
                    ALERT_THRESHOLD, int(entry.get("deep_failure_count", 0))
                )
                failure_total += 1
                update_results.append({
                    "journal": key,
                    "result": "rights_contract_invalid",
                    "error": entry["last_error"],
                })
                continue
            old_failures = int(entry.get("deep_failure_count", 0))
            if old_failures >= ALERT_THRESHOLD and key not in result["alerts"]["recovered"]:
                result["alerts"]["recovered"].append(key)
            candidate_fingerprint = str(entry["candidate"].get("fingerprint", ""))
            if entry.get("awaiting_rights_candidate_fingerprint") != candidate_fingerprint:
                entry["awaiting_rights_since"] = now_iso()
            entry.update({
                "status": "rights_review_pending",
                "last_error": "B8_NEW_ISSUE_SOURCE_AND_PER_DOI_RIGHTS_REVIEW_REQUIRED",
                "deep_failure_count": 0,
                "failure_count": 0,
                "next_deep_retry_at": "",
                "awaiting_rights_candidate_fingerprint": candidate_fingerprint,
                "awaiting_official_count": 0,
                "awaiting_official_since": "",
            })
            update_results.append({
                "journal": key,
                "result": "rights_review_pending",
                "error": entry["last_error"],
            })
            continue
        next_retry_text = str(entry.get("next_deep_retry_at", ""))
        if next_retry_text and key not in forced:
            try:
                next_retry = datetime.fromisoformat(next_retry_text)
            except ValueError:
                next_retry = datetime.min.replace(tzinfo=timezone.utc)
            if next_retry > datetime.now(timezone.utc):
                update_results.append(
                    {
                        "journal": key,
                        "result": "deferred",
                        "error": "",
                        "next_retry_at": next_retry_text,
                    }
                )
                continue
        candidate = entry.get("candidate") or {}
        command = [
            sys.executable,
            str(ROOT / "scripts" / "update_journals.py"),
            "--journal",
            key,
        ]
        if candidate.get("volume"):
            command.extend(["--expected-volume", str(candidate["volume"])])
        if candidate.get("issue"):
            command.extend(["--expected-issue", str(candidate["issue"])])
        if translate:
            command.append("--translate")
        completed = subprocess.run(command, cwd=ROOT, check=False)
        report = read_json(ROOT / "output" / "journal-update-report.json") or {}
        item = (report.get("results") or [{}])[0]
        success = completed.returncode == 0 and item.get("result") == "updated"
        if success:
            if (
                int(entry.get("deep_failure_count", 0)) >= ALERT_THRESHOLD
                and key not in result["alerts"]["recovered"]
            ):
                result["alerts"]["recovered"].append(key)
            ready_issue_id = str(entry.get("authority_observed_issue_id", "")).strip()
            if (
                ready_issue_id
                and str(entry.get("canonical_ready_issue_id", "")).strip()
                != ready_issue_id
            ):
                entry["canonical_ready_issue_id"] = ready_issue_id
                entry["canonical_ready_at"] = now_iso()
            entry.update(
                {
                    "status": "updated",
                    "candidate": None,
                    "candidate_seen_count": 0,
                    "failure_count": 0,
                    "deep_failure_count": 0,
                    "awaiting_official_count": 0,
                    "awaiting_official_since": "",
                    "last_error": "",
                    "last_deep_update_at": now_iso(),
                    "last_deep_attempt_at": now_iso(),
                    "next_deep_retry_at": "",
                }
            )
        else:
            previous_failures = int(entry.get("deep_failure_count", 0))
            error_text = str(
                item.get("error")
                or f"deep update exited {completed.returncode}"
            )
            source_lag = "SourceLagError:" in error_text
            entitlement_blocked = "elsevier_insttoken_required" in error_text
            translation_only = "translation incomplete:" in error_text
            awaiting_official = _is_awaiting_official(error_text)
            if awaiting_official:
                awaiting_count = int(entry.get("awaiting_official_count", 0)) + 1
                since_text = str(entry.get("awaiting_official_since") or "")
                try:
                    since_dt = (
                        datetime.fromisoformat(since_text)
                        if since_text
                        else datetime.now(timezone.utc)
                    )
                except ValueError:
                    since_dt = datetime.now(timezone.utc)
                escalated = (datetime.now(timezone.utc) - since_dt) > timedelta(
                    days=AWAITING_OFFICIAL_ESCALATION_DAYS
                )
                entry["awaiting_official_count"] = awaiting_count
                entry["awaiting_official_since"] = since_text or now_iso()
                if not escalated:
                    backoff_hours = _awaiting_backoff_hours(awaiting_count)
                    entry.update(
                        {
                            "status": "awaiting_official",
                            "last_error": error_text,
                            "last_deep_attempt_at": now_iso(),
                            "next_deep_retry_at": (
                                datetime.now(timezone.utc)
                                + timedelta(hours=backoff_hours)
                            ).replace(microsecond=0).isoformat(),
                        }
                    )
                    update_results.append(
                        {
                            "journal": key,
                            "result": "awaiting_official",
                            "error": error_text,
                        }
                    )
                    continue
            retry_hours = (
                ENTITLEMENT_RETRY_HOURS
                if entitlement_blocked
                else TRANSLATION_RETRY_HOURS
                if translation_only
                else DEEP_RETRY_HOURS
            )
            next_retry = datetime.now(timezone.utc) + timedelta(
                hours=retry_hours
            )
            entry.update(
                {
                    "status": (
                        "source_lag"
                        if source_lag
                        else "entitlement_blocked"
                        if entitlement_blocked
                        else "translation_pending"
                        if translation_only
                        else "update_failed"
                    ),
                    "deep_failure_count": previous_failures + 1,
                    "last_error": error_text,
                    "last_deep_attempt_at": now_iso(),
                    "next_deep_retry_at": next_retry.replace(
                        microsecond=0
                    ).isoformat(),
                }
            )
            if (
                entry["deep_failure_count"] == ALERT_THRESHOLD
                and key not in result["alerts"]["newly_alerting"]
            ):
                result["alerts"]["newly_alerting"].append(key)
            failure_total += 1
        update_results.append(
            {
                "journal": key,
                "result": (
                    "updated"
                    if success
                    else (
                        "source_lag"
                        if source_lag
                        else "entitlement_blocked"
                        if entitlement_blocked
                        else "translation_pending"
                        if translation_only
                        else "preserved_previous"
                    )
                ),
                "error": "" if success else entry["last_error"],
            }
        )
    result["deep_updates"] = update_results
    return failure_total


def public_status(
    state: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, Any]:
    entries = state.get("journals", {})
    volume_only_hints = {
        key: entry["volume_only_metadata_hint"]
        for key, entry in entries.items()
        if isinstance(entry.get("volume_only_metadata_hint"), dict)
        and entry["volume_only_metadata_hint"].get("checked_at")
        == entry.get("last_checked_at")
        and entry.get("status") != "failed"
    }
    awaiting_official = [
        key
        for key, entry in entries.items()
        if (
            int(entry.get("awaiting_official_count", 0)) > 0
            and _is_awaiting_official(str(entry.get("last_error", "")))
        )
        or _is_awaiting_upstream(str(entry.get("last_error", "")))
    ]
    awaiting_set = set(awaiting_official)
    pending_rights = [
        key for key, entry in entries.items()
        if entry.get("status") == "rights_review_pending"
    ]
    rights_set = set(pending_rights)
    # A light probe can restamp a still-failing candidate as "confirmed"
    # while preserving its previous deep_failure_count/last_error. Count
    # unresolved deep publication debt across that transition; an accepted
    # update clears the candidate, count and error together.
    update_failed = [
        key for key, entry in entries.items()
        if entry.get("status") == "update_failed"
        or (
            isinstance(entry.get("candidate"), dict)
            and bool(entry["candidate"])
            and int(entry.get("deep_failure_count", 0) or 0) > 0
            and bool(entry.get("last_error"))
        )
    ]
    # Candidate publication_date is its *labelled issue month*, not proof
    # that an issue is publisher-current or licensed. Surface future-labelled
    # candidates independently so update debt is not mistaken for overdue
    # publisher coverage. Use the producer's observation date, not the
    # machine's clock or any synthetic publisher-observed timestamp.
    future_dated_candidates: list[str] = []
    checked_at_text = str(state.get("updated_at") or "")
    try:
        checked_at = datetime.fromisoformat(
            checked_at_text.replace("Z", "+00:00")
        )
        checked_day = (
            checked_at.astimezone(timezone.utc).date()
            if checked_at.tzinfo is not None
            else None
        )
    except ValueError:
        checked_day = None
    if checked_day is not None:
        for key, entry in entries.items():
            candidate = entry.get("candidate")
            if not isinstance(candidate, dict):
                continue
            publication_date = str(candidate.get("publication_date") or "")
            try:
                label_day = date.fromisoformat(publication_date)
            except ValueError:
                continue
            if label_day > checked_day:
                future_dated_candidates.append(key)
    future_dated_update_failed = [
        key for key in update_failed if key in set(future_dated_candidates)
    ]
    alerting = [
        key
        for key, entry in entries.items()
        if key not in awaiting_set
        and key not in rights_set
        and (
            int(entry.get("failure_count", 0)) >= ALERT_THRESHOLD
            or int(entry.get("deep_failure_count", 0)) >= ALERT_THRESHOLD
        )
    ]
    warnings = [
        key
        for key, entry in entries.items()
        if key not in awaiting_set
        and (
            int(entry.get("failure_count", 0)) > 0
            or int(entry.get("deep_failure_count", 0)) > 0
        )
        and key not in alerting
    ]
    return {
        "schema_version": "1.0",
        "updated_at": state.get("updated_at", now_iso()),
        "status": "degraded" if alerting else "healthy",
        "schedule": "every_two_hours",
        "summary": {
            "configured_journals": len(entries),
            "unchanged": len(result.get("unchanged_journals", [])),
            "candidates": len(result.get("pending_journals", [])),
            "confirmed_updates": len(result.get("confirmed_journals", [])),
            "warnings": len(warnings),
            "awaiting_official": len(awaiting_official),
            "rights_review_pending": len(pending_rights),
            "update_failed": len(update_failed),
            "future_dated_candidates": len(future_dated_candidates),
            "future_dated_update_failed": len(future_dated_update_failed),
            "publisher_issue_signal_blocked": sum(
                entry.get("publisher_current_issue_signal", {}).get("status")
                == "verification_blocked"
                for entry in entries.values()
            ),
            "volume_only_metadata_hint_journals": len(volume_only_hints),
            "failed": len(alerting),
        },
        "warning_journals": warnings,
        "failed_journals": alerting,
        "awaiting_official_journals": awaiting_official,
        "rights_review_pending_journals": pending_rights,
        "update_failed_journals": update_failed,
        "future_dated_candidate_journals": future_dated_candidates,
        "future_dated_update_failed_journals": future_dated_update_failed,
        "publisher_current_issue_signals": {
            key: entry["publisher_current_issue_signal"]
            for key, entry in entries.items()
            if isinstance(entry.get("publisher_current_issue_signal"), dict)
        },
        "volume_only_metadata_hints": volume_only_hints,
        "last_successful_checks": {
            key: entry.get("last_checked_at", "")
            for key, entry in entries.items()
            if not entry.get("last_error")
        },
        "lifecycle": {
            key: {
                field: entry.get(field, "")
                for field in (
                    "authority_observed_issue_id",
                    "authority_observed_at",
                    "canonical_ready_issue_id",
                    "canonical_ready_at",
                )
                if entry.get(field)
            }
            for key, entry in entries.items()
            if any(
                entry.get(field)
                for field in (
                    "authority_observed_issue_id",
                    "authority_observed_at",
                    "canonical_ready_issue_id",
                    "canonical_ready_at",
                )
            )
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Detect journal changes cheaply, then deep-update only confirmed journals."
    )
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE_PATH)
    parser.add_argument("--result", type=Path, default=DEFAULT_RESULT_PATH)
    parser.add_argument(
        "--public-status", type=Path, default=DEFAULT_PUBLIC_STATUS_PATH
    )
    parser.add_argument("--run-updates", action="store_true")
    parser.add_argument("--translate", action="store_true")
    parser.add_argument(
        "--force-deep-journal",
        action="append",
        default=[],
        metavar="JOURNAL",
        help=(
            "Bypass the stored deep retry window for this journal key on an "
            "explicit update run. Repeat for multiple journals."
        ),
    )
    parser.add_argument(
        "--strict",
        action="store_true",
        help="Return a failing exit code when a deep update cannot replace the baseline.",
    )
    args = parser.parse_args()

    config = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))["journals"]
    force_journals = {
        str(key).strip().upper()
        for key in args.force_deep_journal
        if str(key).strip()
    }
    unknown_force_journals = sorted(force_journals - set(config))
    if unknown_force_journals:
        parser.error(
            "unknown --force-deep-journal key(s): "
            + ", ".join(unknown_force_journals)
        )
    if force_journals and not args.run_updates:
        parser.error("--force-deep-journal requires --run-updates")
    state = read_json(args.state) or {
        "schema_version": "1.0",
        "journals": {},
    }
    next_state, result = detect_all(config, state)
    deep_failures = 0
    if args.run_updates:
        deep_failures = run_deep_updates(
            result["confirmed_journals"],
            next_state,
            result,
            translate=args.translate,
            force_journals=force_journals,
        )
    write_json(args.state, next_state)
    write_json(args.result, result)
    write_json(args.public_status, public_status(next_state, result))
    print(json.dumps(result, ensure_ascii=False))
    return 1 if args.strict and deep_failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
