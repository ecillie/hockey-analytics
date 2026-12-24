"""Roster fetching and completeness validation before writes."""

from dataclasses import dataclass
from typing import Protocol, runtime_checkable
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.services import (
    report_ingestion_progress,
)

from app.ingestor.pipeline.domain import (
    Player,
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
from app.ingestor.pipeline.util import (
    normalize_nationality,
    normalize_position,
)
from app.ingestor.sources.nhl.rosters.parse import extract_roster_player_name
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
        teams = tuple(
            Team(
                abbreviation=str(row.teamAbbrev),
                name=row.teamName,
                city=row.placeName,
            )
            for row in standings.standings
        )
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
            groups = (
                (False, roster.forwards),
                (False, roster.defensemen),
                (True, roster.goalies),
            )
            players.extend(
                RosterPlayer(
                    team=abbreviation,
                    birth_country=row.birthCountry,
                    player=Player(
                        external_id=str(row.id),
                        name=extract_roster_player_name(row.firstName, row.lastName),
                        birth_date=row.birthDate.isoformat()
                        if row.birthDate is not None
                        else None,
                        position=normalize_position(row.positionCode, goalie),
                        shoots_catches=row.shootsCatches,
                        nationality=normalize_nationality(row.birthCountry),
                    ),
                )
                for goalie, group in groups
                for row in group
            )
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
