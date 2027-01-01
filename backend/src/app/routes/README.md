# routes

HTTP only: the FastAPI routers for health, players, teams, contracts and league.

Modules:

- `router.py`: `create_router`, the assembler. It builds a plain `APIRouter`
  with the shared error responses and includes each group router.
- `dependencies.py`: `get_service`, the `Service` alias and `API_PREFIX`.
- `health.py`, `players.py`, `teams.py`, `contracts.py`, `league.py`: one
  `create_<group>_router` factory each, building an `APIRouter` with the
  `API_PREFIX` prefix.

Belongs here: path operations that parse a request through `app/api`, call the
service, and return a response model.

Does not belong here: SQL, response rendering, error mapping, or ingestion code.

Data flow: request -> `routes` -> `api` (params, schemas, responses, errors) ->
`queries` -> `db` -> PostgreSQL.
