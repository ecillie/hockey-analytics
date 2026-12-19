# Deploying TradeValue on Azure

TradeValue runs on Azure in two environments, `nonprod` and `prod`, which share
one Postgres server. This guide is the operator's runbook: what runs where, how
a change reaches each environment, how to bring an environment up from nothing,
and how to check or roll back a release. The
[infrastructure guide](../infra/README.md) has the Terraform details, and the
[release workflow](ci-promotion.md) covers branches and promotion.

## What runs where

| Piece | Azure resource | Name (`<env>` is `nonprod` or `prod`) |
|---|---|---|
| API | Container App, Consumption plan, scales to zero (cold starts expected) | `hockey-analytics-<env>-api` |
| Ingestion | Container Apps job, started by hand | `hockey-analytics-<env>-ingest` |
| Frontend | Static Web App, Free plan | `hockey-analytics-<env>-swa` |
| Database | Postgres Flexible Server `B_Standard_B1ms` in Central US, one database per environment | `hockey-analytics-pg`, databases `nonprod` and `prod` |
| Secrets | Key Vault holding `database-url` and the App Insights connection string | `hockey-analytics-np-kv`, `hockey-analytics-prd-kv` |
| Data files | Storage account with `ingestion-data` and `ml-artifacts` containers | `hockeyanalyticsnpst`, `hockeyanalyticsprdst` |
| Telemetry | Log Analytics and Application Insights, with API 5xx and ingestion failure alerts | `hockey-analytics-<env>-logs`, `hockey-analytics-<env>-appi` |
| Images | Public ghcr.io packages tagged with the commit SHA | `ghcr.io/ecillie/hockey-analytics-api`, `ghcr.io/ecillie/hockey-analytics-ingestion` |

Everything except the Postgres server is in East US, in the resource groups
`hockey-analytics-nonprod` and `hockey-analytics-prod`. The server and the
Terraform state live in `hockey-analytics-shared`. The apps use their default
Azure URLs; there is no custom domain.

Neither GitHub nor the images hold Azure credentials. Workflows log in through
OIDC as `hockey-analytics-github-<env>`. The Container App and job read their
secrets from Key Vault through the environment's managed identity, and the
frontend build reads its settings from Azure at deploy time.

## How a change is deployed

Branches decide the environment:

| Push to | Environment | Approval |
|---|---|---|
| `Release-x.y.z` or `Hotfix-x.y.z` | nonprod | None |
| `Prod` | prod | Required in the `prod` GitHub Environment |

Each push starts only the workflows whose paths changed:

| Workflow | Runs on changes to | What it does |
|---|---|---|
| `Infrastructure` | `infra/` | Plans and applies the environment's Terraform root. |
| `API deploy` | `backend/` | Builds and pushes both images, points the API and the ingestion job at them, and smoke-tests `/api/health` and `/api/seasons`. It never starts the job. |
| `Frontend deploy` | `frontend/`, `.nvmrc` | Builds against the environment's API and deploys to the Static Web App, then checks `/`, `/players` and `/players/1`. |

Each workflow can also be run by hand from **Actions → Run workflow** on the
environment's branch. Feature pull requests into `Dev` get a frontend preview on
the nonprod Static Web App and a Terraform plan for both environments.

Two steps never run on a push:

- **Database migrations.** Run the `Database migration` workflow by hand with
  the `nonprod` environment on the release or hotfix branch, or with `prod` on
  `Prod`. Run it before deploying code that needs the new schema.
- **Ingestion.** Start the job when the data needs refreshing (see
  [Load the data](#5-load-the-data)).

## Bring up an environment

Use these steps for a new environment, including the first prod release.
Bootstrap (resource groups, state storage, OIDC identities and budget) is
already applied; see the [infrastructure guide](../infra/README.md#bootstrap)
if it ever has to be rebuilt.

### 1. Apply the environment without its database secret

For nonprod, push to the release branch or run `Infrastructure` on it. For prod,
merge the `Release-x.y.z → Prod` pull request and approve the
`Apply prod` job. Review the prod plan on the pull request first.

`DATABASE_SECRET_READY_<ENV>` is unset, so this apply creates the Key Vault,
storage, telemetry, identity, Static Web App and Container Apps without
`DATABASE_URL`.

The same push also queues `API deploy` and `Frontend deploy`. Approve those
after the apply finishes. The API deploy's `/api/seasons` check fails until
step 3, so expect to rerun it.

### 2. Write the database secret

From a local machine with `az login` and `infra/envs/shared/terraform.tfvars`
in place (`operator_ip` must be your current public IPv4):

```sh
cd infra/envs/shared
terraform init
terraform plan -out shared.tfplan
terraform apply shared.tfplan
```

This creates the environment's database and login and writes `database-url`
into its Key Vault. `envs/shared` never runs from CI.

### 3. Give the apps their database

```sh
gh variable set DATABASE_SECRET_READY_PROD --body true    # or _NONPROD
az keyvault secret show --vault-name hockey-analytics-prd-kv --name database-url \
  --query value -o tsv | gh secret set DATABASE_URL --env prod
```

The first command makes the next apply wire `DATABASE_URL` into the Container
App and job. The second gives the `Database migration` workflow the same URL.
Then rerun `Infrastructure` on the environment's branch and approve the apply.

### 4. Migrate the database

Run `Database migration` with the environment selected, on `Prod` for prod or
the release branch for nonprod. It refuses a URL that isn't Azure Postgres with
`sslmode=require`, applies `upgrade head`, checks the schema and smoke-tests
health, seasons and teams.

Then rerun `API deploy` and `Frontend deploy` on the same branch.

### 5. Load the data

Upload the season CSVs and ML artifacts. The trained model
(`ml/models/*.joblib`) is gitignored, so it must exist locally:

```sh
scripts/upload-blob-data.sh prod    # or nonprod
```

Start ingestion and follow it:

```sh
az containerapp job start --name hockey-analytics-prod-ingest \
  --resource-group hockey-analytics-prod
az containerapp job execution list --name hockey-analytics-prod-ingest \
  --resource-group hockey-analytics-prod --output table
```

The first full nonprod run took about 22 minutes after earlier runs had
already filled most historical contract gaps. On an empty database, expect a
longer historical contract stage. The job times out after 60 minutes, and a
second run only fills the remaining gaps.

### 6. Verify

| Check | How |
|---|---|
| API | `/api/health` returns 200; `/api/overview?season=2025` returns players; `/api/players/<id>/contract` returns a contract. |
| Frontend | `/`, `/players` and a player page load and call this environment's API without CORS errors. |
| Telemetry | App Insights shows `tradevalue-api` and `tradevalue-ingestion` traces plus browser page views. |
| Alerts | The ingestion run produced no failure alert, and the alert action group has the expected email. |

Get the URLs with:

```sh
az containerapp show --name hockey-analytics-prod-api --resource-group hockey-analytics-prod \
  --query properties.configuration.ingress.fqdn -o tsv
az staticwebapp show --name hockey-analytics-prod-swa --resource-group hockey-analytics-prod \
  --query defaultHostname -o tsv
```

## Roll back

- **API or ingestion image.** The API runs one revision at a time. Point it
  back at an earlier image, using the commit SHA of the last good deploy:

  ```sh
  az containerapp update --name hockey-analytics-prod-api \
    --resource-group hockey-analytics-prod \
    --image ghcr.io/ecillie/hockey-analytics-api:<sha>
  ```

  Use `az containerapp job update` with the ingestion image the same way.
  Terraform ignores the image, so a later apply keeps it.
- **Frontend.** Revert the change through the normal promotion path, or run
  `Frontend deploy` by hand on a branch at the last good commit.
- **Database.** Migrations move forward only through the workflow. Downgrade
  from a trusted machine only when the migration's downgrade is known to be
  safe, and prefer a corrective migration.
- **Infrastructure.** Revert the Terraform change and let it promote, or run
  `Infrastructure` on the branch after the revert lands.

## Costs and limits

The Postgres server is free for 12 months, until about November 2027. Decide
before then whether to pay for it or move. A $1 monthly budget emails at 50% and
100% of actual spend. The Static Web Apps Free plan allows three pull request
previews at a time. Log Analytics has a daily ingestion cap, so telemetry stops
for the day if the cap is reached.
