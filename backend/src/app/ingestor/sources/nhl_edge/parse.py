"""Draft validation models for the captured NHL Edge skater payloads.

Unknown fields are ignored, and fractions cover both percentiles and zone shares.
"""

from datetime import date
import string
from typing import Annotated

from pydantic import ConfigDict, Field, RootModel

from app.ingestor.pipeline.schemas import (
    BoundaryModel,
    Integer,
    NonemptyText,
    NonnegativeFloat,
    NonnegativeInteger,
)

type Percentile = Annotated[float, Field(ge=0, le=1)]
# The trailing digits are the player id, the only id a ranked row carries.
type PlayerSlug = Annotated[str, Field(pattern=r"[0-9]+$")]


class LocalizedName(BoundaryModel):
    default: NonemptyText


class Measure(BoundaryModel):
    imperial: NonnegativeFloat
    metric: NonnegativeFloat


class PeriodDescriptor(BoundaryModel):
    number: NonnegativeInteger
    periodType: NonemptyText
    maxRegulationPeriods: NonnegativeInteger


class TeamScore(BoundaryModel):
    abbrev: NonemptyText
    score: NonnegativeInteger


class GameTeam(BoundaryModel):
    abbrev: NonemptyText


class GameOutcome(BoundaryModel):
    lastPeriodType: NonemptyText
    otPeriods: NonnegativeInteger | None = None


class OverlayPlayer(BoundaryModel):
    firstName: LocalizedName
    lastName: LocalizedName


class Overlay(BoundaryModel):
    player: OverlayPlayer
    gameDate: date
    gameType: Integer
    timeInPeriod: NonemptyText
    awayTeam: TeamScore
    homeTeam: TeamScore
    gameOutcome: GameOutcome
    periodDescriptor: PeriodDescriptor


class GameEntry(BoundaryModel):
    gameDate: date
    gameType: Integer
    playerOnHomeTeam: bool
    timeInPeriod: NonemptyText
    periodDescriptor: PeriodDescriptor
    homeTeam: GameTeam
    awayTeam: GameTeam


class CountStat(BoundaryModel):
    value: NonnegativeInteger
    percentile: Percentile
    leagueAvg: NonnegativeFloat


class RankedMeasure(Measure):
    percentile: Percentile
    leagueAvg: Measure


class BestMeasure(RankedMeasure):
    overlay: Overlay


class TopMeasure(Measure):
    overlay: Overlay


class SpeedGame(GameEntry):
    skatingSpeed: Measure


class SkatingSpeedDetails(BoundaryModel):
    maxSkatingSpeed: BestMeasure
    burstsOver22: CountStat
    bursts20To22: CountStat
    bursts18To20: CountStat


class SkatingSpeedDetail(BoundaryModel):
    topSkatingSpeeds: tuple[SpeedGame, ...]
    skatingSpeedDetails: SkatingSpeedDetails


class ShotGame(GameEntry):
    shotSpeed: Measure


class ShotSpeedDetails(BoundaryModel):
    topShotSpeed: BestMeasure
    avgShotSpeed: RankedMeasure
    shotAttemptsOver100: CountStat
    shotAttempts90To100: CountStat
    shotAttempts80To90: CountStat
    shotAttempts70To80: CountStat


class ShotSpeedDetail(BoundaryModel):
    hardestShots: tuple[ShotGame, ...]
    shotSpeedDetails: ShotSpeedDetails


class ZoneTime(BoundaryModel):
    strengthCode: NonemptyText
    offensiveZonePctg: Percentile
    offensiveZonePercentile: Percentile
    offensiveZoneLeagueAvg: Percentile
    neutralZonePctg: Percentile
    neutralZonePercentile: Percentile
    neutralZoneLeagueAvg: Percentile
    defensiveZonePctg: Percentile
    defensiveZonePercentile: Percentile
    defensiveZoneLeagueAvg: Percentile


class ZoneStarts(BoundaryModel):
    offensiveZoneStartsPctg: Percentile
    offensiveZoneStartsPctgPercentile: Percentile
    neutralZoneStartsPctg: Percentile
    neutralZoneStartsPctgPercentile: Percentile
    defensiveZoneStartsPctg: Percentile
    defensiveZoneStartsPctgPercentile: Percentile


class ZoneTimeDetail(BoundaryModel):
    zoneTimeDetails: tuple[ZoneTime, ...]
    zoneStarts: ZoneStarts


class RankedTeam(BoundaryModel):
    abbrev: NonemptyText


class RankedPlayer(BoundaryModel):
    firstName: LocalizedName
    lastName: LocalizedName
    slug: PlayerSlug
    position: NonemptyText
    sweaterNumber: NonnegativeInteger
    team: RankedTeam

    @property
    def player_id(self) -> int:
        return int(self.slug[len(self.slug.rstrip(string.digits)) :])


class SpeedRow(BoundaryModel):
    player: RankedPlayer
    maxSpeed: TopMeasure
    burstsOver22: NonnegativeInteger
    bursts20To22: NonnegativeInteger
    bursts18To20: NonnegativeInteger


class ShotRow(BoundaryModel):
    player: RankedPlayer
    hardestShot: TopMeasure
    shotAttemptsOver100: NonnegativeInteger
    shotAttempts90To100: NonnegativeInteger
    shotAttempts80To90: NonnegativeInteger
    shotAttempts70To80: NonnegativeInteger


class ZoneRow(BoundaryModel):
    player: RankedPlayer
    offensiveZoneTime: Percentile
    neutralZoneTime: Percentile
    defensiveZoneTime: Percentile


class SpeedTopTen(RootModel[tuple[SpeedRow, ...]]):
    model_config = ConfigDict(frozen=True)


class ShotTopTen(RootModel[tuple[ShotRow, ...]]):
    model_config = ConfigDict(frozen=True)


class ZoneTopTen(RootModel[tuple[ZoneRow, ...]]):
    model_config = ConfigDict(frozen=True)
