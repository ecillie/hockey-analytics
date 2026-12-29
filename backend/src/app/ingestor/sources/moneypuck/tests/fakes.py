"""In-memory MoneyPuck repository and landing for stage behavior tests."""

from collections.abc import Sequence
from dataclasses import dataclass, field

from app.ingestor.pipeline.domain import (
    MoneyPuckSummary,
    WriteCounts,
)
from app.ingestor.pipeline.landing import RawPayload
from app.ingestor.sources.moneypuck.rules import (
    MoneyPuckSnapshot,
)


def land_as_new(source_code: str, payloads: Sequence[RawPayload]) -> bool:
    """Stand in for land_source without storage: nothing is ever unchanged."""
    return False


@dataclass(slots=True, kw_only=True, frozen=True)
class MemoryMoneyPuckRepository:
    snapshots: list[MoneyPuckSnapshot] = field(default_factory=list)

    def persist(self, snapshot: MoneyPuckSnapshot) -> MoneyPuckSummary:
        self.snapshots.append(snapshot)
        skaters = sum(row.kind == "skater" for row in snapshot.rows)
        return MoneyPuckSummary(
            players=len({row.external_id for row in snapshot.rows}),
            skater=skaters,
            goalie=len(snapshot.rows) - skaters,
            counts=WriteCounts(
                records_read=sum(r.records_read for r in snapshot.quality),
                records_created=len(snapshot.rows),
                records_updated=0,
                records_skipped=sum(
                    r.duplicate_records + len(r.skipped) for r in snapshot.quality
                ),
            ),
        )
