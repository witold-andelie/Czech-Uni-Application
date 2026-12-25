"""Publication withholds the records it cannot state, instead of failing all of them.

The public research library publishes two kinds of claim about a position: that the
announcement says what the record says (its pay state, its degree threshold) and
that its official page still announces it.  A record whose live evidence fails used
to fail the whole snapshot, which withheld every other position for a reason that
belonged to one record alone.  Selection now withholds those records by id and
reason - docs/PRODUCT.md calls them the review background - while validation still
refuses to publish one.

The 2026-09-26 owner decision removed compensation evidence from that list: a
vacancy whose announcement states no pay, or states that the post is unpaid, is a
real position and is published as it stands with the state shown and no amount
invented.  What survives of the paid-only rule is (a) the views that promise pay
keep requiring confirmed evidence, and (b) the snapshot contract refuses an amount
on a record that does not confirm pay.  Both are pinned below.

These tests run the real selection over the real candidate file, because the
distinction they protect is between records that are withheld and records that
are published, not between fixtures.
"""

from __future__ import annotations

import json
import shutil
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "services" / "ingestion" / "src"))

import publish  # noqa: E402
from live_evidence import (  # noqa: E402
    CONFIRMED_STATUSES,
    entering_publication,
    load_evidence,
    parse_ts,
    requires_live_evidence,
)

SOURCES = ROOT / "data" / "sources"
CANDIDATES = SOURCES / "browse" / "nine-hei-jobs.json"
COMMITTED_EVIDENCE = SOURCES / "coverage" / "live-title-verification.json"
LIVE_EVIDENCE = COMMITTED_EVIDENCE


@pytest.fixture(scope="module", autouse=True)
def evidence_as_of_today(tmp_path_factory):
    """The committed evidence with its newest check moved to now.

    These tests pin what selection does with fresh and failed checks. Whether a
    refresh ran in the last seven days is not theirs: read as committed, a week
    without one turns CI red and the deploy is skipped.
    """
    global LIVE_EVIDENCE
    evidence = json.loads(COMMITTED_EVIDENCE.read_text(encoding="utf-8"))
    stamps = [
        (row, key, moment)
        for row in evidence["rows"]
        for key in ("checkedAt", "verifiedAt")
        if (moment := parse_ts(row.get(key))) is not None
    ]
    shift = datetime.now(timezone.utc) - max(moment for _row, _key, moment in stamps)
    for row, key, moment in stamps:
        row[key] = (moment + shift).strftime("%Y-%m-%dT%H:%M:%SZ")
    LIVE_EVIDENCE = tmp_path_factory.mktemp("evidence") / COMMITTED_EVIDENCE.name
    LIVE_EVIDENCE.write_text(json.dumps(evidence, ensure_ascii=False), encoding="utf-8")
    yield
    LIVE_EVIDENCE = COMMITTED_EVIDENCE


def staged_selection(tmp_path: Path, evidence: Path | None = None) -> tuple[list[dict], dict]:
    """Run the publication selection over the real candidate file."""
    staging = tmp_path / "candidate" / "browse"
    staging.mkdir(parents=True)
    shutil.copy(CANDIDATES, staging / "nine-hei-jobs.json")
    publish._select_approved_jobs(tmp_path / "candidate", evidence or LIVE_EVIDENCE)
    payload = json.loads((staging / "nine-hei-jobs.json").read_text(encoding="utf-8"))
    return payload["jobs"], payload["publicationSelection"]


def evidence_failing_one_published_record(tmp_path: Path) -> tuple[Path, str]:
    """The real evidence with one published, still-open record's check failing.

    Whether the day's data withholds anything is not this file's business: on
    2026-10-12 every approved record verified, and the tests that required a
    withheld record in the real data failed CI. The record taken here is one the
    real selection publishes, with no announced window already closed.
    """
    jobs, _selection = staged_selection(tmp_path / "real")
    published = {job["id"] for job in jobs}
    payload = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    now = datetime.now(timezone.utc)
    ident = next(
        job["id"]
        for job in sorted(entering_publication(payload), key=lambda job: job["id"])
        if job["id"] in published and requires_live_evidence(job, payload.get("windows") or [], now)
    )
    evidence = load_evidence(LIVE_EVIDENCE)
    rows = [row for row in evidence.get("rows") or [] if row.get("candidateId") != ident]
    rows.append({"candidateId": ident, "status": "non_match", "httpStatus": 200, "matched": False,
                 "checkedAt": now.strftime("%Y-%m-%dT%H:%M:%SZ"), "reason": "titles not found in test body"})
    path = tmp_path / "live-title-verification.json"
    path.write_text(json.dumps({**evidence, "rows": rows}, ensure_ascii=False), encoding="utf-8")
    return path, ident


def candidate_records() -> dict[str, dict]:
    payload = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    return {job["id"]: job for job in payload["jobs"]}


def test_published_records_never_invent_compensation(tmp_path: Path) -> None:
    """Withholding must not become a quieter way to state pay the announcement omits.

    Unconfirmed pay is published as it stands, so the record may not carry an
    amount: the number is exactly what the announcement does not say.
    """
    jobs, selection = staged_selection(tmp_path)
    assert jobs, "the selection published nothing"
    assert any(job["paidStatus"] != "confirmed" for job in jobs), (
        "the current candidate set should publish vacancies whose announcement states no pay"
    )
    for job in jobs:
        assert job["paidStatus"] in {"confirmed", "unconfirmed", "unpaid"}
        if job["paidStatus"] != "confirmed":
            assert job["salary"]["amount"] is None, f"{job['id']} states pay it does not confirm"
    assert all(job["publicationStatus"] == "approved" for job in jobs)
    assert all(job["translationStatus"] == "verified" for job in jobs)
    assert selection["approved"] == len(jobs)
    assert selection["withheldCount"] == len(selection["withheld"])


def test_every_withheld_record_says_why_and_is_not_published(tmp_path: Path) -> None:
    evidence, failing = evidence_failing_one_published_record(tmp_path)
    jobs, selection = staged_selection(tmp_path / "failing", evidence)
    published_ids = {job["id"] for job in jobs}
    assert failing in {item["id"] for item in selection["withheld"]}
    for item in selection["withheld"]:
        assert item["id"] not in published_ids
        assert item["reasons"] or item.get("liveEvidence"), item
        for reason in item["reasons"]:
            assert item["id"] in reason
    assert set(selection["withheldIds"]) == {item["id"] for item in selection["withheld"]}


def test_unconfirmed_pay_is_published_not_withheld(tmp_path: Path) -> None:
    """The owner decision, applied to the real candidate set.

    A vacancy whose announcement does not state compensation is a position: it is
    published with `paidStatus` unconfirmed, and no pay-related reason may push it
    into the review background.  The confirmed-pay promise moved into the filters
    that make it, which docs/PRODUCT.md lists and JobResults renders.
    """
    jobs, selection = staged_selection(tmp_path)
    published = {job["id"] for job in jobs}
    withheld = {item["id"]: item for item in selection["withheld"]}
    unconfirmed = {
        ident for ident, record in candidate_records().items()
        if record.get("publicationStatus") == "approved" and record.get("paidStatus") != "confirmed"
    }
    assert unconfirmed, "the candidate set should still carry unconfirmed-pay vacancies"
    for ident in unconfirmed:
        for reason in withheld.get(ident, {}).get("reasons", []):
            assert "compensation evidence" not in reason
        if ident in withheld:
            # Withheld for its announcement, never for what that announcement
            # does or does not say about pay.
            assert withheld[ident].get("liveEvidence"), (
                f"{ident} states no pay, so only its live announcement may withhold it"
            )
        else:
            assert ident in published, f"{ident} states no pay and is published as it stands"


def test_records_whose_source_no_longer_verifies_them_are_withheld_not_closed(tmp_path: Path) -> None:
    """Some official pages no longer answer with the record's own announcement.

    docs/CRAWLING_RULES.md: an unavailable official source holds publication of
    the record.  AGENTS.md: a 404 is not evidence that a vacancy ended.  The
    records therefore keep their own lifecycleStatus and are withheld from the
    snapshot with the live-evidence reason recorded - they are neither marked
    closed nor silently dropped.
    """
    evidence, failing = evidence_failing_one_published_record(tmp_path)
    jobs, selection = staged_selection(tmp_path / "failing", evidence)
    withheld = {item["id"]: item for item in selection["withheld"]}
    records = candidate_records()
    unverified = {
        ident for ident, item in withheld.items() if item.get("liveEvidence")
    }
    assert failing in unverified, "a record whose source no longer verifies it must be withheld"
    for ident in unverified:
        record = records[ident]
        assert record.get("lifecycleStatus") not in {"closed", "expired"}, (
            f"{ident} must not be closed on the strength of an HTTP status alone"
        )
        assert record.get("publicationStatus") == "approved"
        assert withheld[ident]["liveEvidence"].startswith("no live verification within ")
    assert unverified & {job["id"] for job in jobs} == set()


def test_live_evidence_gate_passes_for_the_staged_selection(tmp_path: Path) -> None:
    """Every published record either has fresh live proof or a closed window.

    The gate itself is the shared rule (services/ingestion/src/live_evidence.py);
    what this test protects is that withholding did not quietly widen it.  The
    window exemption is the gate's own: a record whose announced deadline has
    already passed is expected to be archived rather than to re-prove a live
    announcement.
    """
    staging = tmp_path / "candidate" / "browse"
    staging.mkdir(parents=True)
    shutil.copy(CANDIDATES, staging / "nine-hei-jobs.json")
    publish._select_approved_jobs(tmp_path / "candidate", LIVE_EVIDENCE)
    staged_jobs = staging / "nine-hei-jobs.json"
    payload = json.loads(staged_jobs.read_text(encoding="utf-8"))

    assert publish.live_evidence_errors(staged_jobs, LIVE_EVIDENCE, publish.LIVE_EVIDENCE_MAX_AGE_DAYS) == []

    evidence = load_evidence(LIVE_EVIDENCE)
    fresh: set[str] = set()
    for row in evidence.get("rows") or []:
        if str(row.get("status")) not in set(CONFIRMED_STATUSES):
            continue
        checked = row.get("checkedAt") or row.get("verifiedAt")
        if not isinstance(checked, str):
            continue
        try:
            moment = datetime.fromisoformat(checked.replace("Z", "+00:00"))
        except ValueError:
            continue
        if datetime.now(timezone.utc) - moment <= timedelta(days=publish.LIVE_EVIDENCE_MAX_AGE_DAYS):
            fresh.add(str(row.get("candidateId")))

    closed_windows: set[str] = set()
    for window in payload.get("windows") or []:
        moment = parse_ts(window.get("closesAt"))
        if moment is not None and moment < datetime.now(timezone.utc):
            closed_windows.add(str(window.get("ownerId")))

    # Same scope as the gate: records already closed, expired or unavailable
    # stay in the file as archive and are not exposed, so they need no fresh
    # proof (live_evidence.entering_publication).
    for job in entering_publication(payload):
        assert job["id"] in fresh or job["id"] in closed_windows, (
            f"{job['id']} is published without fresh live verification and without a "
            "closed announced window"
        )


def test_a_record_the_live_gate_cannot_confirm_is_still_withheld(tmp_path: Path) -> None:
    """Unconfirmed pay is published; an unconfirmed announcement is not.

    The 2026-09-26 decision widened what may be published, not the live-evidence
    gate: an approved, reviewed, public record that no official page still
    announces stays in the review background with its reason recorded.
    """
    staging = tmp_path / "candidate" / "browse"
    staging.mkdir(parents=True)
    payload = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    payload["jobs"].append({
        "id": "job-unannounced",
        "publicationStatus": "approved",
        "translationStatus": "verified",
        "visibility": "public",
        "paidStatus": "unconfirmed",
    })
    (staging / "nine-hei-jobs.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    publish._select_approved_jobs(tmp_path / "candidate", LIVE_EVIDENCE)
    selected = json.loads((staging / "nine-hei-jobs.json").read_text(encoding="utf-8"))
    assert "job-unannounced" not in {job["id"] for job in selected["jobs"]}
    withheld = {item["id"]: item for item in selected["publicationSelection"]["withheld"]}
    assert "job-unannounced" in withheld
    assert withheld["job-unannounced"].get("liveEvidence"), (
        "a record withheld for its pay state would show the old, withdrawn rule"
    )


def select_with_broken(tmp_path: Path, idents: set[str]) -> tuple[list[str], list[str], dict]:
    """Selection over the real candidate file with *idents* failing the contract."""
    root = tmp_path / "candidate"
    (root / "browse").mkdir(parents=True)
    shutil.copy(SOURCES / "msmt-hei-baseline.json", root / "msmt-hei-baseline.json")
    payload = json.loads(CANDIDATES.read_text(encoding="utf-8"))
    for job in payload["jobs"]:
        if job["id"] in idents:
            job["applicationUrl"] = "data:text/html,unsafe"
    path = root / "browse" / "nine-hei-jobs.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    _excluded, errors = publish._select_approved_jobs(root, LIVE_EVIDENCE)
    selected = json.loads(path.read_text(encoding="utf-8"))
    return [job["id"] for job in selected["jobs"]], errors, selected["publicationSelection"]


def test_one_record_the_contract_refuses_is_withheld_and_the_rest_published(tmp_path: Path, capsys) -> None:
    """A bad field on one record once failed CI, refresh, auto-review and link merge together."""
    before, errors, _selection = select_with_broken(tmp_path / "clean", set())
    assert errors == []
    victim = sorted(before)[0]
    published, errors, selection = select_with_broken(tmp_path / "broken", {victim})
    assert errors == []
    assert sorted(published) == sorted(set(before) - {victim})
    reasons = next(item["reasons"] for item in selection["withheld"] if item["id"] == victim)
    assert any("applicationUrl" in reason and victim in reason for reason in reasons), reasons
    assert "::warning title=Withheld by the publication contract::" in capsys.readouterr().out


def test_many_records_the_contract_refuses_fail_the_publication(tmp_path: Path) -> None:
    before, _errors, _selection = select_with_broken(tmp_path / "clean", set())
    _published, errors, _selection = select_with_broken(tmp_path / "broken", set(before))
    assert any(error.startswith("CONTRACT_WITHHELD_TOO_MANY") for error in errors), errors[:3]
