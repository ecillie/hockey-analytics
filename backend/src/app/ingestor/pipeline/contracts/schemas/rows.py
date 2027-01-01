"""Key selection for contract and season rows.

Cells stay raw: conversions raise domain errors, so they run outside validation
to keep the first failure and its type.
"""

import re
from collections.abc import Mapping

from pydantic import AliasChoices, Field, model_validator

from app.ingestor.pipeline.schemas import BoundaryModel


def is_blank(value: object) -> bool:
    return value is None or value == "" or value == [] or value == {}


def reduce_key(key: str) -> str:
    """Keep the letters, and the percent sign that sets a share apart from money."""
    return re.sub(r"[^a-z%]", "", key.lower())


class SeasonCells(BoundaryModel):
    """Keys match on letters and "%"; a present alias wins even when blank."""

    season: object = None
    cap_hit: object = Field(
        None, validation_alias=AliasChoices("caphit", "caphitcents")
    )
    salary: object = Field(
        None, validation_alias=AliasChoices("nhlsalary", "basesalary")
    )
    signing_bonus: object = Field(
        None, validation_alias=AliasChoices("signingbonus", "signingbonuses")
    )
    performance_bonus: object = Field(
        None,
        validation_alias=AliasChoices(
            "performancebonus", "performancebonuses", "perfbonus", "perfbonuses"
        ),
    )
    minors_salary: object = Field(None, validation_alias="minorssalary")
    clause: object = None
    owning_team: object = Field(
        None, validation_alias=AliasChoices("owningteam", "team")
    )
    kind: object = Field(None, validation_alias="type")

    @model_validator(mode="before")
    @classmethod
    def normalize_keys(cls, row: Mapping[str, object]) -> dict[str, object]:
        return {reduce_key(key): value for key, value in row.items()}


class UncountedSeasonCells(BoundaryModel):
    """Keys match exactly; a present alias wins even when blank."""

    cap_hit: object = Field(None, validation_alias=AliasChoices("capHit", "cap_hit"))
    buyout: object = None


class ContractCells(BoundaryModel):
    """Keys match exactly; a blank value falls through to the next alias."""

    details: object = Field(
        default_factory=list, validation_alias=AliasChoices("details", "seasons")
    )
    term: object = Field(
        None, validation_alias=AliasChoices("term", "termYears", "seasonsCount")
    )
    kind: object = Field(None, validation_alias=AliasChoices("type", "contractType"))
    total_value: object = Field(
        None, validation_alias=AliasChoices("value", "totalValue")
    )
    signed_on: object = Field(
        None, validation_alias=AliasChoices("signingDate", "signed_on")
    )
    signing_team: object = Field(
        None, validation_alias=AliasChoices("signingTeam", "team")
    )
    expiry_status: object = Field(
        None, validation_alias=AliasChoices("expiryStatus", "expiry")
    )
    external_id: object = Field(None, validation_alias=AliasChoices("id", "contractId"))

    @model_validator(mode="before")
    @classmethod
    def drop_blank_cells(cls, row: Mapping[str, object]) -> dict[str, object]:
        return {key: value for key, value in row.items() if not is_blank(value)}
