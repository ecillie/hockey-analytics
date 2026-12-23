# queries

Read queries: raw SQL text constants and the repository that runs them.

Modules:

- `repository.py`: the `ApiRepository` Protocol and `SqlApiRepository`, which
  executes the SQL and returns rows.
- `shared.py`: `SUMMARY_CTES`, the summary query prefix that the repository uses
  for summary rows and the summary count, and the season lookup SQL
  (`SEASONS_SQL`, `CURRENT_SEASON_SQL`, `HAS_SEASON_SQL`).
- `players/sql.py`, `teams/sql.py`, `contracts/sql.py`: the SQL constants for
  each domain.

Belongs here: SQL text, and repository methods that take validated parameters
and return rows.

Does not belong here: HTTP concerns, response rendering, or writes from
ingestion.

Data flow: `routes` -> `api` service -> `queries` repository -> `db` connection
-> PostgreSQL.
