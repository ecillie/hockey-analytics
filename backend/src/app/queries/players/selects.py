"""PostgreSQL queries for players."""

from sqlalchemy import (
    Integer,
    Text,
    bindparam,
    case,
    cast,
    desc,
    extract,
    func,
    null,
    select,
    true,
    union,
)

from app.db.models import (
    GoalieSeasonStat,
    Player,
    PlayerTeamStint,
    SkaterSeasonStat,
    Team,
)
from app.queries import shared

_FULL_NAME = func.concat_ws(" ", Player.first_name, Player.last_name)

_LATEST_STINT = shared.latest_stint(
    PlayerTeamStint.season_start_year.desc(),
    PlayerTeamStint.departed_on.is_(None).desc(),
    PlayerTeamStint.departed_on.desc().nulls_last(),
    PlayerTeamStint.joined_on.desc().nulls_last(),
    PlayerTeamStint.id.desc(),
)

PLAYER_IDENTITY = (
    select(
        Player.id,
        Player.first_name,
        Player.last_name,
        _FULL_NAME.label("full_name"),
        Player.birth_date,
        case(
            (Player.birth_date.is_(None), null()),
            else_=cast(
                extract("year", func.age(func.current_date(), Player.birth_date)),
                Integer,
            ),
        ).label("age"),
        Player.primary_position,
        Player.shoots_catches,
        Player.nationality,
        Player.active,
        cast(Player.roster_status, Text).label("roster_status"),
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


GOALIE_SQL = """
        WITH basic AS (
          SELECT SUM(g.games_played)::int games_played, SUM(g.wins)::int wins,
            SUM(g.losses)::int losses, SUM(g.overtime_losses)::int overtime_losses,
            SUM(g.shots_against)::int shots_against, SUM(g.saves)::int saves,
            CASE WHEN SUM(g.shots_against) > 0 THEN SUM(g.saves)::float / SUM(g.shots_against) END save_percentage,
            SUM(g.goals_against)::int goals_against, SUM(g.time_on_ice_seconds)::int time_on_ice_seconds,
            CASE WHEN SUM(g.time_on_ice_seconds) > 0 THEN SUM(g.goals_against) * 3600.0 / SUM(g.time_on_ice_seconds) END gaa,
            SUM(g.shutouts)::int shutouts
          FROM goalie_season_stats g WHERE g.player_id=:player_id AND g.season_start_year=:season AND g.game_type=2
            AND (g.stat_scope='TOTAL' OR NOT EXISTS (SELECT 1 FROM goalie_season_stats x WHERE x.player_id=g.player_id AND x.season_start_year=g.season_start_year AND x.game_type=2 AND x.stat_scope='TOTAL'))
        ), advanced AS (
          SELECT SUM(a.expected_goals_against)::float xga, SUM(a.goals_against)::float ga
          FROM goalie_advanced_season_stats a WHERE a.player_id=:player_id AND a.season_start_year=:season AND a.game_type=2 AND a.situation='all'
            AND (a.stat_scope='TOTAL' OR NOT EXISTS (SELECT 1 FROM goalie_advanced_season_stats x WHERE x.player_id=a.player_id AND x.season_start_year=a.season_start_year AND x.game_type=2 AND x.situation=a.situation AND x.stat_scope='TOTAL'))
        ) SELECT *, CASE WHEN xga IS NOT NULL AND ga IS NOT NULL THEN xga-ga END gsae FROM basic CROSS JOIN advanced
        """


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
    .where(_FULL_NAME.ilike(bindparam("q")))
    .order_by(Player.active.desc(), Player.last_name, Player.first_name, Player.id)
    .limit(bindparam("limit"))
)
