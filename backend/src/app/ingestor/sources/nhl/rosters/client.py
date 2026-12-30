"""Roster fetching and completeness validation before writes."""

import logging
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from app.ingestor.pipeline.landing import RawPayload, land_source
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)

from app.ingestor.pipeline.domain import (
    RosterPlayer,
    RosterSummary,
    Team,
)
from app.ingestor.pipeline.policy import CountPolicy
from app.ingestor.pipeline.repository.http import (
    SourceClient,
)
from app.ingestor.pipeline.schemas import (
    Standings,
    Roster,
    validate_payload,
)
from app.ingestor.sources.nhl.rosters.parse import (
    parse_roster_players,
    parse_standings_teams,
)
from app.ingestor.sources.nhl.rosters.rules import (
    NhlRosterOptions,
    NhlRosterSnapshot,
)
from app.ingestor.sources.nhl.stats.client import decode_page

logger = logging.getLogger(__name__)

# The one value that differs between two fetches of unchanged standings: the
# time of the request. Rosters are byte-identical and are kept as received.
STANDINGS_TIMESTAMP = re.compile(rb'("standingsDateTimeUtc"\s*:\s*)"[^"]*"')


@runtime_checkable
class NhlRosterRepository(Protocol):
    def persist(self, snapshot: NhlRosterSnapshot) -> RosterSummary: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlRosterService:
    client: SourceClient
    repository: NhlRosterRepository
    options: NhlRosterOptions
    context: IngestionContext | None = None
    land: Callable[[str, Sequence[RawPayload]], bool] = land_source

    def ingest(self) -> RosterSummary:
        received: list[RawPayload] = []
        try:
            teams = self.fetch_teams(received)
            rosters = {
                team.abbreviation: self.fetch_roster(team.abbreviation, received)
                for team in teams
            }
        except Exception as failure:
            if len(received) > 0:
                try:
                    self.land("nhl", tuple(received))
                except Exception:
                    # The storage error replaces the first error, and the Azure
                    # SDK raises from None, which hides it, so it is logged here.
                    context_fields = {} if self.context is None else self.context.fields
                    logger.warning(
                        "NHL roster fetch failed",
                        exc_info=failure,
                        extra=context_fields | {"event": "ingestion.fetch_failed"},
                    )
                    raise
            raise
        if self.land("nhl", tuple(received)):
            return RosterSummary(
                teams=0, active_players=0, records_skipped=len(received)
            )
        players: list[RosterPlayer] = []
        for abbreviation, content in rosters.items():
            source = f"NHL roster {abbreviation}"
            roster = validate_payload(
                decode_page(content, source=source), Roster, source=source
            )
            players.extend(parse_roster_players(roster, team=abbreviation))
        if violation := CountPolicy(
            source="NHL rosters players", minimum=self.options.minimum_active_players
        ).find_violation(len(players)):
            raise violation
        report_ingestion_progress(
            self.context,
            event="ingestion.validated",
            values={"validated": len(players)},
        )
        return self.repository.persist(
            NhlRosterSnapshot(
                season=self.options.season,
                teams=teams,
                players=tuple(players),
            )
        )

    def fetch_teams(self, received: list[RawPayload]) -> tuple[Team, ...]:
        """The teams of the current standings, whose body is added to `received`."""
        content = STANDINGS_TIMESTAMP.sub(
            rb'\1""',
            self.client.get_json_bytes("https://api-web.nhle.com/v1/standings/now"),
        )
        received.append(self.build_payload("standings", content))
        standings = validate_payload(
            decode_page(content, source="NHL rosters"),
            Standings,
            source="NHL rosters",
        )
        teams = {team.abbreviation: team for team in parse_standings_teams(standings)}
        if violation := CountPolicy(
            source="NHL rosters teams", minimum=self.options.minimum_teams
        ).find_violation(len(teams)):
            raise violation
        return tuple(teams.values())

    def fetch_roster(self, abbreviation: str, received: list[RawPayload]) -> bytes:
        content = self.client.get_json_bytes(
            f"https://api-web.nhle.com/v1/roster/{abbreviation}/current"
        )
        received.append(self.build_payload(f"roster/{abbreviation}", content))
        return content

    def build_payload(self, name: str, content: bytes) -> RawPayload:
        # The addresses name no season, which decides the stints that are saved,
        # so the key does: the same bytes are processed again after July 1.
        return RawPayload(
            external_key=f"{name}/{self.options.season}",
            content=content,
            content_type="application/json",
        )
