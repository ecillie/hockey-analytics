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

## Proposed tables (suggestion)

A suggestion for #295, not a decision. No table, model or migration exists yet.
It follows the season stat tables in `app/db/models/stats.py`.

### Key values

Player payloads carry no player id or season, so the caller supplies both from
its request.

| Column | Value comes from |
| --- | --- |
| `player_id` | `player_external_ids` row with the `nhl` source and `external_id` = the NHL player id as text. Player payloads: the id in the request path. Top-10 rows: `RankedPlayer.player_id`, parsed from the trailing digits of `player.slug`. |
| `season_start_year` | First four digits of the requested `{season}` (`20252026` is `2025`). The `seasons` row must exist. |
| `game_type` | The requested `{game-type}`. |
| `source_id` | New `data_sources` row with code `nhl_edge`. |

Player requests would be built from existing `nhl` links of skaters, so
`player_id` is known before the call. A top-10 id with no link is skipped and
counted in `records_skipped`; no player is created from a name. Edge ids are NHL
ids, so no `nhl_edge` rows in `player_external_ids` are suggested.

### Columns in every table

| Column | Type | Null | Key |
| --- | --- | --- | --- |
| `id` | `BigInteger` identity | no | primary key |
| `player_id` | `BigInteger` | no | FK `players.id`, on delete cascade |
| `season_start_year` | `SmallInteger` | no | FK `seasons.start_year`, restrict |
| `game_type` | `SmallInteger`, check `IN (2, 3)` | no | |
| `source_id` | `BigInteger` | no | FK `data_sources.id`, restrict |
| `ingestion_run_id` | `BigInteger` | yes | FK `ingestion_runs.id`, set null |
| `source_row_hash` | `String(128)` | yes | |
| `created_at`, `updated_at` | `DateTime(timezone=True)`, default now | no | |

Constraints are named as in the stat tables: `<table>_pkey` and
`<table>_<column>_fkey`. There is no `team_id` or `stat_scope`: player payloads
are not split by team.

Below, `Measure` columns keep the `imperial` value, and
all metric columns are `NOT NULL` unless marked.

### `skater_edge_skating_speed_season_stats`

Unique grain `..._grain_idx`: (`player_id`, `season_start_year`, `game_type`,
`source_id`). Fields are under `skatingSpeedDetails`.

| Column | Type | Payload field |
| --- | --- | --- |
| `max_speed_imperial` | `Double` | `maxSkatingSpeed.imperial` |
| `max_speed_percentile` | `Double` | `maxSkatingSpeed.percentile` |
| `max_speed_league_avg_imperial` | `Double` | `maxSkatingSpeed.leagueAvg.imperial` |
| `max_speed_game_date` | `Date` | `maxSkatingSpeed.overlay.gameDate` |
| `bursts_over_22`, `bursts_20_to_22`, `bursts_18_to_20` | `Integer` | `.value` of `burstsOver22`, `bursts20To22`, `bursts18To20` |
| `bursts_over_22_percentile`, `bursts_20_to_22_percentile`, `bursts_18_to_20_percentile` | `Double` | `.percentile` of the same |
| `bursts_over_22_league_avg`, `bursts_20_to_22_league_avg`, `bursts_18_to_20_league_avg` | `Double` | `.leagueAvg` of the same |

### `skater_edge_shot_speed_season_stats`

Same grain as skating speed. Fields are under `shotSpeedDetails`.

| Column | Type | Payload field |
| --- | --- | --- |
| `top_shot_speed_imperial` | `Double` | `topShotSpeed.imperial` |
| `top_shot_speed_percentile` | `Double` | `topShotSpeed.percentile` |
| `top_shot_speed_league_avg_imperial` | `Double` | `topShotSpeed.leagueAvg.imperial` |
| `top_shot_speed_game_date` | `Date` | `topShotSpeed.overlay.gameDate` |
| `avg_shot_speed_imperial` | `Double` | `avgShotSpeed.imperial` |
| `avg_shot_speed_percentile` | `Double` | `avgShotSpeed.percentile` |
| `avg_shot_speed_league_avg_imperial` | `Double` | `avgShotSpeed.leagueAvg.imperial` |
| `attempts_over_100`, `attempts_90_to_100`, `attempts_80_to_90`, `attempts_70_to_80` | `Integer` | `.value` of `shotAttemptsOver100`, `shotAttempts90To100`, `shotAttempts80To90`, `shotAttempts70To80` |
| `attempts_over_100_percentile`, `attempts_90_to_100_percentile`, `attempts_80_to_90_percentile`, `attempts_70_to_80_percentile` | `Double` | `.percentile` of the same |
| `attempts_over_100_league_avg`, `attempts_90_to_100_league_avg`, `attempts_80_to_90_league_avg`, `attempts_70_to_80_league_avg` | `Double` | `.leagueAvg` of the same |

### `skater_edge_zone_time_season_stats`

One row per strength. Unique grain: (`player_id`, `season_start_year`,
`game_type`, `situation`, `source_id`). Fields are under `zoneTimeDetails[]`.

| Column | Type | Payload field |
| --- | --- | --- |
| `situation` | `String(24)` | `strengthCode` (`all`, `es`, `pp`, `pk`) |
| `offensive_zone_pct`, `neutral_zone_pct`, `defensive_zone_pct` | `Double` | `offensiveZonePctg`, `neutralZonePctg`, `defensiveZonePctg` |
| `offensive_zone_percentile`, `neutral_zone_percentile`, `defensive_zone_percentile` | `Double` | `offensiveZonePercentile`, `neutralZonePercentile`, `defensiveZonePercentile` |
| `offensive_zone_league_avg`, `neutral_zone_league_avg`, `defensive_zone_league_avg` | `Double` | `offensiveZoneLeagueAvg`, `neutralZoneLeagueAvg`, `defensiveZoneLeagueAvg` |

`..._pct` is a share of time and `..._percentile` a percentile, both 0 to 1.

### `skater_edge_zone_start_season_stats`

Separate because zone starts have no strength. Same grain as skating speed.
Fields are under `zoneStarts`.

| Column | Type | Payload field |
| --- | --- | --- |
| `offensive_zone_start_pct`, `neutral_zone_start_pct`, `defensive_zone_start_pct` | `Double` | `offensiveZoneStartsPctg`, `neutralZoneStartsPctg`, `defensiveZoneStartsPctg` |
| `offensive_zone_start_percentile`, `neutral_zone_start_percentile`, `defensive_zone_start_percentile` | `Double` | `offensiveZoneStartsPctgPercentile`, `neutralZoneStartsPctgPercentile`, `defensiveZoneStartsPctgPercentile` |

### `skater_edge_top_ten_season_ranks`

One row per player per requested list. Unique grain: (`season_start_year`,
`game_type`, `source_id`, `category`, `positions`, `situation`, `sort_by`,
`player_id`). Add an index on (`player_id`, `season_start_year`).

| Column | Type | Value comes from |
| --- | --- | --- |
| `category` | `String(16)`: `skating_speed`, `shot_speed`, `zone_time` | endpoint requested |
| `positions` | `String(8)` | `{positions}` in the request |
| `situation` | `String(24)` | `{strength}` in the zone time request; `all` for the other two lists, which have none |
| `sort_by` | `String(16)` | `{sort-by}` in the request |
| `rank` | `SmallInteger`, check `>= 1` | position of the row in the list, from 1 |
| `best_game_date` | `Date`, null | `maxSpeed.overlay.gameDate` or `hardestShot.overlay.gameDate`; null for zone time |
| `extra_metrics` | `JSONB` | the row values below |

`extra_metrics` keys, by category:

- `skating_speed`: `max_speed_imperial` (`maxSpeed.imperial`),
  `bursts_over_22`, `bursts_20_to_22`, `bursts_18_to_20` (`burstsOver22`,
  `bursts20To22`, `bursts18To20`).
- `shot_speed`: `top_shot_speed_imperial` (`hardestShot.imperial`),
  `attempts_over_100`, `attempts_90_to_100`, `attempts_80_to_90`,
  `attempts_70_to_80` (`shotAttemptsOver100`, `shotAttempts90To100`,
  `shotAttempts80To90`, `shotAttempts70To80`).
- `zone_time`: `offensive_zone_pct`, `neutral_zone_pct`, `defensive_zone_pct`
  (`offensiveZoneTime`, `neutralZoneTime`, `defensiveZoneTime`).

### Repeated nightly loads

- Season stat tables: insert with `ON CONFLICT` on the grain, updating the
  metric columns, `source_row_hash`, `ingestion_run_id` and `updated_at`. A
  second load of the same player and season changes the row in place. A row
  whose hash is unchanged can be left alone and counted as skipped.
- Top-10 ranks: players drop off a list, so an upsert would leave stale rows.
  In one transaction, delete the rows of that list (every grain column except
  `player_id`) and insert the new ones.
- A failed or rejected fetch writes nothing and deletes nothing.
- Only the latest values are kept. Older payloads stay in `source_records`.

### Fields left out

| Model fields | Reason |
| --- | --- |
| Every `metric` value, including `leagueAvg.metric` | A unit conversion of `imperial` (observed ratio about 1.609). |
| `topSkatingSpeeds[]`, `hardestShots[]` (all of `SpeedGame`, `ShotGame`, `GameEntry`) | Per-game detail, not a season value. The models keep no game id to join to `games`. |
| `overlay.player`, `gameType`, `timeInPeriod`, `awayTeam`, `homeTeam`, `gameOutcome`, `periodDescriptor` | Describe the game of a best value; only its date is kept. |
| Ranked `firstName`, `lastName`, `position`, `sweaterNumber`, `team.abbrev` | Player and team facts owned by other tables; names are never a key. |
| Ranked `slug` | Read only for the player id. |

Fields the models ignore, such as `headshot`, logos and `gameCenterLink`, are
not proposed.

### Open choices for #295

- Keep the metric values too, instead of `imperial` only.
- Store the 10 best games per player; this needs a game id in the models, likely
  from `gameCenterLink`, and a child table.
- Store top-10 lists at all, and if so which `positions` and `sort-by` values to
  request.
- Typed columns or tables per category instead of `extra_metrics`.
- Keep Edge strength codes in `situation`, or map them to the values other
  sources use.
- Which players to request nightly, and whether to include postseason
  (`game_type` 3, not observed).
- Add seasons through the yearly data revision only, or also at load time with
  `ensure_seasons`.
- How to treat a player with no Edge data; that response was not observed.
