# api

What the routes use: the pieces that shape a request and a response, plus the
service that applies the business rules.

Modules and packages:

- `service.py`: the service that reads through the repository and builds results.
- `domain.py`: the domain types the service works with.
- `params/`: query and path parameter aliases (`query.py`) and the parameter
  policy (`policy.py`).
- `schemas/`: response models, split by topic (`common`, `comparison`,
  `contracts`, `health`, `league`, `players`, `teams`).
- `responses/`: JSON and CSV rendering helpers (`util.py`).
- `errors/`: error classes and their HTTP mapping, split by topic (`common`,
  `league`, `players`, `teams`).
- `tests/`: test support (`fakes.py`, `fixtures.py`) for the service and routes.

Does not belong here: path operations (`routes`), SQL and the repository
(`queries`), or anything that pulls data in (`ingestor`).

Data flow: `routes` -> `api` -> `queries`; `api` shapes what goes in and out.
