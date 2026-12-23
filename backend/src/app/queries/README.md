# queries

Read queries: raw SQL text constants and the repository that runs them.

Modules:

- `repository.py`: the `ApiRepository` Protocol and `SqlApiRepository`, which
  executes the SQL and returns rows.
- `shared.py`: `SUMMARY_CTES` and the seasons SQL used by more than one domain.
- `players/sql.py`, `teams/sql.py`, `contracts/sql.py`: the SQL constants for
  each domain.

Belongs here: SQL text, and repository methods that take validated parameters
and return rows.

Does not belong here: HTTP concerns, response rendering, or writes from
ingestion.

Data flow: `routes` -> `api` service -> `queries` repository -> `db` connection
-> PostgreSQL.
