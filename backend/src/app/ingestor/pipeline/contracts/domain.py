"""Immutable contract values with isolated source snapshots."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum, auto


@dataclass(slots=True, kw_only=True, frozen=True)
class ContractSeason:
    season_start_year: int
    cap_hit_cents: int
    base_salary_cents: int | None = None
    signing_bonus_cents: int | None = None
    performance_bonus_cents: int | None = None
    minors_salary_cents: int | None = None
    clause: str | None = None
    owning_team: str | None = None
    is_slide: bool = False
    source_snapshot: str | None = None

    @property
    def source_payload(self) -> dict[str, object] | None:
        return (
            None if self.source_snapshot is None else json.loads(self.source_snapshot)
        )


@dataclass(slots=True, kw_only=True, frozen=True)
class ParsedContract:
    contract_type: str | None
    is_entry_level: bool
    total_value_cents: int | None
    term_years: int
    signed_on: date | None
    signing_team: str | None
    expiry_status: str | None
    seasons: tuple[ContractSeason, ...]
    external_id: str | None = None
    source_snapshot: str | None = None

    @property
    def source_payload(self) -> dict[str, object] | None:
        return (
            None if self.source_snapshot is None else json.loads(self.source_snapshot)
        )


@dataclass(slots=True, kw_only=True, frozen=True)
class Candidate:
    player_id: int
    first_name: str
    last_name: str
    nhl_id: str | None
    missing_seasons: tuple[int, ...]

    @property
    def record_key(self) -> str:
        """The external key of this player's profile status records."""
        return self.nhl_id if self.nhl_id is not None else str(self.player_id)


type ProfileStatuses = Mapping[tuple[str, str], str | None]
"""Profile record statuses, by source code and the player's record key."""


@dataclass(slots=True, kw_only=True, frozen=True)
class StoredContract:
    contract_id: int
    player_id: int
    signing_team_id: int | None
    total_value_cents: int | None


@dataclass(slots=True, kw_only=True, frozen=True)
class ContractBatchInputs:
    """The stored caps, team names and stints that saving a batch uses.

    A save also reads stored contracts and their seasons, which are not here.
    """

    season_caps: Mapping[int, int | None]
    team_lookup: Mapping[str, int]
    stint_teams: Mapping[int, Mapping[int, tuple[int, ...]]]
    """Team ids by player id, then by season."""


@dataclass(slots=True, kw_only=True, frozen=True)
class BatchLanding:
    """What landing a batch's pages decided and stored."""

    unchanged: bool
    raw_uris: Mapping[int, str]
    """The stored page each player's result came from, by player id."""


@dataclass(slots=True, kw_only=True, frozen=True)
class ActivePlayer:
    name: str
    slug: str
    team: str
    position: str
    nationality: str | None
    birth_date: str | None


class ProfileSource(StrEnum):
    CAPSPACE = auto()
    CAPWAGES = auto()


class ProfileStatus(StrEnum):
    FAILED = auto()
    NO_CONTRACTS = auto()
    NO_MATCHING_CONTRACTS = auto()
    NO_NHL_ID = auto()
    NOT_FOUND = auto()
    PARSE_FAILED = auto()
    SUCCEEDED = auto()


class AbsenceReason(StrEnum):
    NO_CONTRACTS = auto()
    NO_NHL_ID = auto()
    NOT_FOUND = auto()


class FailureReason(StrEnum):
    FAILED = auto()
    PARSE_FAILED = auto()


@dataclass(slots=True, kw_only=True, frozen=True)
class ContractsFound:
    first: ParsedContract
    remaining: tuple[ParsedContract, ...] = ()

    @property
    def contracts(self) -> tuple[ParsedContract, ...]:
        return (self.first, *self.remaining)


@dataclass(slots=True, kw_only=True, frozen=True)
class ContractsAbsent:
    reason: AbsenceReason
    detail: str | None = None


@dataclass(slots=True, kw_only=True, frozen=True)
class ProfileFailure:
    reason: FailureReason
    detail: str


type ProfileOutcome = ContractsFound | ContractsAbsent | ProfileFailure


@dataclass(slots=True, kw_only=True, frozen=True)
class FetchedPage:
    """One profile response as received, for raw landing."""

    url: str
    content: bytes


@dataclass(slots=True, kw_only=True, frozen=True)
class ProfileResult:
    candidate: Candidate
    url: str
    outcome: ProfileOutcome
    html: str | None = None
    source_code: ProfileSource = ProfileSource.CAPSPACE
    fallback_attempted: bool = False
    primary_url: str | None = None
    """The CapSpace address, set only when a fallback was tried."""
    primary_status: ProfileStatus | None = None
    fallback_status: ProfileStatus | None = None
    pages: tuple[FetchedPage, ...] = ()

    @property
    def contracts(self) -> tuple[ParsedContract, ...]:
        return (
            self.outcome.contracts if isinstance(self.outcome, ContractsFound) else ()
        )

    @property
    def status(self) -> ProfileStatus:
        if (
            isinstance(self.outcome, ContractsAbsent)
            and self.outcome.reason is AbsenceReason.NO_CONTRACTS
            and self.source_code is ProfileSource.CAPWAGES
        ):
            return ProfileStatus.NO_MATCHING_CONTRACTS
        if isinstance(self.outcome, (ContractsAbsent, ProfileFailure)):
            return ProfileStatus(self.outcome.reason.value)
        if self.source_code is ProfileSource.CAPWAGES and not self.covers_target:
            return ProfileStatus.NO_MATCHING_CONTRACTS
        return ProfileStatus.SUCCEEDED

    @property
    def error(self) -> str | None:
        return None if isinstance(self.outcome, ContractsFound) else self.outcome.detail

    @property
    def was_answered(self) -> bool:
        """Whether the last attempt of this player's CapSpace request got a response.

        An error status is a response, but one to an earlier attempt does not
        count. Fallback addresses in ``pages`` say nothing about it, even when
        this result came from one of them.
        """
        address = self.url if self.primary_url is None else self.primary_url
        return any(page.url == address for page in self.pages)

    @property
    def target_seasons_covered(self) -> frozenset[int]:
        targets = frozenset(self.candidate.missing_seasons)
        return frozenset(
            season.season_start_year
            for contract in self.contracts
            for season in contract.seasons
            if season.season_start_year in targets
        )

    @property
    def covers_target(self) -> bool:
        return len(self.target_seasons_covered) > 0


def build_parsed_profile(
    *,
    candidate: Candidate,
    url: str,
    contracts: tuple[ParsedContract, ...],
    html: str | None = None,
    source_code: ProfileSource = ProfileSource.CAPSPACE,
    fallback_attempted: bool = False,
    primary_url: str | None = None,
    primary_status: ProfileStatus | None = None,
    fallback_status: ProfileStatus | None = None,
) -> ProfileResult:
    outcome = (
        ContractsAbsent(reason=AbsenceReason.NO_CONTRACTS)
        if len(contracts) == 0
        else ContractsFound(first=contracts[0], remaining=contracts[1:])
    )
    return ProfileResult(
        candidate=candidate,
        url=url,
        outcome=outcome,
        html=html,
        source_code=source_code,
        fallback_attempted=fallback_attempted,
        primary_url=primary_url,
        primary_status=primary_status,
        fallback_status=fallback_status,
    )


@dataclass(slots=True, kw_only=True, frozen=True)
class ActiveContractProfile:
    player: ActivePlayer
    contracts: tuple[ParsedContract, ...]


@dataclass(slots=True, kw_only=True, frozen=True)
class ActiveContractSnapshot:
    profiles: tuple[ActiveContractProfile, ...]
    failed_slugs: tuple[str, ...]


@dataclass(slots=True, kw_only=True, frozen=True)
class ActiveSeasonWrite:
    contract_id: int
    external_id: str
    owning_team_id: int | None
    detail: ContractSeason


@dataclass(slots=True, kw_only=True, frozen=True)
class ActiveContractWrite:
    player_id: int
    source_id: int
    item: ActivePlayer
    contract: ParsedContract
    index: int
    signing_team_id: int | None
    owning_team_id: int | None


class CandidateSelection(StrEnum):
    """Which players a CapSpace contract run asks for, and for which seasons."""

    STAT_GAPS = auto()
    """Played seasons in the range that have no contract season yet."""
    CURRENT_ROSTER = auto()
    """Players on a roster in ``first_season``, for every season in the range."""


@dataclass(slots=True, kw_only=True, frozen=True)
class HistoricalContractLimits:
    maximum_workers: int = 8
    maximum_batch_size: int = 1000


@dataclass(slots=True, kw_only=True, frozen=True)
class HistoricalContractOptions:
    first_season: int = 2008
    last_season: int = 2025
    limit: int | None = None
    workers: int = 4
    batch_size: int = 100
    player_id: int | None = None
    nhl_id: str | None = None
    force: bool = False
    selection: CandidateSelection = CandidateSelection.STAT_GAPS
    limits: HistoricalContractLimits = field(default_factory=HistoricalContractLimits)


@dataclass(slots=True, kw_only=True, frozen=True)
class CurrentContractOptions:
    """Refresh of current and future contract seasons for rostered players."""

    season: int
    horizon_years: int = 8
    workers: int = 4
    batch_size: int = 100
    maximum_profile_failure_ratio: float = 0.02


@dataclass(slots=True, kw_only=True, frozen=True)
class ActiveContractOptions:
    minimum_players: int = 500
    minimum_profile_success_ratio: float = 0.98
    workers: int = 10


@dataclass(slots=True, kw_only=True, frozen=True)
class ProfileHttpOptions:
    capspace_base_url: str = "https://cap-space.com"
    capwages_base_url: str = "https://capwages.com"
    timeout: float = 30.0
    max_attempts: int = 4
    maximum_backoff: float = 8.0
    maximum_retry_after: float = 30.0
    retryable_statuses: tuple[int, ...] = (429, 500, 502, 503, 504)
    capwages_slug_suffixes: tuple[str, ...] = ("", "-1", "-2", "-3")
    capwages_fallback: bool = False
    """CapWages returns 403 to the ingestion client, so CapSpace is the only
    contract source unless this is turned back on."""
