# NHL Edge source

The NHL Edge API is **unofficial and undocumented**. It can change or disappear
without notice.

Every claim here carries one of two marks:

- **[O]** observed: seen in responses on 2026-12-28.
- **[C]** community-reported: from the community
  [Zmalski/NHL-API-Reference](https://github.com/Zmalski/NHL-API-Reference), not
  verified unless also marked [O].

Base URL: `https://api-web.nhle.com` [O].

## Endpoints that answered

All returned `200` with JSON for season `20252026`, game type `2` [O]. Sample
files are in `tests/backend/fixtures/ingestion/` and are the unedited response
bodies.

| Data | Path | Sample |
| --- | --- | --- |
| Skating speed, player | `/v1/edge/skater-skating-speed-detail/{player-id}/{season}/{game-type}` | `nhl_edge_skater_skating_speed_detail.json` |
| Shot speed, player | `/v1/edge/skater-shot-speed-detail/{player-id}/{season}/{game-type}` | `nhl_edge_skater_shot_speed_detail.json` |
| Zone time, player | `/v1/edge/skater-zone-time/{player-id}/{season}/{game-type}` | `nhl_edge_skater_zone_time.json` |
| Skating speed, top 10 | `/v1/edge/skater-speed-top-10/{positions}/{sort-by}/{season}/{game-type}` | `nhl_edge_skater_speed_top_10.json` |
| Shot speed, top 10 | `/v1/edge/skater-shot-speed-top-10/{positions}/{sort-by}/{season}/{game-type}` | `nhl_edge_skater_shot_speed_top_10.json` |
| Zone time, top 10 | `/v1/edge/skater-zone-time-top-10/{positions}/{strength}/{sort-by}/{season}/{game-type}` | `nhl_edge_skater_zone_time_top_10.json` |

The player zone time path that answered has no `-detail` suffix, unlike the other
two [O]; a suffixed form was not tried.
The samples use player `8478402`; the top-10 samples use positions `all`, sort
`max` or `offensive`, and strength `all` [O].

## Path parameters

| Parameter | Values |
| --- | --- |
| `player-id` | NHL player id, integer. `8478402` answered [O]. |
| `season` | Both years, `20252026` [O]. `20262027` also answered for player skating speed [O]. |
| `game-type` | `2` regular season [O]; `3` postseason [C], not tried. |
| `positions` | `all` on all three top-10 paths [O]; `F`, `D` on skating speed top 10 and `F` on shot speed top 10 [O]; `F`, `D` elsewhere [C]. |
| `strength` (zone time top 10) | `all`, `es` (even strength), `pp` (power play), `pk` (penalty kill) [O]; meanings [C]. |
| `sort-by`, skating speed | `max` (rows descend by `maxSpeed`) [O]; `over-22` (rows descend by `burstsOver22`) [O]; the community reference lists this option's value as unknown. |
| `sort-by`, shot speed | `max` (rows descend by `hardestShot`) [O]; `over-100` (rows descend by `shotAttemptsOver100`) [O]; the community reference lists this option's value as unknown. |
| `sort-by`, zone time | `offensive`, `neutral` (rows descend by that zone's time), `defensive` (rows **ascend** by `defensiveZoneTime`) [O]. |

Other `sort-by` values may exist; none were tried. An unknown value
(`not-a-sort`, skating speed) returned `404` with an HTML body, not JSON [O].

## Paths that did not answer with data

Every community-reported season path above answered [O]. The community also
reports a `/now` form in place of `{season}/{game-type}` [C]. Each returned
`307` with an empty body and a `Location` header naming the `20262027/2` path
[O]:

| Path | Status |
| --- | --- |
| `/v1/edge/skater-skating-speed-detail/{player-id}/now` | 307 [O] |
| `/v1/edge/skater-shot-speed-detail/{player-id}/now` | 307 [O] |
| `/v1/edge/skater-zone-time/{player-id}/now` | 307 [O] |
| `/v1/edge/skater-speed-top-10/{positions}/{sort-by}/now` | 307 [O] |
| `/v1/edge/skater-shot-speed-top-10/{positions}/{sort-by}/now` | 307 [O] |
| `/v1/edge/skater-zone-time-top-10/{positions}/{strength}/{sort-by}/now` | 307 [O] |

## Units

- `imperial` / `metric` pairs: the payload names no unit. Speeds are mph and
  km/h [C]; the observed ratio between the two values is about 1.609 [O].
- `burstsOver22`, `bursts20To22`, `bursts18To20`: counts of skating bursts in
  mph ranges; the unit comes from the community reference [C] and is not in the
  field name or payload [O].
- `shotAttemptsOver100`, `shotAttempts90To100`, `shotAttempts80To90`,
  `shotAttempts70To80`: counts of shot attempts in mph ranges [C]; the unit is
  not in the field name or payload [O].
- `percentile` / `...Percentile`: values from 0 to 1 [O].
- `...Pctg`, `...ZoneTime`, `...LeagueAvg` for zones: fractions from 0 to 1, not
  seconds; the three zones of one row add to about 1 [O].
- `leagueAvg` next to a count `value`: a decimal in the same measure; its
  averaging basis is **unknown**.
- `timeInPeriod`: `MM:SS` string [O]; elapsed or remaining is **unknown**.
- `avgShotSpeed`: which shots are averaged is **unknown**.

## Response fields

All field names, types and structure below are [O]. `[]` marks a list. Fields
grouped with braces share a parent.

### Shared objects

**Localized name**: `default` string, plus optional language keys. Seen:
`cs`, `de`, `es`, `fi`, `sk`, `sv` on player names; `fr` on team names.

**Game team** (`homeTeam`, `awayTeam` of a game entry): `commonName`,
`placeNameWithPreposition` (localized names), `abbrev`, `slug`,
`teamLogo.{light, dark}` (URLs).

**Overlay** (`overlay`, the game in which a best value was set):
`player.{firstName, lastName}` (localized names), `gameDate` (`YYYY-MM-DD`),
`gameType`, `timeInPeriod`, `awayTeam.{abbrev, score}`,
`homeTeam.{abbrev, score}`, `gameOutcome.lastPeriodType` (`REG`, `OT`, `SO`),
`gameOutcome.otPeriods` (integer, only on some games),
`periodDescriptor.{number, periodType, maxRegulationPeriods}`.

**Game entry** (rows of `topSkatingSpeeds[]` and `hardestShots[]`):
`gameCenterLink` (site-relative path), `gameDate`, `gameType`,
`playerOnHomeTeam` (boolean), `timeInPeriod`,
`periodDescriptor.{number, periodType, maxRegulationPeriods}` (`periodType`
seen: `REG`, `OT`), `homeTeam`, `awayTeam` (game team).

**Ranked player** (`player` of a top-10 row): `firstName`, `lastName`
(localized names), `slug`, `headshot` (URL), `position` (`C`, `L`, `R`, `D`),
`sweaterNumber`, `team.{commonName, placeNameWithPreposition, abbrev, slug,
teamLogo.{light, dark}}`.

No top-10 row carries a numeric player id field; the id appears only at the end
of `player.slug` and in the `player.headshot` URL.

### Player skating speed

- `topSkatingSpeeds[]` (10 rows): game entry, plus
  `skatingSpeed.{imperial, metric}`.
- `skatingSpeedDetails.maxSkatingSpeed`: `imperial`, `metric`, `percentile`,
  `leagueAvg.{imperial, metric}`, `overlay`.
- `skatingSpeedDetails.{burstsOver22, bursts20To22, bursts18To20}`: each
  `value` (integer), `percentile`, `leagueAvg`.

### Player shot speed

- `hardestShots[]` (10 rows): game entry, plus `shotSpeed.{imperial, metric}`.
- `shotSpeedDetails.topShotSpeed`: `imperial`, `metric`, `percentile`,
  `leagueAvg.{imperial, metric}`, `overlay`.
- `shotSpeedDetails.avgShotSpeed`: `imperial`, `metric`, `percentile`,
  `leagueAvg.{imperial, metric}`.
- `shotSpeedDetails.{shotAttemptsOver100, shotAttempts90To100,
  shotAttempts80To90, shotAttempts70To80}`: each `value` (integer),
  `percentile`, `leagueAvg`.

### Player zone time

- `zoneTimeDetails[]` (4 rows): `strengthCode` (`all`, `es`, `pp`, `pk`),
  `offensiveZonePctg`, `offensiveZonePercentile`, `offensiveZoneLeagueAvg`,
  `neutralZonePctg`, `neutralZonePercentile`, `neutralZoneLeagueAvg`,
  `defensiveZonePctg`, `defensiveZonePercentile`, `defensiveZoneLeagueAvg`.
- `zoneStarts`: `offensiveZoneStartsPctg`, `offensiveZoneStartsPctgPercentile`,
  `neutralZoneStartsPctg`, `neutralZoneStartsPctgPercentile`,
  `defensiveZoneStartsPctg`, `defensiveZoneStartsPctgPercentile`.

### Top 10 lists

Each body is a bare JSON list of 10 rows.

- Skating speed: `[].player` (ranked player), `[].maxSpeed.{imperial, metric,
  overlay}`, `[].burstsOver22`, `[].bursts20To22`, `[].bursts18To20`.
- Shot speed: `[].player`, `[].hardestShot.{imperial, metric, overlay}`,
  `[].shotAttemptsOver100`, `[].shotAttempts90To100`,
  `[].shotAttempts80To90`, `[].shotAttempts70To80`.
- Zone time: `[].player`, `[].offensiveZoneTime`, `[].neutralZoneTime`,
  `[].defensiveZoneTime`.
