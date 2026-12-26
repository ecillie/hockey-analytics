"""CapSpace constants, current-season selection and the profile failure limit."""

from collections.abc import Mapping

from app.ingestor.pipeline.contracts.domain import (
    CandidateSelection,
    CurrentContractOptions,
    HistoricalContractOptions,
    ProfileHttpOptions,
    ProfileSource,
    ProfileStatus,
)
from app.ingestor.pipeline.contracts.errors import ProfileFailureRatioError

CAPSPACE_BASE_URL = ProfileHttpOptions().capspace_base_url
CAPWAGES_BASE_URL = ProfileHttpOptions().capwages_base_url
CAPSPACE_SOURCE = ProfileSource.CAPSPACE
CAPWAGES_SOURCE = ProfileSource.CAPWAGES
STATUS_FAILED = ProfileStatus.FAILED
STATUS_NO_CONTRACTS = ProfileStatus.NO_CONTRACTS
STATUS_NO_MATCHING_CONTRACTS = ProfileStatus.NO_MATCHING_CONTRACTS
STATUS_NO_NHL_ID = ProfileStatus.NO_NHL_ID
STATUS_NOT_FOUND = ProfileStatus.NOT_FOUND
STATUS_PARSE_FAILED = ProfileStatus.PARSE_FAILED
STATUS_SUCCEEDED = ProfileStatus.SUCCEEDED
FAILURE_STATUSES = frozenset({STATUS_FAILED, STATUS_PARSE_FAILED})
RETRYABLE_HTTP_STATUSES = frozenset(ProfileHttpOptions().retryable_statuses)
CAPWAGES_SLUG_SUFFIXES = ProfileHttpOptions().capwages_slug_suffixes
DEFAULT_FIRST_SEASON = HistoricalContractOptions().first_season
DEFAULT_LAST_SEASON = HistoricalContractOptions().last_season
MAX_WORKERS = HistoricalContractOptions().limits.maximum_workers
DEFAULT_BATCH_SIZE = HistoricalContractOptions().batch_size
MAX_BATCH_SIZE = HistoricalContractOptions().limits.maximum_batch_size


def build_current_selection(
    options: CurrentContractOptions,
) -> HistoricalContractOptions:
    return HistoricalContractOptions(
        first_season=options.season,
        last_season=options.season + options.horizon_years,
        workers=options.workers,
        batch_size=options.batch_size,
        selection=CandidateSelection.CURRENT_ROSTER,
    )


def find_profile_failure_violation(
    summary: Mapping[str, int], maximum_ratio: float
) -> ProfileFailureRatioError | None:
    requested = summary.get("profiles_requested", 0)
    failed = summary.get("profiles_failed", 0)
    if requested > 0 and failed / requested > maximum_ratio:
        return ProfileFailureRatioError(
            failed=failed, requested=requested, maximum_ratio=maximum_ratio
        )
    return None
