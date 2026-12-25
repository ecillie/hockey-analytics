"""Roster fetching and completeness validation before writes."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)

from app.ingestor.pipeline.domain import (
    RosterPlayer,
    RosterSummary,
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


@runtime_checkable
class NhlRosterRepository(Protocol):
    def persist(self, snapshot: NhlRosterSnapshot) -> RosterSummary: ...


@dataclass(slots=True, kw_only=True, frozen=True)
class NhlRosterService:
    client: SourceClient
    repository: NhlRosterRepository
    options: NhlRosterOptions
    context: IngestionContext | None = None

    def ingest(self) -> RosterSummary:
        standings = validate_payload(
            self.client.get_json("https://api-web.nhle.com/v1/standings/now"),
            Standings,
            source="NHL rosters",
        )
        teams = parse_standings_teams(standings)
        unique = {team.abbreviation: team for team in teams}
        if violation := CountPolicy(
            source="NHL rosters teams", minimum=self.options.minimum_teams
        ).find_violation(len(unique)):
            raise violation
        players: list[RosterPlayer] = []
        for abbreviation in unique:
            roster = validate_payload(
                self.client.get_json(
                    f"https://api-web.nhle.com/v1/roster/{abbreviation}/current"
                ),
                Roster,
                source=f"NHL roster {abbreviation}",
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
                teams=tuple(unique.values()),
                players=tuple(players),
            )
        )
