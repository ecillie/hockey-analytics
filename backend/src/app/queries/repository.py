"""Typed persistence boundary for read-only API operations."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from pydantic import TypeAdapter
from sqlalchemy import ColumnElement, Executable, func, literal_column, or_, select
from sqlalchemy.orm import Session

from app.api.domain import (
    CapRow,
    ContractRow,
    ContractSeasonRow,
    GoalieRow,
    IdentityRow,
    PlayerPage,
    PlayerQuery,
    SeasonRow,
    SummaryRow,
    TeamRow,
)
from app.queries import shared
from app.queries.contracts import selects as contracts_selects
from app.queries.players import selects as players_selects
from app.queries.teams import selects as teams_selects


@runtime_checkable
class ApiRepository(Protocol):
    def check_health(self) -> None: ...
    def current_season(self, latest: int) -> int | None: ...
    def has_season(self, season: int, latest: int) -> bool: ...
    def seasons(self, latest: int) -> tuple[SeasonRow, ...]: ...
    def player(self, player_id: int) -> IdentityRow | None: ...
    def team(self, team_id: int) -> TeamRow | None: ...
    def players(self, query: PlayerQuery) -> PlayerPage: ...
    def teams(self) -> tuple[TeamRow, ...]: ...
    def roster_counts(self, team_id: int) -> Mapping[str, int]: ...
    def roster(
        self, team_id: int, season: int, status: str | None
    ) -> tuple[SummaryRow, ...]: ...
    def summary_for_player(self, player_id: int, season: int) -> SummaryRow | None: ...
    def goalie(self, player_id: int, season: int) -> GoalieRow | None: ...
    def player_seasons(self, player_id: int) -> tuple[int, ...]: ...
    def leaders(
        self, season: int, position: str | None, team: str | None, limit: int
    ) -> tuple[SummaryRow, ...]: ...
    def contract(self, player_id: int, current_season: int) -> ContractRow | None: ...
    def contract_seasons(self, contract_id: int) -> tuple[ContractSeasonRow, ...]: ...
    def contract_players(self, team_id: int, season: int) -> tuple[int, ...]: ...
    def cap(self, team_id: int, season: int, relief: int) -> CapRow | None: ...
    def search_players(self, query: str, limit: int) -> tuple[int, ...]: ...
    def search_teams(self, query: str, limit: int) -> tuple[TeamRow, ...]: ...
    def overview(self, season: int) -> tuple[SummaryRow, ...]: ...


def contains_pattern(term: str) -> str:
    """LIKE pattern matching ``term`` literally, using PostgreSQL's backslash escape."""
    literal = term.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{literal}%"


def read_one[T](
    session: Session,
    statement: Executable,
    params: Mapping[str, object],
    row_type: type[T],
) -> T | None:
    row = session.execute(statement, params).mappings().first()
    return None if row is None else TypeAdapter(row_type).validate_python(dict(row))


def read_all[T](
    session: Session,
    statement: Executable,
    params: Mapping[str, object],
    row_type: type[T],
) -> tuple[T, ...]:
    rows = session.execute(statement, params).mappings()
    adapter = TypeAdapter(row_type)
    return tuple(adapter.validate_python(dict(row)) for row in rows)


def _select_summary_rows(
    session: Session,
    season: int,
    *criteria: ColumnElement[bool],
    order_by: tuple[ColumnElement, ...] = (shared.SUMMARY.c.id.asc(),),
    limit: int | None = None,
    offset: int | None = None,
) -> tuple[SummaryRow, ...]:
    statement = (
        select(shared.SUMMARY)
        .where(*criteria)
        .order_by(*order_by)
        .limit(limit)
        .offset(offset)
    )
    return read_all(session, statement, {"season": season}, SummaryRow)


@dataclass(slots=True, kw_only=True, frozen=True)
class SqlApiRepository:
    session: Session

    def check_health(self) -> None:
        self.session.execute(select(literal_column("1")))

    def current_season(self, latest: int) -> int | None:
        return self.session.execute(
            shared.CURRENT_SEASON, {"latest_started_season": latest}
        ).scalar_one_or_none()

    def has_season(self, season: int, latest: int) -> bool:
        return self.session.execute(
            shared.HAS_SEASON,
            {"season": season, "latest_started_season": latest},
        ).scalar_one()

    def seasons(self, latest: int) -> tuple[SeasonRow, ...]:
        return read_all(
            self.session,
            shared.SEASONS,
            {"latest_started_season": latest},
            SeasonRow,
        )

    def player(self, player_id: int) -> IdentityRow | None:
        return read_one(
            self.session,
            players_selects.PLAYER_IDENTITY,
            {"player_id": player_id},
            IdentityRow,
        )

    def team(self, team_id: int) -> TeamRow | None:
        return read_one(self.session, teams_selects.TEAM, {"team_id": team_id}, TeamRow)

    def players(self, query: PlayerQuery) -> PlayerPage:
        summary = shared.SUMMARY.c
        criteria = [
            or_(
                summary.games_played.is_not(None),
                summary.team_id.is_not(None),
                summary.cap_hit_cents.is_not(None),
            )
        ]
        if query.team is not None:
            criteria.append(func.upper(summary.abbreviation) == func.upper(query.team))
        if query.position is not None:
            criteria.append(summary.primary_position == query.position)
        if query.roster_status is not None:
            criteria.append(summary.roster_status == query.roster_status)
        if query.search is not None and query.search != "":
            criteria.append(summary.full_name.ilike(contains_pattern(query.search)))
        total = self.session.execute(
            select(func.count()).select_from(shared.SUMMARY).where(*criteria),
            {"season": query.season},
        ).scalar_one()
        columns = {
            "name": summary.full_name,
            "team": summary.abbreviation,
            "gamesPlayed": summary.games_played,
            "goals": summary.goals,
            "assists": summary.assists,
            "points": summary.points,
            "gameScore": summary.game_score,
            "gameScorePer60": summary.game_score_per_60,
            "hockeyValue": summary.hockey_value,
            "capHitCents": summary.cap_hit_cents,
        }
        column = columns[query.sort]
        direction = column.asc() if query.order == "asc" else column.desc()
        rows = _select_summary_rows(
            self.session,
            query.season,
            *criteria,
            order_by=(direction.nulls_last(), summary.id.asc()),
            limit=query.page_size,
            offset=(query.page - 1) * query.page_size,
        )
        return PlayerPage(rows=rows, total=total)

    def teams(self) -> tuple[TeamRow, ...]:
        return read_all(self.session, teams_selects.TEAMS, {}, TeamRow)

    def roster_counts(self, team_id: int) -> Mapping[str, int]:
        rows = self.session.execute(
            teams_selects.ROSTER_COUNTS, {"team_id": team_id}
        ).mappings()
        return {row["roster_status"]: row["count"] for row in rows}

    def roster(
        self, team_id: int, season: int, status: str | None
    ) -> tuple[SummaryRow, ...]:
        summary = shared.SUMMARY.c
        criteria = [summary.team_id == team_id]
        if status is not None:
            criteria.append(summary.roster_status == status)
        return _select_summary_rows(
            self.session,
            season,
            *criteria,
            order_by=(summary.full_name.asc(), summary.id.asc()),
            limit=100,
        )

    def summary_for_player(self, player_id: int, season: int) -> SummaryRow | None:
        rows = _select_summary_rows(
            self.session, season, shared.SUMMARY.c.id == player_id
        )
        return next(iter(rows), None)

    def goalie(self, player_id: int, season: int) -> GoalieRow | None:
        return read_one(
            self.session,
            players_selects.GOALIE,
            {"player_id": player_id, "season": season},
            GoalieRow,
        )

    def player_seasons(self, player_id: int) -> tuple[int, ...]:
        rows = self.session.execute(
            players_selects.PLAYER_SEASONS, {"player_id": player_id}
        ).scalars()
        return tuple(rows)

    def leaders(
        self, season: int, position: str | None, team: str | None, limit: int
    ) -> tuple[SummaryRow, ...]:
        summary = shared.SUMMARY.c
        criteria = [summary.hockey_value.is_not(None)]
        if position is not None:
            criteria.append(summary.primary_position == position)
        if team is not None:
            criteria.append(func.upper(summary.abbreviation) == func.upper(team))
        return _select_summary_rows(
            self.session,
            season,
            *criteria,
            order_by=(summary.hockey_value.desc().nulls_last(), summary.id.asc()),
            limit=limit,
        )

    def contract(self, player_id: int, current_season: int) -> ContractRow | None:
        return read_one(
            self.session,
            contracts_selects.CONTRACT,
            {"player_id": player_id, "current_season": current_season},
            ContractRow,
        )

    def contract_seasons(self, contract_id: int) -> tuple[ContractSeasonRow, ...]:
        return read_all(
            self.session,
            contracts_selects.CONTRACT_SEASONS,
            {"contract_id": contract_id},
            ContractSeasonRow,
        )

    def contract_players(self, team_id: int, season: int) -> tuple[int, ...]:
        return tuple(
            self.session.execute(
                contracts_selects.CONTRACT_PLAYERS,
                {"team_id": team_id, "season": season},
            ).scalars()
        )

    def cap(self, team_id: int, season: int, relief: int) -> CapRow | None:
        return read_one(
            self.session,
            teams_selects.CAP,
            {"team_id": team_id, "season": season, "buried_relief_cents": relief},
            CapRow,
        )

    def search_players(self, query: str, limit: int) -> tuple[int, ...]:
        return tuple(
            self.session.execute(
                players_selects.SEARCH_PLAYERS,
                {"q": contains_pattern(query), "limit": limit},
            ).scalars()
        )

    def search_teams(self, query: str, limit: int) -> tuple[TeamRow, ...]:
        return read_all(
            self.session,
            teams_selects.SEARCH_TEAMS,
            {"q": contains_pattern(query), "limit": limit},
            TeamRow,
        )

    def overview(self, season: int) -> tuple[SummaryRow, ...]:
        return _select_summary_rows(
            self.session, season, shared.SUMMARY.c.games_played.is_not(None)
        )
