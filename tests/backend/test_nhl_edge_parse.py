"""The NHL Edge payload models accept the captured shapes and reject broken ones."""

from collections.abc import Callable
from datetime import date
import importlib
import json
from pathlib import Path

import pytest

from app.ingestor.pipeline.errors import PayloadViolation
from app.ingestor.pipeline.schemas import validate_payload

pytestmark = [
    pytest.mark.unit,
    pytest.mark.xfail(
        strict=True,
        raises=ModuleNotFoundError,
        reason="awaiting implementation: app.ingestor.sources.nhl_edge.parse",
    ),
]

FIXTURES = Path(__file__).parent.joinpath("fixtures", "ingestion")
SAMPLES = {
    "SkatingSpeedDetail": "nhl_edge_skater_skating_speed_detail.json",
    "ShotSpeedDetail": "nhl_edge_skater_shot_speed_detail.json",
    "ZoneTimeDetail": "nhl_edge_skater_zone_time.json",
    "SpeedTopTen": "nhl_edge_skater_speed_top_10.json",
    "ShotTopTen": "nhl_edge_skater_shot_speed_top_10.json",
    "ZoneTopTen": "nhl_edge_skater_zone_time_top_10.json",
}


def _under(prefix: str, names: tuple[str, ...]) -> tuple[str, ...]:
    return tuple(f"{prefix}.{name}" for name in names)


def _field(name: str, children: tuple[str, ...]) -> tuple[str, ...]:
    return (name, *_under(name, children))


ZONES = ("offensive", "neutral", "defensive")
MEASURE = ("imperial", "metric")
PERIOD = ("number", "periodType", "maxRegulationPeriods")
NAMES = (*_field("firstName", ("default",)), *_field("lastName", ("default",)))
OVERLAY = (
    *_field("player", NAMES),
    "gameDate",
    "gameType",
    "timeInPeriod",
    *_field("awayTeam", ("abbrev", "score")),
    *_field("homeTeam", ("abbrev", "score")),
    *_field("gameOutcome", ("lastPeriodType",)),
    *_field("periodDescriptor", PERIOD),
)
GAME = (
    "gameDate",
    "gameType",
    "playerOnHomeTeam",
    "timeInPeriod",
    *_field("periodDescriptor", PERIOD),
    *_field("homeTeam", ("abbrev",)),
    *_field("awayTeam", ("abbrev",)),
)
RANKED_MEASURE = (*MEASURE, "percentile", *_field("leagueAvg", MEASURE))
BEST_MEASURE = (*RANKED_MEASURE, *_field("overlay", OVERLAY))
TOP_MEASURE = (*MEASURE, *_field("overlay", OVERLAY))
COUNT = ("value", "percentile", "leagueAvg")
PLAYER = _field(
    "player",
    (*NAMES, "slug", "position", "sweaterNumber", *_field("team", ("abbrev",))),
)

# Every field each model requires, as the dotted path an error must name.
REQUIRED = {
    "SkatingSpeedDetail": (
        "topSkatingSpeeds",
        *_under("topSkatingSpeeds.9", (*GAME, *_field("skatingSpeed", MEASURE))),
        *_field(
            "skatingSpeedDetails",
            (
                *_field("maxSkatingSpeed", BEST_MEASURE),
                *_field("burstsOver22", COUNT),
                *_field("bursts20To22", COUNT),
                *_field("bursts18To20", COUNT),
            ),
        ),
    ),
    "ShotSpeedDetail": (
        "hardestShots",
        *_under("hardestShots.9", (*GAME, *_field("shotSpeed", MEASURE))),
        *_field(
            "shotSpeedDetails",
            (
                *_field("topShotSpeed", BEST_MEASURE),
                *_field("avgShotSpeed", RANKED_MEASURE),
                *_field("shotAttemptsOver100", COUNT),
                *_field("shotAttempts90To100", COUNT),
                *_field("shotAttempts80To90", COUNT),
                *_field("shotAttempts70To80", COUNT),
            ),
        ),
    ),
    "ZoneTimeDetail": (
        "zoneTimeDetails",
        *_under(
            "zoneTimeDetails.3",
            (
                "strengthCode",
                *(
                    f"{zone}Zone{suffix}"
                    for zone in ZONES
                    for suffix in ("Pctg", "Percentile", "LeagueAvg")
                ),
            ),
        ),
        *_field(
            "zoneStarts",
            tuple(
                f"{zone}ZoneStarts{suffix}"
                for zone in ZONES
                for suffix in ("Pctg", "PctgPercentile")
            ),
        ),
    ),
    "SpeedTopTen": _under(
        "9",
        (
            *PLAYER,
            *_field("maxSpeed", TOP_MEASURE),
            "burstsOver22",
            "bursts20To22",
            "bursts18To20",
        ),
    ),
    "ShotTopTen": _under(
        "9",
        (
            *PLAYER,
            *_field("hardestShot", TOP_MEASURE),
            "shotAttemptsOver100",
            "shotAttempts90To100",
            "shotAttempts80To90",
            "shotAttempts70To80",
        ),
    ),
    "ZoneTopTen": _under("9", (*PLAYER, *(f"{zone}ZoneTime" for zone in ZONES))),
}

FRACTION_NAMES = {
    "percentile",
    *(
        f"{zone}Zone{suffix}"
        for zone in ZONES
        for suffix in (
            "Pctg",
            "Percentile",
            "LeagueAvg",
            "StartsPctg",
            "StartsPctgPercentile",
            "Time",
        )
    ),
}
MEASURE_NAMES = {"imperial", "metric", "leagueAvg"}
COUNT_NAMES = {
    "number",
    "maxRegulationPeriods",
    "score",
    "sweaterNumber",
    "value",
    "burstsOver22",
    "bursts20To22",
    "bursts18To20",
    "shotAttemptsOver100",
    "shotAttempts90To100",
    "shotAttempts80To90",
    "shotAttempts70To80",
}
TEXT_NAMES = {
    "default",
    "periodType",
    "lastPeriodType",
    "abbrev",
    "timeInPeriod",
    "strengthCode",
    "slug",
    "position",
}


def _leaves(model: str, names: set[str]) -> tuple[str, ...]:
    paths = REQUIRED[model]
    return tuple(
        path
        for path in paths
        if path.rsplit(".", 1)[-1] in names
        and not any(other.startswith(f"{path}.") for other in paths)
    )


def _sample(model: str):
    return json.loads(FIXTURES.joinpath(SAMPLES[model]).read_text())


def _holder(body: object, path: str) -> tuple[dict[str, object], str]:
    """Return the object holding the last key of a path the body already has."""
    *parents, leaf = path.split(".")
    node = body
    for key in parents:
        if isinstance(node, list):
            node = node[int(key)]
        else:
            assert isinstance(node, dict), path
            node = node[key]
    assert isinstance(node, dict) and leaf in node, path
    return node, leaf


def _with(body: object, path: str, value: object) -> object:
    holder, key = _holder(body, path)
    holder[key] = value
    return body


def _validate(model: str, body: object):
    parse = importlib.import_module("app.ingestor.sources.nhl_edge.parse")
    return validate_payload(body, getattr(parse, model), source="NHL Edge")


def _rejection(model: str, body: object) -> str:
    with pytest.raises(PayloadViolation) as violation:
        _validate(model, body)
    return violation.value.reason


def test_skating_speed_detail_sample_loads() -> None:
    result = _validate("SkatingSpeedDetail", _sample("SkatingSpeedDetail"))

    assert len(result.topSkatingSpeeds) == 10
    first = result.topSkatingSpeeds[0]
    assert first.gameDate == date(2025, 10, 8)
    assert first.playerOnHomeTeam is True
    assert (first.homeTeam.abbrev, first.awayTeam.abbrev) == ("EDM", "CGY")
    assert (first.skatingSpeed.imperial, first.skatingSpeed.metric) == (
        24.6119,
        39.609,
    )
    assert result.topSkatingSpeeds[9].gameDate == date(2025, 11, 1)
    details = result.skatingSpeedDetails
    best = details.maxSkatingSpeed
    assert (best.metric, best.percentile) == (39.6089, 0.9967)
    assert best.leagueAvg.imperial == 22.1684
    assert best.overlay.player.lastName.default == "McDavid"
    assert (best.overlay.homeTeam.score, best.overlay.awayTeam.score) == (3, 4)
    assert best.overlay.gameOutcome.lastPeriodType == "SO"
    assert best.overlay.gameOutcome.otPeriods is None
    over_22 = details.burstsOver22
    assert (over_22.value, over_22.percentile, over_22.leagueAvg) == (151, 1.0, 3.8472)
    assert details.bursts20To22.value == 530
    assert details.bursts18To20.value == 922


def test_shot_speed_detail_sample_loads() -> None:
    result = _validate("ShotSpeedDetail", _sample("ShotSpeedDetail"))

    assert len(result.hardestShots) == 10
    assert result.hardestShots[0].playerOnHomeTeam is False
    assert result.hardestShots[0].shotSpeed.metric == 132.05
    assert result.hardestShots[9].shotSpeed.imperial == 78.53
    details = result.shotSpeedDetails
    assert details.topShotSpeed.metric == 132.0467
    assert details.topShotSpeed.overlay.gameDate == date(2025, 11, 13)
    assert details.topShotSpeed.overlay.homeTeam.score == 5
    average = details.avgShotSpeed
    assert (average.imperial, average.percentile) == (48.3919, 0.2574)
    assert average.leagueAvg.metric == 85.603
    over_100 = details.shotAttemptsOver100
    assert (over_100.value, over_100.percentile, over_100.leagueAvg) == (0, 0.0, 0.0049)
    assert details.shotAttempts90To100.leagueAvg == 0.6399
    assert details.shotAttempts80To90.value == 5
    assert details.shotAttempts70To80.value == 56


def test_zone_time_detail_sample_loads() -> None:
    result = _validate("ZoneTimeDetail", _sample("ZoneTimeDetail"))

    strengths = {zone.strengthCode: zone for zone in result.zoneTimeDetails}
    assert {code: zone.offensiveZonePctg for code, zone in strengths.items()} == {
        "all": 0.47687929,
        "es": 0.45271129,
        "pp": 0.63524141,
        "pk": 0.36419038,
    }
    assert strengths["all"].neutralZonePercentile == 0.0541176470588
    assert strengths["all"].defensiveZoneLeagueAvg == 0.4011711
    assert result.zoneStarts.offensiveZoneStartsPctg == 0.4407
    assert result.zoneStarts.offensiveZoneStartsPctgPercentile == 0.9537
    assert result.zoneStarts.defensiveZoneStartsPctg == 0.2476


def test_speed_top_ten_sample_loads_in_rank_order() -> None:
    rows = _validate("SpeedTopTen", _sample("SpeedTopTen")).root

    assert [row.player.player_id for row in rows] == [
        8479359,
        8477492,
        8478402,
        8483431,
        8482105,
        8484186,
        8482259,
        8479675,
        8481043,
        8480015,
    ]
    first = rows[0]
    assert (first.player.position, first.player.sweaterNumber) == ("L", 29)
    assert first.player.team.abbrev == "BUF"
    assert first.maxSpeed.metric == 40.1352
    assert first.maxSpeed.overlay.gameDate == date(2026, 3, 12)
    assert (first.burstsOver22, first.bursts20To22, first.bursts18To20) == (
        14,
        183,
        502,
    )
    assert rows[2].player.firstName.default == "Connor"
    assert rows[7].maxSpeed.overlay.gameOutcome.otPeriods == 1


def test_shot_top_ten_sample_loads_in_rank_order() -> None:
    rows = _validate("ShotTopTen", _sample("ShotTopTen")).root

    assert [row.player.player_id for row in rows] == [
        8482095,
        8479987,
        8477506,
        8481806,
        8476468,
        8476525,
        8478013,
        8477986,
        8475167,
        8479982,
    ]
    first = rows[0]
    assert first.player.lastName.default == "Kleven"
    assert (first.hardestShot.imperial, first.hardestShot.metric) == (103.51, 166.5832)
    assert (
        first.shotAttemptsOver100,
        first.shotAttempts90To100,
        first.shotAttempts80To90,
        first.shotAttempts70To80,
    ) == (1, 26, 32, 80)
    assert rows[7].hardestShot.overlay.gameOutcome.otPeriods == 1


def test_zone_top_ten_sample_loads_in_rank_order() -> None:
    rows = _validate("ZoneTopTen", _sample("ZoneTopTen")).root

    assert [row.player.player_id for row in rows] == [
        8476906,
        8480830,
        8480801,
        8475786,
        8480208,
        8482093,
        8478427,
        8479323,
        8481528,
        8475791,
    ]
    first = rows[0]
    assert (first.player.team.abbrev, first.player.sweaterNumber) == ("CAR", 4)
    assert (
        first.offensiveZoneTime,
        first.neutralZoneTime,
        first.defensiveZoneTime,
    ) == (0.49576938, 0.17822173, 0.32600889)


@pytest.mark.parametrize(
    ("model", "path"),
    [
        pytest.param(model, path, id=f"{model}-{path}")
        for model, paths in REQUIRED.items()
        for path in paths
    ],
)
def test_a_missing_required_field_is_named(model: str, path: str) -> None:
    body = _sample(model)
    holder, key = _holder(body, path)
    holder.pop(key)

    assert f" {path}: " in _rejection(model, body)


def _with_unknown_fields(node: object) -> object:
    if isinstance(node, dict):
        known = {key: _with_unknown_fields(value) for key, value in node.items()}
        return {**known, "addedUpstream": {"nested": 1}}
    if isinstance(node, list):
        return [_with_unknown_fields(item) for item in node]
    return node


@pytest.mark.parametrize("model", SAMPLES)
def test_unknown_fields_at_any_depth_are_ignored(model: str) -> None:
    extended = _with_unknown_fields(_sample(model))

    assert _validate(model, extended) == _validate(model, _sample(model))


HTML_ERROR = "<!DOCTYPE html><html><body>503 Service Unavailable</body></html>"


def _html_text(sample: object) -> object:
    return HTML_ERROR


def _empty_list(sample: object) -> object:
    return []


def _object_inside_list(sample: object) -> object:
    return [sample]


def _empty_object(sample: object) -> object:
    return {}


def _one_row_without_list(sample: object) -> object:
    assert isinstance(sample, list)
    return sample[0]


def _list_inside_object(sample: object) -> object:
    return {"data": sample}


OBJECT_SHAPES = (_html_text, _empty_list, _object_inside_list)
LIST_SHAPES = (_html_text, _empty_object, _one_row_without_list, _list_inside_object)
WRONG_SHAPES = [
    pytest.param(model, shape, id=f"{model}{shape.__name__}")
    for model in SAMPLES
    for shape in (LIST_SHAPES if model.endswith("TopTen") else OBJECT_SHAPES)
]


@pytest.mark.parametrize(("model", "shape"), WRONG_SHAPES)
def test_a_wrong_top_level_shape_is_rejected(
    model: str, shape: Callable[[object], object]
) -> None:
    _rejection(model, shape(_sample(model)))


@pytest.mark.parametrize(
    ("model", "path", "value"),
    [
        pytest.param(model, path, value, id=f"{model}-{path}={value!r}")
        for model in SAMPLES
        for names, values in (
            (FRACTION_NAMES, (1.0001, -0.0001)),
            (MEASURE_NAMES, (-0.01, float("inf"))),
            (COUNT_NAMES, (-1,)),
            (TEXT_NAMES, ("  ",)),
        )
        for path in _leaves(model, names)
        for value in values
    ],
)
def test_an_out_of_range_value_is_named(model: str, path: str, value: object) -> None:
    body = _with(_sample(model), path, value)

    assert f" {path}: " in _rejection(model, body)


@pytest.mark.parametrize("fraction", [0.0, 1.0])
@pytest.mark.parametrize("model", SAMPLES)
def test_range_limits_themselves_are_accepted(model: str, fraction: float) -> None:
    body = _sample(model)
    for path in _leaves(model, FRACTION_NAMES):
        _with(body, path, fraction)
    for path in _leaves(model, MEASURE_NAMES | COUNT_NAMES):
        _with(body, path, 0)

    _validate(model, body)


OVERLAYS = [
    pytest.param(model, path, id=model)
    for model, path in (
        ("SkatingSpeedDetail", "skatingSpeedDetails.maxSkatingSpeed.overlay"),
        ("ShotSpeedDetail", "shotSpeedDetails.topShotSpeed.overlay"),
        ("SpeedTopTen", "7.maxSpeed.overlay"),
        ("ShotTopTen", "7.hardestShot.overlay"),
    )
]


def _outcome(body: object, overlay: str) -> dict[str, object]:
    holder, key = _holder(body, f"{overlay}.gameOutcome")
    outcome = holder[key]
    assert isinstance(outcome, dict)
    return outcome


@pytest.mark.parametrize(("model", "overlay"), OVERLAYS)
def test_overtime_periods_are_kept_when_present(model: str, overlay: str) -> None:
    body = _sample(model)
    _outcome(body, overlay)["otPeriods"] = 2

    parsed = _validate(model, body).model_dump(mode="json")

    assert _outcome(parsed, overlay)["otPeriods"] == 2


@pytest.mark.parametrize(("model", "overlay"), OVERLAYS)
def test_overtime_periods_may_be_absent(model: str, overlay: str) -> None:
    body = _sample(model)
    _outcome(body, overlay).pop("otPeriods", None)

    parsed = _validate(model, body).model_dump(mode="json")

    assert _outcome(parsed, overlay)["otPeriods"] is None


@pytest.mark.parametrize(("model", "overlay"), OVERLAYS)
def test_negative_overtime_periods_are_named(model: str, overlay: str) -> None:
    body = _sample(model)
    _outcome(body, overlay)["otPeriods"] = -1

    assert f" {overlay}.gameOutcome.otPeriods: " in _rejection(model, body)


@pytest.mark.parametrize(
    ("model", "slug"),
    [
        pytest.param("SpeedTopTen", "tyler-kleven", id="SpeedTopTen-no-digits"),
        pytest.param("ShotTopTen", "tyler-kleven", id="ShotTopTen-no-digits"),
        pytest.param("ZoneTopTen", "tyler-kleven", id="ZoneTopTen-no-digits"),
        pytest.param("SpeedTopTen", "tyler-kleven-", id="trailing-hyphen"),
        pytest.param("SpeedTopTen", "8482095-tyler-kleven", id="leading-digits"),
        pytest.param("SpeedTopTen", "tyler-kleven-8482095-x", id="digits-not-last"),
    ],
)
def test_a_slug_without_trailing_digits_fails_validation(model: str, slug: str) -> None:
    body = _with(_sample(model), "9.player.slug", slug)

    assert " 9.player.slug: " in _rejection(model, body)


def test_player_id_is_the_last_run_of_digits_in_the_slug() -> None:
    body = _with(_sample("SpeedTopTen"), "0.player.slug", "line-2-winger-8478402")

    assert _validate("SpeedTopTen", body).root[0].player.player_id == 8478402
