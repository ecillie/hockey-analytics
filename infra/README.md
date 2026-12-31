# Infrastructure and Azure deployment

Terraform and the operator runbook for TradeValue on Azure. It runs in two
environments, `nonprod` and `prod`, which share one Postgres server. Everything
runs in East US except that server, which is in Central US because Azure offers
this subscription no Postgres Flexible Server versions in East US. Branches and
promotion are covered in the [release workflow](../docs/ci-promotion.md).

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

The environments live in the resource groups `hockey-analytics-nonprod` and
`hockey-analytics-prod`. The server and the Terraform state live in
`hockey-analytics-shared`. The apps use their default Azure URLs; there is no
custom domain.

Neither GitHub nor the images hold Azure credentials. Workflows log in through
OIDC as `hockey-analytics-github-<env>`. The Container App and job read their
secrets from Key Vault through their own managed identities, and the
frontend build reads its settings from Azure at deploy time.

## Terraform layout

| Directory | Purpose | Runs from |
|---|---|---|
| `bootstrap/` | One-time setup: resource groups, Terraform state storage, GitHub OIDC identities, cost budget. | A local machine, once. |
| `modules/environment/` | Module for one environment: Key Vault, storage, observability, identity, Container App, Static Web App, alerts. | Called by `envs/nonprod` and `envs/prod`. |
| `modules/shared/` | Module for the shared Postgres server, per-environment databases and roles, and the `database-url` Key Vault secrets. | Called by `envs/shared`. |
| `envs/nonprod/` | Root for the nonprod environment (state container `tfstate-nonprod`). | GitHub Actions (see [Infrastructure workflow](#infrastructure-workflow)) or a local machine. |
| `envs/prod/` | Root for the prod environment (state container `tfstate-prod`). | GitHub Actions or a local machine. |
| `envs/shared/` | Root for the shared Postgres server (state key `shared.tfstate` in container `tfstate`). | A local machine only. |

## Bootstrap

Bootstrap creates:

- Resource groups `hockey-analytics-shared`, `hockey-analytics-nonprod`, and
  `hockey-analytics-prod`.
- A private storage account in the shared group with versioning and 30-day soft
  delete, holding three containers: `tfstate` (bootstrap), `tfstate-nonprod`,
  and `tfstate-prod`.
- Two user-assigned identities, `hockey-analytics-github-nonprod` and
  `hockey-analytics-github-prod`, each federated with one GitHub Environment of
  `ecillie/hockey-analytics` and with its pull request runs, which plan without
  an Environment. The subjects use the repository's immutable OIDC form,
  `repo:ecillie@157654232/hockey-analytics@1105536195:...`. Each identity gets Contributor and Role Based
  Access Control Administrator on its own resource group and Storage Blob Data
  Contributor on its own state container.
- A monthly subscription budget (default $1) that emails at 50% and 100% of
  actual spend and 100% of forecast spend.

### Prerequisites

- Terraform `~> 1.17.1` and the Azure CLI.
- An account with Owner (or Contributor plus User Access Administrator) on the
  subscription, since bootstrap creates role assignments.

### First run

```sh
az login
cd infra/bootstrap

cat > terraform.tfvars <<'EOF'
subscription_id            = "<subscription-guid>"
state_storage_account_name = "<globally-unique, 3-24 lowercase letters/digits>"
budget_contact_emails      = ["you@example.com"]
EOF

terraform init
terraform plan -out bootstrap.tfplan
terraform apply bootstrap.tfplan
```

`terraform.tfvars` is not committed; it holds the subscription ID and email.

Bootstrap has already been applied and its state lives in
`hockeyanalyticstfstate/tfstate/bootstrap.tfstate` (see `backend.tf`). To make
changes later, run `az login`, recreate `terraform.tfvars`, then
`terraform init` and `terraform plan` as usual.

The provider registers every Azure resource provider the deployment needs, because the
GitHub identities are scoped to their resource groups and cannot register
providers themselves. Add new namespaces to `providers.tf` here.

Bootstrap also grants the operator Storage Blob Data Contributor on
`tfstate-nonprod` and `tfstate-prod`, so the environment roots can be planned
locally.

The shared state holds the Postgres administrator and login passwords. Only the
operator who ran bootstrap can read the `tfstate` container; each environment's
deploy identity can read only its own state container. Grant no one else access.

### Rebuilding from scratch

`backend.tf` points at a storage account this configuration creates, so a
first run on a fresh subscription must start with local state:

1. Move `backend.tf` aside and run the first-run commands above.
2. Restore `backend.tf` and run `terraform init -migrate-state`. Role
   assignments can take a few minutes, so retry if it returns a 403.
3. Delete the local `terraform.tfstate` and `terraform.tfstate.backup`.

Resource groups that already exist must be imported first, for example
`terraform import azurerm_resource_group.shared /subscriptions/<id>/resourceGroups/hockey-analytics-shared`.

### Configure GitHub

The `nonprod` and `prod` GitHub Environments exist, with your approval required
on `prod`. Their names must stay lowercase: the federated credentials match the
OIDC subject exactly.

The Infrastructure workflow reads repository-level settings, because pull
request plans run outside any Environment. Take the IDs from
`terraform output`:

| Setting | Kind | Value |
|---|---|---|
| `AZURE_TENANT_ID` | variable | `azure_tenant_id` |
| `AZURE_SUBSCRIPTION_ID` | variable | `azure_subscription_id` |
| `AZURE_CLIENT_ID_NONPROD` | variable | `github_nonprod_client_id` |
| `AZURE_CLIENT_ID_PROD` | variable | `github_prod_client_id` |
| `TF_OPERATOR_PRINCIPAL_ID` | variable | `operator_principal_id` for both environment roots |
| `DATABASE_SECRET_READY_NONPROD`, `DATABASE_SECRET_READY_PROD` | variable | `database_secret_ready` per root; unset means `false` |
| `TF_ALERT_EMAIL_ADDRESSES` | secret | `alert_email_addresses` as a JSON list, for example `["you@example.com"]` |

The Environments also hold `AZURE_CLIENT_ID`, `AZURE_TENANT_ID`, and
`AZURE_SUBSCRIPTION_ID` secrets for workflows that run inside an Environment.

Environment configurations use the same storage account with
`container_name` set to `nonprod_state_container_name` or
`prod_state_container_name`.

## How a change is deployed

Branches decide the environment:

| Push to | Environment | Approval |
|---|---|---|
| `Release-x.y.z` or `Hotfix-x.y.z` | nonprod | None |
| `Prod` | prod | Required in the `prod` GitHub Environment |

Each push starts only the workflows whose paths changed: `Infrastructure`
(`infra/`), `API deploy` (`backend/`) and `Frontend deploy` (`frontend/`,
`.nvmrc`); each is described below. Each can also be run by hand from
**Actions → Run workflow** on the environment's branch. Feature pull requests
into `Dev` get a frontend preview on the nonprod Static Web App and a Terraform
plan for both environments.

Two steps never run on a push:

- **Database migrations.** Run the `Database migration` workflow by hand with
  the `nonprod` environment on the release or hotfix branch, or with `prod` on
  `Prod`. Run it before deploying code that needs the new schema.
- **Ingestion.** Start the job when the data needs refreshing (see
  [Ingestion job](#ingestion-job)).

## Infrastructure workflow

`.github/workflows/infrastructure.yml` runs when `infra/` or the workflow
changes. It logs in to Azure through OIDC; no Azure credential is stored in
GitHub.

| Trigger | What runs |
|---|---|
| Pull request | `terraform plan` for `envs/nonprod` and `envs/prod`, shown in the run summary. Plans skip the state lock. |
| Push to `Release-x.y.z` or `Hotfix-x.y.z` | Plan and apply `envs/nonprod` in the `nonprod` Environment. |
| Push to `Prod` | Plan and apply `envs/prod` after approval in the `prod` Environment. Review the prod plan on the promotion pull request before approving. |
| Manual run | The same as a push to the selected branch. |

`envs/shared` and `bootstrap/` stay local.

## Environments and shared Postgres

Each root under `envs/` keeps its own state in the bootstrap storage account
and reads a gitignored `terraform.tfvars`. Create it before `terraform init`.

| Root | `terraform.tfvars` inputs |
|---|---|
| `envs/nonprod`, `envs/prod` | `subscription_id` (optional if `ARM_SUBSCRIPTION_ID` is set), `operator_principal_id` (object ID granted Key Vault Secrets Officer), `alert_email_addresses` (optional, sensitive), `database_secret_ready` (default `false`). |
| `envs/shared` | `subscription_id` (optional if `ARM_SUBSCRIPTION_ID` is set), `operator_ip` (your public IPv4, for example from `curl -s https://api.ipify.org`). |

`envs/shared` is applied locally, never from CI. It needs a reachable Postgres
server for the `postgresql` provider. Its firewall admits `operator_ip` and,
through Azure's `0.0.0.0` "allow Azure services" rule, the Container Apps, which
have no fixed outbound IP. Logins still need TLS and a per-environment
password. GitHub-hosted runners use Azure IPs and pass the same rule, so there
is no per-run firewall rule; the `Database migration` workflow checks that it
can reach the server on port 5432 before it migrates. It writes the `database-url` secret into
`hockey-analytics-np-kv` and `hockey-analytics-prd-kv`, so those vaults must
exist first.

## Bring up an environment

Use these steps for a new environment, including the first prod release.
Bootstrap is already applied; see [Bootstrap](#bootstrap) if it ever has to be
rebuilt.

### 1. Apply the environment without its database secret

For nonprod, push to the release branch or run `Infrastructure` on it. For prod,
merge the `Release-x.y.z → Prod` pull request and approve the `Apply prod` job.
Review the prod plan on the pull request first. To apply from a local machine
instead:

```sh
cd infra/envs/<root>
terraform init
terraform plan -out <root>.tfplan
terraform apply <root>.tfplan
```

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

Before prod's first apply creates `hockey-analytics-prd-kv`, apply
`envs/shared` for nonprod only:

```sh
cd infra/envs/shared
terraform plan -out shared.tfplan \
  -target='module.shared.azurerm_key_vault_secret.database_url["nonprod"]' \
  -target='module.shared.postgresql_grant.connect["nonprod"]' \
  -target='module.shared.postgresql_grant.public_connect_revoke["nonprod"]' \
  -target='module.shared.postgresql_grant.schema["nonprod"]' \
  -target='module.shared.azurerm_postgresql_flexible_server_firewall_rule.azure_services'
terraform apply shared.tfplan
```

Run a full `envs/shared` apply after the prod vault exists.

### 3. Give the apps their database

```sh
gh variable set DATABASE_SECRET_READY_PROD --body true    # or _NONPROD
az keyvault secret show --vault-name hockey-analytics-prd-kv --name database-url \
  --query value -o tsv | gh secret set DATABASE_URL --env prod
```

The first command makes the next apply wire `DATABASE_URL` into the Container
App and job (the same as applying with `database_secret_ready = true`). The
second gives the `Database migration` workflow the same URL. Then rerun
`Infrastructure` on the environment's branch and approve the apply.

### 4. Migrate the database

Run `Database migration` with the environment selected, on `Prod` for prod or
the release branch for nonprod. It refuses a URL that isn't Azure Postgres with
`sslmode=require`, applies `upgrade head`, checks the schema and smoke-tests
health, seasons and teams.

Then rerun `API deploy` and `Frontend deploy` on the same branch.

### 5. Load the data

Run [Data upload](#data-upload), then start the [ingestion job](#ingestion-job).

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

## API deploy workflow

`.github/workflows/api-deploy.yml` runs when `backend/` or the workflow changes
on a `Release-x.y.z`, `Hotfix-x.y.z`, or `Prod` push, or when run manually.

1. It builds `backend/docker/Dockerfile` and
   `backend/docker/ingestion.Dockerfile`, fails if
   either image contains a `.env` file, and pushes
   `ghcr.io/ecillie/hockey-analytics-api:<commit SHA>` and
   `ghcr.io/ecillie/hockey-analytics-ingestion:<commit SHA>`.
2. It logs in through OIDC and points the environment's Container App and
   ingestion job at those images: nonprod from a release or hotfix branch, prod
   from `Prod` after approval in the `prod` Environment. The job's image changes
   but the job does not run.
3. It smoke-tests `/api/health` and `/api/seasons` on the app's URL.

The Container App's health probes also use `/api/health`. Terraform sets
`CORS_ORIGINS` on the API to the environment's Static Web App default URL.

The API image copies only `requirements/requirements.txt`, `pyproject.toml` and
`src` (removed after install), and the build fails on a `.env` file, so no
secret is baked into the public image. Secrets come from Key Vault at runtime.

Deploys share a concurrency group with Terraform applies for the same
environment, so they never run at the same time. Terraform ignores the image,
so an apply does not roll a deploy back.

The Container App and job pull their images without registry credentials, so
both packages must be public. ghcr.io creates each as private on its first push;
set each to Public once under the package's **Package settings → Danger Zone →
Change visibility**.

The API needs `DATABASE_URL`, so deploy only after `envs/shared` has written
`database-url` and the environment has been applied with
`database_secret_ready = true`.

## Data upload

`scripts/upload-blob-data.sh <nonprod|prod>` uploads the local data files to the
environment's storage account. Your az login needs Storage Blob Data
Contributor there; Terraform grants it to `operator_principal_id`.

| Container | Contents |
|---|---|
| `ingestion-data` | `backend/data/**/*.csv`, keeping its folders, for example `skater advanced/skaters_2008_to_2024.csv` |
| `ml-artifacts` | `models/*.joblib` from `ml/models`, and `evaluation/outputs/*` from `ml/evaluation/outputs` |

The joblib model is gitignored, so it must exist locally first. Rerunning the
script overwrites blobs in place and doesn't delete blobs missing locally.

## Ingestion job

The ingestion job runs only when started by hand:

```bash
az containerapp job start \
  --name hockey-analytics-<env>-ingest \
  --resource-group hockey-analytics-<env>
az containerapp job execution list --name hockey-analytics-<env>-ingest \
  --resource-group hockey-analytics-<env> --output table
```

Each run downloads every blob in the environment's private `ingestion-data`
container (the `backend/data` layout, for example
`skater advanced/skaters_2008_to_2024.csv`) into a temporary folder, sets
`TRADEVALUE_DATA_DIR` to it, and runs `run_all`. It uses storage as the
job's own managed identity (`AZURE_CLIENT_ID`); the account has shared keys
disabled. `terraform output ingestion_data_container_url` gives the container
URL.

The job also gets `TRADEVALUE_STORAGE_BACKEND=blob` and
`TRADEVALUE_STORAGE_ACCOUNT_URL` (the account's blob endpoint) so it can land
raw files. The job's identity, `hockey-analytics-<env>-ingest-id`, holds Key
Vault Secrets User, Storage Blob Data Reader on the account and Storage Blob
Data Contributor on the `ingestion-data` container only. The API's identity has
no storage write role. The job cannot write raw files until the environment has
been applied, so apply it before running a job image that lands raw files. New
role assignments can take a few minutes to take effect, so if that apply fails
on the job's Key Vault secrets, run it again.

Migration `20261228_0001` and the job image that needs it go out together. Run
`Database migration` and deploy the new image with `API deploy`, and do not
start the job until both have finished. In between, the job image and the schema
do not match. To go back, see [Roll back](#roll-back).

A run that exits nonzero, including a failed download or an empty container,
fails the execution and fires the ingestion failure alert. The replica timeout
is `ingestion_timeout_seconds` (60 minutes by default). The first nonprod run
on 2026-11-27 hit the earlier 30-minute limit during historical contract gap
filling: stats stages took about 10.5 minutes, current contracts 4.3 minutes,
and historical contracts commit about 100 players every 35-40 seconds. Later
runs only fill remaining gaps and finish sooner.

## Frontend deploy workflow

`.github/workflows/frontend-deploy.yml` deploys `frontend/` to the environment's
Static Web App. `scripts/frontend-deploy-settings.sh` reads the settings each
build needs from Azure: the API URL, the Static Web App host and deploy token,
and the Application Insights connection string. No GitHub secret holds them.

- A `Release-x.y.z` or `Hotfix-x.y.z` push deploys nonprod. A `Prod` push
  deploys prod after approval in the `prod` Environment. Each build sets `ENV`,
  `VITE_API_BASE_URL`, `VITE_USE_MOCK_API=false` and
  `VITE_APPINSIGHTS_CONNECTION_STRING`, then the workflow checks that `/`,
  `/players` and `/players/1` serve the app.
- A pull request into `Dev` that changes the frontend gets a preview on the
  nonprod Static Web App, built against the nonprod API, and the action
  comments its URL on the pull request. Closing the pull request removes the
  preview. The Free plan allows three previews at a time. Pull requests from
  forks are skipped because they get no OIDC token.
- With previews on, the nonprod API also sets `CORS_ORIGIN_REGEX` to accept
  only this app's preview hosts (`<subdomain>-<number>.<region>…azurestaticapps.net`).

The browser Application Insights SDK runs with cookies disabled
(`disableCookiesUsage`), so the app has no consent banner.

`frontend/public/staticwebapp.config.json` rewrites client routes such as
`/players/1` to `index.html`.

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

  Exception: once migration `20261228_0001` is applied, do not point the
  ingestion job at an image built before it. That image names the old
  `source_records` unique key when it saves contract records, so those saves
  fail. The API image does not write `source_records`. The migration's downgrade
  fails once a row has no payload or runs have repeated a hash, so fix forward
  with a corrective change instead of downgrading.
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
previews at a time. Log Analytics keeps logs for 31 days, the free amount, and
has a daily ingestion cap of 0.1 GB in prod and 0.05 GB in nonprod, so telemetry
stops for the day if the cap is reached.
