"""Land fetched payloads in storage under their hash and record them."""

import hashlib
import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import exists, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection
from sqlalchemy.orm import aliased

from app.db.database import open_database_connection_transaction
from app.db.models.ingestion import IngestionRun, SourceRecord
from app.ingestor.pipeline.landing.domain import (
    RAW_PREFIX as RAW_PREFIX,
    RawPayload as RawPayload,
)
from app.ingestor.pipeline.landing.errors import (
    RawLandingError as RawLandingError,
    RawLandingIncomplete as RawLandingIncomplete,
)
from app.ingestor.pipeline.landing.schemas import RawLanding as RawLanding
from app.ingestor.pipeline.repository import load_source_ids
from app.ingestor.pipeline.tracking.domain import IngestionContext
from app.ingestor.pipeline.tracking.errors import UnknownIngestionSourceError
from app.ingestor.pipeline.tracking.ingestion_tracking import current_run_id
from app.util.environment import load_storage_settings
from app.util.storage import open_store
from app.util.storage.base import (
    ObjectExistsError,
    ObjectStore,
    StorageUnavailableError,
)


logger = logging.getLogger(__name__)

ENTITY_TYPE = "raw_payload"

# Set for one command run, so no source needs a parameter to be reloaded.
force_reload_enabled: ContextVar[bool] = ContextVar(
    "force_reload_enabled", default=False
)


@contextmanager
def force_reload(enabled: bool) -> Generator[None]:
    """Make is_unchanged skip nothing inside the block, when enabled."""
    token = force_reload_enabled.set(enabled)
    try:
        yield
    finally:
        force_reload_enabled.reset(token)


@dataclass(slots=True, kw_only=True, frozen=True)
class SourceLanding:
    """What one landing call stored, and whether the source can skip it."""

    landings: tuple[RawLanding, ...]
    unchanged: bool


def land_source(
    source_code: str, payloads: Sequence[RawPayload], *, batch: bool = False
) -> bool:
    """Land and commit one source's payloads; say whether it can skip them.

    Each external_key must capture every input that changes what gets persisted,
    such as the season or the target seasons, not only the URL. Otherwise the
    same bytes fetched for different inputs are wrongly skipped.
    """
    return land_source_pages(source_code, payloads, batch=batch).unchanged


def land_source_pages(
    source_code: str, payloads: Sequence[RawPayload], *, batch: bool = False
) -> SourceLanding:
    """land_source, also returning where each payload was stored."""
    settings = load_storage_settings()
    try:
        with (
            open_store(settings, settings.ingestion_container) as store,
            open_database_connection_transaction() as connection,
        ):
            landings = land_raw(
                store,
                connection,
                source_code=source_code,
                payloads=payloads,
                fetched_at=datetime.now(UTC),
            )
            return SourceLanding(
                landings=landings,
                unchanged=is_unchanged(connection, landings=landings, batch=batch),
            )
    except StorageUnavailableError as error:
        raise RawLandingError(source=source_code) from error


def land_after_failure(
    land: Callable[[], object],
    failure: Exception,
    context: IngestionContext | None,
) -> None:
    """Land what was received before failure, which the caller then raises.

    When landing raises too, its error replaces failure, and the Azure SDK raises
    from None, which hides failure from the traceback, so failure is logged here.
    """
    try:
        land()
    except Exception:
        log_fetch_failure(failure, context)
        raise


def log_fetch_failure(failure: Exception, context: IngestionContext | None) -> None:
    """Log a fetch error that a landing error is about to replace."""
    context_fields = {} if context is None else context.fields
    logger.warning(
        "Fetch failed before landing failed",
        exc_info=failure,
        extra=context_fields | {"event": "ingestion.fetch_failed"},
    )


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
    batch=True all be among them with no later run, whatever its status, having
    recorded one of those keys with another hash. Each external_key must capture
    every input that changes what gets persisted (season, target seasons), not
    only the URL. force or force_reload skips nothing. This only reads. A dry
    run does not call land_raw, so it has no landings to ask about.
    """
    run_id = current_run_id.get()
    forced = force or force_reload_enabled.get()
    if forced or len(landings) == 0 or run_id is None:
        return False
    previous_run_id = find_last_successful_run(connection, run_id)
    if previous_run_id is None:
        return False
    previous = load_run_set(connection, previous_run_id)
    landed = {(landing.external_key, landing.payload_hash) for landing in landings}
    if not batch:
        return landed == previous
    # A later run that stopped part way may still have persisted a changed batch.
    return landed <= previous and (
        load_pairs_recorded_since(
            connection,
            previous_run_id,
            external_keys={external_key for external_key, _ in landed},
        )
        <= landed
    )


def find_last_successful_run(connection: Connection, run_id: int) -> int | None:
    """The newest successful run of this run's job that landed payloads."""
    current = aliased(IngestionRun)
    return connection.execute(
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
    ).scalar_one_or_none()


def load_run_set(connection: Connection, run_id: int) -> set[tuple[str, str]]:
    """Every payload the run landed.

    Records are matched by run, not source: a run may land another source's pages.
    """
    rows = connection.execute(
        select(SourceRecord.external_key, SourceRecord.payload_hash).where(
            SourceRecord.ingestion_run_id == run_id,
            SourceRecord.entity_type == ENTITY_TYPE,
        )
    )
    return {(external_key, payload_hash) for external_key, payload_hash in rows}


def load_pairs_recorded_since(
    connection: Connection, run_id: int, *, external_keys: set[str]
) -> set[tuple[str, str]]:
    """What later runs of the run's job recorded under these keys."""
    earlier = aliased(IngestionRun)
    rows = connection.execute(
        select(SourceRecord.external_key, SourceRecord.payload_hash)
        .join(IngestionRun, IngestionRun.id == SourceRecord.ingestion_run_id)
        .join(
            earlier,
            (earlier.source_id == IngestionRun.source_id)
            & (earlier.job_name == IngestionRun.job_name),
        )
        .where(
            earlier.id == run_id,
            tuple_(IngestionRun.started_at, IngestionRun.id)
            > tuple_(earlier.started_at, earlier.id),
            SourceRecord.entity_type == ENTITY_TYPE,
            SourceRecord.external_key.in_(external_keys),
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
