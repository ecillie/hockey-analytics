# ingestor

Everything that pulls data in. Excluded from the API wheel.

Status: partly populated. `pipeline/` (shared modules, repository package,
test support and `tracking/`), `sources/nhl` (including `schedule/`),
`sources/moneypuck` and `ingestion.py` (the composition root) are here.
Contracts, derived data, the other sources and `run_all.py` still live in
`app/ScriptingFiles/FullDataScript` until later issues (#271 and #272).

Test support follows the same layers. `pipeline/tests` holds the generic fakes
and scenarios, `sources/nhl/tests` and `sources/moneypuck/tests` hold the
per-source fakes, `sources/tests` holds the scenarios, identities and fixtures
that name a source, and `tests/` holds the `migrated_database` fixture for the
composition root.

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
