"""Set-based reconstruction of canonical season-ending team assignments."""

from typing import Protocol, runtime_checkable

from sqlalchemy import (
    CTE,
    ColumnElement,
    Exists,
    Label,
    Select,
    SQLColumnExpression,
    Update,
    exists,
    func,
    literal,
    select,
    true,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection
from sqlalchemy.orm import aliased

from app.db.models import (
    DataSource,
    GoalieAdvancedSeasonStat,
    GoalieSeasonStat,
    PlayerTeamStint,
    SkaterAdvancedSeasonStat,
    SkaterSeasonStat,
)
from app.ingestor.derived.team_stints.policy import SeasonRangePolicy

type StatModel = (
    type[SkaterSeasonStat]
    | type[GoalieSeasonStat]
    | type[SkaterAdvancedSeasonStat]
    | type[GoalieAdvancedSeasonStat]
)


@runtime_checkable
class TeamStintQuery(Protocol):
    def __call__(
        self,
        connection: Connection,
        *,
        first_season: int | None = None,
        last_season: int | None = None,
    ) -> dict[str, int]: ...


def build_team_stint_params(
    first_season: int | None, last_season: int | None
) -> dict[str, int | None]:
    if violation := SeasonRangePolicy(
        first_season=first_season, last_season=last_season
    ).find_violation():
        raise violation
    return {"first_season": first_season, "last_season": last_season}


def select_candidates(
    model: StatModel,
    *,
    source_code: str,
    source_priority: int,
    row_filter: ColumnElement[bool],
    first_season: int | None,
    last_season: int | None,
) -> Select:
    statement = (
        select(
            model.player_id,
            model.season_start_year,
            model.team_id,
            model.games_played,
            literal(source_priority).label("source_priority"),
            model.source_id,
        )
        .join(DataSource, DataSource.id == model.source_id)
        .where(
            row_filter,
            model.stat_scope == "TEAM",
            model.team_id.is_not(None),
            DataSource.code == source_code,
        )
    )
    if first_season is not None:
        statement = statement.where(model.season_start_year >= first_season)
    if last_season is not None:
        statement = statement.where(model.season_start_year <= last_season)
    return statement


def build_canonical_assignments(
    first_season: int | None, last_season: int | None
) -> CTE:
    """Pick one team per player and season, preferring the NHL statistics."""
    stats = (
        select_candidates(
            model,
            source_code="nhl",
            source_priority=0,
            row_filter=model.game_type == 2,
            first_season=first_season,
            last_season=last_season,
        )
        for model in (SkaterSeasonStat, GoalieSeasonStat)
    )
    advanced = (
        select_candidates(
            model,
            source_code="moneypuck",
            source_priority=1,
            row_filter=model.situation == "all",
            first_season=first_season,
            last_season=last_season,
        )
        for model in (SkaterAdvancedSeasonStat, GoalieAdvancedSeasonStat)
    )
    candidates = union_all(*stats, *advanced).cte("candidates")
    return (
        select(
            candidates.c.player_id,
            candidates.c.season_start_year,
            candidates.c.team_id,
            candidates.c.source_id,
        )
        .distinct(candidates.c.player_id, candidates.c.season_start_year)
        .order_by(
            candidates.c.player_id,
            candidates.c.season_start_year,
            candidates.c.source_priority,
            candidates.c.games_played.desc().nulls_last(),
            candidates.c.team_id,
        )
        .cte("canonical")
    )


def season_has_tagged_stint(
    player_id: SQLColumnExpression[int], season_start_year: SQLColumnExpression[int]
) -> Exists:
    """Match when any stint of the player in the season names its source."""
    tagged = aliased(PlayerTeamStint)
    return exists().where(
        tagged.player_id == player_id,
        tagged.season_start_year == season_start_year,
        tagged.source_id.is_not(None),
    )


def select_missing_assignments(canonical: CTE) -> CTE:
    """Keep the picks with no tagged stint in the season and none for the team."""
    pick_is_stored = exists().where(
        PlayerTeamStint.player_id == canonical.c.player_id,
        PlayerTeamStint.season_start_year == canonical.c.season_start_year,
        PlayerTeamStint.team_id == canonical.c.team_id,
    )
    return (
        select(canonical)
        .where(
            ~season_has_tagged_stint(
                canonical.c.player_id, canonical.c.season_start_year
            ),
            ~pick_is_stored,
        )
        .cte("missing")
    )


def tag_untagged_stints(canonical: CTE) -> Update:
    """Tag the picked team's stints in seasons that have no tagged stint."""
    return (
        update(PlayerTeamStint)
        .where(
            PlayerTeamStint.player_id == canonical.c.player_id,
            PlayerTeamStint.season_start_year == canonical.c.season_start_year,
            PlayerTeamStint.team_id == canonical.c.team_id,
            PlayerTeamStint.source_id.is_(None),
            ~season_has_tagged_stint(
                PlayerTeamStint.player_id, PlayerTeamStint.season_start_year
            ),
        )
        .values(
            source_id=canonical.c.source_id,
            is_derived=True,
            updated_at=func.current_timestamp(),
        )
    )


def count_rows(rows: CTE, label: str) -> Label[int]:
    return select(func.count()).select_from(rows).scalar_subquery().label(label)


def plan_team_stint_backfill(
    connection: Connection,
    *,
    first_season: int | None = None,
    last_season: int | None = None,
) -> dict[str, int]:
    params = build_team_stint_params(first_season, last_season)
    canonical = build_canonical_assignments(**params)
    missing = select_missing_assignments(canonical)
    statement = select(
        count_rows(canonical, "canonical_assignments"),
        count_rows(missing, "missing_assignments"),
    )
    return dict(connection.execute(statement).mappings().one())


def apply_team_stint_backfill(
    connection: Connection,
    *,
    first_season: int | None = None,
    last_season: int | None = None,
) -> dict[str, int]:
    params = build_team_stint_params(first_season, last_season)
    canonical = build_canonical_assignments(**params)
    missing = select_missing_assignments(canonical)
    connection.execute(tag_untagged_stints(canonical))
    inserted = (
        insert(PlayerTeamStint)
        .from_select(
            [
                PlayerTeamStint.player_id,
                PlayerTeamStint.season_start_year,
                PlayerTeamStint.team_id,
                PlayerTeamStint.source_id,
                PlayerTeamStint.is_derived,
            ],
            select(
                missing.c.player_id,
                missing.c.season_start_year,
                missing.c.team_id,
                missing.c.source_id,
                true(),
            ).order_by(missing.c.season_start_year, missing.c.player_id),
        )
        .on_conflict_do_nothing()
        .returning(PlayerTeamStint.id)
        .cte("inserted")
    )
    statement = select(
        count_rows(canonical, "canonical_assignments"),
        count_rows(missing, "missing_assignments"),
        count_rows(inserted, "inserted_assignments"),
    )
    return dict(connection.execute(statement).mappings().one())
