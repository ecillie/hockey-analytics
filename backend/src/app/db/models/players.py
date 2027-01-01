"""Players, their external identifiers, LTIR overrides and team stints."""

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    CHAR,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    SmallInteger,
    String,
    Text,
    PrimaryKeyConstraint,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ENUM
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import conv

from app.db.models.base import Base

roster_status_enum = ENUM(
    "ACTIVE",
    "MINORS",
    "LTIR",
    "UNKNOWN",
    name="roster_status",
    create_type=False,
)


class Player(Base):
    __tablename__ = "players"

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    first_name: Mapped[str] = mapped_column(String(100))
    last_name: Mapped[str] = mapped_column(String(100))
    birth_date: Mapped[date | None] = mapped_column(Date)
    primary_position: Mapped[str | None] = mapped_column(String(3))
    shoots_catches: Mapped[str | None] = mapped_column(CHAR(1))
    nationality: Mapped[str | None] = mapped_column(String(3))
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    roster_status: Mapped[str] = mapped_column(
        roster_status_enum,
        server_default=text("'UNKNOWN'"),
        comment=(
            "Roster classification used by cap calculations. UNKNOWN means the "
            "free sources did not provide enough evidence."
        ),
    )
    roster_status_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="players_pkey"),
        CheckConstraint(
            "primary_position IS NULL "
            "OR primary_position IN ('C', 'LW', 'RW', 'D', 'G', 'F')",
            name=conv("players_valid_position"),
        ),
        CheckConstraint(
            "shoots_catches IS NULL OR shoots_catches IN ('L', 'R')",
            name=conv("players_valid_handedness"),
        ),
        Index("players_name_idx", func.lower(last_name), func.lower(first_name)),
        Index("players_roster_status_idx", "roster_status"),
    )


class PlayerExternalId(Base):
    __tablename__ = "player_external_ids"

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    player_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "players.id", name="player_external_ids_player_id_fkey", ondelete="CASCADE"
        ),
    )
    source_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "data_sources.id",
            name="player_external_ids_source_id_fkey",
            ondelete="RESTRICT",
        ),
    )
    external_id: Mapped[str] = mapped_column(Text)
    source_slug: Mapped[str | None] = mapped_column(Text)
    source_name: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="player_external_ids_pkey"),
        UniqueConstraint(
            "source_id", "external_id", name="player_external_ids_source_key"
        ),
        Index("player_external_ids_player_idx", "player_id", "source_id"),
    )


class LtirOverride(Base):
    __tablename__ = "ltir_overrides"

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    player_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "players.id", name="ltir_overrides_player_id_fkey", ondelete="CASCADE"
        ),
    )
    start_date: Mapped[date] = mapped_column(Date)
    end_date: Mapped[date | None] = mapped_column(Date)
    notes: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="ltir_overrides_pkey"),
        CheckConstraint(
            "end_date IS NULL OR end_date >= start_date",
            name=conv("ltir_overrides_valid_dates"),
        ),
        Index("ltir_overrides_player_dates_idx", "player_id", "start_date", "end_date"),
        {
            "comment": (
                "Manual LTIR date ranges. Active overrides take precedence over "
                "NHL and AHL roster feeds."
            )
        },
    )


class PlayerTeamStint(Base):
    __tablename__ = "player_team_stints"

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    player_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "players.id", name="player_team_stints_player_id_fkey", ondelete="CASCADE"
        ),
    )
    season_start_year: Mapped[int] = mapped_column(
        SmallInteger,
        ForeignKey(
            "seasons.start_year",
            name="player_team_stints_season_start_year_fkey",
            ondelete="RESTRICT",
        ),
    )
    team_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "teams.id", name="player_team_stints_team_id_fkey", ondelete="RESTRICT"
        ),
    )
    joined_on: Mapped[date | None] = mapped_column(Date)
    departed_on: Mapped[date | None] = mapped_column(Date)
    roster_status: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    source_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "data_sources.id",
            name="player_team_stints_source_id_fkey",
            ondelete="RESTRICT",
        ),
    )
    is_derived: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))

    __table_args__ = (
        PrimaryKeyConstraint("id", name="player_team_stints_pkey"),
        CheckConstraint(
            "departed_on IS NULL OR joined_on IS NULL OR departed_on >= joined_on",
            name=conv("player_team_stints_valid_dates"),
        ),
        Index(
            "player_team_stints_identity_idx",
            "player_id",
            "season_start_year",
            "team_id",
            func.coalesce(joined_on, text("DATE '0001-01-01'")),
            unique=True,
        ),
    )
