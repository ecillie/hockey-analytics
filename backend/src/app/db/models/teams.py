"""NHL teams."""

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Identity,
    Integer,
    PrimaryKeyConstraint,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models.base import Base


class Team(Base):
    __tablename__ = "teams"

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    nhl_team_id: Mapped[int | None] = mapped_column(Integer)
    nhl_franchise_id: Mapped[int | None] = mapped_column(Integer)
    abbreviation: Mapped[str] = mapped_column(String(4))
    name: Mapped[str] = mapped_column(String(120))
    city: Mapped[str | None] = mapped_column(String(120))
    active: Mapped[bool] = mapped_column(Boolean, server_default=text("true"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="teams_pkey"),
        UniqueConstraint("nhl_team_id", name="teams_nhl_team_id_key"),
        UniqueConstraint("abbreviation", name="teams_abbreviation_key"),
    )
