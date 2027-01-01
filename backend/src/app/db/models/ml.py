"""Machine-learning models: model versions and their predictions."""

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Identity,
    Index,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql.elements import conv

from app.db.models.base import Base


class ModelVersion(Base):
    __tablename__ = "model_versions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False))
    model_type: Mapped[str] = mapped_column(String(32))
    version: Mapped[str] = mapped_column(String(64))
    artifact_uri: Mapped[str] = mapped_column(Text)
    feature_schema: Mapped[dict[str, object]] = mapped_column(JSONB)
    training_start_season: Mapped[int | None] = mapped_column(SmallInteger)
    training_end_season: Mapped[int | None] = mapped_column(SmallInteger)
    evaluation_metrics: Mapped[dict[str, object]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="model_versions_pkey"),
        ForeignKeyConstraint(
            ["training_start_season"],
            ["seasons.start_year"],
            name="model_versions_training_start_season_fkey",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["training_end_season"],
            ["seasons.start_year"],
            name="model_versions_training_end_season_fkey",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "model_type", "version", name="model_versions_model_version_key"
        ),
        CheckConstraint(
            "training_start_season IS NULL"
            " OR training_end_season IS NULL"
            " OR training_end_season >= training_start_season",
            name=conv("model_versions_valid_training_range"),
        ),
        Index(
            "model_versions_one_active_per_type_idx",
            "model_type",
            unique=True,
            postgresql_where=text("active"),
        ),
    )


class Prediction(Base):
    __tablename__ = "predictions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False))
    model_version_id: Mapped[int] = mapped_column(BigInteger)
    player_id: Mapped[int | None] = mapped_column(BigInteger)
    target_season: Mapped[int | None] = mapped_column(SmallInteger)
    actual_contract_season_id: Mapped[int | None] = mapped_column(BigInteger)
    position_group: Mapped[str] = mapped_column(String(16))
    predicted_aav_cents: Mapped[int | None] = mapped_column(BigInteger)
    predicted_cap_percentage: Mapped[Decimal | None] = mapped_column(Numeric(9, 8))
    input_features: Mapped[dict[str, object]] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="predictions_pkey"),
        ForeignKeyConstraint(
            ["model_version_id"],
            ["model_versions.id"],
            name="predictions_model_version_id_fkey",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="predictions_player_id_fkey",
            ondelete="SET NULL",
        ),
        ForeignKeyConstraint(
            ["target_season"],
            ["seasons.start_year"],
            name="predictions_target_season_fkey",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["actual_contract_season_id"],
            ["contract_seasons.id"],
            name="predictions_actual_contract_season_id_fkey",
            ondelete="SET NULL",
        ),
        CheckConstraint(
            "position_group IN ('forward', 'defense', 'goalie')",
            name=conv("predictions_valid_position_group"),
        ),
        CheckConstraint(
            "predicted_aav_cents IS NULL OR predicted_aav_cents >= 0",
            name=conv("predictions_nonnegative_aav"),
        ),
        CheckConstraint(
            "predicted_cap_percentage IS NULL OR predicted_cap_percentage >= 0",
            name=conv("predictions_nonnegative_cap_percentage"),
        ),
        Index(
            "predictions_player_history_idx",
            "player_id",
            text("created_at DESC"),
        ),
        Index(
            "predictions_model_idx",
            "model_version_id",
            text("created_at DESC"),
        ),
    )
