# Hockey Analytics

An NHL analytics app for exploring player performance, contracts, teams, and
estimated salary-cap value. Data comes from the NHL, MoneyPuck, CapSpace,
and AHL HockeyTech/LeagueStat feeds.

The stack is React 19, TypeScript, Vite, FastAPI, PostgreSQL, and Python ML tools.
Use Python 3.12, uv 0.13.1, and Node.js 24.

## Quick start

Frontend (uses mock data by default; no API or database needed):

```bash
cd frontend
npm ci
npm run dev
```

To use a running API, create `frontend/.env.local` and restart the dev server:

```dotenv
VITE_API_BASE_URL=http://localhost:8000
VITE_USE_MOCK_API=false
```

API, from the repository root:

```bash
uv sync --locked --all-groups
cp backend/.env.example backend/.env
uv run python -m alembic -c backend/alembic.ini upgrade head
uv run uvicorn app.main:create_runtime_app --factory --reload
```

Edit `backend/.env` with your local PostgreSQL credentials before running the
migration. The API serves at `http://localhost:8000`, with interactive docs at
`/docs`.

## Where to look

| Topic | Read |
| --- | --- |
| Test, lint, and agent commands | [AGENTS.md](AGENTS.md) |
| API setup, configuration, contract, and logging | [backend/README.md](backend/README.md) |
| Database schema and migration rules | [backend/database/README.md](backend/database/README.md) |
| Data ingestion | [FullDataScript README](backend/src/app/ScriptingFiles/FullDataScript/README.md) |
| Azure infrastructure and deployment | [infra/README.md](infra/README.md) |
| Branch promotion and releases | [docs/ci-promotion.md](docs/ci-promotion.md) |
| ML features, training, and evaluation | [ml/README.md](ml/README.md) |

Feature branches start from current `origin/Dev` and every feature PR targets
`Dev`.

## Repository map

| Location | Purpose |
| --- | --- |
| `backend/src/app/` | API, ingestion, and shared Python code |
| `backend/database/`, `backend/migrations/` | Frozen initial schema, database tools, and migrations |
| `backend/data/` | Historical source CSVs |
| `frontend/src/` | React app and API client |
| `ml/src/ml/` | Features, training, and evaluation |
| `tests/backend/`, `tests/ml/` | Python tests |
| `.github/workflows/` | CI and release automation |

This independent project is not affiliated with the NHL, AHL, MoneyPuck,
CapSpace, CapWages, or their organizations.
