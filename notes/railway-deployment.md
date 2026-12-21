# Deploy PreFlight to Railway

Run Railway commands from the repository root with a current Railway CLI.
Use the existing `preflight` project, its `production` environment, and its
running PostgreSQL service.
Use Node.js 22 or newer and run `npm ci` from the repository root to install
the locked Railway TypeScript SDK for local IaC evaluation.

## 1. Create the application services

```sh
railway login
railway link
railway config plan --environment production
railway config apply --environment production
```

At the link prompts, select `preflight` and `production`. Review the plan
before confirming apply. On first use it should create two empty services,
`litellm` and `preflight-api`. The named IaC partial owns those two services.
The existing database and volume should show no changes. Use the dashboard
for runtime variables and the generated domain. [Railway Infrastructure as Code](https://docs.railway.com/infrastructure-as-code)

| Service | Upload and build context | Dockerfile | Deploy health check |
| --- | --- | --- | --- |
| `litellm` | Repository root `/` | `infrastructure/litellm/Dockerfile` | `/health/liveliness` on 4000 |
| `preflight-api` | Repository root `/` | `Dockerfile` | `/healthz` on `PORT` |

Leave the service Root Directory at its default `/` and leave the Start
Command override empty on both services. IaC sets the Dockerfile paths and
one replica per service. Run `railway up` with the default upload exclusions
enabled. Railway builds for `linux/amd64`. [Railway CLI uploads](https://docs.railway.com/cli/up)

## 2. Set runtime variables and networking

Set the following variables in each service's **Variables** tab.

| Service | Variable | Value |
| --- | --- | --- |
| `litellm` | `PORT` | `4000` so Railway probes the fixed gateway port |
| `litellm` | `OPENROUTER_API_KEY` | OpenRouter production API key |
| `litellm` | `LITELLM_MASTER_KEY` | New production gateway key |
| `preflight-api` | `DATABASE_URL` | `${{Postgres.DATABASE_URL}}` for the private PostgreSQL URL |
| `preflight-api` | `LLM_BASE_URL` | `http://${{litellm.RAILWAY_PRIVATE_DOMAIN}}:4000/v1` |
| `preflight-api` | `LITELLM_MASTER_KEY` | `${{litellm.LITELLM_MASTER_KEY}}` |
| `preflight-api` | `FORGE_APP_ID` | Full production Forge app ARI from `integrations/preflight/manifest.yml` |
| `preflight-api` | `PREFLIGHT_CREDENTIAL_KEYS` | JSON keyring stored as a backend secret |
| `preflight-api` | `PREFLIGHT_CREDENTIAL_ACTIVE_KEY_VERSION` | `1` for a fresh keyring |
| `preflight-api` | `PREFLIGHT_REMOTE_BASE_URL` | `https://${{RAILWAY_PUBLIC_DOMAIN}}` |
| `preflight-api` | `RAILWAY_DEPLOYMENT_OVERLAP_SECONDS` | `0` |

Use the database service's actual canvas name if it differs from `Postgres`.
Confirm that its private URL uses the Railway internal hostname. The
backend and Alembic both normalize `postgres://` and `postgresql://` to
`postgresql+asyncpg://`. Use the Railway-assigned backend `PORT`. The
startup command sets `FORGE_ENVIRONMENT_TYPE=PRODUCTION` and leaves
`FORGE_INSTALLATION_IDS` unset for dynamic onboarding. It starts the API with
`--max-iterations 8` and sets `LLM_MODEL=preflight-default` and
`LLM_FALLBACK_MODEL=preflight-fallback`. It takes
`LLM_MAX_OUTPUT_TOKENS` from the environment and defaults to 8192 when the
variable is unset or empty. The finalization timeout defaults to 60 seconds
and the analysis timeout defaults to 180 seconds. Use 30 seconds for
`LLM_REQUEST_TIMEOUT_SECONDS`. The gateway's 25-second deployment timeout
applies to investigation. For finalization, the API sends LiteLLM a shorter
per-attempt timeout to leave time for the gateway response, up to 55 seconds
with the default finalization timeout. The remaining round time can shorten
each attempt. The [round budgets and finalization reservations](../docs/developer-guide.md#model-limits-and-fallback)
apply, including the $0.25 round cost budget. Keep provider
credentials in the gateway and enter GitHub credentials through Jira
project settings. [Railway reference variables](https://docs.railway.com/variables)

For a fresh installation, use a trusted local terminal to generate the two
new values and copy them directly to the respective secret fields.

```sh
printf 'sk-%s\n' "$(openssl rand -hex 32)"
printf '{"1":"%s"}\n' "$(openssl rand -base64 32)"
```

The first line is the LiteLLM master key. The second line is the backend
credential keyring. Store a protected backup of the keyring and retain
existing versions on redeploy or when restoring a database with encrypted
credentials. Keep automatic tracing off.

On `preflight-api` only, use **Settings → Networking → Public Networking →
Generate Domain** and leave the target port on the backend's `PORT`. Use its
HTTPS origin for Forge. Keep `litellm` on private networking with no public
domain or TCP proxy. Check the existing PostgreSQL service for a public TCP
proxy or domain and remove any public ingress before production. Keep all
three services in the same Railway environment. [Railway private networking](https://docs.railway.com/networking/private-networking)

## 3. Deploy in order

Apply the staged variable and networking changes in the dashboard before
uploading code.

```sh
railway up --service litellm --environment production
railway up --service preflight-api --environment production
```

Wait for PostgreSQL to be available and the gateway deployment to be
**Active** before the second command. The backend's pre-deploy step runs
`/app/.venv/bin/alembic -c /app/alembic.ini upgrade head` from the new image
on the private network. A failed migration blocks the new worker from
starting. Revision `0006_onboarding_revision` is the expected head for this
release. The backend becomes ready only after the schema checks and
startup recovery complete. [Railway pre-deploy commands](https://docs.railway.com/deployments/pre-deploy-command)

On subsequent backend releases, use a maintenance window. Drain or let
active Jira analyses finish, then remove the active backend deployment from
its **Deployments** menu before running `railway up` for its replacement.
Railway normally starts the new process for its health check while the
previous process is still running, even with overlap set to zero. PreFlight
reconciles interrupted work on startup and requires a sole backend worker
for the database. Take a database backup before a schema-changing release.
[Railway deployment lifecycle](https://docs.railway.com/deployments/reference)

### v0.9.3 configuration hotfix

The [isolated gateway regression](repository-onboarding.md#recreate-the-development-litellm-container)
validated the existing LiteLLM 1.108.32 build, production launcher and gateway
configuration against a loopback OpenRouter stub. Reuse the verified production
gateway on the private network with both aliases, the 25-second deployment
settings and the privacy flags.

After approval, run these commands from the existing PreFlight checkout to
create a clean worktree from the release tag and link it to production.

```sh
git fetch origin tag v0.9.3
git worktree add --detach ../preflight-v0.9.3 v0.9.3
cd ../preflight-v0.9.3
railway link --project preflight --environment production
```

In the Railway production dashboard, stage these overrides on `preflight-api`.

| Variable | Value | Accepted range |
| --- | ---: | ---: |
| `LLM_MAX_OUTPUT_TOKENS` | 16384 | 256–32768 |
| `LLM_FINALIZATION_TIMEOUT_SECONDS` | 90 | 1–120 |
| `LLM_ANALYSIS_TIMEOUT_SECONDS` | 240 | 1–600 |

With these settings, the API reserves 90 seconds of the 240-second round for
finalization. Each finalization attempt gets up to 90 seconds at the API and
85 seconds at LiteLLM, subject to the remaining round time. The 16384-token
setting is a per-attempt ceiling. Investigation protects the planned
finalization reservation, and the 65536-token round completion budget and
$0.25 round cost budget can reduce the tokens available to a request.

Drain active Jira analyses in the maintenance window and remove the active
API deployment as described above. From the tagged worktree, upload the API.

```sh
railway up --service preflight-api --environment production
railway deployment list --service preflight-api --environment production --limit 1
```

Wait for **Active**, then run the HTTPS, Forge authentication, database and
private-gateway checks in the next section. Confirm the installed version
from the backend without inference.

```sh
railway ssh --service preflight-api --environment production -- \
  'python -c "from importlib.metadata import version; print(version(\"preflight\"))"'
```

Expect `0.9.3` and Alembic revision `0006_onboarding_revision (head)`.
The hotfix uses the existing Forge installation. With separate approval for
paid inference, assign an authorized Jira smoke issue and inspect the final
task state, `llm.attempt_failed` phase and timeout source if present,
and `llm.usage` totals. For a rollback, restore the previous API variable
values and follow section 5 using `v0.9.2` and the existing gateway.

## 4. Verify HTTPS and deploy Forge

```sh
export PREFLIGHT_REMOTE_BASE_URL='https://<generated-backend-domain>'
curl -fsS -o /dev/null -w 'Health HTTP %{http_code}\n' "$PREFLIGHT_REMOTE_BASE_URL/healthz"
for route in /.well-known/agent-card.json /forge/repository/status; do
  curl -sS -o /dev/null -w '%{http_code}\n' "$PREFLIGHT_REMOTE_BASE_URL$route"
done
```

Expect HTTP 200 with an empty body for health and HTTP 401 for each Forge
route without a FIT. Confirm both deployments are **Active**. Connect to the
backend with `railway ssh --service preflight-api --environment production`
and run the following inside the container to check the schema and the private
gateway without an inference request.

```sh
alembic -c /app/alembic.ini current
python -c 'import os, urllib.request; url = os.environ["LLM_BASE_URL"].removesuffix("/v1"); print(urllib.request.urlopen(url + "/health/liveliness", timeout=5).status)'
exit
```

Expect `0006_onboarding_revision (head)` and 200. In the Forge CLI session,
keep the same HTTPS origin exported.
Use Node.js 24 and an authenticated Forge CLI with access to the registered
app. Verify commercial Jira Cloud and Rovo access on the target site and
have a Jira site administrator ready to approve the installation.

```sh
cd integrations/preflight
npm ci
npm test
forge lint
forge deploy --environment production
forge install --environment production --site '<site>.atlassian.net' --product jira
```

For an existing installation, add `--upgrade` to `forge install`. Review
remote-storage and permissions changes when Forge requests major-version
approval. For distribution, enable sharing in the Forge developer console
and provide the installation link to site administrators. Verify that a
project administrator can open **PreFlight repository** and onboard with a
repository-scoped PAT and consent. Use the existing [onboarding verification
sequence](repository-onboarding.md#live-verification) for authorized Jira
traffic. Agree on eligible OpenRouter endpoints and retention settings
before sending private repository data through the production gateway.

## 5. Roll back

If a deployment fails, inspect its build, pre-deploy and startup logs. A
failed pre-deploy step requires a fresh deployment after correction. For a
backend rollback, use the same maintenance window and stop the current backend
before selecting **Rollback** on a compatible prior deployment, or run
`railway up --service preflight-api --environment production` from the
previous release checkout. Verify schema compatibility first. An image
rollback leaves the applied Alembic revision in place. If the schema is
incompatible, recover from the approved database backup with its matching
credential keyring before starting the older backend. Recheck health, Forge
authentication and the private gateway after restoration.
[Railway deployment actions](https://docs.railway.com/deployments/reference)
