"""Data sources, seasons and ingestion bookkeeping."""

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    SmallInteger,
    String,
    Text,
    PrimaryKeyConstraint,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.schema import conv

from app.db.models.base import Base


class DataSource(Base):
    __tablename__ = "data_sources"

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    code: Mapped[str] = mapped_column(String(32))
    display_name: Mapped[str] = mapped_column(String(100))
    base_url: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="data_sources_pkey"),
        UniqueConstraint("code", name="data_sources_code_key"),
    )


class Season(Base):
    __tablename__ = "seasons"

    start_year: Mapped[int] = mapped_column(
        SmallInteger, primary_key=True, autoincrement=False
    )
    end_year: Mapped[int] = mapped_column(SmallInteger)
    label: Mapped[str] = mapped_column(String(9))
    regular_start_date: Mapped[date | None] = mapped_column(Date)
    regular_end_date: Mapped[date | None] = mapped_column(Date)
    salary_cap_cents: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("start_year", name="seasons_pkey"),
        UniqueConstraint("label", name="seasons_label_key"),
        CheckConstraint(
            "end_year = start_year + 1", name=conv("seasons_consecutive_years")
        ),
        CheckConstraint(
            "salary_cap_cents IS NULL OR salary_cap_cents >= 0",
            name=conv("seasons_positive_salary_cap"),
        ),
        CheckConstraint(
            "regular_start_date IS NULL OR regular_end_date IS NULL "
            "OR regular_end_date >= regular_start_date",
            name=conv("seasons_valid_dates"),
        ),
    )


class IngestionRun(Base):
    __tablename__ = "ingestion_runs"

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    source_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "data_sources.id", name="ingestion_runs_source_id_fkey", ondelete="RESTRICT"
        ),
    )
    job_name: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(16), server_default=text("'running'"))
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    records_read: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    records_created: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    records_updated: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    records_skipped: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    error_message: Mapped[str | None] = mapped_column(Text)
    run_metadata: Mapped[dict[str, object]] = mapped_column(
        "metadata", JSONB, server_default=text("'{}'::JSONB")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="ingestion_runs_pkey"),
        CheckConstraint(
            "status IN ('running', 'succeeded', 'failed', 'cancelled')",
            name=conv("ingestion_runs_valid_status"),
        ),
        CheckConstraint(
            "records_read >= 0 AND records_created >= 0 "
            "AND records_updated >= 0 AND records_skipped >= 0",
            name=conv("ingestion_runs_nonnegative_counts"),
        ),
        Index("ingestion_runs_recent_idx", "job_name", text("started_at DESC")),
    )


class SourceRecord(Base):
    __tablename__ = "source_records"

    id: Mapped[int] = mapped_column(
        BigInteger, Identity(always=False), primary_key=True
    )
    ingestion_run_id: Mapped[int | None] = mapped_column(
        BigInteger,
        ForeignKey(
            "ingestion_runs.id",
            name="source_records_ingestion_run_id_fkey",
            ondelete="SET NULL",
        ),
    )
    source_id: Mapped[int] = mapped_column(
        BigInteger,
        ForeignKey(
            "data_sources.id", name="source_records_source_id_fkey", ondelete="RESTRICT"
        ),
    )
    entity_type: Mapped[str] = mapped_column(String(64))
    external_key: Mapped[str] = mapped_column(Text)
    payload_hash: Mapped[str] = mapped_column(String(128))
    payload: Mapped[object | None] = mapped_column(JSONB(none_as_null=True))
    raw_uri: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str | None] = mapped_column(Text)
    fetched_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", name="source_records_pkey"),
        UniqueConstraint(
            "source_id",
            "entity_type",
            "external_key",
            "payload_hash",
            "ingestion_run_id",
            name="source_records_version_key",
            postgresql_nulls_not_distinct=True,
        ),
        Index(
            "source_records_lookup_idx",
            "source_id",
            "entity_type",
            "external_key",
            text("fetched_at DESC"),
        ),
    )
