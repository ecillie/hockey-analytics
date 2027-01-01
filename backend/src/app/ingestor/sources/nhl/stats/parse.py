"""NHL stats row parsing."""

from app.ingestor.pipeline.domain import (
    PlayerKind,
    StatRow,
    StatLayout,
)
from app.ingestor.pipeline.policy import (
    find_stat_violation,
)
from app.ingestor.pipeline.schemas import (
    GoalieStatRow,
    SkaterStatRow,
    validate_payload,
)
from app.ingestor.pipeline.util import (
    parse_number,
    order_team_abbreviations,
    normalize_position,
    hash_source_row,
)
from app.ingestor.sources.nhl.stats.rules import (
    StatsJob,
)


def normalize_stat_row(
    raw: dict[str, object], job: StatsJob, layout: StatLayout
) -> StatRow:
    source = f"NHL {job.kind} {job.season}/{job.game_type}"
    value = validate_payload(
        raw,
        SkaterStatRow if job.kind == PlayerKind.SKATER else GoalieStatRow,
        source=source,
    )
    if violation := find_stat_violation(job.kind, raw, source=source):
        raise violation
    return StatRow(
        kind=job.kind,
        external_id=str(value.playerId),
        season=job.season,
        name=next(
            (
                name
                for name in (value.skaterFullName, value.goalieFullName, value.lastName)
                if name is not None and name != ""
            ),
            "Unknown",
        ),
        position=normalize_position(value.positionCode, job.kind == PlayerKind.GOALIE),
        shoots_catches=value.shootsCatches,
        teams=order_team_abbreviations(value.teamAbbrevs),
        game_type=job.game_type,
        situation=None,
        metrics=tuple(
            parse_number(raw.get(spec.source_field), spec.integer)
            for spec in layout.metrics
        ),
        source_row_hash=hash_source_row(raw),
    )
