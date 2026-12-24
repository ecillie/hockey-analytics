# queries

Read queries: SQLAlchemy Core statements built from `app.db.models`, and the
repository that runs them.

Modules:

- `repository.py`: the `ApiRepository` Protocol and `SqlApiRepository`, which
  executes the statements and returns rows. `read_one` and `read_all` validate
  each row with pydantic.
- `shared.py`: the parts several queries share. The latest-stint lookup
  `LATEST_STINT`, used by the player and team statements. Helpers: `summed` and
  `prefer_total`. Columns: `PLAYER_COLUMNS` and `FULL_NAME`. The
  summary CTE `SUMMARY`, which the repository uses for summary rows and the
  summary count. The season statements `SEASONS`, `CURRENT_SEASON` and
  `HAS_SEASON`.
- `players/selects.py`, `teams/selects.py`, `contracts/selects.py`: the
  statements for each domain, named in upper case (for example
  `PLAYER_IDENTITY`, `TEAMS` and `CONTRACT`).

Belongs here: Core statements built from the models, with values passed to them
as bound parameters, and repository methods that take validated parameters and
return rows.

Does not belong here: HTTP concerns, response rendering, or writes from
ingestion.

Data flow: `routes` -> `api` service -> `queries` repository -> `db` connection
-> PostgreSQL.
