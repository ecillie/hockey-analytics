"""Validate a bounded active CapWages fetch before opening its write transaction."""

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from contextlib import AbstractContextManager
from dataclasses import dataclass
from functools import partial
import hashlib
import json
from typing import Protocol, runtime_checkable
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)
from app.util.observability.domain import LogLevel

import requests
from app.ingestor.pipeline.contracts.domain import (
    ActiveContractProfile,
    ActiveContractSnapshot,
    ActivePlayer,
)
from app.ingestor.pipeline.contracts.errors import (
    ActiveProfileCoverageError,
)
from app.ingestor.pipeline.contracts.repository.http import (
    ActiveProfileResponse,
    ActiveSessionFactory,
)
from app.ingestor.pipeline.landing import (
    RawPayload,
    land_after_failure,
    land_source,
)
from app.ingestor.pipeline.repository.http import (
    report_request_recovery,
)
from app.ingestor.pipeline.contracts.domain import ActiveContractOptions
from app.ingestor.pipeline.contracts.policy import (
    find_active_option_violation,
)
from app.ingestor.sources.capwages.parse import (
    parse_active_index,
    parse_active_players,
    parse_active_profile,
)


INDEX_URL = "https://capwages.com/players/active"

# Takes a source code and its payloads; says whether they can be skipped.
type SourceLander = Callable[[str, Sequence[RawPayload]], bool]


@dataclass(slots=True, kw_only=True, frozen=True)
class StoredContractInputs:
    """The stored values, besides the pages, that decide what a run persists."""

    # Salary cap in cents by season start year.
    salary_caps: Mapping[int, int]
    # Team id by abbreviation.
    team_ids: Mapping[str, int]


@runtime_checkable
class ActiveContractRepository(Protocol):
    def load_stored_inputs(self) -> StoredContractInputs: ...

    def save_snapshot(
        self, snapshot: ActiveContractSnapshot
    ) -> dict[str, int | str]: ...


type ActiveRepositoryFactory = Callable[
    [], AbstractContextManager[ActiveContractRepository]
]


@dataclass(slots=True, kw_only=True, frozen=True)
class ActiveContractService:
    session_factory: ActiveSessionFactory
    repository_factory: ActiveRepositoryFactory
    context: IngestionContext | None = None
    land: SourceLander = land_source

    def fetch_page(self, url: str, *, timeout: float) -> ActiveProfileResponse:
        with self.session_factory() as session:
            response = session.get(url, timeout=timeout)
            response.raise_for_status()
            report_request_recovery(response, self.context)
            return response

    def fetch_profiles(
        self, players: tuple[ActivePlayer, ...], workers: int
    ) -> tuple[dict[str, ActiveProfileResponse], tuple[str, ...]]:
        """Each profile page by slug, and the slugs whose request failed."""
        pages: dict[str, ActiveProfileResponse] = {}
        failed: list[str] = []
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(
                    self.fetch_page, build_profile_url(player.slug), timeout=30
                ): player.slug
                for player in players
            }
            for future in as_completed(futures):
                slug = futures[future]
                try:
                    page = resolve_profile_future(future)
                except BaseException:
                    executor.shutdown(wait=False, cancel_futures=True)
                    raise
                if page is None:
                    failed.append(slug)
                if page is not None:
                    pages[slug] = page
        return pages, tuple(failed)

    def land_pages(self, pages: Mapping[str, ActiveProfileResponse]) -> bool:
        # Read in its own transaction, closed before the landing call opens one. A
        # change made after this read changes the keys of the next run, unless it
        # is reverted before that run reads again: then the pages can be skipped
        # although this run saved them with the changed value.
        with self.repository_factory() as repository:
            inputs = digest_stored_inputs(repository.load_stored_inputs())
        return self.land(
            "capwages",
            tuple(build_page_payload(url, page, inputs) for url, page in pages.items()),
        )

    def parse_index(
        self, index: ActiveProfileResponse, options: ActiveContractOptions
    ) -> tuple[ActivePlayer, ...]:
        """Read the players; an index that cannot be read is still landed."""
        try:
            active = parse_active_index(
                index.text, minimum_rows=options.minimum_players
            )
            return parse_active_players(active, minimum_rows=options.minimum_players)
        except Exception as failure:
            land_after_failure(
                partial(self.land_pages, {INDEX_URL: index}), failure, self.context
            )
            raise

    def parse_snapshot(
        self,
        players: tuple[ActivePlayer, ...],
        pages: Mapping[str, ActiveProfileResponse],
        failed: tuple[str, ...],
    ) -> ActiveContractSnapshot:
        contracts = {
            player.slug: parse_active_profile(pages[player.slug].text, slug=player.slug)
            for player in players
            if player.slug in pages
        }
        report_ingestion_progress(
            self.context,
            event="ingestion.profiles_fetched",
            values={
                "fetched": len(players),
                "validated": len(contracts),
                "failed": len(failed),
            },
            level=LogLevel.DEBUG,
        )
        return ActiveContractSnapshot(
            profiles=tuple(
                ActiveContractProfile(
                    player=player, contracts=contracts.get(player.slug, ())
                )
                for player in players
            ),
            failed_slugs=failed,
        )

    def run(self, options: ActiveContractOptions) -> dict[str, int | str]:
        if violation := find_active_option_violation(options):
            raise violation
        index = self.fetch_page(INDEX_URL, timeout=60)
        players = self.parse_index(index, options)
        pages, failed = self.fetch_profiles(players, options.workers)
        fetched = {INDEX_URL: index} | {
            build_profile_url(slug): page for slug, page in pages.items()
        }
        unchanged = self.land_pages(fetched)
        ratio = (len(players) - len(failed)) / len(players)
        if ratio < options.minimum_profile_success_ratio:
            raise ActiveProfileCoverageError(
                ratio=ratio, minimum=options.minimum_profile_success_ratio
            )
        if unchanged:
            return summarize_unchanged(players, failed, skipped=len(fetched))
        snapshot = self.parse_snapshot(players, pages, failed)
        report_ingestion_progress(
            self.context,
            event="ingestion.validated",
            values={"validated": len(snapshot.profiles)},
        )
        with self.repository_factory() as repository:
            return repository.save_snapshot(snapshot)


def build_profile_url(slug: str) -> str:
    return f"https://capwages.com/players/{slug}"


def digest_stored_inputs(inputs: StoredContractInputs) -> str:
    """A short digest that is equal whenever the caps and teams are equal."""
    encoded = json.dumps(
        [sorted(inputs.salary_caps.items()), sorted(inputs.team_ids.items())]
    )
    return hashlib.sha256(encoded.encode()).hexdigest()[:16]


def build_page_payload(
    url: str, page: ActiveProfileResponse, inputs: str
) -> RawPayload:
    # The URL names the player, and the digest stands for the stored salary caps
    # and teams that a page is saved with; no run option changes what it persists.
    # The bytes land as received; nothing is normalised or removed before hashing,
    # so any change to a page, a cap or a team reloads the whole set.
    return RawPayload(
        external_key=f"{url} inputs={inputs}",
        content=page.content,
        content_type="text/html",
    )


def summarize_unchanged(
    players: tuple[ActivePlayer, ...], failed: tuple[str, ...], *, skipped: int
) -> dict[str, int | str]:
    return {
        "players": len(players),
        "contracts": 0,
        "contract_seasons": 0,
        "profile_failures": len(failed),
        "records_read": 0,
        "records_created": 0,
        "records_updated": 0,
        "records_skipped": skipped,
        "reconciliation_policy": "retain_missing",
    }


def resolve_profile_future(
    future: Future[ActiveProfileResponse],
) -> ActiveProfileResponse | None:
    try:
        return future.result()
    except requests.RequestException:
        return None
