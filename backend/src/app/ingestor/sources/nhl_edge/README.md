# NHL Edge source

The NHL Edge API is **unofficial and undocumented**. It can change or disappear
without notice.

Every claim about the API here carries one of two marks (suggestions and risk
assessments are labelled as such):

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

## Behavior under gentle load

Measured on 2026-12-28 from one machine: 72 requests to `api-web.nhle.com`, in
two short runs of 24 and 48 [O]. By status: 65 `200`, 6 `307` (the `/now` forms)
and 1 `404` (the invented `sort-by`) [O].

### Response times and sizes

`200` responses only [O]. Sizes are body bytes with no compression requested.
In the 48-request run a time runs from sending the request, on a new connection,
to reading the last byte; the 24-request run's timing method was not recorded.

| Endpoint | Requests | Median ms | Slowest ms | Size, bytes |
| --- | --- | --- | --- | --- |
| `skater-skating-speed-detail` | 10 | 346.5 | 408 | 9385–9680 |
| `skater-shot-speed-detail` | 9 | 265 | 367 | 9629–9883 |
| `skater-zone-time` | 9 | 367 | 371 | 1743–1753 |
| `skater-speed-top-10` | 12 | 266.5 | 386 | 9557–9822 |
| `skater-shot-speed-top-10` | 11 | 272 | 291 | 10017–10498 |
| `skater-zone-time-top-10` | 14 | 241.5 | 293 | 6000–6217 |
| All six | 65 | 274 | 408 | 1743–10498 |

The fastest `200` took 141 ms. The `307` responses took 107–196 ms with empty
bodies, and the `404` took 136 ms with 398 bytes [O].

### Limit signals

- No `429` and no `403` in the 72 requests [O].
- No `Retry-After`, `Age` or rate-limit header (a name containing `ratelimit` or
  `rate-limit`) and no `cf-mitigated` header in the 48-request run, where every
  header name was checked [O]. The 24-request run recorded only `Cache-Control`,
  `cf-cache-status`, `Server` and `Location`, so it says nothing about the others.
- The server is Cloudflare (`server: cloudflare`) [O].
- `Cache-Control` on the `200` and `307` responses was `no-transform` with equal
  `max-age` and `s-maxage` of 0 to 14 seconds; on the `404` it was
  `must-revalidate,no-cache,no-store` [O].
- `cf-cache-status`: 58 `EXPIRED`, 7 `MISS`, 4 `BYPASS`, 3 `HIT`; the three `HIT`s
  were `307`s, so no timed `200` was a cache hit [O].
- All 48 responses of the second run carried a weak `ETag` and
  `Vary: Accept-Encoding` [O]. Conditional and compressed requests were not tried.

This is **not the true ceiling**. Nothing was pushed until it failed: the runs
were short and sequential, and a faster, longer or concurrent load may be limited
or blocked.

### Pacing

Used: one request at a time, with a pause of at least 1.2 s after each response,
so requests started about 1.3 to 1.6 s apart (the first run also had two gaps of
about 13 to 17 s) [O].

**Suggestion** for a scheduled job (not a known limit):

- One request at a time, at least 1 s apart, with no concurrency.
- Stop the run on a `429` or `403`; honor `Retry-After` if one ever appears.
- Retry timeouts and `5xx` a few times with growing delays, then give up.
- Budget for run length: at about 1.5 s per request, 1,000 players times 3 detail
  endpoints is 3,000 requests, about 75 minutes. The player count is an example.

## Change risks

Assessment of building on this API; observations it rests on are marked.

- Unofficial and undocumented: paths, fields or access can change or stop without
  notice, and no limit is published to us, so a working pace can stop working.
- Cloudflare sits in front of it [O] and could start blocking or challenging
  automated clients.
- Path names are not uniform: zone time has no `-detail` suffix [O].
- `/now` redirects to a season the server picks (`20262027/2` on the measurement
  date) [O]. Request an explicit season instead.
- Errors may not be JSON: the observed `404` was HTML [O]. Check status and
  content before parsing.
- Top-10 rows have no numeric player id field [O]; taking it from `slug` or the
  `headshot` URL depends on an incidental format.
- Units are missing from payload and field names, and some averaging bases are
  unknown (see [Units](#units)), so a meaning could change without a visible
  schema change.
- Shapes vary: `otPeriods` appears only on some games and localized names carry
  different language keys [O]. Models should not assume every key is present.
- Sort direction differs: `defensive` zone time ascends, the other observed sorts
  descend [O].
- Field coverage comes from a small sample of players, one game type and one day;
  other players or the postseason may differ.
