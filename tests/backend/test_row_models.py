"""The row models refuse fields they do not declare."""

from datetime import date

from pydantic import ValidationError
import pytest

from app.ingestor.pipeline.domain import (
    Game,
    Player,
    PlayerKind,
    RosterPlayer,
    StatRow,
    Team,
)


class TestRowModelFields:
    @pytest.fixture(
        params=[
            pytest.param(
                (
                    Game,
                    {
                        "external_id": 2025020001,
                        "game_date": date(2025, 10, 7),
                        "away_team": "TOR",
                        "home_team": "MTL",
                        "start_time_utc": None,
                        "venue": None,
                        "game_state": None,
                        "away_score": None,
                        "home_score": None,
                    },
                ),
                id="game",
            ),
            pytest.param((Team, {"abbreviation": "TOR"}), id="team"),
            pytest.param(
                (
                    RosterPlayer,
                    {
                        "team": "TOR",
                        "player": Player(external_id="7", name="Fixture Player"),
                        "birth_country": None,
                    },
                ),
                id="roster-player",
            ),
            pytest.param(
                (
                    StatRow,
                    {
                        "kind": PlayerKind.SKATER,
                        "external_id": "7",
                        "season": 2025,
                        "name": "Fixture Player",
                        "position": None,
                        "teams": (),
                        "game_type": 2,
                        "situation": None,
                        "metrics": (),
                        "source_row_hash": "hash",
                    },
                ),
                id="stat-row",
            ),
        ]
    )
    def case(self, request):
        return request.param

    def test_an_unknown_field_is_rejected(self, case):
        model, fields = case
        model.model_validate(fields)
        with pytest.raises(ValidationError) as failure:
            model.model_validate({**fields, "unexpected": 1})
        assert [(error["type"], error["loc"]) for error in failure.value.errors()] == [
            ("extra_forbidden", ("unexpected",))
        ]
