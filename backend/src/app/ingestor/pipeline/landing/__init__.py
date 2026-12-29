"""Land fetched payloads in storage under their hash and record them."""

import hashlib
from collections.abc import Sequence
from contextlib import suppress
from datetime import UTC, datetime

from sqlalchemy import exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection
from sqlalchemy.orm import aliased

from app.db.models.ingestion import IngestionRun, SourceRecord
from app.ingestor.pipeline.landing.domain import (
    RAW_PREFIX as RAW_PREFIX,
    RawPayload as RawPayload,
)
from app.ingestor.pipeline.landing.errors import RawLandingError as RawLandingError
from app.ingestor.pipeline.landing.schemas import RawLanding as RawLanding
from app.ingestor.pipeline.repository import load_source_ids
from app.ingestor.pipeline.tracking.errors import UnknownIngestionSourceError
from app.ingestor.pipeline.tracking.ingestion_tracking import current_run_id
from app.util.storage.base import (
    ObjectExistsError,
    ObjectStore,
    StorageUnavailableError,
)


ENTITY_TYPE = "raw_payload"


def land_raw(
    store: ObjectStore,
    connection: Connection,
    *,
    source_code: str,
    payloads: Sequence[RawPayload],
    fetched_at: datetime,
) -> tuple[RawLanding, ...]:
    """Store every payload, then record them in the caller's transaction."""
    if len(payloads) == 0:
        return ()
    source_id = load_source_ids(connection).get(source_code)
    if source_id is None:
        raise UnknownIngestionSourceError(source_code=source_code)
    landings = tuple(
        describe_payload(source_code, payload, fetched_at) for payload in payloads
    )
    for landing, payload in zip(landings, payloads, strict=True):
        write_payload(store, landing, payload.content)
    record_landings(connection, source_id, landings)
    return landings


def is_unchanged(
    connection: Connection,
    *,
    landings: Sequence[RawLanding],
    force: bool = False,
    batch: bool = False,
) -> bool:
    """Whether these landings repeat the job's last successful run.

    The landed (external_key, payload_hash) pairs must equal that run's, or with
    batch=True all be among them. This only reads. A dry run does not call
    land_raw, so it has no landings to ask about.
    """
    run_id = current_run_id.get()
    if force or len(landings) == 0 or run_id is None:
        return False
    previous = load_last_successful_set(connection, run_id)
    landed = {(landing.external_key, landing.payload_hash) for landing in landings}
    return landed <= previous if batch else landed == previous


def load_last_successful_set(
    connection: Connection, run_id: int
) -> set[tuple[str, str]]:
    """Every payload the newest successful run of this run's job landed.

    Records are matched by run, not source: a run may land another source's pages.
    """
    current = aliased(IngestionRun)
    previous = (
        select(IngestionRun.id)
        .join(
            current,
            (current.source_id == IngestionRun.source_id)
            & (current.job_name == IngestionRun.job_name),
        )
        .where(
            current.id == run_id,
            IngestionRun.id != run_id,
            IngestionRun.status == "succeeded",
            exists().where(
                SourceRecord.ingestion_run_id == IngestionRun.id,
                SourceRecord.entity_type == ENTITY_TYPE,
            ),
        )
        .order_by(IngestionRun.started_at.desc(), IngestionRun.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    rows = connection.execute(
        select(SourceRecord.external_key, SourceRecord.payload_hash).where(
            SourceRecord.ingestion_run_id == previous,
            SourceRecord.entity_type == ENTITY_TYPE,
        )
    )
    return {(external_key, payload_hash) for external_key, payload_hash in rows}


def describe_payload(
    source_code: str, payload: RawPayload, fetched_at: datetime
) -> RawLanding:
    digest = hashlib.sha256(payload.content).hexdigest()
    day = fetched_at.astimezone(UTC).date().isoformat()
    return RawLanding(
        source=source_code,
        external_key=payload.external_key,
        raw_uri=f"{RAW_PREFIX}{source_code}/{day}/{digest}",
        payload_hash=digest,
        fetched_at=fetched_at,
        content_type=payload.content_type,
    )


def write_payload(store: ObjectStore, landing: RawLanding, content: bytes) -> None:
    try:
        # The key ends in the content's hash, so an existing object is this one.
        with suppress(ObjectExistsError):
            store.write(landing.raw_uri, content)
    except StorageUnavailableError as error:
        raise RawLandingError(source=landing.source) from error


def record_landings(
    connection: Connection, source_id: int, landings: Sequence[RawLanding]
) -> None:
    run_id = current_run_id.get()
    values = [
        landing.model_dump(
            include={"external_key", "raw_uri", "payload_hash", "fetched_at"}
        )
        | {
            "source_id": source_id,
            "entity_type": ENTITY_TYPE,
            "ingestion_run_id": run_id,
        }
        for landing in landings
    ]
    connection.execute(
        insert(SourceRecord).on_conflict_do_nothing(
            index_elements=[
                SourceRecord.source_id,
                SourceRecord.entity_type,
                SourceRecord.external_key,
                SourceRecord.payload_hash,
                SourceRecord.ingestion_run_id,
            ]
        ),
        values,
    )
