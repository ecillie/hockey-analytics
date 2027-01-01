"""MoneyPuck row validation and normalization into stat rows."""

import json

from app.ingestor.pipeline.domain import (
    PlayerKind,
    StatRow,
    StatLayout,
)
from app.ingestor.pipeline.schemas import (
    MoneyPuckRow,
    validate_payload,
)
from app.ingestor.pipeline.util import (
    parse_number,
    parse_team_abbreviation,
    normalize_position,
    hash_source_row,
)
from app.ingestor.sources.moneypuck.rules import build_report_source

DOTTED_TEAM_CODES = {"L.A": "LAK", "N.J": "NJD", "S.J": "SJS", "T.B": "TBL"}


def normalize_row(
    raw: dict[str, object], kind: PlayerKind, layout: StatLayout
) -> StatRow:
    value = validate_payload(
        raw,
        MoneyPuckRow,
        source=build_report_source(kind),
    )
    metrics = tuple(
        parse_number(raw.get(spec.source_field), spec.integer)
        for spec in layout.metrics
    )
    extra = {
        key: parse_number(item) if item not in (None, "") else None
        for key, item in raw.items()
    }
    code = ("" if value.team is None else value.team).strip().upper()
    team = parse_team_abbreviation(DOTTED_TEAM_CODES.get(code, code))
    return StatRow(
        kind=kind,
        external_id=str(value.playerId),
        season=value.season,
        name=value.name,
        position=normalize_position(value.position, kind == PlayerKind.GOALIE),
        teams=(team,) if team is not None else (),
        game_type=2,
        situation=value.situation[:24],
        metrics=metrics,
        source_row_hash=hash_source_row(raw),
        extra_metrics_json=json.dumps(extra),
    )
