"""PostgreSQL queries for players."""

from sqlalchemy import (
    Double,
    Integer,
    and_,
    bindparam,
    case,
    cast,
    desc,
    func,
    select,
    true,
    union,
)

from app.db.models import (
    GoalieAdvancedSeasonStat,
    GoalieSeasonStat,
    Player,
    PlayerTeamStint,
    SkaterSeasonStat,
    Team,
)
from app.queries import shared

_LATEST_STINT = shared.latest_stint(
    PlayerTeamStint.season_start_year.desc(),
    PlayerTeamStint.departed_on.is_(None).desc(),
    PlayerTeamStint.departed_on.desc().nulls_last(),
    PlayerTeamStint.joined_on.desc().nulls_last(),
    PlayerTeamStint.id.desc(),
)

PLAYER_IDENTITY = (
    select(
        *shared.PLAYER_COLUMNS,
        Team.id.label("team_id"),
        Team.nhl_team_id,
        Team.abbreviation,
        Team.name.label("team_name"),
        Team.city.label("team_city"),
        Team.active.label("team_active"),
    )
    .select_from(Player)
    .outerjoin(_LATEST_STINT, true())
    .outerjoin(Team, Team.id == _LATEST_STINT.c.team_id)
    .where(Player.id == bindparam("player_id"))
)


_BASIC = (
    select(
        shared.summed(GoalieSeasonStat.games_played, Integer),
        shared.summed(GoalieSeasonStat.wins, Integer),
        shared.summed(GoalieSeasonStat.losses, Integer),
        shared.summed(GoalieSeasonStat.overtime_losses, Integer),
        shared.summed(GoalieSeasonStat.shots_against, Integer),
        shared.summed(GoalieSeasonStat.saves, Integer),
        case(
            (
                func.sum(GoalieSeasonStat.shots_against) > 0,
                cast(func.sum(GoalieSeasonStat.saves), Double)
                / func.sum(GoalieSeasonStat.shots_against),
            )
        ).label("save_percentage"),
        shared.summed(GoalieSeasonStat.goals_against, Integer),
        shared.summed(GoalieSeasonStat.time_on_ice_seconds, Integer),
        case(
            (
                func.sum(GoalieSeasonStat.time_on_ice_seconds) > 0,
                func.sum(GoalieSeasonStat.goals_against)
                * 3600.0
                / func.sum(GoalieSeasonStat.time_on_ice_seconds),
            )
        ).label("gaa"),
        shared.summed(GoalieSeasonStat.shutouts, Integer),
    )
    .where(
        GoalieSeasonStat.player_id == bindparam("player_id"),
        GoalieSeasonStat.season_start_year == bindparam("season"),
        GoalieSeasonStat.game_type == 2,
        shared.prefer_total(GoalieSeasonStat),
    )
    .cte("basic")
)

_ADVANCED = (
    select(
        cast(func.sum(GoalieAdvancedSeasonStat.expected_goals_against), Double).label(
            "xga"
        ),
        cast(func.sum(GoalieAdvancedSeasonStat.goals_against), Double).label("ga"),
    )
    .where(
        GoalieAdvancedSeasonStat.player_id == bindparam("player_id"),
        GoalieAdvancedSeasonStat.season_start_year == bindparam("season"),
        GoalieAdvancedSeasonStat.game_type == 2,
        GoalieAdvancedSeasonStat.situation == "all",
        shared.prefer_total(GoalieAdvancedSeasonStat, "situation"),
    )
    .cte("advanced")
)

GOALIE = select(
    _BASIC,
    _ADVANCED,
    case(
        (
            and_(_ADVANCED.c.xga.is_not(None), _ADVANCED.c.ga.is_not(None)),
            _ADVANCED.c.xga - _ADVANCED.c.ga,
        )
    ).label("gsae"),
).select_from(_BASIC.join(_ADVANCED, true()))


_HISTORY = union(
    select(SkaterSeasonStat.season_start_year).where(
        SkaterSeasonStat.player_id == bindparam("player_id"),
        SkaterSeasonStat.game_type == 2,
    ),
    select(GoalieSeasonStat.season_start_year).where(
        GoalieSeasonStat.player_id == bindparam("player_id"),
        GoalieSeasonStat.game_type == 2,
    ),
).subquery("history")

PLAYER_SEASONS = (
    select(_HISTORY.c.season_start_year.label("season"))
    .distinct()
    .order_by(desc("season"))
    .limit(40)
)


SEARCH_PLAYERS = (
    select(Player.id)
    .where(shared.FULL_NAME.ilike(bindparam("q")))
    .order_by(Player.active.desc(), Player.last_name, Player.first_name, Player.id)
    .limit(bindparam("limit"))
)
