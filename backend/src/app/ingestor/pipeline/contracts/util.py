"""Exact source amount, season, text, and signing date conversion."""

import hashlib
import json
import re
from collections import Counter
from collections.abc import Iterable, Sequence
from app.ingestor.pipeline.contracts.domain import (
    Candidate,
    ContractBatchInputs,
    HistoricalContractOptions,
    ProfileResult,
    ProfileSource,
    ProfileStatus,
    ProfileStatuses,
)
from app.ingestor.pipeline.contracts.schemas.serialization import (
    serialize_contract,
)
from datetime import date
from decimal import ROUND_HALF_UP, Decimal, DecimalException, InvalidOperation

from app.ingestor.pipeline.contracts.errors import (
    MoneyFailure,
    MoneyParseError,
    SeasonParseError,
    SigningDateParseError,
)
from app.ingestor.pipeline.landing.domain import RawPayload
from app.ingestor.pipeline.landing.schemas import RawLanding
from dateutil.parser import parse as parse_date


# CapSpace writes a new token into every page it serves. It is blanked before
# hashing and storing, and is the only part of a page that is changed.
SESSION_TOKEN = re.compile(rb"(const CSRF_TOKEN = ')[^']*'")


def normalize_page(content: bytes) -> bytes:
    return SESSION_TOKEN.sub(rb"\1'", content)


def build_batch_payloads(
    results: Iterable[ProfileResult],
    options: HistoricalContractOptions,
    inputs: ContractBatchInputs,
) -> tuple[RawPayload, ...]:
    """One payload for each page, keyed by address, player, seasons and digest."""
    return tuple(
        RawPayload(
            external_key=build_page_key(page.url, result.candidate, options, inputs),
            content=normalize_page(page.content),
            content_type="text/html",
        )
        for result in results
        for page in result.pages
    )


def collect_result_raw_uris(
    results: Iterable[ProfileResult],
    options: HistoricalContractOptions,
    inputs: ContractBatchInputs,
    landings: Sequence[RawLanding],
) -> dict[int, str]:
    """Where the page of each result's own address was stored, by player id.

    A result whose request got no response has no page, so it is left out.
    """
    stored = {landing.external_key: landing.raw_uri for landing in landings}
    keys = (
        (
            result.candidate.player_id,
            build_page_key(result.url, result.candidate, options, inputs),
        )
        for result in results
    )
    return {player_id: stored[key] for player_id, key in keys if key in stored}


def build_page_key(
    url: str,
    candidate: Candidate,
    options: HistoricalContractOptions,
    inputs: ContractBatchInputs,
) -> str:
    targets = ",".join(map(str, sorted(candidate.missing_seasons)))
    return (
        f"{url} player={candidate.player_id} targets={targets} "
        f"range={options.first_season}-{options.last_season} "
        f"inputs={digest_player_inputs(inputs, candidate.player_id)}"
    )


def digest_player_inputs(inputs: ContractBatchInputs, player_id: int) -> str:
    """A short digest of the stored caps, team names and stints a save uses.

    A save also reads stored contracts and contract seasons. They are not part
    of the digest, so after a hand edit of one only a forced run is sure to save
    an unchanged page again.

    Seasons without a cap are left out: a save can insert such a season itself,
    and counting it would reload the next identical run for nothing. A save
    inserts no team and no stint, so each of those counts.
    """
    stints = inputs.stint_teams.get(player_id, {})
    encoded = json.dumps(
        [
            sorted(
                (season, cap)
                for season, cap in inputs.season_caps.items()
                if cap is not None
            ),
            sorted(inputs.team_lookup.items()),
            sorted((season, sorted(teams)) for season, teams in stints.items()),
        ]
    )
    return hashlib.sha256(encoded.encode()).hexdigest()[:16]


def parse_money_cents(value: object, *, rounding: str = ROUND_HALF_UP) -> int | None:
    if value is None or str(value).strip() in {"", "-", "—", "–", "N/A", "NA"}:
        return None
    text = str(value).strip().replace("$", "").replace(",", "").replace(" ", "")
    try:
        amount = Decimal(text)
    except InvalidOperation as error:
        raise MoneyParseError(
            value=str(value), reason=MoneyFailure.MALFORMED
        ) from error
    if not amount.is_finite():
        raise MoneyParseError(value=str(value), reason=MoneyFailure.NONFINITE)
    if amount < 0:
        raise MoneyParseError(value=str(value), reason=MoneyFailure.NEGATIVE)
    try:
        return int((amount * 100).quantize(Decimal("1"), rounding=rounding))
    except DecimalException as error:
        raise MoneyParseError(
            value=str(value), reason=MoneyFailure.UNREPRESENTABLE
        ) from error


def parse_season_start_year(value: object) -> int:
    text = clean_text(value).replace("–", "-").replace("—", "-")
    found = re.fullmatch(r"(\d{4})\s*-\s*(\d{2}|\d{4})", text)
    if found is None:
        raise SeasonParseError(value=str(value))
    year = int(found.group(1))
    end = found.group(2)
    expected_end = str(year + 1) if len(end) == 4 else f"{(year + 1) % 100:02d}"
    if year < 1900 or year > 2200 or end != expected_end:
        raise SeasonParseError(value=str(value))
    return year


def clean_text(value: object) -> str:
    return " ".join(str("" if value is None else value).replace("\xa0", " ").split())


def parse_optional_text(value: object) -> str | None:
    text = clean_text(value)
    return text if text != "" else None


def parse_signing_date(value: object) -> date | None:
    text = clean_text(value)
    if text == "":
        return None
    if found := re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", text):
        return build_calendar_date(value, tuple(map(int, found.groups())))
    if found := re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", text):
        month, day, year = map(int, found.groups())
        return build_calendar_date(value, (year, month, day))
    # CapWages writes "Aug 20, 2024", "Aug. 20 2024" and sometimes only
    # "August 2024". A month without a day stays unknown rather than invented.
    month_only = re.fullmatch(r"[A-Za-z]{3,9}\.?\s+\d{4}", text) is not None
    if (
        not month_only
        and re.fullmatch(r"[A-Za-z]{3,9}\.?\s+\d{1,2},?\s*\d{4}", text) is None
    ):
        raise SigningDateParseError(value=str(value))
    try:
        parsed = parse_date(text).date()
    except ValueError as error:
        raise SigningDateParseError(value=str(value)) from error
    return None if month_only else parsed


def build_calendar_date(value: object, parts: tuple[int, ...]) -> date:
    try:
        return date(*parts)
    except ValueError as error:
        raise SigningDateParseError(value=str(value)) from error


def parse_expiry_status(value: object) -> str | None:
    text = clean_text(value).upper()
    return next((status for status in ("RFA", "UFA") if status in text), None)


def parse_contract_type(value: object) -> str | None:
    text = clean_text(value)[:32]
    return text if text != "" else None


def is_entry_level(value: object) -> bool:
    text = clean_text(value).upper()
    return "ENTRY" in text or "ELC" in text


def decode_snapshot(snapshot: str | None) -> dict[str, object] | None:
    if snapshot is None:
        return None
    return json.loads(snapshot)


type SourceProfileRecords = dict[str, list[tuple[Candidate, dict[str, object]]]]


def serialize_profile_result(result: ProfileResult) -> dict[str, object]:
    return {
        "status": result.status,
        "error": result.error,
        "url": result.url,
        "contracts": [serialize_contract(contract) for contract in result.contracts],
    }


def group_source_records(
    candidates: Iterable[Candidate],
    results: Iterable[ProfileResult],
) -> SourceProfileRecords:
    grouped: SourceProfileRecords = {
        ProfileSource.CAPSPACE: [
            (candidate, {"status": ProfileStatus.NO_NHL_ID})
            for candidate in candidates
            if candidate.nhl_id in (None, "")
        ]
    }
    for result in results:
        grouped.setdefault(result.source_code, []).append(
            (result.candidate, serialize_profile_result(result))
        )
    return grouped


def collect_profile_statuses(
    candidates: Iterable[Candidate],
    results: Iterable[ProfileResult],
) -> ProfileStatuses:
    """The status of every record that saving these results would write."""
    return {
        (source_code, candidate.record_key): str(payload["status"])
        for source_code, records in group_source_records(candidates, results).items()
        for candidate, payload in records
    }


def calculate_profile_metrics(results: Iterable[ProfileResult]) -> Counter[str]:
    materialized = list(results)
    return Counter(
        {
            "profiles_succeeded": sum(
                result.status == ProfileStatus.SUCCEEDED for result in materialized
            ),
            "profiles_with_target_coverage": sum(
                result.covers_target for result in materialized
            ),
            "profiles_not_found": sum(
                result.status == ProfileStatus.NOT_FOUND for result in materialized
            ),
            "profiles_failed": sum(
                result.status in (ProfileStatus.FAILED, ProfileStatus.PARSE_FAILED)
                for result in materialized
            ),
            "profiles_no_contracts": sum(
                result.status == ProfileStatus.NO_CONTRACTS for result in materialized
            ),
            "profiles_no_matching_contracts": sum(
                result.status == ProfileStatus.NO_MATCHING_CONTRACTS
                for result in materialized
            ),
            "capspace_profiles_succeeded": sum(
                result.status == ProfileStatus.SUCCEEDED
                and result.source_code == ProfileSource.CAPSPACE
                for result in materialized
            ),
            "capwages_profiles_succeeded": sum(
                result.status == ProfileStatus.SUCCEEDED
                and result.source_code == ProfileSource.CAPWAGES
                for result in materialized
            ),
            "capwages_fallbacks_attempted": sum(
                result.fallback_attempted for result in materialized
            ),
            "capwages_fallbacks_failed": sum(
                result.fallback_status
                in (ProfileStatus.FAILED, ProfileStatus.PARSE_FAILED)
                for result in materialized
            ),
            "capwages_fallbacks_not_found": sum(
                result.fallback_status == ProfileStatus.NOT_FOUND
                for result in materialized
            ),
            "contracts_parsed": sum(len(result.contracts) for result in materialized),
        }
    )


def count_skipped_profiles(results: Iterable[ProfileResult]) -> int:
    """Profiles of an unchanged batch that no failure count already covers."""
    counted = (
        ProfileStatus.FAILED,
        ProfileStatus.PARSE_FAILED,
        ProfileStatus.NOT_FOUND,
    )
    return sum(result.status not in counted for result in results)


def count_unprocessed_records(summary: dict[str, int]) -> int:
    return (
        summary.get("records_skipped", 0)
        + summary.get("players_without_nhl_ids", 0)
        + summary.get("profiles_failed", 0)
        + summary.get("profiles_not_found", 0)
    )
