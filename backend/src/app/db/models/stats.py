"""Models for games and the season, advanced season and per-game stat tables."""

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    Double,
    ForeignKey,
    Identity,
    Index,
    Integer,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.elements import conv

from app.db.models.base import Base

_NOW = text("CURRENT_TIMESTAMP")
_EMPTY_JSON = text("'{}'::JSONB")
_GRAIN_TEAM = text("COALESCE(team_id, 0)")
_SEASON_DESC = text("season_start_year DESC")


class Game(Base):
    __tablename__ = "games"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="games_pkey"),
        UniqueConstraint("nhl_game_id", name="games_nhl_game_id_key"),
        CheckConstraint("game_type IN (1, 2, 3)", name=conv("games_valid_game_type")),
        CheckConstraint(
            "away_team_id <> home_team_id", name=conv("games_distinct_teams")
        ),
        CheckConstraint(
            "(away_score IS NULL OR away_score >= 0) "
            "AND (home_score IS NULL OR home_score >= 0)",
            name=conv("games_nonnegative_scores"),
        ),
        Index("games_schedule_idx", "season_start_year", "game_type", "start_time_utc"),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    nhl_game_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    season_start_year: Mapped[int] = mapped_column(
        SmallInteger,
        ForeignKey(
            "seasons.start_year",
            name="games_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    game_type: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    game_date: Mapped[date] = mapped_column(Date, nullable=False)
    start_time_utc: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    away_team_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("teams.id", name="games_away_team_id_fkey", ondelete="RESTRICT"),
        nullable=False,
    )
    home_team_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey("teams.id", name="games_home_team_id_fkey", ondelete="RESTRICT"),
        nullable=False,
    )
    venue: Mapped[str | None] = mapped_column(String(200))
    game_state: Mapped[str | None] = mapped_column(String(32))
    away_score: Mapped[int | None] = mapped_column(SmallInteger)
    home_score: Mapped[int | None] = mapped_column(SmallInteger)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )


class SkaterSeasonStat(Base):
    __tablename__ = "skater_season_stats"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="skater_season_stats_pkey"),
        CheckConstraint(
            "(stat_scope = 'TEAM' AND team_id IS NOT NULL) "
            "OR (stat_scope = 'TOTAL' AND team_id IS NULL)",
            name=conv("skater_season_stats_valid_scope"),
        ),
        CheckConstraint(
            "game_type IN (2, 3)", name=conv("skater_season_stats_valid_game_type")
        ),
        Index(
            "skater_season_stats_grain_idx",
            "player_id",
            "season_start_year",
            _GRAIN_TEAM,
            "stat_scope",
            "game_type",
            "source_id",
            unique=True,
        ),
        Index(
            "skater_season_stats_player_history_idx",
            "player_id",
            _SEASON_DESC,
            "game_type",
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    player_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "players.id", name="skater_season_stats_player_id_fkey", ondelete="CASCADE"
        ),
        nullable=False,
    )
    season_start_year: Mapped[int] = mapped_column(
        SmallInteger,
        ForeignKey(
            "seasons.start_year",
            name="skater_season_stats_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    team_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "teams.id", name="skater_season_stats_team_id_fkey", ondelete="RESTRICT"
        ),
    )
    stat_scope: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default=text("'TEAM'")
    )
    game_type: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    source_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "data_sources.id",
            name="skater_season_stats_source_id_fkey",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    ingestion_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "ingestion_runs.id",
            name="skater_season_stats_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
    )
    games_played: Mapped[int | None] = mapped_column(SmallInteger)
    goals: Mapped[int | None] = mapped_column(SmallInteger)
    assists: Mapped[int | None] = mapped_column(SmallInteger)
    points: Mapped[int | None] = mapped_column(SmallInteger)
    plus_minus: Mapped[int | None] = mapped_column(SmallInteger)
    penalty_minutes: Mapped[int | None] = mapped_column(SmallInteger)
    power_play_goals: Mapped[int | None] = mapped_column(SmallInteger)
    power_play_points: Mapped[int | None] = mapped_column(SmallInteger)
    short_handed_goals: Mapped[int | None] = mapped_column(SmallInteger)
    shots: Mapped[int | None] = mapped_column(SmallInteger)
    shooting_percentage: Mapped[float | None] = mapped_column(Double)
    source_row_hash: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )


class GoalieSeasonStat(Base):
    __tablename__ = "goalie_season_stats"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="goalie_season_stats_pkey"),
        CheckConstraint(
            "(stat_scope = 'TEAM' AND team_id IS NOT NULL) "
            "OR (stat_scope = 'TOTAL' AND team_id IS NULL)",
            name=conv("goalie_season_stats_valid_scope"),
        ),
        CheckConstraint(
            "game_type IN (2, 3)", name=conv("goalie_season_stats_valid_game_type")
        ),
        Index(
            "goalie_season_stats_grain_idx",
            "player_id",
            "season_start_year",
            _GRAIN_TEAM,
            "stat_scope",
            "game_type",
            "source_id",
            unique=True,
        ),
        Index(
            "goalie_season_stats_player_history_idx",
            "player_id",
            _SEASON_DESC,
            "game_type",
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    player_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "players.id", name="goalie_season_stats_player_id_fkey", ondelete="CASCADE"
        ),
        nullable=False,
    )
    season_start_year: Mapped[int] = mapped_column(
        SmallInteger,
        ForeignKey(
            "seasons.start_year",
            name="goalie_season_stats_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    team_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "teams.id", name="goalie_season_stats_team_id_fkey", ondelete="RESTRICT"
        ),
    )
    stat_scope: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default=text("'TEAM'")
    )
    game_type: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    source_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "data_sources.id",
            name="goalie_season_stats_source_id_fkey",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    ingestion_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "ingestion_runs.id",
            name="goalie_season_stats_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
    )
    games_played: Mapped[int | None] = mapped_column(SmallInteger)
    wins: Mapped[int | None] = mapped_column(SmallInteger)
    losses: Mapped[int | None] = mapped_column(SmallInteger)
    overtime_losses: Mapped[int | None] = mapped_column(SmallInteger)
    shots_against: Mapped[int | None] = mapped_column(Integer)
    saves: Mapped[int | None] = mapped_column(Integer)
    save_percentage: Mapped[float | None] = mapped_column(Double)
    goals_against: Mapped[int | None] = mapped_column(Integer)
    goals_against_average: Mapped[float | None] = mapped_column(Double)
    shutouts: Mapped[int | None] = mapped_column(SmallInteger)
    time_on_ice_seconds: Mapped[int | None] = mapped_column(Integer)
    source_row_hash: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )


class SkaterAdvancedSeasonStat(Base):
    __tablename__ = "skater_advanced_season_stats"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="skater_advanced_season_stats_pkey"),
        CheckConstraint(
            "(stat_scope = 'TEAM' AND team_id IS NOT NULL) "
            "OR (stat_scope = 'TOTAL' AND team_id IS NULL)",
            name=conv("skater_advanced_stats_valid_scope"),
        ),
        CheckConstraint(
            "game_type IN (2, 3)", name=conv("skater_advanced_stats_valid_game_type")
        ),
        Index(
            "skater_advanced_stats_grain_idx",
            "player_id",
            "season_start_year",
            _GRAIN_TEAM,
            "stat_scope",
            "game_type",
            "situation",
            "source_id",
            unique=True,
        ),
        Index(
            "skater_advanced_stats_training_idx",
            "season_start_year",
            "situation",
            "player_id",
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    player_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "players.id",
            name="skater_advanced_season_stats_player_id_fkey",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    season_start_year: Mapped[int] = mapped_column(
        SmallInteger,
        ForeignKey(
            "seasons.start_year",
            name="skater_advanced_season_stats_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    team_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "teams.id",
            name="skater_advanced_season_stats_team_id_fkey",
            ondelete="RESTRICT",
        ),
    )
    stat_scope: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default=text("'TEAM'")
    )
    game_type: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("2")
    )
    situation: Mapped[str] = mapped_column(String(24), nullable=False)
    source_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "data_sources.id",
            name="skater_advanced_season_stats_source_id_fkey",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    ingestion_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "ingestion_runs.id",
            name="skater_advanced_season_stats_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
    )
    games_played: Mapped[int | None] = mapped_column(SmallInteger)
    ice_time_seconds: Mapped[float | None] = mapped_column(Double)
    shifts: Mapped[int | None] = mapped_column(Integer)
    game_score: Mapped[float | None] = mapped_column(Double)
    individual_points: Mapped[int | None] = mapped_column(SmallInteger)
    individual_goals: Mapped[int | None] = mapped_column(SmallInteger)
    individual_primary_assists: Mapped[int | None] = mapped_column(SmallInteger)
    individual_secondary_assists: Mapped[int | None] = mapped_column(SmallInteger)
    individual_expected_goals: Mapped[float | None] = mapped_column(Double)
    individual_shots_on_goal: Mapped[int | None] = mapped_column(Integer)
    individual_unblocked_attempts: Mapped[int | None] = mapped_column(Integer)
    on_ice_expected_goals_pct: Mapped[float | None] = mapped_column(Double)
    shots_blocked: Mapped[int | None] = mapped_column(Integer)
    takeaways: Mapped[int | None] = mapped_column(Integer)
    giveaways: Mapped[int | None] = mapped_column(Integer)
    penalties: Mapped[int | None] = mapped_column(Integer)
    penalties_drawn: Mapped[int | None] = mapped_column(Integer)
    offensive_zone_shift_starts: Mapped[int | None] = mapped_column(Integer)
    defensive_zone_shift_starts: Mapped[int | None] = mapped_column(Integer)
    neutral_zone_shift_starts: Mapped[int | None] = mapped_column(Integer)
    extra_metrics: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, server_default=_EMPTY_JSON
    )
    source_row_hash: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )


class GoalieAdvancedSeasonStat(Base):
    __tablename__ = "goalie_advanced_season_stats"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="goalie_advanced_season_stats_pkey"),
        CheckConstraint(
            "(stat_scope = 'TEAM' AND team_id IS NOT NULL) "
            "OR (stat_scope = 'TOTAL' AND team_id IS NULL)",
            name=conv("goalie_advanced_stats_valid_scope"),
        ),
        CheckConstraint(
            "game_type IN (2, 3)", name=conv("goalie_advanced_stats_valid_game_type")
        ),
        Index(
            "goalie_advanced_stats_grain_idx",
            "player_id",
            "season_start_year",
            _GRAIN_TEAM,
            "stat_scope",
            "game_type",
            "situation",
            "source_id",
            unique=True,
        ),
        Index(
            "goalie_advanced_stats_training_idx",
            "season_start_year",
            "situation",
            "player_id",
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    player_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "players.id",
            name="goalie_advanced_season_stats_player_id_fkey",
            ondelete="CASCADE",
        ),
        nullable=False,
    )
    season_start_year: Mapped[int] = mapped_column(
        SmallInteger,
        ForeignKey(
            "seasons.start_year",
            name="goalie_advanced_season_stats_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    team_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "teams.id",
            name="goalie_advanced_season_stats_team_id_fkey",
            ondelete="RESTRICT",
        ),
    )
    stat_scope: Mapped[str] = mapped_column(
        String(8), nullable=False, server_default=text("'TEAM'")
    )
    game_type: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, server_default=text("2")
    )
    situation: Mapped[str] = mapped_column(String(24), nullable=False)
    source_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "data_sources.id",
            name="goalie_advanced_season_stats_source_id_fkey",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    ingestion_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "ingestion_runs.id",
            name="goalie_advanced_season_stats_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
    )
    games_played: Mapped[int | None] = mapped_column(SmallInteger)
    ice_time_seconds: Mapped[float | None] = mapped_column(Double)
    expected_goals_against: Mapped[float | None] = mapped_column(Double)
    goals_against: Mapped[float | None] = mapped_column(Double)
    unblocked_shot_attempts: Mapped[int | None] = mapped_column(Integer)
    blocked_shot_attempts: Mapped[int | None] = mapped_column(Integer)
    expected_rebounds: Mapped[float | None] = mapped_column(Double)
    rebounds: Mapped[int | None] = mapped_column(Integer)
    expected_freezes: Mapped[float | None] = mapped_column(Double)
    freezes: Mapped[int | None] = mapped_column(Integer)
    expected_shots_on_goal: Mapped[float | None] = mapped_column(Double)
    shots_on_goal: Mapped[int | None] = mapped_column(Integer)
    flurry_adjusted_expected_goals: Mapped[float | None] = mapped_column(Double)
    low_danger_shots: Mapped[int | None] = mapped_column(Integer)
    medium_danger_shots: Mapped[int | None] = mapped_column(Integer)
    high_danger_shots: Mapped[int | None] = mapped_column(Integer)
    low_danger_expected_goals: Mapped[float | None] = mapped_column(Double)
    medium_danger_expected_goals: Mapped[float | None] = mapped_column(Double)
    high_danger_expected_goals: Mapped[float | None] = mapped_column(Double)
    low_danger_goals: Mapped[int | None] = mapped_column(Integer)
    medium_danger_goals: Mapped[int | None] = mapped_column(Integer)
    high_danger_goals: Mapped[int | None] = mapped_column(Integer)
    extra_metrics: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, server_default=_EMPTY_JSON
    )
    source_row_hash: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )


class PlayerGameStat(Base):
    __tablename__ = "player_game_stats"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="player_game_stats_pkey"),
        UniqueConstraint(
            "game_id",
            "player_id",
            "team_id",
            "source_id",
            name="player_game_stats_row_key",
        ),
        CheckConstraint(
            "position_type IN ('skater', 'goalie')",
            name=conv("player_game_stats_valid_position_type"),
        ),
        Index(
            "player_game_stats_history_idx",
            "player_id",
            text("game_id DESC"),
        ),
    )

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    game_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "games.id", name="player_game_stats_game_id_fkey", ondelete="CASCADE"
        ),
        nullable=False,
    )
    player_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "players.id", name="player_game_stats_player_id_fkey", ondelete="CASCADE"
        ),
        nullable=False,
    )
    team_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "teams.id", name="player_game_stats_team_id_fkey", ondelete="RESTRICT"
        ),
        nullable=False,
    )
    source_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "data_sources.id",
            name="player_game_stats_source_id_fkey",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    ingestion_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "ingestion_runs.id",
            name="player_game_stats_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
    )
    position_type: Mapped[str] = mapped_column(String(8), nullable=False)
    time_on_ice_seconds: Mapped[int | None] = mapped_column(Integer)
    goals: Mapped[int | None] = mapped_column(SmallInteger)
    assists: Mapped[int | None] = mapped_column(SmallInteger)
    points: Mapped[int | None] = mapped_column(SmallInteger)
    shots: Mapped[int | None] = mapped_column(SmallInteger)
    saves: Mapped[int | None] = mapped_column(SmallInteger)
    goals_against: Mapped[int | None] = mapped_column(SmallInteger)
    extra_metrics: Mapped[dict[str, object]] = mapped_column(
        JSONB, nullable=False, server_default=_EMPTY_JSON
    )
    source_row_hash: Mapped[str | None] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=_NOW
    )
