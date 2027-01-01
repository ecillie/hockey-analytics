# api

What the routes use: the pieces that shape a request and a response, plus the
service that applies the business rules.

Modules and packages:

- `service.py`: the service that reads through the repository and builds results.
- `domain.py`: the domain types the service works with.
- `params/`: query and path parameter aliases (`query.py`) and calendar
  visibility and salary-cap estimation policy (`policy.py`).
- `schemas/`: response models, split by topic (`common`, `comparison`,
  `contracts`, `health`, `league`, `players`, `teams`).
- `responses/`: row-to-data builders and top-summary selection for route
  responses (`util.py`).
- `errors/`: exception classes and their status codes, split by topic (`common`,
  `league`, `players`, `teams`). `main.py` turns them into the HTTP error
  envelope.
- `tests/`: test support (`fakes.py`, `fixtures.py`) for the service and routes.

Does not belong here: path operations (`routes`), SQL and the repository
(`queries`), or anything that pulls data in (`ingestor`).

Data flow: `routes` -> `api` -> `queries`; `api` shapes what goes in and out.
