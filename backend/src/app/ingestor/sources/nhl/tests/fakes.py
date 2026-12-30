"""In-memory NHL repositories for stage behavior tests."""

from collections.abc import Sequence
from dataclasses import dataclass, field

from app.ingestor.pipeline.landing import RawPayload
from app.ingestor.pipeline.domain import (
    NhlStatsSummary,
    RosterSummary,
    ScheduleSummary,
    WriteCounts,
)
from app.ingestor.sources.nhl.stats.rules import (
    NhlStatsSnapshot,
)
from app.ingestor.sources.nhl.rosters.rules import (
    NhlRosterSnapshot,
)
from app.ingestor.sources.nhl.schedule.rules import (
    ScheduleSnapshot,
)


@dataclass(slots=True, kw_only=True, frozen=True)
class MemoryNhlStatsRepository:
    snapshots: list[NhlStatsSnapshot] = field(default_factory=list)

    def persist(self, snapshot: NhlStatsSnapshot) -> NhlStatsSummary:
        self.snapshots.append(snapshot)
        skaters = sum(row.kind == "skater" for row in snapshot.rows)
        return NhlStatsSummary(
            skater=skaters,
            goalie=len(snapshot.rows) - skaters,
            team_stints=0,
            counts=WriteCounts(
                records_read=len(snapshot.rows),
                records_created=len(snapshot.rows),
                records_updated=0,
                records_skipped=0,
            ),
        )


def land_as_changed(source_code: str, payloads: Sequence[RawPayload]) -> bool:
    """Stand in for landing with no storage or database; nothing is ever skipped."""
    return False


@dataclass(slots=True, kw_only=True, frozen=True)
class MemoryRosterRepository:
    snapshots: list[NhlRosterSnapshot] = field(default_factory=list)

    def persist(self, snapshot: NhlRosterSnapshot) -> RosterSummary:
        self.snapshots.append(snapshot)
        return RosterSummary(
            teams=len(snapshot.teams), active_players=len(snapshot.players)
        )


@dataclass(slots=True, kw_only=True, frozen=True)
class MemoryScheduleRepository:
    snapshots: list[ScheduleSnapshot] = field(default_factory=list)

    def persist(self, snapshot: ScheduleSnapshot) -> ScheduleSummary:
        self.snapshots.append(snapshot)
        return ScheduleSummary(
            games=len(snapshot.games),
            counts=WriteCounts(
                records_read=snapshot.records_read,
                records_created=len(snapshot.games),
                records_updated=0,
                records_skipped=snapshot.records_read - len(snapshot.games),
            ),
        )
