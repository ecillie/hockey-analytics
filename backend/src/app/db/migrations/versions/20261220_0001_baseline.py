"""Create the TradeValue baseline schema and reference data from the models.

Revision ID: 20261220_0001
Revises: None
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = "20261220_0001"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "data_sources",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("code", sa.String(length=32), nullable=False),
        sa.Column("display_name", sa.String(length=100), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="data_sources_pkey"),
        sa.UniqueConstraint("code", name="data_sources_code_key"),
    )
    op.create_table(
        "players",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("first_name", sa.String(length=100), nullable=False),
        sa.Column("last_name", sa.String(length=100), nullable=False),
        sa.Column("birth_date", sa.Date(), nullable=True),
        sa.Column("primary_position", sa.String(length=3), nullable=True),
        sa.Column("shoots_catches", sa.CHAR(length=1), nullable=True),
        sa.Column("nationality", sa.String(length=3), nullable=True),
        sa.Column(
            "active", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column(
            "roster_status",
            postgresql.ENUM(
                "ACTIVE", "MINORS", "LTIR", "UNKNOWN", name="roster_status"
            ),
            server_default=sa.text("'UNKNOWN'"),
            nullable=False,
            comment="Roster classification used by cap calculations. UNKNOWN means the free sources did not provide enough evidence.",
        ),
        sa.Column(
            "roster_status_updated_at", sa.DateTime(timezone=True), nullable=True
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "primary_position IS NULL OR primary_position IN ('C', 'LW', 'RW', 'D', 'G', 'F')",
            name=op.f("players_valid_position"),
        ),
        sa.CheckConstraint(
            "shoots_catches IS NULL OR shoots_catches IN ('L', 'R')",
            name=op.f("players_valid_handedness"),
        ),
        sa.PrimaryKeyConstraint("id", name="players_pkey"),
    )
    op.create_index(
        "players_name_idx",
        "players",
        [sa.literal_column("lower(last_name)"), sa.literal_column("lower(first_name)")],
        unique=False,
    )
    op.create_index(
        "players_roster_status_idx", "players", ["roster_status"], unique=False
    )
    op.create_table(
        "seasons",
        sa.Column("start_year", sa.SmallInteger(), autoincrement=False, nullable=False),
        sa.Column("end_year", sa.SmallInteger(), nullable=False),
        sa.Column("label", sa.String(length=9), nullable=False),
        sa.Column("regular_start_date", sa.Date(), nullable=True),
        sa.Column("regular_end_date", sa.Date(), nullable=True),
        sa.Column("salary_cap_cents", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "end_year = start_year + 1", name=op.f("seasons_consecutive_years")
        ),
        sa.CheckConstraint(
            "regular_start_date IS NULL OR regular_end_date IS NULL OR regular_end_date >= regular_start_date",
            name=op.f("seasons_valid_dates"),
        ),
        sa.CheckConstraint(
            "salary_cap_cents IS NULL OR salary_cap_cents >= 0",
            name=op.f("seasons_positive_salary_cap"),
        ),
        sa.PrimaryKeyConstraint("start_year", name="seasons_pkey"),
        sa.UniqueConstraint("label", name="seasons_label_key"),
    )
    op.create_table(
        "teams",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("nhl_team_id", sa.Integer(), nullable=True),
        sa.Column("nhl_franchise_id", sa.Integer(), nullable=True),
        sa.Column("abbreviation", sa.String(length=4), nullable=False),
        sa.Column("name", sa.String(length=120), nullable=False),
        sa.Column("city", sa.String(length=120), nullable=True),
        sa.Column(
            "active", sa.Boolean(), server_default=sa.text("true"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="teams_pkey"),
        sa.UniqueConstraint("abbreviation", name="teams_abbreviation_key"),
        sa.UniqueConstraint("nhl_team_id", name="teams_nhl_team_id_key"),
    )
    op.create_table(
        "contracts",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("player_id", sa.BigInteger(), nullable=False),
        sa.Column("signing_team_id", sa.BigInteger(), nullable=True),
        sa.Column("source_id", sa.BigInteger(), nullable=True),
        sa.Column("external_id", sa.Text(), nullable=True),
        sa.Column("signed_on", sa.Date(), nullable=True),
        sa.Column("start_season", sa.SmallInteger(), nullable=False),
        sa.Column("end_season", sa.SmallInteger(), nullable=False),
        sa.Column("term_years", sa.SmallInteger(), nullable=False),
        sa.Column("contract_type", sa.String(length=32), nullable=True),
        sa.Column("expiry_status", sa.String(length=8), nullable=True),
        sa.Column("total_value_cents", sa.BigInteger(), nullable=True),
        sa.Column("average_value_cents", sa.BigInteger(), nullable=True),
        sa.Column(
            "is_entry_level",
            sa.Boolean(),
            server_default=sa.text("false"),
            nullable=False,
        ),
        sa.Column(
            "source_payload",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "expiry_status IS NULL OR expiry_status IN ('RFA', 'UFA')",
            name=op.f("contracts_valid_expiry_status"),
        ),
        sa.CheckConstraint(
            "average_value_cents IS NULL OR average_value_cents >= 0",
            name=op.f("contracts_nonnegative_average"),
        ),
        sa.CheckConstraint(
            "end_season >= start_season", name=op.f("contracts_valid_seasons")
        ),
        sa.CheckConstraint("term_years > 0", name=op.f("contracts_positive_term")),
        sa.CheckConstraint(
            "total_value_cents IS NULL OR total_value_cents >= 0",
            name=op.f("contracts_nonnegative_value"),
        ),
        sa.ForeignKeyConstraint(
            ["end_season"],
            ["seasons.start_year"],
            name="contracts_end_season_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="contracts_player_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["signing_team_id"],
            ["teams.id"],
            name="contracts_signing_team_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["data_sources.id"],
            name="contracts_source_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["start_season"],
            ["seasons.start_year"],
            name="contracts_start_season_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="contracts_pkey"),
    )
    op.create_index(
        "contracts_player_seasons_idx",
        "contracts",
        ["player_id", "start_season", "end_season"],
        unique=False,
    )
    op.create_index(
        "contracts_source_external_id_idx",
        "contracts",
        ["source_id", "external_id"],
        unique=True,
        postgresql_where=sa.text("source_id IS NOT NULL AND external_id IS NOT NULL"),
    )
    op.create_table(
        "games",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("nhl_game_id", sa.BigInteger(), nullable=False),
        sa.Column("season_start_year", sa.SmallInteger(), nullable=False),
        sa.Column("game_type", sa.SmallInteger(), nullable=False),
        sa.Column("game_date", sa.Date(), nullable=False),
        sa.Column("start_time_utc", sa.DateTime(timezone=True), nullable=True),
        sa.Column("away_team_id", sa.BigInteger(), nullable=False),
        sa.Column("home_team_id", sa.BigInteger(), nullable=False),
        sa.Column("venue", sa.String(length=200), nullable=True),
        sa.Column("game_state", sa.String(length=32), nullable=True),
        sa.Column("away_score", sa.SmallInteger(), nullable=True),
        sa.Column("home_score", sa.SmallInteger(), nullable=True),
        sa.Column("last_synced_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(away_score IS NULL OR away_score >= 0) AND (home_score IS NULL OR home_score >= 0)",
            name=op.f("games_nonnegative_scores"),
        ),
        sa.CheckConstraint(
            "away_team_id <> home_team_id", name=op.f("games_distinct_teams")
        ),
        sa.CheckConstraint(
            "game_type IN (1, 2, 3)", name=op.f("games_valid_game_type")
        ),
        sa.ForeignKeyConstraint(
            ["away_team_id"],
            ["teams.id"],
            name="games_away_team_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["home_team_id"],
            ["teams.id"],
            name="games_home_team_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["season_start_year"],
            ["seasons.start_year"],
            name="games_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="games_pkey"),
        sa.UniqueConstraint("nhl_game_id", name="games_nhl_game_id_key"),
    )
    op.create_index(
        "games_schedule_idx",
        "games",
        ["season_start_year", "game_type", "start_time_utc"],
        unique=False,
    )
    op.create_table(
        "ingestion_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("job_name", sa.String(length=120), nullable=False),
        sa.Column(
            "status",
            sa.String(length=16),
            server_default=sa.text("'running'"),
            nullable=False,
        ),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "records_read", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "records_created", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "records_updated", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column(
            "records_skipped", sa.Integer(), server_default=sa.text("0"), nullable=False
        ),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column(
            "metadata",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::JSONB"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'cancelled')",
            name=op.f("ingestion_runs_valid_status"),
        ),
        sa.CheckConstraint(
            "records_read >= 0 AND records_created >= 0 AND records_updated >= 0 AND records_skipped >= 0",
            name=op.f("ingestion_runs_nonnegative_counts"),
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["data_sources.id"],
            name="ingestion_runs_source_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="ingestion_runs_pkey"),
    )
    op.create_index(
        "ingestion_runs_recent_idx",
        "ingestion_runs",
        ["job_name", sa.literal_column("started_at DESC")],
        unique=False,
    )
    op.create_table(
        "ltir_overrides",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("player_id", sa.BigInteger(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "end_date IS NULL OR end_date >= start_date",
            name=op.f("ltir_overrides_valid_dates"),
        ),
        sa.ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="ltir_overrides_player_id_fkey",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="ltir_overrides_pkey"),
        comment="Manual LTIR date ranges. Active overrides take precedence over NHL and AHL roster feeds.",
    )
    op.create_index(
        "ltir_overrides_player_dates_idx",
        "ltir_overrides",
        ["player_id", "start_date", "end_date"],
        unique=False,
    )
    op.create_table(
        "model_versions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("model_type", sa.String(length=32), nullable=False),
        sa.Column("version", sa.String(length=64), nullable=False),
        sa.Column("artifact_uri", sa.Text(), nullable=False),
        sa.Column(
            "feature_schema", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column("training_start_season", sa.SmallInteger(), nullable=True),
        sa.Column("training_end_season", sa.SmallInteger(), nullable=True),
        sa.Column(
            "evaluation_metrics",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "active", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "training_start_season IS NULL OR training_end_season IS NULL OR training_end_season >= training_start_season",
            name=op.f("model_versions_valid_training_range"),
        ),
        sa.ForeignKeyConstraint(
            ["training_end_season"],
            ["seasons.start_year"],
            name="model_versions_training_end_season_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["training_start_season"],
            ["seasons.start_year"],
            name="model_versions_training_start_season_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="model_versions_pkey"),
        sa.UniqueConstraint(
            "model_type", "version", name="model_versions_model_version_key"
        ),
    )
    op.create_index(
        "model_versions_one_active_per_type_idx",
        "model_versions",
        ["model_type"],
        unique=True,
        postgresql_where=sa.text("active"),
    )
    op.create_table(
        "player_external_ids",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("player_id", sa.BigInteger(), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=False),
        sa.Column("source_slug", sa.Text(), nullable=True),
        sa.Column("source_name", sa.Text(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="player_external_ids_player_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["data_sources.id"],
            name="player_external_ids_source_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="player_external_ids_pkey"),
        sa.UniqueConstraint(
            "source_id", "external_id", name="player_external_ids_source_key"
        ),
    )
    op.create_index(
        "player_external_ids_player_idx",
        "player_external_ids",
        ["player_id", "source_id"],
        unique=False,
    )
    op.create_table(
        "player_team_stints",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("player_id", sa.BigInteger(), nullable=False),
        sa.Column("season_start_year", sa.SmallInteger(), nullable=False),
        sa.Column("team_id", sa.BigInteger(), nullable=False),
        sa.Column("joined_on", sa.Date(), nullable=True),
        sa.Column("departed_on", sa.Date(), nullable=True),
        sa.Column("roster_status", sa.String(length=32), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "departed_on IS NULL OR joined_on IS NULL OR departed_on >= joined_on",
            name=op.f("player_team_stints_valid_dates"),
        ),
        sa.ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="player_team_stints_player_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["season_start_year"],
            ["seasons.start_year"],
            name="player_team_stints_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name="player_team_stints_team_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="player_team_stints_pkey"),
    )
    op.create_index(
        "player_team_stints_identity_idx",
        "player_team_stints",
        [
            "player_id",
            "season_start_year",
            "team_id",
            sa.literal_column("coalesce(joined_on, DATE '0001-01-01')"),
        ],
        unique=True,
    )
    op.create_table(
        "contract_seasons",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("contract_id", sa.BigInteger(), nullable=False),
        sa.Column("season_start_year", sa.SmallInteger(), nullable=False),
        sa.Column("owning_team_id", sa.BigInteger(), nullable=True),
        sa.Column("base_salary_cents", sa.BigInteger(), nullable=True),
        sa.Column("signing_bonus_cents", sa.BigInteger(), nullable=True),
        sa.Column("performance_bonus_cents", sa.BigInteger(), nullable=True),
        sa.Column("total_cash_cents", sa.BigInteger(), nullable=True),
        sa.Column("cap_hit_cents", sa.BigInteger(), nullable=False),
        sa.Column("cap_percentage", sa.Numeric(precision=9, scale=8), nullable=True),
        sa.Column(
            "is_slide", sa.Boolean(), server_default=sa.text("false"), nullable=False
        ),
        sa.Column(
            "clauses",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(base_salary_cents IS NULL OR base_salary_cents >= 0) AND (signing_bonus_cents IS NULL OR signing_bonus_cents >= 0) AND (performance_bonus_cents IS NULL OR performance_bonus_cents >= 0) AND (total_cash_cents IS NULL OR total_cash_cents >= 0) AND cap_hit_cents >= 0",
            name=op.f("contract_seasons_nonnegative_money"),
        ),
        sa.CheckConstraint(
            "cap_percentage IS NULL OR cap_percentage >= 0",
            name=op.f("contract_seasons_nonnegative_cap_percentage"),
        ),
        sa.ForeignKeyConstraint(
            ["contract_id"],
            ["contracts.id"],
            name="contract_seasons_contract_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["owning_team_id"],
            ["teams.id"],
            name="contract_seasons_owning_team_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["season_start_year"],
            ["seasons.start_year"],
            name="contract_seasons_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="contract_seasons_pkey"),
        sa.UniqueConstraint(
            "contract_id",
            "season_start_year",
            name="contract_seasons_contract_year_key",
        ),
    )
    op.create_index(
        "contract_seasons_season_idx",
        "contract_seasons",
        ["season_start_year", "contract_id"],
        unique=False,
    )
    op.create_table(
        "goalie_advanced_season_stats",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("player_id", sa.BigInteger(), nullable=False),
        sa.Column("season_start_year", sa.SmallInteger(), nullable=False),
        sa.Column("team_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "stat_scope",
            sa.String(length=8),
            server_default=sa.text("'TEAM'"),
            nullable=False,
        ),
        sa.Column(
            "game_type", sa.SmallInteger(), server_default=sa.text("2"), nullable=False
        ),
        sa.Column("situation", sa.String(length=24), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("ingestion_run_id", sa.BigInteger(), nullable=True),
        sa.Column("games_played", sa.SmallInteger(), nullable=True),
        sa.Column("ice_time_seconds", sa.Double(), nullable=True),
        sa.Column("expected_goals_against", sa.Double(), nullable=True),
        sa.Column("goals_against", sa.Double(), nullable=True),
        sa.Column("unblocked_shot_attempts", sa.Integer(), nullable=True),
        sa.Column("blocked_shot_attempts", sa.Integer(), nullable=True),
        sa.Column("expected_rebounds", sa.Double(), nullable=True),
        sa.Column("rebounds", sa.Integer(), nullable=True),
        sa.Column("expected_freezes", sa.Double(), nullable=True),
        sa.Column("freezes", sa.Integer(), nullable=True),
        sa.Column("expected_shots_on_goal", sa.Double(), nullable=True),
        sa.Column("shots_on_goal", sa.Integer(), nullable=True),
        sa.Column("flurry_adjusted_expected_goals", sa.Double(), nullable=True),
        sa.Column("low_danger_shots", sa.Integer(), nullable=True),
        sa.Column("medium_danger_shots", sa.Integer(), nullable=True),
        sa.Column("high_danger_shots", sa.Integer(), nullable=True),
        sa.Column("low_danger_expected_goals", sa.Double(), nullable=True),
        sa.Column("medium_danger_expected_goals", sa.Double(), nullable=True),
        sa.Column("high_danger_expected_goals", sa.Double(), nullable=True),
        sa.Column("low_danger_goals", sa.Integer(), nullable=True),
        sa.Column("medium_danger_goals", sa.Integer(), nullable=True),
        sa.Column("high_danger_goals", sa.Integer(), nullable=True),
        sa.Column(
            "extra_metrics",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::JSONB"),
            nullable=False,
        ),
        sa.Column("source_row_hash", sa.String(length=128), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(stat_scope = 'TEAM' AND team_id IS NOT NULL) OR (stat_scope = 'TOTAL' AND team_id IS NULL)",
            name=op.f("goalie_advanced_stats_valid_scope"),
        ),
        sa.CheckConstraint(
            "game_type IN (2, 3)", name=op.f("goalie_advanced_stats_valid_game_type")
        ),
        sa.ForeignKeyConstraint(
            ["ingestion_run_id"],
            ["ingestion_runs.id"],
            name="goalie_advanced_season_stats_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="goalie_advanced_season_stats_player_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["season_start_year"],
            ["seasons.start_year"],
            name="goalie_advanced_season_stats_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["data_sources.id"],
            name="goalie_advanced_season_stats_source_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name="goalie_advanced_season_stats_team_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="goalie_advanced_season_stats_pkey"),
    )
    op.create_index(
        "goalie_advanced_stats_grain_idx",
        "goalie_advanced_season_stats",
        [
            "player_id",
            "season_start_year",
            sa.literal_column("COALESCE(team_id, 0)"),
            "stat_scope",
            "game_type",
            "situation",
            "source_id",
        ],
        unique=True,
    )
    op.create_index(
        "goalie_advanced_stats_training_idx",
        "goalie_advanced_season_stats",
        ["season_start_year", "situation", "player_id"],
        unique=False,
    )
    op.create_table(
        "goalie_season_stats",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("player_id", sa.BigInteger(), nullable=False),
        sa.Column("season_start_year", sa.SmallInteger(), nullable=False),
        sa.Column("team_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "stat_scope",
            sa.String(length=8),
            server_default=sa.text("'TEAM'"),
            nullable=False,
        ),
        sa.Column("game_type", sa.SmallInteger(), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("ingestion_run_id", sa.BigInteger(), nullable=True),
        sa.Column("games_played", sa.SmallInteger(), nullable=True),
        sa.Column("wins", sa.SmallInteger(), nullable=True),
        sa.Column("losses", sa.SmallInteger(), nullable=True),
        sa.Column("overtime_losses", sa.SmallInteger(), nullable=True),
        sa.Column("shots_against", sa.Integer(), nullable=True),
        sa.Column("saves", sa.Integer(), nullable=True),
        sa.Column("save_percentage", sa.Double(), nullable=True),
        sa.Column("goals_against", sa.Integer(), nullable=True),
        sa.Column("goals_against_average", sa.Double(), nullable=True),
        sa.Column("shutouts", sa.SmallInteger(), nullable=True),
        sa.Column("time_on_ice_seconds", sa.Integer(), nullable=True),
        sa.Column("source_row_hash", sa.String(length=128), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(stat_scope = 'TEAM' AND team_id IS NOT NULL) OR (stat_scope = 'TOTAL' AND team_id IS NULL)",
            name=op.f("goalie_season_stats_valid_scope"),
        ),
        sa.CheckConstraint(
            "game_type IN (2, 3)", name=op.f("goalie_season_stats_valid_game_type")
        ),
        sa.ForeignKeyConstraint(
            ["ingestion_run_id"],
            ["ingestion_runs.id"],
            name="goalie_season_stats_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="goalie_season_stats_player_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["season_start_year"],
            ["seasons.start_year"],
            name="goalie_season_stats_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["data_sources.id"],
            name="goalie_season_stats_source_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name="goalie_season_stats_team_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="goalie_season_stats_pkey"),
    )
    op.create_index(
        "goalie_season_stats_grain_idx",
        "goalie_season_stats",
        [
            "player_id",
            "season_start_year",
            sa.literal_column("COALESCE(team_id, 0)"),
            "stat_scope",
            "game_type",
            "source_id",
        ],
        unique=True,
    )
    op.create_index(
        "goalie_season_stats_player_history_idx",
        "goalie_season_stats",
        ["player_id", sa.literal_column("season_start_year DESC"), "game_type"],
        unique=False,
    )
    op.create_table(
        "player_game_stats",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("game_id", sa.BigInteger(), nullable=False),
        sa.Column("player_id", sa.BigInteger(), nullable=False),
        sa.Column("team_id", sa.BigInteger(), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("ingestion_run_id", sa.BigInteger(), nullable=True),
        sa.Column("position_type", sa.String(length=8), nullable=False),
        sa.Column("time_on_ice_seconds", sa.Integer(), nullable=True),
        sa.Column("goals", sa.SmallInteger(), nullable=True),
        sa.Column("assists", sa.SmallInteger(), nullable=True),
        sa.Column("points", sa.SmallInteger(), nullable=True),
        sa.Column("shots", sa.SmallInteger(), nullable=True),
        sa.Column("saves", sa.SmallInteger(), nullable=True),
        sa.Column("goals_against", sa.SmallInteger(), nullable=True),
        sa.Column(
            "extra_metrics",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::JSONB"),
            nullable=False,
        ),
        sa.Column("source_row_hash", sa.String(length=128), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "position_type IN ('skater', 'goalie')",
            name=op.f("player_game_stats_valid_position_type"),
        ),
        sa.ForeignKeyConstraint(
            ["game_id"],
            ["games.id"],
            name="player_game_stats_game_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["ingestion_run_id"],
            ["ingestion_runs.id"],
            name="player_game_stats_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="player_game_stats_player_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["data_sources.id"],
            name="player_game_stats_source_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name="player_game_stats_team_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="player_game_stats_pkey"),
        sa.UniqueConstraint(
            "game_id",
            "player_id",
            "team_id",
            "source_id",
            name="player_game_stats_row_key",
        ),
    )
    op.create_index(
        "player_game_stats_history_idx",
        "player_game_stats",
        ["player_id", sa.literal_column("game_id DESC")],
        unique=False,
    )
    op.create_table(
        "skater_advanced_season_stats",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("player_id", sa.BigInteger(), nullable=False),
        sa.Column("season_start_year", sa.SmallInteger(), nullable=False),
        sa.Column("team_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "stat_scope",
            sa.String(length=8),
            server_default=sa.text("'TEAM'"),
            nullable=False,
        ),
        sa.Column(
            "game_type", sa.SmallInteger(), server_default=sa.text("2"), nullable=False
        ),
        sa.Column("situation", sa.String(length=24), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("ingestion_run_id", sa.BigInteger(), nullable=True),
        sa.Column("games_played", sa.SmallInteger(), nullable=True),
        sa.Column("ice_time_seconds", sa.Double(), nullable=True),
        sa.Column("shifts", sa.Integer(), nullable=True),
        sa.Column("game_score", sa.Double(), nullable=True),
        sa.Column("individual_points", sa.SmallInteger(), nullable=True),
        sa.Column("individual_goals", sa.SmallInteger(), nullable=True),
        sa.Column("individual_primary_assists", sa.SmallInteger(), nullable=True),
        sa.Column("individual_secondary_assists", sa.SmallInteger(), nullable=True),
        sa.Column("individual_expected_goals", sa.Double(), nullable=True),
        sa.Column("individual_shots_on_goal", sa.Integer(), nullable=True),
        sa.Column("individual_unblocked_attempts", sa.Integer(), nullable=True),
        sa.Column("on_ice_expected_goals_pct", sa.Double(), nullable=True),
        sa.Column("shots_blocked", sa.Integer(), nullable=True),
        sa.Column("takeaways", sa.Integer(), nullable=True),
        sa.Column("giveaways", sa.Integer(), nullable=True),
        sa.Column("penalties", sa.Integer(), nullable=True),
        sa.Column("penalties_drawn", sa.Integer(), nullable=True),
        sa.Column("offensive_zone_shift_starts", sa.Integer(), nullable=True),
        sa.Column("defensive_zone_shift_starts", sa.Integer(), nullable=True),
        sa.Column("neutral_zone_shift_starts", sa.Integer(), nullable=True),
        sa.Column(
            "extra_metrics",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::JSONB"),
            nullable=False,
        ),
        sa.Column("source_row_hash", sa.String(length=128), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(stat_scope = 'TEAM' AND team_id IS NOT NULL) OR (stat_scope = 'TOTAL' AND team_id IS NULL)",
            name=op.f("skater_advanced_stats_valid_scope"),
        ),
        sa.CheckConstraint(
            "game_type IN (2, 3)", name=op.f("skater_advanced_stats_valid_game_type")
        ),
        sa.ForeignKeyConstraint(
            ["ingestion_run_id"],
            ["ingestion_runs.id"],
            name="skater_advanced_season_stats_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="skater_advanced_season_stats_player_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["season_start_year"],
            ["seasons.start_year"],
            name="skater_advanced_season_stats_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["data_sources.id"],
            name="skater_advanced_season_stats_source_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name="skater_advanced_season_stats_team_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="skater_advanced_season_stats_pkey"),
    )
    op.create_index(
        "skater_advanced_stats_grain_idx",
        "skater_advanced_season_stats",
        [
            "player_id",
            "season_start_year",
            sa.literal_column("COALESCE(team_id, 0)"),
            "stat_scope",
            "game_type",
            "situation",
            "source_id",
        ],
        unique=True,
    )
    op.create_index(
        "skater_advanced_stats_training_idx",
        "skater_advanced_season_stats",
        ["season_start_year", "situation", "player_id"],
        unique=False,
    )
    op.create_table(
        "skater_season_stats",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("player_id", sa.BigInteger(), nullable=False),
        sa.Column("season_start_year", sa.SmallInteger(), nullable=False),
        sa.Column("team_id", sa.BigInteger(), nullable=True),
        sa.Column(
            "stat_scope",
            sa.String(length=8),
            server_default=sa.text("'TEAM'"),
            nullable=False,
        ),
        sa.Column("game_type", sa.SmallInteger(), nullable=False),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("ingestion_run_id", sa.BigInteger(), nullable=True),
        sa.Column("games_played", sa.SmallInteger(), nullable=True),
        sa.Column("goals", sa.SmallInteger(), nullable=True),
        sa.Column("assists", sa.SmallInteger(), nullable=True),
        sa.Column("points", sa.SmallInteger(), nullable=True),
        sa.Column("plus_minus", sa.SmallInteger(), nullable=True),
        sa.Column("penalty_minutes", sa.SmallInteger(), nullable=True),
        sa.Column("power_play_goals", sa.SmallInteger(), nullable=True),
        sa.Column("power_play_points", sa.SmallInteger(), nullable=True),
        sa.Column("short_handed_goals", sa.SmallInteger(), nullable=True),
        sa.Column("shots", sa.SmallInteger(), nullable=True),
        sa.Column("shooting_percentage", sa.Double(), nullable=True),
        sa.Column("source_row_hash", sa.String(length=128), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "(stat_scope = 'TEAM' AND team_id IS NOT NULL) OR (stat_scope = 'TOTAL' AND team_id IS NULL)",
            name=op.f("skater_season_stats_valid_scope"),
        ),
        sa.CheckConstraint(
            "game_type IN (2, 3)", name=op.f("skater_season_stats_valid_game_type")
        ),
        sa.ForeignKeyConstraint(
            ["ingestion_run_id"],
            ["ingestion_runs.id"],
            name="skater_season_stats_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="skater_season_stats_player_id_fkey",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["season_start_year"],
            ["seasons.start_year"],
            name="skater_season_stats_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["data_sources.id"],
            name="skater_season_stats_source_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["team_id"],
            ["teams.id"],
            name="skater_season_stats_team_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="skater_season_stats_pkey"),
    )
    op.create_index(
        "skater_season_stats_grain_idx",
        "skater_season_stats",
        [
            "player_id",
            "season_start_year",
            sa.literal_column("COALESCE(team_id, 0)"),
            "stat_scope",
            "game_type",
            "source_id",
        ],
        unique=True,
    )
    op.create_index(
        "skater_season_stats_player_history_idx",
        "skater_season_stats",
        ["player_id", sa.literal_column("season_start_year DESC"), "game_type"],
        unique=False,
    )
    op.create_table(
        "source_records",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("ingestion_run_id", sa.BigInteger(), nullable=True),
        sa.Column("source_id", sa.BigInteger(), nullable=False),
        sa.Column("entity_type", sa.String(length=64), nullable=False),
        sa.Column("external_key", sa.Text(), nullable=False),
        sa.Column("payload_hash", sa.String(length=128), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column(
            "fetched_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["ingestion_run_id"],
            ["ingestion_runs.id"],
            name="source_records_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            ["data_sources.id"],
            name="source_records_source_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="source_records_pkey"),
        sa.UniqueConstraint(
            "source_id",
            "entity_type",
            "external_key",
            "payload_hash",
            name="source_records_version_key",
        ),
    )
    op.create_index(
        "source_records_lookup_idx",
        "source_records",
        [
            "source_id",
            "entity_type",
            "external_key",
            sa.literal_column("fetched_at DESC"),
        ],
        unique=False,
    )
    op.create_table(
        "predictions",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("model_version_id", sa.BigInteger(), nullable=False),
        sa.Column("player_id", sa.BigInteger(), nullable=True),
        sa.Column("target_season", sa.SmallInteger(), nullable=True),
        sa.Column("actual_contract_season_id", sa.BigInteger(), nullable=True),
        sa.Column("position_group", sa.String(length=16), nullable=False),
        sa.Column("predicted_aav_cents", sa.BigInteger(), nullable=True),
        sa.Column(
            "predicted_cap_percentage", sa.Numeric(precision=9, scale=8), nullable=True
        ),
        sa.Column(
            "input_features", postgresql.JSONB(astext_type=sa.Text()), nullable=False
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("CURRENT_TIMESTAMP"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "position_group IN ('forward', 'defense', 'goalie')",
            name=op.f("predictions_valid_position_group"),
        ),
        sa.CheckConstraint(
            "predicted_aav_cents IS NULL OR predicted_aav_cents >= 0",
            name=op.f("predictions_nonnegative_aav"),
        ),
        sa.CheckConstraint(
            "predicted_cap_percentage IS NULL OR predicted_cap_percentage >= 0",
            name=op.f("predictions_nonnegative_cap_percentage"),
        ),
        sa.ForeignKeyConstraint(
            ["actual_contract_season_id"],
            ["contract_seasons.id"],
            name="predictions_actual_contract_season_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["model_version_id"],
            ["model_versions.id"],
            name="predictions_model_version_id_fkey",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="predictions_player_id_fkey",
            ondelete="SET NULL",
        ),
        sa.ForeignKeyConstraint(
            ["target_season"],
            ["seasons.start_year"],
            name="predictions_target_season_fkey",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="predictions_pkey"),
    )
    op.create_index(
        "predictions_model_idx",
        "predictions",
        ["model_version_id", sa.literal_column("created_at DESC")],
        unique=False,
    )
    op.create_index(
        "predictions_player_history_idx",
        "predictions",
        ["player_id", sa.literal_column("created_at DESC")],
        unique=False,
    )

    op.execute(
        """
        INSERT INTO data_sources (code, display_name, base_url)
        VALUES
            ('nhl', 'NHL', 'https://www.nhl.com'),
            ('moneypuck', 'MoneyPuck', 'https://moneypuck.com'),
            ('capwages', 'CapWages', 'https://capwages.com'),
            ('capspace', 'CapSpace', 'https://cap-space.com'),
            ('ahl', 'AHL', 'https://theahl.com')
        """
    )
    op.execute(
        """
        INSERT INTO seasons (start_year, end_year, label, salary_cap_cents)
        VALUES
        (2005, 2006, '2005-06', 3900000000),
        (2006, 2007, '2006-07', 4400000000),
        (2007, 2008, '2007-08', 5030000000),
        (2008, 2009, '2008-09', 5670000000),
        (2009, 2010, '2009-10', 5680000000),
        (2010, 2011, '2010-11', 5940000000),
        (2011, 2012, '2011-12', 6430000000),
        (2012, 2013, '2012-13', 7020000000),
        (2013, 2014, '2013-14', 6430000000),
        (2014, 2015, '2014-15', 6900000000),
        (2015, 2016, '2015-16', 7140000000),
        (2016, 2017, '2016-17', 7300000000),
        (2017, 2018, '2017-18', 7500000000),
        (2018, 2019, '2018-19', 7950000000),
        (2019, 2020, '2019-20', 8150000000),
        (2020, 2021, '2020-21', 8150000000),
        (2021, 2022, '2021-22', 8150000000),
        (2022, 2023, '2022-23', 8250000000),
        (2023, 2024, '2023-24', 8350000000),
        (2024, 2025, '2024-25', 8800000000),
        (2025, 2026, '2025-26', 9550000000),
        (2026, 2027, '2026-27', 10400000000)
        """
    )


def downgrade() -> None:
    op.drop_index("predictions_player_history_idx", table_name="predictions")
    op.drop_index("predictions_model_idx", table_name="predictions")
    op.drop_table("predictions")
    op.drop_index("source_records_lookup_idx", table_name="source_records")
    op.drop_table("source_records")
    op.drop_index(
        "skater_season_stats_player_history_idx", table_name="skater_season_stats"
    )
    op.drop_index("skater_season_stats_grain_idx", table_name="skater_season_stats")
    op.drop_table("skater_season_stats")
    op.drop_index(
        "skater_advanced_stats_training_idx", table_name="skater_advanced_season_stats"
    )
    op.drop_index(
        "skater_advanced_stats_grain_idx", table_name="skater_advanced_season_stats"
    )
    op.drop_table("skater_advanced_season_stats")
    op.drop_index("player_game_stats_history_idx", table_name="player_game_stats")
    op.drop_table("player_game_stats")
    op.drop_index(
        "goalie_season_stats_player_history_idx", table_name="goalie_season_stats"
    )
    op.drop_index("goalie_season_stats_grain_idx", table_name="goalie_season_stats")
    op.drop_table("goalie_season_stats")
    op.drop_index(
        "goalie_advanced_stats_training_idx", table_name="goalie_advanced_season_stats"
    )
    op.drop_index(
        "goalie_advanced_stats_grain_idx", table_name="goalie_advanced_season_stats"
    )
    op.drop_table("goalie_advanced_season_stats")
    op.drop_index("contract_seasons_season_idx", table_name="contract_seasons")
    op.drop_table("contract_seasons")
    op.drop_index("player_team_stints_identity_idx", table_name="player_team_stints")
    op.drop_table("player_team_stints")
    op.drop_index("player_external_ids_player_idx", table_name="player_external_ids")
    op.drop_table("player_external_ids")
    op.drop_index(
        "model_versions_one_active_per_type_idx",
        table_name="model_versions",
        postgresql_where=sa.text("active"),
    )
    op.drop_table("model_versions")
    op.drop_index("ltir_overrides_player_dates_idx", table_name="ltir_overrides")
    op.drop_table("ltir_overrides")
    op.drop_index("ingestion_runs_recent_idx", table_name="ingestion_runs")
    op.drop_table("ingestion_runs")
    op.drop_index("games_schedule_idx", table_name="games")
    op.drop_table("games")
    op.drop_index(
        "contracts_source_external_id_idx",
        table_name="contracts",
        postgresql_where=sa.text("source_id IS NOT NULL AND external_id IS NOT NULL"),
    )
    op.drop_index("contracts_player_seasons_idx", table_name="contracts")
    op.drop_table("contracts")
    op.drop_table("teams")
    op.drop_table("seasons")
    op.drop_index("players_roster_status_idx", table_name="players")
    op.drop_index("players_name_idx", table_name="players")
    op.drop_table("players")
    op.drop_table("data_sources")
    op.execute("DROP TYPE IF EXISTS roster_status")
