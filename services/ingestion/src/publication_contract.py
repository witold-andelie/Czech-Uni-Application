"""Validation contract for immutable public catalogue snapshots.

The validator recalculates structural and business invariants from snapshot
files. A manifest flag or a plausible record count is never accepted as proof
that a snapshot is publishable.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, Iterable
from urllib.parse import urlsplit
import urllib.parse

from engine.urls import official_detail_allowed
from publication_rules import (
    FACT_NORMALIZATION_VERSION,
    JOB_FACT_VERSIONS,
    UNAPPROVED_PUBLICATION,
    UNAPPROVED_TRANSLATION,
    offering_fact_hash,
    rendered_offering_windows,
    review_job_fact_hash,
    reviewer_role,
    rule,
    translation_content_hash,
    valid_calendar_date,
    validate_cscse_reference,
    validate_salary,
    validate_window,
    window_signature,
)

ROOT = Path(__file__).resolve().parents[3]
POLICY_PATH = ROOT / "config" / "publication-policy.json"

VERSION_RE = re.compile(r"^v\d{4}-\d{2}-\d{2}\.\d+$")
SHA256_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
LANGUAGE_RE = re.compile(r"^[a-z]{2,3}(?:-[A-Za-z0-9]{2,8})*$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
# Counts introduced after a snapshot was published stay optional for that
# snapshot: every declared count must still match the validator's own
# recomputation, and no manifest may declare a count nobody recomputes.
OPTIONAL_MANIFEST_COUNT_KEYS = {"linkedInventoryOfferings"}
LEGACY_GENERIC_LISTING_JOBS = {("v2026-09-17.1", "job-cuni-d3s-postdoc")}


def load_policy(path: Path = POLICY_PATH) -> dict[str, Any]:
    policy = json.loads(path.read_text(encoding="utf-8"))
    if policy.get("schemaVersion") != 1:
        raise ValueError("Unsupported publication policy schemaVersion")
    required = policy.get("requiredFiles")
    if not isinstance(required, list) or not required:
        raise ValueError("Publication policy requiredFiles must be a non-empty list")
    for rel in required:
        if not isinstance(rel, str) or not safe_relative_path(rel):
            raise ValueError(f"Unsafe publication-policy path: {rel!r}")
    return policy


@dataclass(frozen=True)
class ValidationResult:
    errors: list[str]
    counts: dict[str, int]

    @property
    def passed(self) -> bool:
        return not self.errors


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(65536):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def sha256_text(value: str) -> str:
    return f"sha256:{hashlib.sha256(value.encode('utf-8')).hexdigest()}"


def safe_relative_path(value: str) -> bool:
    if not value or "\\" in value:
        return False
    path = PurePosixPath(value)
    return not path.is_absolute() and all(part not in {"", ".", ".."} for part in path.parts)


POLICY = load_policy()
REQUIRED_FILES: tuple[str, ...] = tuple(POLICY["requiredFiles"])
LOCALES: tuple[str, ...] = tuple(POLICY["locales"])


def snapshot_file(root: Path, relative: str) -> Path:
    if not safe_relative_path(relative):
        raise ValueError(f"Unsafe snapshot path: {relative!r}")
    resolved_root = root.resolve()
    target = (root / PurePosixPath(relative)).resolve()
    if target != resolved_root and resolved_root not in target.parents:
        raise ValueError(f"Snapshot path escapes root: {relative!r}")
    return target


def valid_web_url(value: Any, *, https_only: bool = False) -> bool:
    if not isinstance(value, str) or not value.strip():
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    schemes = {"https"} if https_only else {"http", "https"}
    return (
        parsed.scheme.lower() in schemes
        and bool(parsed.hostname)
        and parsed.username is None
        and parsed.password is None
    )


def valid_iso_datetime(value: Any) -> bool:
    if not isinstance(value, str) or not value:
        return False
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
        return True
    except ValueError:
        return False


def _load_object(root: Path, relative: str, errors: list[str]) -> dict[str, Any] | None:
    try:
        target = snapshot_file(root, relative)
    except ValueError as exc:
        errors.append(str(exc))
        return None
    if not target.is_file():
        errors.append(f"Missing required file: {relative}")
        return None
    if target.stat().st_size == 0:
        errors.append(f"Required file is empty: {relative}")
        return None
    try:
        value = json.loads(target.read_text(encoding="utf-8"))
    except Exception as exc:
        errors.append(f"Invalid JSON in {relative}: {exc}")
        return None
    if not isinstance(value, dict):
        errors.append(f"Top-level JSON must be an object: {relative}")
        return None
    return value


def _unique_ids(items: Any, label: str, errors: list[str], *, key: str = "id") -> set[str]:
    if not isinstance(items, list):
        errors.append(f"{label} must be an array")
        return set()
    result: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"{label}[{index}] must be an object")
            continue
        ident = item.get(key)
        if not isinstance(ident, str) or not ident or not SAFE_ID_RE.fullmatch(ident):
            errors.append(f"{label}[{index}].{key} is missing or unsafe")
            continue
        if ident in result:
            errors.append(f"Duplicate {label} {key}: {ident}")
        result.add(ident)
    return result


def _localized(value: Any, label: str, errors: list[str]) -> None:
    if not isinstance(value, dict):
        errors.append(f"{label} must contain zh-CN, en and cs")
        return
    for locale in LOCALES:
        text = value.get(locale)
        if not isinstance(text, str) or not text.strip():
            errors.append(f"{label}.{locale} must be non-empty")


def _urls(item: dict[str, Any], fields: Iterable[str], label: str, errors: list[str], *, https_only: bool = False) -> None:
    for field in fields:
        value = item.get(field)
        if value is not None and not valid_web_url(value, https_only=https_only):
            errors.append(rule("URL_INVALID", f"{label}.{field} is not an allowed web URL"))


def _require_url(
    item: dict[str, Any],
    field: str,
    label: str,
    errors: list[str],
    code: str,
    *,
    https_only: bool = False,
) -> None:
    value = item.get(field)
    if value is None or value == "":
        errors.append(rule(code, f"{label}.{field} is required"))
    elif not valid_web_url(value, https_only=https_only):
        errors.append(rule("URL_INVALID", f"{label}.{field} is not an allowed web URL"))


def _validate_baseline(data: dict[str, Any], errors: list[str]) -> set[str]:
    institutions = data.get("institutions")
    ids = _unique_ids(institutions, "institutions", errors)
    if not ids:
        errors.append("Institution baseline must not be empty")
        return ids
    for item in institutions if isinstance(institutions, list) else []:
        if not isinstance(item, dict) or item.get("id") not in ids:
            continue
        ident = item["id"]
        if not isinstance(item.get("officialName"), str) or not item["officialName"].strip():
            errors.append(f"institution {ident} has no officialName")
        if item.get("ownership") not in {"public", "private", "state", "unknown"}:
            errors.append(f"institution {ident} has invalid ownership")
        _urls(item, ("officialUrl", "officialUrlSource"), f"institution {ident}", errors)
        source = item.get("source")
        if not isinstance(source, dict) or not valid_web_url(source.get("registryUrl")):
            errors.append(f"institution {ident} has no official registry evidence URL")
        validate_cscse_reference(item, ident, errors)
    return ids


def _validate_portals(data: dict[str, Any], institution_ids: set[str], errors: list[str]) -> int:
    rows = data.get("institutions")
    ids = _unique_ids(rows, "apply portals", errors, key="institutionId")
    missing = institution_ids - ids
    unknown = ids - institution_ids
    if missing:
        errors.append(f"Apply portals missing institutions: {sorted(missing)}")
    if unknown:
        errors.append(f"Apply portals reference unknown institutions: {sorted(unknown)}")
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("institutionId") not in ids:
            continue
        ident = row["institutionId"]
        if row.get("kind") not in {"e_application", "admissions_info", "missing"}:
            errors.append(f"apply portal {ident} has invalid kind")
        _urls(row, ("officialUrl", "applyUrl", "applyUrlEn", "admissionsUrl", "admissionsUrlEn"), f"apply portal {ident}", errors)
        if row.get("kind") == "e_application" and not valid_web_url(row.get("applyUrl")):
            errors.append(f"apply portal {ident} is e_application without an allowed applyUrl")
    return len(ids)


def _validate_inventory(
    data: dict[str, Any],
    institution_ids: set[str],
    baseline: dict[str, Any] | None,
    errors: list[str],
) -> tuple[int, int, int]:
    schools = data.get("schools")
    school_ids = _unique_ids(schools, "inventory schools", errors)
    unknown = school_ids - institution_ids
    if unknown:
        errors.append(f"Inventory references unknown institutions: {sorted(unknown)}")
    row_ids: set[str] = set()
    rows_by_school: dict[str, set[str]] = {}
    total = 0
    for school in schools if isinstance(schools, list) else []:
        if not isinstance(school, dict):
            continue
        rows = school.get("rows")
        if not isinstance(rows, list):
            errors.append(f"inventory school {school.get('id')} rows must be an array")
            continue
        rows_by_school[str(school.get("id"))] = set()
        for index, row in enumerate(rows):
            total += 1
            label = f"inventory {school.get('id')} row {index}"
            if not isinstance(row, list) or len(row) != 7:
                errors.append(f"{label} must contain exactly 7 fields")
                continue
            ident, title, degree, _faculty, _years, language, _isced = row
            if not isinstance(ident, str) or not SAFE_ID_RE.fullmatch(ident):
                errors.append(f"{label} has an unsafe id")
            elif ident in row_ids:
                errors.append(f"Duplicate inventory row id: {ident}")
            else:
                row_ids.add(ident)
                rows_by_school[str(school.get("id"))].add(ident)
            if not isinstance(title, str) or not title.strip():
                errors.append(f"{label} has an empty title")
            if degree not in {"b", "m", "d", "o", "u"}:
                errors.append(f"{label} has invalid degree code")
            if not isinstance(language, str) or not LANGUAGE_RE.fullmatch(language):
                errors.append(f"{label} has invalid teaching language")
    declared = data.get("counts")
    if not isinstance(declared, dict) or declared.get("schools") != len(school_ids) or declared.get("programmes") != total:
        errors.append("Inventory embedded counts do not match actual records")
    linked = _validate_programme_links(data, school_ids, rows_by_school, declared, baseline, errors)
    _validate_programme_details(data, rows_by_school, errors)
    if not school_ids or total == 0:
        errors.append("Inventory must contain at least one school and one record")
    return len(school_ids), total, linked


def _registrable_host(value: Any) -> str:
    """Registrable domain of an https URL, mirroring the resolver's own rule."""
    if not isinstance(value, str) or not value.strip():
        return ""
    parsed = urllib.parse.urlsplit(value.strip())
    if parsed.scheme != "https" or parsed.username or parsed.password:
        return ""
    host = (parsed.hostname or "").casefold()
    labels = [label for label in host.split(".") if label]
    return ".".join(labels[-2:]) if len(labels) > 2 else ".".join(labels)


STUDYIN_PATH_RE = re.compile(r"^[a-z0-9-]+/[a-z0-9-]+$")


def _validate_programme_details(data: dict[str, Any], rows_by_school: dict[str, set[str]], errors: list[str]) -> None:
    """studyin.gov.cz facts sit beside existing rows in a fixed six-field shape."""
    if "programmeDetails" not in data:
        return
    raw = data.get("programmeDetails")
    if not isinstance(raw, dict):
        errors.append(rule("PROGRAMME_DETAIL_INVALID", "Inventory programmeDetails must be an object keyed by row id"))
        return
    rows = set().union(*rows_by_school.values()) if rows_by_school else set()
    for ident, entry in raw.items():
        if ident not in rows:
            errors.append(rule("PROGRAMME_DETAIL_INVALID", f"Inventory programme detail {ident!r} has no matching row"))
            continue
        if not isinstance(entry, list) or len(entry) != 6:
            errors.append(rule("PROGRAMME_DETAIL_INVALID", f"Inventory programme detail {ident} must have six fields"))
            continue
        city, forms, credits, amount, currency, path = entry
        problems = [
            city is not None and not (isinstance(city, str) and city.strip()),
            forms is not None and not (isinstance(forms, str) and re.fullmatch(r"[fcd]+", forms)),
            credits is not None and not (isinstance(credits, int) and not isinstance(credits, bool) and credits > 0),
            amount is not None and not (isinstance(amount, (int, float)) and not isinstance(amount, bool) and amount > 0),
            (amount is None) != (currency is None),
            currency is not None and not (isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency)),
            not (isinstance(path, str) and STUDYIN_PATH_RE.fullmatch(path)),
        ]
        if any(problems):
            errors.append(rule("PROGRAMME_DETAIL_INVALID", f"Inventory programme detail {ident} has an invalid field"))
    counts = data.get("counts") if isinstance(data.get("counts"), dict) else {}
    if counts.get("programmesWithDetails") != len(raw):
        errors.append(
            rule(
                "PROGRAMME_DETAIL_COUNT_MISMATCH",
                f"Inventory counts.programmesWithDetails {counts.get('programmesWithDetails')} does not match {len(raw)} details",
            )
        )


def _validate_programme_links(
    data: dict[str, Any],
    school_ids: set[str],
    rows_by_school: dict[str, set[str]],
    declared: Any,
    baseline: dict[str, Any] | None,
    errors: list[str],
) -> int:
    """School-owned programme pages must exist as rows, be https, and stay on the school's own domain.

    This is the anti-fabrication gate for the "specific programme page" feature:
    a published link that points at another organisation, or at a row this
    inventory does not have, is a fabricated target and must block publication.
    """
    # Imported here so the resolver stays the single definition of which domains
    # a school's own programme pages may live on.
    from resolve_programme_links import domains_for_institutions

    raw = data.get("programmeLinks", {})
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        errors.append(rule("PROGRAMME_LINK_INVALID", "Inventory programmeLinks must be an object keyed by row id"))
        return 0
    if "programmeLinks" not in data:
        # A build made without the school programme page index carries no links
        # and no count; that is a complete, publishable state, not an error.
        return 0
    institution_hosts = domains_for_institutions((baseline or {}).get("institutions") or [])
    linked = 0
    for ident, entry in raw.items():
        if not isinstance(ident, str) or not SAFE_ID_RE.fullmatch(ident):
            errors.append(rule("PROGRAMME_LINK_INVALID", f"Inventory programme link id {ident!r} is not a safe id"))
            continue
        owner = next((school_id for school_id, row_ids in rows_by_school.items() if ident in row_ids), None)
        if owner is None:
            errors.append(rule("PROGRAMME_LINK_INVALID", f"Inventory programme link {ident} has no matching row"))
            continue
        if not isinstance(entry, dict):
            errors.append(rule("PROGRAMME_LINK_INVALID", f"Inventory programme link {ident} must be an object"))
            continue
        url = entry.get("url")
        if not valid_web_url(url, https_only=True):
            errors.append(rule("PROGRAMME_LINK_INVALID", f"Inventory programme link {ident} has an invalid https url"))
            continue
        if entry.get("kind") != "school_programme_page":
            errors.append(rule("PROGRAMME_LINK_INVALID", f"Inventory programme link {ident} has an unexpected kind"))
            continue
        host = _registrable_host(url)
        if host not in institution_hosts.get(owner, set()):
            errors.append(
                rule(
                    "PROGRAMME_LINK_FOREIGN_DOMAIN",
                    f"Inventory programme link {ident} points outside {owner} domains: {url}",
                )
            )
            continue
        if entry.get("reachability") not in {"verified", "unverified", "access_control", "http_200_title_not_confirmed"}:
            errors.append(rule("PROGRAMME_LINK_INVALID", f"Inventory programme link {ident} has an unknown reachability"))
            continue
        linked += 1
    if isinstance(declared, dict) and declared.get("linkedProgrammes") != linked:
        errors.append(
            rule(
                "PROGRAMME_LINK_COUNT_MISMATCH",
                f"Inventory counts.linkedProgrammes {declared.get('linkedProgrammes')!r} does not match {linked} links",
            )
        )
    return linked


def _validate_tracer(data: dict[str, Any], name: str, institution_ids: set[str], errors: list[str]) -> tuple[set[str], set[str]]:
    institution_id = data.get("institutionId")
    if institution_id not in institution_ids:
        errors.append(f"{name} references unknown institution {institution_id!r}")
    offerings = data.get("offerings")
    offering_ids = _unique_ids(offerings, f"{name} offerings", errors)
    if not offering_ids:
        errors.append(f"{name} must contain at least one offering")
    for item in offerings if isinstance(offerings, list) else []:
        if not isinstance(item, dict) or item.get("id") not in offering_ids:
            continue
        ident = item["id"]
        if item.get("institutionId") != institution_id:
            errors.append(f"{name} offering {ident} has mismatched institutionId")
        _localized(item.get("title"), f"{name} offering {ident}.title", errors)
        languages = item.get("teachingLanguages")
        if not isinstance(languages, list) or not languages or any(not isinstance(lang, str) or not LANGUAGE_RE.fullmatch(lang) for lang in languages):
            errors.append(f"{name} offering {ident} has invalid teachingLanguages")
        _urls(item, ("applicationUrl", "languageEvidenceUrl"), f"{name} offering {ident}", errors)
        publication_status = item.get("publicationStatus")
        translation_status = item.get("translationStatus")
        if publication_status != "approved" or translation_status != "verified" or publication_status in UNAPPROVED_PUBLICATION or translation_status in UNAPPROVED_TRANSLATION:
            errors.append(rule("TRACER_NOT_APPROVED", f"{name} offering {ident} is not approved for publication"))
    evidence = data.get("evidence")
    evidence_ids = _unique_ids(evidence, f"{name} evidence", errors)
    for item in evidence if isinstance(evidence, list) else []:
        if isinstance(item, dict) and item.get("id") in evidence_ids:
            _require_url(item, "url", f"{name} evidence {item['id']}", errors, "URL_REQUIRED_EVIDENCE")
    windows = data.get("windows")
    window_ids = _unique_ids(windows, f"{name} windows", errors)
    top_level_by_id: dict[str, dict[str, Any]] = {}
    for item in windows if isinstance(windows, list) else []:
        if not isinstance(item, dict) or item.get("id") not in window_ids:
            continue
        ident = item["id"]
        top_level_by_id[ident] = item
        validate_window(
            item,
            f"{name} window",
            errors,
            owner_ids=offering_ids,
            evidence_ids=evidence_ids,
            expected_owner_type="offering",
        )
        _urls(item, ("applicationUrl",), f"{name} window {ident}", errors)
    for item in offerings if isinstance(offerings, list) else []:
        if not isinstance(item, dict) or item.get("id") not in offering_ids:
            continue
        ident = item["id"]
        rendered = rendered_offering_windows(item)
        for nested in rendered:
            validate_window(
                nested,
                f"{name} nested window",
                errors,
                owner_ids={ident},
                evidence_ids=evidence_ids,
                expected_owner_type="offering",
            )
            _urls(nested, ("applicationUrl",), f"{name} nested window {nested.get('id')}", errors)
            nested_id = nested.get("id")
            if isinstance(nested_id, str) and nested_id in top_level_by_id:
                if window_signature(nested) != window_signature(top_level_by_id[nested_id]):
                    errors.append(rule("TRACER_WINDOW_MISMATCH", f"{name} offering {ident} nested window {nested_id} does not match the top-level window"))
        titles = item.get("title") if isinstance(item.get("title"), dict) else {}
        owned = [row for row in (windows if isinstance(windows, list) else []) if isinstance(row, dict) and row.get("ownerId") == ident]
        _validate_offering_review(item, f"{name} offering {ident}", errors, windows=owned + rendered, titles=titles)
    return offering_ids, window_ids


def _validate_translation_review(
    job: dict[str, Any],
    label: str,
    errors: list[str],
    *,
    windows: list[dict[str, Any]],
    evidence_hash: str | None,
) -> None:
    source_hash = job.get("sourceHash")
    if not isinstance(source_hash, str) or not SHA256_RE.fullmatch(source_hash):
        errors.append(f"{label}.sourceHash must be a SHA256 value")
        source_hash = None
    review = job.get("translationReview")
    if not isinstance(review, dict) or (source_hash is not None and review.get("sourceHash") != source_hash):
        errors.append(f"{label}.translationReview must match sourceHash")
        return
    if review.get("normalizationVersion") not in JOB_FACT_VERSIONS:
        errors.append(rule("REVIEW_NORMALIZATION_INVALID", f"{label} review normalizationVersion is missing or stale"))
    if not reviewer_role(review.get("reviewer")):
        errors.append(rule("REVIEW_REVIEWER_MISSING", f"{label} review is missing reviewer identity or role"))
    expected_fact = review_job_fact_hash(job, windows, review)
    if review.get("factHash") != expected_fact:
        errors.append(rule("REVIEW_FACT_HASH_MISMATCH", f"{label} reviewed facts do not match the published record"))
    if not isinstance(review.get("evidenceHash"), str) or not SHA256_RE.fullmatch(str(review.get("evidenceHash"))):
        errors.append(rule("REVIEW_EVIDENCE_HASH_MISMATCH", f"{label} review evidenceHash is missing"))
    elif source_hash is not None and review.get("evidenceHash") != source_hash:
        errors.append(rule("REVIEW_EVIDENCE_HASH_MISMATCH", f"{label} review evidenceHash does not match sourceHash"))
    elif evidence_hash is not None and review.get("evidenceHash") != evidence_hash:
        errors.append(rule("REVIEW_EVIDENCE_HASH_MISMATCH", f"{label} evidence sourceHash does not match the review"))
    locales = review.get("locales")
    if not isinstance(locales, dict):
        errors.append(f"{label}.translationReview.locales is missing")
        return
    titles = job.get("title") if isinstance(job.get("title"), dict) else {}
    for locale in LOCALES:
        item = locales.get(locale)
        if not isinstance(item, dict):
            errors.append(f"{label} has no {locale} review")
            continue
        # Machine titles are accepted only from the automatic pipeline (owner
        # decision 2026-10-02); a human review states "reviewed" throughout.
        accepted = {"reviewed", "machine"} if reviewer_role(review.get("reviewer")) == "automatic_pipeline" else {"reviewed"}
        if item.get("status") not in accepted:
            errors.append(rule("REVIEW_TRANSLATION_NOT_REVIEWED", f"{label} {locale} translation is not reviewed"))
        if source_hash is not None and item.get("translatedFromHash") != source_hash:
            errors.append(f"{label} {locale} review is stale")
        if not valid_iso_datetime(item.get("reviewedAt")):
            errors.append(f"{label} {locale} reviewedAt is invalid")
        expected_translation = translation_content_hash(titles.get(locale))
        if item.get("contentHash") != expected_translation:
            errors.append(rule("REVIEW_TRANSLATION_HASH_MISMATCH", f"{label} {locale} translated content does not match the review"))


def _validate_offering_review(
    offering: dict[str, Any],
    label: str,
    errors: list[str],
    *,
    windows: list[dict[str, Any]],
    titles: dict[str, Any],
) -> None:
    source_hash = offering.get("sourceHash")
    if not isinstance(source_hash, str) or not SHA256_RE.fullmatch(source_hash):
        errors.append(f"{label}.sourceHash must be a SHA256 value")
        return
    review = offering.get("translationReview")
    if not isinstance(review, dict) or review.get("sourceHash") != source_hash:
        errors.append(f"{label}.translationReview must match sourceHash")
        return
    if review.get("normalizationVersion") != FACT_NORMALIZATION_VERSION:
        errors.append(rule("REVIEW_NORMALIZATION_INVALID", f"{label} review normalizationVersion is missing or stale"))
    if not reviewer_role(review.get("reviewer")):
        errors.append(rule("REVIEW_REVIEWER_MISSING", f"{label} review is missing reviewer identity or role"))
    if review.get("factHash") != offering_fact_hash(offering, windows):
        errors.append(rule("REVIEW_FACT_HASH_MISMATCH", f"{label} reviewed facts do not match the published record"))
    if review.get("evidenceHash") != source_hash:
        errors.append(rule("REVIEW_EVIDENCE_HASH_MISMATCH", f"{label} review evidenceHash does not match sourceHash"))
    locales = review.get("locales")
    if not isinstance(locales, dict):
        errors.append(f"{label}.translationReview.locales is missing")
        return
    for locale in LOCALES:
        item = locales.get(locale)
        if not isinstance(item, dict) or item.get("status") != "reviewed":
            errors.append(f"{label} {locale} translation is not reviewed")
            continue
        if item.get("translatedFromHash") != source_hash:
            errors.append(f"{label} {locale} review is stale")
        if not valid_iso_datetime(item.get("reviewedAt")):
            errors.append(f"{label} {locale} reviewedAt is invalid")
        if item.get("contentHash") != translation_content_hash(titles.get(locale)):
            errors.append(rule("REVIEW_TRANSLATION_HASH_MISMATCH", f"{label} {locale} translated content does not match the review"))


def _validate_reviewed_offerings(data: dict[str, Any], institution_ids: set[str], errors: list[str]) -> int:
    offerings = data.get("offerings")
    offering_ids = _unique_ids(offerings, "reviewed offerings", errors)
    evidence = data.get("evidence")
    evidence_ids = _unique_ids(evidence, "reviewed offering evidence", errors)
    windows = data.get("windows")
    window_ids = _unique_ids(windows, "reviewed offering windows", errors)
    for item in evidence if isinstance(evidence, list) else []:
        if isinstance(item, dict) and item.get("id") in evidence_ids:
            _require_url(item, "url", f"reviewed offering evidence {item['id']}", errors, "URL_REQUIRED_EVIDENCE")
    window_rows = [item for item in windows if isinstance(item, dict)] if isinstance(windows, list) else []
    for item in window_rows:
        if item.get("id") not in window_ids:
            continue
        validate_window(
            item,
            "reviewed offering window",
            errors,
            owner_ids=offering_ids,
            evidence_ids=evidence_ids,
            expected_owner_type="offering",
        )
        _urls(item, ("applicationUrl",), f"reviewed offering window {item.get('id')}", errors)
    for offering in offerings if isinstance(offerings, list) else []:
        if not isinstance(offering, dict) or offering.get("id") not in offering_ids:
            continue
        ident = offering["id"]
        label = f"reviewed offering {ident}"
        if offering.get("institutionId") not in institution_ids:
            errors.append(f"{label} references unknown institution")
        if offering.get("publicationStatus") != "approved" or offering.get("translationStatus") != "verified":
            errors.append(rule("TRACER_NOT_APPROVED", f"{label} is not approved for publication"))
        _localized(offering.get("title"), f"{label}.title", errors)
        languages = offering.get("teachingLanguages")
        if not isinstance(languages, list) or not languages or any(not isinstance(lang, str) or not LANGUAGE_RE.fullmatch(lang) for lang in languages):
            errors.append(f"{label} has invalid teachingLanguages")
        if offering.get("applicationTargetKind") not in {"programme_page", "general_portal", "unknown"}:
            errors.append(f"{label} has invalid applicationTargetKind")
        if offering.get("applicationTargetKind") == "general_portal":
            if offering.get("applicationUrl"):
                errors.append(f"{label} general portal must not be stored as a programme-specific applicationUrl")
            _require_url(offering, "generalApplyPortalUrl", label, errors, "URL_REQUIRED_APPLICATION")
        _require_url(offering, "officialProgrammeUrl", label, errors, "URL_REQUIRED_SOURCE")
        _validate_offering_review(
            offering,
            label,
            errors,
            windows=window_rows,
            titles=offering.get("title") if isinstance(offering.get("title"), dict) else {},
        )
    declared = data.get("counts")
    if not isinstance(declared, dict) or declared.get("offerings") != len(offering_ids):
        errors.append("Reviewed-offering embedded counts do not match actual records")
    return len(offering_ids)


def withheld_reasons(job: dict[str, Any], label: str) -> list[str]:
    """Why an otherwise reviewed record is kept out of the public library.

    A per-record reason describes what the record itself cannot support. Owner
    decision 2026-09-26 (docs/PRODUCT.md, docs/DATA_MODEL.md): compensation
    evidence is no longer such a reason. A vacancy whose announcement says
    nothing about pay is a real position, so it is published as it stands -
    keeping ``paidStatus`` ``unconfirmed``, no invented amount, and a site label
    that says the vacancy does not state compensation. The views that promise
    pay (funded doctoral positions, the confirmed-pay filter, the paidMaster
    coverage metric) keep their own confirmed-pay requirement; a record that is
    not confirmed may not carry a salary amount at all, which snapshot
    validation still refuses.

    Withholding therefore now covers only records whose own official page no
    longer verifies them, which the live-evidence gate records separately. This
    seam stays so any future per-record reason is stated in one place instead of
    failing a whole publication again.
    """
    reasons: list[str] = []
    del label, job  # no per-record evidence reason withholds today
    return reasons


RESEARCH_EMPLOYER_ID_RE = re.compile(r"^rvvi-\d{8}$")


def _validate_research_employers(raw: Any, errors: list[str]) -> set[str]:
    if raw is None:
        return set()
    if not isinstance(raw, list):
        errors.append(rule("RESEARCH_EMPLOYER_INVALID", "researchEmployers must be a list"))
        return set()
    ids: set[str] = set()
    for item in raw:
        ident = item.get("id") if isinstance(item, dict) else None
        problems = [
            not isinstance(item, dict),
            not (isinstance(ident, str) and RESEARCH_EMPLOYER_ID_RE.fullmatch(ident)),
            isinstance(item, dict) and not (isinstance(item.get("officialName"), str) and item["officialName"].strip()),
            isinstance(item, dict) and item.get("legalType") != "research_institute",
            isinstance(item, dict) and item.get("ownership") != "public",
            isinstance(item, dict) and item.get("officialUrl") is not None and not valid_web_url(item.get("officialUrl")),
            isinstance(item, dict) and not valid_web_url((item.get("source") or {}).get("registryUrl"), https_only=True),
            ident in ids,
        ]
        if any(problems):
            errors.append(rule("RESEARCH_EMPLOYER_INVALID", f"research employer {ident!r} is malformed or repeated"))
            continue
        ids.add(ident)
    return ids


def _validate_jobs(
    data: dict[str, Any],
    institution_ids: set[str],
    errors: list[str],
    *,
    snapshot_version: str | None = None,
) -> int:
    # Public research institutions that employ published vacancies, from the
    # official v. v. i. register (harvest_research_institutions.py).
    institution_ids = institution_ids | _validate_research_employers(data.get("researchEmployers"), errors)
    jobs = data.get("jobs")
    job_ids = _unique_ids(jobs, "research jobs", errors)
    evidence = data.get("evidence")
    evidence_ids = _unique_ids(evidence, "research job evidence", errors)
    windows = data.get("windows")
    window_ids = _unique_ids(windows, "research job windows", errors)

    evidence_hash_by_id: dict[str, str] = {}
    for item in evidence if isinstance(evidence, list) else []:
        if not isinstance(item, dict) or item.get("id") not in evidence_ids:
            continue
        ident = item["id"]
        _require_url(item, "url", f"research job evidence {ident}", errors, "URL_REQUIRED_EVIDENCE", https_only=True)
        _localized(item.get("note"), f"research job evidence {ident}.note", errors)
        source_hash = item.get("sourceHash")
        if isinstance(source_hash, str):
            evidence_hash_by_id[ident] = source_hash

    window_rows = [item for item in windows if isinstance(item, dict)] if isinstance(windows, list) else []
    windows_by_owner: dict[str, int] = {}
    for item in window_rows:
        if item.get("id") not in window_ids:
            continue
        ident = item["id"]
        owner_id = item.get("ownerId")
        validate_window(
            item,
            "research job window",
            errors,
            owner_ids=job_ids,
            evidence_ids=evidence_ids,
            expected_owner_type="research_job",
        )
        if isinstance(owner_id, str) and owner_id in job_ids:
            windows_by_owner[owner_id] = windows_by_owner.get(owner_id, 0) + 1
        _urls(item, ("applicationUrl",), f"research job window {ident}", errors, https_only=True)

    for job in jobs if isinstance(jobs, list) else []:
        if not isinstance(job, dict) or job.get("id") not in job_ids:
            continue
        ident = job["id"]
        label = f"research job {ident}"
        if job.get("employerId") not in institution_ids:
            errors.append(f"{label} references unknown employer {job.get('employerId')!r}")
        _localized(job.get("title"), f"{label}.title", errors)
        laboratory = job.get("laboratory")
        if laboratory is not None:
            _localized(laboratory, f"{label}.laboratory", errors)
        if job.get("publicationStatus") != "approved":
            errors.append(f"{label} is not approved for publication")
        if job.get("translationStatus") != "verified":
            errors.append(f"{label} translations are not verified")
        evidence_id = f"ev-{ident}"
        if evidence_id not in evidence_ids:
            errors.append(f"{label} has no matching source evidence")
        _validate_translation_review(
            job,
            label,
            errors,
            windows=window_rows,
            evidence_hash=evidence_hash_by_id.get(evidence_id),
        )
        if job.get("minimumDegree") not in {"bachelor", "master", "doctorate", "other", "unknown"}:
            errors.append(f"{label} has invalid minimumDegree")
        # docs/DATA_MODEL.md (科研资格规则): doctorateRequired is true / false /
        # null.  null is a real reading, not a missing value: the announcement
        # states no doctoral requirement of the applicant, and the record must
        # then be rendered as "公告未说明" and never read as "not required".  The
        # collector writes null for exactly that case (see
        # harvest_nine_hei_jobs.extract_qualifications), so requiring a strict
        # boolean here withheld every such candidate without any cause in the
        # source text.  The key itself must still be present on a published row.
        doctorate_required = job.get("doctorateRequired")
        if "doctorateRequired" not in job or (
            doctorate_required is not None and type(doctorate_required) is not bool
        ):
            errors.append(f"{label}.doctorateRequired must be true, false or null (announcement silent)")
        if job.get("doctoralEnrollment") not in {"required", "optional", "not_required", "unspecified"}:
            errors.append(f"{label} has invalid doctoralEnrollment")
        errors.extend(withheld_reasons(job, label))
        # A67/A68: fundingType is optional for snapshots predating the field but
        # must use the controlled vocabulary once present.
        if job.get("fundingType") is not None and job.get("fundingType") not in {"employment", "stipend", "mixed", "unknown"}:
            errors.append(f"{label} has invalid fundingType")
        if job.get("applicationHostVerified") is not True:
            errors.append(f"{label} application host is not verified")
        if job.get("lifecycleStatus") not in {"open", "closed", "expired", "unavailable", "unknown"}:
            errors.append(f"{label} has invalid lifecycleStatus")
        if job.get("visibility") not in {"public", "archived"}:
            errors.append(f"{label} has invalid published visibility")
        if job.get("visibility") == "public" and (job.get("wholeOpportunityClosed") is True or job.get("lifecycleStatus") in {"closed", "expired"}):
            errors.append(f"{label} is closed or expired but still public")
        languages = job.get("workingLanguages")
        if not isinstance(languages, list) or not languages or any(not isinstance(lang, str) or not LANGUAGE_RE.fullmatch(lang) for lang in languages):
            errors.append(f"{label} has invalid workingLanguages")
        _require_url(job, "sourceUrl", label, errors, "URL_REQUIRED_SOURCE", https_only=True)
        if job.get("officialDetailUrl"):
            _urls(job, ("officialDetailUrl",), label, errors, https_only=True)
        detail = job.get("officialDetailUrl") or job.get("sourceUrl")
        if isinstance(detail, str) and detail.strip():
            allowed, reason = official_detail_allowed(
                detail,
                {
                    "url": job.get("listingUrl") or "",
                    "singleVacancyDocument": job.get("singleVacancyDocument") is True,
                },
            )
            if not allowed and reason == "official-detail-url-is-generic-listing":
                if (snapshot_version, ident) not in LEGACY_GENERIC_LISTING_JOBS:
                    errors.append(
                        rule(
                            "URL_GENERIC_LISTING",
                            f"{label} official vacancy description is a generic listing URL",
                        )
                    )
        if job.get("applicationMethod") == "official_instructions":
            _urls(job, ("applicationUrl",), label, errors, https_only=True)
        else:
            _require_url(job, "applicationUrl", label, errors, "URL_REQUIRED_APPLICATION", https_only=True)
        validate_salary(job.get("salary"), label, errors)
        salary = job.get("salary")
        # Owner decision 2026-09-26 (docs/PRODUCT.md, docs/DATA_MODEL.md): a
        # vacancy whose announcement does not state compensation, or states that
        # the post is unpaid, is published as it stands - the pay state itself is
        # no longer a validation failure. What the record still may not do is
        # state a number the announcement does not say: an amount on a record
        # without confirmed compensation evidence is fabrication, so the snapshot
        # refuses it. This mirrors the built-side rule in
        # apps/web/scripts/published-contract.mjs.
        if job.get("paidStatus") not in {"confirmed", "unconfirmed", "unpaid"}:
            errors.append(f"{label} has invalid paidStatus")
        if isinstance(salary, dict):
            if job.get("paidStatus") != "confirmed" and salary.get("amount") is not None:
                errors.append(
                    rule(
                        "SALARY_AMOUNT_UNCONFIRMED",
                        f"{label} states a salary amount without confirmed compensation evidence",
                    )
                )
            salary_fte = salary.get("basisFte")
            if salary_fte is not None and (
                not isinstance(salary_fte, (int, float))
                or isinstance(salary_fte, bool)
                or not 0 < salary_fte <= 1
            ):
                errors.append(f"{label}.salary.basisFte must be null or a number in (0, 1]")
        employment_fte = job.get("employmentFte")
        if employment_fte is not None and (
            not isinstance(employment_fte, (int, float))
            or isinstance(employment_fte, bool)
            or not 0 < employment_fte <= 1
        ):
            errors.append(f"{label}.employmentFte must be null or a number in (0, 1]")
        employment_start = job.get("employmentStartsAt")
        if employment_start is not None and not valid_calendar_date(employment_start):
            errors.append(rule("EMPLOYMENT_DATE_INVALID", f"{label}.employmentStartsAt must be null or YYYY-MM-DD"))

    declared = data.get("counts")
    skipped = data.get("skipped")
    skipped_count = len(skipped) if isinstance(skipped, list) else 0
    if not isinstance(declared, dict) or declared.get("jobs") != len(job_ids) or declared.get("skipped") != skipped_count:
        errors.append("Research-job embedded counts do not match actual records")
    return len(job_ids)


def job_record_errors(
    job: dict[str, Any],
    *,
    institution_ids: set[str],
    research_employers: list[dict[str, Any]],
    windows: list[dict[str, Any]],
    evidence: list[dict[str, Any]],
) -> list[str]:
    """The contract errors this one record would add to a snapshot.

    The snapshot's own checks, run over the record alone, so selection can
    withhold it and name why instead of the whole publication failing.
    """
    ident = job.get("id")
    data: dict[str, Any] = {
        "jobs": [job],
        "windows": [item for item in windows if item.get("ownerId") == ident],
        "evidence": [item for item in evidence if item.get("id") == f"ev-{ident}"],
        "counts": {"jobs": 1, "skipped": 0},
        "skipped": [],
    }
    employers = [item for item in research_employers if item.get("id") == job.get("employerId")]
    if employers:
        data["researchEmployers"] = employers
    errors: list[str] = []
    _validate_jobs(data, institution_ids, errors)
    return errors


def baseline_institution_ids(data: dict[str, Any]) -> set[str]:
    return _validate_baseline(data, [])


def _validate_coordinates(data: dict[str, Any], institution_ids: set[str], errors: list[str]) -> int:
    rows = data.get("institutions")
    ids = _unique_ids(rows, "institution coordinates", errors, key="institutionId")
    if ids != institution_ids:
        errors.append("Coordinate institution IDs must exactly match the official baseline")
    for item in rows if isinstance(rows, list) else []:
        if not isinstance(item, dict) or item.get("institutionId") not in ids:
            continue
        ident = item["institutionId"]
        lat = item.get("lat")
        lon = item.get("lon")
        if not isinstance(lat, (int, float)) or isinstance(lat, bool) or not -90 <= lat <= 90:
            errors.append(f"coordinates {ident} has invalid latitude")
        if not isinstance(lon, (int, float)) or isinstance(lon, bool) or not -180 <= lon <= 180:
            errors.append(f"coordinates {ident} has invalid longitude")
    return len(ids)


def validate_dataset(snapshot_root: Path) -> ValidationResult:
    errors: list[str] = []
    loaded = {rel: _load_object(snapshot_root, rel, errors) for rel in REQUIRED_FILES}
    if any(value is None for value in loaded.values()):
        return ValidationResult(errors, {})

    baseline = loaded["msmt-hei-baseline.json"] or {}
    institution_ids = _validate_baseline(baseline, errors)
    portal_count = _validate_portals(loaded["admissions/apply-portals.json"] or {}, institution_ids, errors)
    inventory_schools, inventory_offerings, linked_programmes = _validate_inventory(
        loaded["browse/nine-hei-inventory.json"] or {}, institution_ids, baseline, errors
    )
    _validate_tracer(loaded["admissions/cuni-mff-cs-tracer.json"] or {}, "CUNI tracer", institution_ids, errors)
    _validate_tracer(loaded["admissions/muni-fi-tracer.json"] or {}, "MUNI tracer", institution_ids, errors)
    reviewed_count = _validate_reviewed_offerings(loaded["admissions/reviewed-offerings.json"] or {}, institution_ids, errors)
    snapshot_version = snapshot_root.name if VERSION_RE.fullmatch(snapshot_root.name) else None
    job_count = _validate_jobs(
        loaded["browse/nine-hei-jobs.json"] or {},
        institution_ids,
        errors,
        snapshot_version=snapshot_version,
    )
    coordinate_count = _validate_coordinates(loaded["browse/hei-coordinates.json"] or {}, institution_ids, errors)

    outline = loaded["browse/czechia-outline.json"] or {}
    if not isinstance(outline.get("geojson"), dict):
        errors.append("Czechia outline has no GeoJSON object")
    basemap = loaded["browse/czechia-basemap.json"] or {}
    for field in ("regions", "cities"):
        if not isinstance(basemap.get(field), list) or not basemap[field]:
            errors.append(f"Czechia basemap {field} must be a non-empty array")

    counts = {
        "institutions": len(institution_ids),
        "portals": portal_count,
        "inventoryOfferings": inventory_offerings,
        "inventorySchools": inventory_schools,
        "linkedInventoryOfferings": linked_programmes,
        "jobs": job_count,
        "coordinates": coordinate_count,
        "reviewedOfferings": reviewed_count,
    }
    return ValidationResult(errors, counts)


def validate_snapshot(snapshot_root: Path, *, expected_version: str | None = None) -> ValidationResult:
    result = validate_dataset(snapshot_root)
    errors = list(result.errors)
    manifest = _load_object(snapshot_root, "manifest.json", errors)
    if manifest is None:
        return ValidationResult(errors, result.counts)

    version = manifest.get("version")
    if not isinstance(version, str) or not VERSION_RE.fullmatch(version):
        errors.append("Manifest version is missing or invalid")
    if expected_version is not None and version != expected_version:
        errors.append(f"Manifest version {version!r} does not match active version {expected_version!r}")
    if snapshot_root.name != version:
        errors.append("Manifest version does not match immutable snapshot directory name")
    if manifest.get("schemaVersion") != POLICY["schemaVersion"]:
        errors.append("Manifest schemaVersion does not match publication policy")
    if manifest.get("policyVersion") != POLICY["policyVersion"]:
        errors.append("Manifest policyVersion does not match publication policy")
    if manifest.get("status") != "published":
        errors.append("Manifest status must be published")
    if not valid_iso_datetime(manifest.get("publishedAt")):
        errors.append("Manifest publishedAt is invalid")
    validation = manifest.get("validation")
    if not isinstance(validation, dict) or validation.get("passed") is not True or validation.get("errors") != []:
        errors.append("Manifest validation must be the strict successful result")
    counts_declared = manifest.get("counts")
    if not isinstance(counts_declared, dict):
        errors.append("Manifest counts must be an object")
    else:
        unknown = set(counts_declared) - set(result.counts)
        if unknown:
            errors.append(f"Manifest counts declare keys the validator does not recompute: {sorted(unknown)}")
        for key, value in result.counts.items():
            declared = counts_declared.get(key)
            if declared is None and key in OPTIONAL_MANIFEST_COUNT_KEYS:
                # A snapshot published before this count existed cannot carry it;
                # it must still match on everything it does declare.
                continue
            if declared != value:
                errors.append(f"Manifest counts do not match actual records: {counts_declared} != {result.counts}")
                break

    checksums = manifest.get("checksums")
    if not isinstance(checksums, dict) or set(checksums) != set(REQUIRED_FILES):
        errors.append("Manifest checksums must contain exactly the required file set")
    else:
        for relative in REQUIRED_FILES:
            expected = checksums.get(relative)
            if not isinstance(expected, str) or not SHA256_RE.fullmatch(expected):
                errors.append(f"Manifest checksum is invalid for {relative}")
                continue
            try:
                actual = sha256_file(snapshot_file(snapshot_root, relative))
            except (OSError, ValueError) as exc:
                errors.append(f"Cannot hash {relative}: {exc}")
                continue
            if actual != expected:
                errors.append(f"Checksum mismatch for {relative}: {actual} != {expected}")

    return ValidationResult(errors, result.counts)
