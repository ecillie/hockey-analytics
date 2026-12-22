# ingestor

Everything that pulls data in. Excluded from the API wheel.

Status: partly populated. `pipeline/` (shared modules, repository package,
test support, `contracts/` and `tracking/`), `sources/nhl` (including
`schedule/`), `sources/moneypuck`, `sources/capspace`, `sources/capwages` and
`ingestion.py` (the composition root) are here. The CapSpace and CapWages parts
of `pipeline/contracts` stay together until #278 reshapes them. Derived data
(`roster_status`, `team_stints`) and `run_all.py`, plus `fetch_data.py` and the
roster and team-stint entrypoints, still live in
`app/ScriptingFiles/FullDataScript` until #272.

Test support follows the same layers. `pipeline/tests` holds the generic fakes
and scenarios, `pipeline/contracts/tests` holds the contract fakes, fixtures and
strategies, `sources/capspace/tests` holds the CapSpace transport helper,
`sources/nhl/tests` and `sources/moneypuck/tests` hold the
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
