# ingestor

Everything that pulls data in. Excluded from the API wheel.

Status: target layout, not yet populated. Ingestion code currently lives under
`app/ScriptingFiles/FullDataScript`.

Planned layout:

- `pipeline/`: shared steps (client, land raw, parse, rules, persist, record),
  including `contracts/` and `tracking/` (ingestion_runs bookkeeping).
- `sources/`: `nhl`, `nhl_edge`, `moneypuck`, `capspace`, `capwages`.
- `derived/`: data built from stored data, not fetched (`roster_status`,
  `team_stints`).
- `run_all.py`: the full-ingestion entrypoint.

Does not belong here: HTTP routes or read queries for the API.

Data flow: source -> `pipeline` (land raw, parse, rules, persist, record) ->
`db` -> PostgreSQL; `derived` reads stored data and writes back.
