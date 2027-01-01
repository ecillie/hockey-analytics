"""Contract models: a contract and its per-season cap figures."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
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


class Contract(Base):
    __tablename__ = "contracts"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False))
    player_id: Mapped[int] = mapped_column(BigInteger)
    signing_team_id: Mapped[int | None] = mapped_column(BigInteger)
    source_id: Mapped[int | None] = mapped_column(BigInteger)
    external_id: Mapped[str | None] = mapped_column(Text)
    signed_on: Mapped[date | None] = mapped_column(Date)
    start_season: Mapped[int] = mapped_column(SmallInteger)
    end_season: Mapped[int] = mapped_column(SmallInteger)
    term_years: Mapped[int] = mapped_column(SmallInteger)
    contract_type: Mapped[str | None] = mapped_column(String(32))
    expiry_status: Mapped[str | None] = mapped_column(String(8))
    total_value_cents: Mapped[int | None] = mapped_column(BigInteger)
    average_value_cents: Mapped[int | None] = mapped_column(BigInteger)
    is_entry_level: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    source_payload: Mapped[dict[str, object]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="contracts_pkey"),
        ForeignKeyConstraint(
            ["player_id"],
            ["players.id"],
            name="contracts_player_id_fkey",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["signing_team_id"],
            ["teams.id"],
            name="contracts_signing_team_id_fkey",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["source_id"],
            ["data_sources.id"],
            name="contracts_source_id_fkey",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["start_season"],
            ["seasons.start_year"],
            name="contracts_start_season_fkey",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["end_season"],
            ["seasons.start_year"],
            name="contracts_end_season_fkey",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "end_season >= start_season", name=conv("contracts_valid_seasons")
        ),
        CheckConstraint("term_years > 0", name=conv("contracts_positive_term")),
        CheckConstraint(
            "expiry_status IS NULL OR expiry_status IN ('RFA', 'UFA')",
            name=conv("contracts_valid_expiry_status"),
        ),
        CheckConstraint(
            "total_value_cents IS NULL OR total_value_cents >= 0",
            name=conv("contracts_nonnegative_value"),
        ),
        CheckConstraint(
            "average_value_cents IS NULL OR average_value_cents >= 0",
            name=conv("contracts_nonnegative_average"),
        ),
        Index(
            "contracts_source_external_id_idx",
            "source_id",
            "external_id",
            unique=True,
            postgresql_where=text("source_id IS NOT NULL AND external_id IS NOT NULL"),
        ),
        Index(
            "contracts_player_seasons_idx",
            "player_id",
            "start_season",
            "end_season",
        ),
    )


class ContractSeason(Base):
    __tablename__ = "contract_seasons"

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=False))
    contract_id: Mapped[int] = mapped_column(BigInteger)
    season_start_year: Mapped[int] = mapped_column(SmallInteger)
    owning_team_id: Mapped[int | None] = mapped_column(BigInteger)
    base_salary_cents: Mapped[int | None] = mapped_column(BigInteger)
    signing_bonus_cents: Mapped[int | None] = mapped_column(BigInteger)
    performance_bonus_cents: Mapped[int | None] = mapped_column(BigInteger)
    total_cash_cents: Mapped[int | None] = mapped_column(BigInteger)
    cap_hit_cents: Mapped[int] = mapped_column(BigInteger)
    cap_percentage: Mapped[Decimal | None] = mapped_column(Numeric(9, 8))
    is_slide: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))
    clauses: Mapped[dict[str, object]] = mapped_column(
        JSONB, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="contract_seasons_pkey"),
        ForeignKeyConstraint(
            ["contract_id"],
            ["contracts.id"],
            name="contract_seasons_contract_id_fkey",
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["season_start_year"],
            ["seasons.start_year"],
            name="contract_seasons_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["owning_team_id"],
            ["teams.id"],
            name="contract_seasons_owning_team_id_fkey",
            ondelete="RESTRICT",
        ),
        UniqueConstraint(
            "contract_id",
            "season_start_year",
            name="contract_seasons_contract_year_key",
        ),
        CheckConstraint(
            "(base_salary_cents IS NULL OR base_salary_cents >= 0)"
            " AND (signing_bonus_cents IS NULL OR signing_bonus_cents >= 0)"
            " AND (performance_bonus_cents IS NULL OR performance_bonus_cents >= 0)"
            " AND (total_cash_cents IS NULL OR total_cash_cents >= 0)"
            " AND cap_hit_cents >= 0",
            name=conv("contract_seasons_nonnegative_money"),
        ),
        CheckConstraint(
            "cap_percentage IS NULL OR cap_percentage >= 0",
            name=conv("contract_seasons_nonnegative_cap_percentage"),
        ),
        Index("contract_seasons_season_idx", "season_start_year", "contract_id"),
    )
