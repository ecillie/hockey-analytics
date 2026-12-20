# routes

HTTP only: the FastAPI routers for health, players, teams and contracts.

Status: target layout, not yet populated. Routes still live in `app/api/routes.py`.

Belongs here: path operations that parse a request through `app/api`, call a
query in `app/queries`, and return a response model.

Does not belong here: SQL or Core expressions, response rendering, error
mapping, or ingestion code.

Data flow: request -> `routes` -> `api` (params, schemas, responses, errors) ->
`queries` -> `db` -> PostgreSQL.
