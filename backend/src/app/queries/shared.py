"""Query parts shared across the read-only public API.

Holds the latest-stint lookup, the season lookups, the player columns and the
summary CTE. The CTE deliberately chooses TOTAL rows when present and otherwise aggregates team stints.
That rule prevents traded players from being counted twice while still supporting
seasons whose source has no TOTAL row.
"""

from sqlalchemy import (
    BigInteger,
    ColumnElement,
    Double,
    Integer,
    Label,
    Text,
    and_,
    bindparam,
    case,
    cast,
    extract,
    func,
    null,
    or_,
    select,
)
from sqlalchemy.orm import InstrumentedAttribute, aliased
from sqlalchemy.types import TypeEngine

from app.db.models import (
    Contract,
    ContractSeason,
    GoalieAdvancedSeasonStat,
    GoalieSeasonStat,
    ModelVersion,
    Player,
    PlayerTeamStint,
    Prediction,
    Season,
    SkaterAdvancedSeasonStat,
    SkaterSeasonStat,
    Team,
)

type SeasonStat = (
    SkaterSeasonStat
    | SkaterAdvancedSeasonStat
    | GoalieSeasonStat
    | GoalieAdvancedSeasonStat
)


# Team of the enclosing query's player: the latest season's open or last-ended stint.
LATEST_STINT = (
    select(PlayerTeamStint.team_id)
    .where(PlayerTeamStint.player_id == Player.id)
    .order_by(
        PlayerTeamStint.season_start_year.desc(),
        PlayerTeamStint.departed_on.is_(None).desc(),
        PlayerTeamStint.departed_on.desc().nulls_last(),
        PlayerTeamStint.joined_on.desc().nulls_last(),
        PlayerTeamStint.id.desc(),
    )
    .limit(1)
    .lateral()
)


def summed(column: InstrumentedAttribute, type_: type[TypeEngine]) -> Label:
    """Sum of ``column`` cast to ``type_``, under the column's own name."""
    return cast(func.sum(column), type_).label(column.key)


def prefer_total(stat: type[SeasonStat], *extra_grain: str) -> ColumnElement[bool]:
    """Keep TOTAL rows of ``stat``, or team rows where no TOTAL row exists."""
    total = aliased(stat, name="total")
    grain = ("player_id", "season_start_year", "game_type", *extra_grain)
    has_total = (
        select(total.id)
        .where(
            *(getattr(total, name) == getattr(stat, name) for name in grain),
            total.stat_scope == "TOTAL",
        )
        .exists()
    )
    return or_(stat.stat_scope == "TOTAL", ~has_total)


FULL_NAME = func.concat_ws(" ", Player.first_name, Player.last_name)

PLAYER_COLUMNS = (
    Player.id,
    Player.first_name,
    Player.last_name,
    FULL_NAME.label("full_name"),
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
)


_SEASON = bindparam("season", type_=Integer)

_TEAM_CHOICE = (
    select(
        PlayerTeamStint.player_id,
        PlayerTeamStint.season_start_year,
        Team.id.label("team_id"),
        Team.nhl_team_id,
        Team.abbreviation,
        Team.name.label("team_name"),
        Team.city.label("team_city"),
        Team.active.label("team_active"),
    )
    .distinct(PlayerTeamStint.player_id, PlayerTeamStint.season_start_year)
    .join(Team, Team.id == PlayerTeamStint.team_id)
    .where(PlayerTeamStint.season_start_year == _SEASON)
    .order_by(
        PlayerTeamStint.player_id,
        PlayerTeamStint.season_start_year,
        PlayerTeamStint.departed_on.is_(None).desc(),
        PlayerTeamStint.departed_on.desc().nulls_last(),
        PlayerTeamStint.joined_on.desc().nulls_last(),
        PlayerTeamStint.id.desc(),
    )
    .cte("team_choice")
)

_TRADITIONAL = (
    select(
        SkaterSeasonStat.player_id,
        summed(SkaterSeasonStat.games_played, Integer),
        summed(SkaterSeasonStat.goals, Integer),
        summed(SkaterSeasonStat.assists, Integer),
        summed(SkaterSeasonStat.points, Integer),
        summed(SkaterSeasonStat.plus_minus, Integer),
        summed(SkaterSeasonStat.penalty_minutes, Integer),
        summed(SkaterSeasonStat.power_play_goals, Integer),
        summed(SkaterSeasonStat.power_play_points, Integer),
        summed(SkaterSeasonStat.short_handed_goals, Integer),
        summed(SkaterSeasonStat.shots, Integer),
        case(
            (
                func.sum(SkaterSeasonStat.shots) > 0,
                cast(func.sum(SkaterSeasonStat.goals), Double)
                / func.sum(SkaterSeasonStat.shots),
            )
        ).label("shooting_percentage"),
    )
    .where(
        SkaterSeasonStat.season_start_year == _SEASON,
        SkaterSeasonStat.game_type == 2,
        prefer_total(SkaterSeasonStat),
    )
    .group_by(SkaterSeasonStat.player_id)
    .cte("traditional")
)

_HAS_ICE_TIME = func.sum(SkaterAdvancedSeasonStat.ice_time_seconds) > 0

_ADVANCED = (
    select(
        SkaterAdvancedSeasonStat.player_id,
        summed(SkaterAdvancedSeasonStat.ice_time_seconds, Double),
        summed(SkaterAdvancedSeasonStat.shifts, Integer),
        summed(SkaterAdvancedSeasonStat.game_score, Double),
        summed(SkaterAdvancedSeasonStat.individual_expected_goals, Double),
        summed(SkaterAdvancedSeasonStat.takeaways, Integer),
        summed(SkaterAdvancedSeasonStat.giveaways, Integer),
        summed(SkaterAdvancedSeasonStat.shots_blocked, Integer),
        summed(SkaterAdvancedSeasonStat.penalties, Integer),
        summed(SkaterAdvancedSeasonStat.penalties_drawn, Integer),
        case(
            (
                _HAS_ICE_TIME,
                func.sum(SkaterAdvancedSeasonStat.game_score)
                * 3600.0
                / func.sum(SkaterAdvancedSeasonStat.ice_time_seconds),
            )
        ).label("game_score_per_60"),
        case(
            (
                _HAS_ICE_TIME,
                func.sum(SkaterAdvancedSeasonStat.individual_expected_goals)
                * 3600.0
                / func.sum(SkaterAdvancedSeasonStat.ice_time_seconds),
            )
        ).label("expected_goals_per_60"),
        case(
            (
                _HAS_ICE_TIME,
                func.sum(
                    SkaterAdvancedSeasonStat.on_ice_expected_goals_pct
                    * SkaterAdvancedSeasonStat.ice_time_seconds
                )
                / func.sum(SkaterAdvancedSeasonStat.ice_time_seconds),
            )
        ).label("on_ice_expected_goals_pct"),
    )
    .where(
        SkaterAdvancedSeasonStat.season_start_year == _SEASON,
        SkaterAdvancedSeasonStat.game_type == 2,
        SkaterAdvancedSeasonStat.situation == "all",
        prefer_total(SkaterAdvancedSeasonStat, "situation"),
    )
    .group_by(SkaterAdvancedSeasonStat.player_id)
    .cte("advanced")
)

_GOALIE = (
    select(
        GoalieSeasonStat.player_id,
        summed(GoalieSeasonStat.games_played, Integer),
    )
    .where(
        GoalieSeasonStat.season_start_year == _SEASON,
        GoalieSeasonStat.game_type == 2,
        prefer_total(GoalieSeasonStat),
    )
    .group_by(GoalieSeasonStat.player_id)
    .cte("goalie")
)

_POSITION_GROUP = case((Player.primary_position == "D", "defense"), else_="forward")

_ELIGIBLE = (
    select(
        _ADVANCED.c.player_id,
        _POSITION_GROUP.label("position_group"),
        _ADVANCED.c.game_score_per_60,
        (
            _ADVANCED.c.ice_time_seconds / func.nullif(_TRADITIONAL.c.games_played, 0)
        ).label("toi_per_game"),
    )
    .select_from(_ADVANCED)
    .join(Player, Player.id == _ADVANCED.c.player_id)
    .outerjoin(_TRADITIONAL, _TRADITIONAL.c.player_id == _ADVANCED.c.player_id)
    .where(
        Player.primary_position != "G",
        _TRADITIONAL.c.games_played >= 20,
        _ADVANCED.c.ice_time_seconds > 0,
    )
    .cte("eligible")
)

_THRESHOLDS = (
    select(
        _ELIGIBLE.c.position_group,
        func.percentile_cont(0.20)
        .within_group(_ELIGIBLE.c.toi_per_game)
        .label("toi_threshold"),
    )
    .group_by(_ELIGIBLE.c.position_group)
    .cte("thresholds")
)

_REPLACEMENT = (
    select(
        _ELIGIBLE.c.position_group,
        func.percentile_cont(0.50)
        .within_group(_ELIGIBLE.c.game_score_per_60)
        .label("replacement_gs60"),
    )
    .join(_THRESHOLDS, _THRESHOLDS.c.position_group == _ELIGIBLE.c.position_group)
    .where(_ELIGIBLE.c.toi_per_game <= _THRESHOLDS.c.toi_threshold)
    .group_by(_ELIGIBLE.c.position_group)
    .cte("replacement")
)

_ACTIVE_MODEL = (
    select(ModelVersion.id, ModelVersion.version)
    .where(
        ModelVersion.active,
        ModelVersion.model_type.in_(("skater_value", "skater-value")),
    )
    .order_by(ModelVersion.created_at.desc())
    .limit(1)
    .cte("active_model")
)

_PROJECTION = (
    select(
        Prediction.player_id,
        cast(
            func.nullif(Prediction.input_features["predicted_hockey_value"].astext, ""),
            Double,
        ).label("projected_hockey_value"),
        _ACTIVE_MODEL.c.version.label("model_version"),
    )
    .distinct(Prediction.player_id)
    .join(_ACTIVE_MODEL, _ACTIVE_MODEL.c.id == Prediction.model_version_id)
    .where(
        Prediction.target_season == _SEASON + 1,
        Prediction.input_features.has_key("predicted_hockey_value"),
    )
    .order_by(Prediction.player_id, Prediction.created_at.desc())
    .cte("projection")
)

_CAP_HIT = (
    select(
        Contract.player_id,
        cast(func.max(ContractSeason.cap_hit_cents), BigInteger).label("cap_hit_cents"),
    )
    .join(ContractSeason, ContractSeason.contract_id == Contract.id)
    .where(ContractSeason.season_start_year == _SEASON)
    .group_by(Contract.player_id)
    .cte("cap_hit")
)

_HAS_REPLACEMENT = and_(
    _ADVANCED.c.game_score_per_60.is_not(None),
    _REPLACEMENT.c.replacement_gs60.is_not(None),
)

_GS60_ABOVE_REPLACEMENT = (
    _ADVANCED.c.game_score_per_60 - _REPLACEMENT.c.replacement_gs60
)

SUMMARY = (
    select(
        *PLAYER_COLUMNS,
        _TEAM_CHOICE.c.team_id,
        _TEAM_CHOICE.c.nhl_team_id,
        _TEAM_CHOICE.c.abbreviation,
        _TEAM_CHOICE.c.team_name,
        _TEAM_CHOICE.c.team_city,
        _TEAM_CHOICE.c.team_active,
        cast(_SEASON, Integer).label("season"),
        func.coalesce(_TRADITIONAL.c.games_played, _GOALIE.c.games_played).label(
            "games_played"
        ),
        _TRADITIONAL.c.goals,
        _TRADITIONAL.c.assists,
        _TRADITIONAL.c.points,
        _TRADITIONAL.c.plus_minus,
        _TRADITIONAL.c.penalty_minutes,
        _TRADITIONAL.c.power_play_goals,
        _TRADITIONAL.c.power_play_points,
        _TRADITIONAL.c.short_handed_goals,
        _TRADITIONAL.c.shots,
        _TRADITIONAL.c.shooting_percentage,
        _ADVANCED.c.ice_time_seconds,
        _ADVANCED.c.shifts,
        _ADVANCED.c.game_score,
        _ADVANCED.c.game_score_per_60,
        _ADVANCED.c.individual_expected_goals,
        _ADVANCED.c.expected_goals_per_60,
        _ADVANCED.c.on_ice_expected_goals_pct,
        _ADVANCED.c.takeaways,
        _ADVANCED.c.giveaways,
        _ADVANCED.c.shots_blocked,
        _ADVANCED.c.penalties,
        _ADVANCED.c.penalties_drawn,
        case(
            (
                _HAS_REPLACEMENT,
                _GS60_ABOVE_REPLACEMENT * _ADVANCED.c.ice_time_seconds / 3600.0,
            )
        ).label("hockey_value"),
        _PROJECTION.c.projected_hockey_value,
        case((_HAS_REPLACEMENT, _GS60_ABOVE_REPLACEMENT)).label(
            "gs60_above_replacement"
        ),
        case(
            (_PROJECTION.c.model_version.is_not(None), _PROJECTION.c.model_version),
            (
                _ADVANCED.c.game_score_per_60.is_not(None),
                func.coalesce(
                    select(_ACTIVE_MODEL.c.version).scalar_subquery(),
                    "replacement-level-v1",
                ),
            ),
        ).label("model_version"),
        _CAP_HIT.c.cap_hit_cents,
    )
    .select_from(Player)
    .outerjoin(_TEAM_CHOICE, _TEAM_CHOICE.c.player_id == Player.id)
    .outerjoin(_TRADITIONAL, _TRADITIONAL.c.player_id == Player.id)
    .outerjoin(_ADVANCED, _ADVANCED.c.player_id == Player.id)
    .outerjoin(_GOALIE, _GOALIE.c.player_id == Player.id)
    .outerjoin(_REPLACEMENT, _REPLACEMENT.c.position_group == _POSITION_GROUP)
    .outerjoin(_PROJECTION, _PROJECTION.c.player_id == Player.id)
    .outerjoin(_CAP_HIT, _CAP_HIT.c.player_id == Player.id)
    .cte("summary")
)


_HAS_STARTED = Season.start_year <= bindparam("latest_started_season")

SEASONS = (
    select(
        Season.start_year,
        Season.end_year,
        Season.label,
        Season.salary_cap_cents,
    )
    .where(_HAS_STARTED)
    .order_by(Season.start_year)
)


CURRENT_SEASON = select(func.max(Season.start_year)).where(_HAS_STARTED)


HAS_SEASON = select(
    select(Season.start_year)
    .where(Season.start_year == bindparam("season"), _HAS_STARTED)
    .exists()
)
