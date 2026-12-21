# Connect GitHub to a Jira project

Use the installed PreFlight app in commercial Jira Cloud. A Jira site
administrator can approve the app installation. A project administrator must
configure each project and authorize repository analysis separately.

For the hosted Codegeist evaluation, use the [judge setup guide](../docs/judge-setup.md).

## Create a GitHub credential

1. In GitHub, open **Settings → Developer settings → Personal access tokens →
   Fine-grained tokens → Generate new token**.
2. Set a name and an expiration. Under **Resource owner**, select the user or
   organization that owns the repository.
3. Under **Repository access**, choose **Only select repositories** and select
   the repository for this Jira project.
4. Under **Repository permissions**, give **Contents** read-only access. Keep
   the required **Metadata** read-only access. Leave other permissions disabled.
   If the organization requires approval, wait for the token's approval.
5. Copy the generated token directly into Jira project settings. GitHub shows
   it at creation time. Choose a repository with content on its default branch.

Use a token that begins with `github_pat_`. The connectivity check confirms
the GitHub account can authenticate, the repository resolves at the requested
owner and name, and the scoped read and search tools can run. A completed
search with zero matches is valid. An incomplete search response also confirms
that GitHub accepted the scoped request, with matches limited to those found
before GitHub's search deadline. MCP errors and malformed responses fail the
check. Backend `forge.repository_validation.stage` events distinguish
`no_hits`, `incomplete`, and failures and record elapsed time per stage.
GitHub may allow read access to public
repositories beyond the selected private repository. The test cannot determine
the token's complete permissions or repository grant list. Check both in
GitHub. [GitHub PAT instructions](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens#creating-a-fine-grained-personal-access-token)
and [Contents API permissions](https://docs.github.com/en/rest/repos/contents?apiVersion=2022-11-28#get-repository-content).

## Configure the Jira project

1. Open **Project settings → Apps → PreFlight repository**. Check the project
   shown at the top of the page.
2. Enter the GitHub owner and repository name as separate fields. Paste the
   fine-grained PAT into the password field and choose **Test connection**.
3. Read the consent text and check the acceptance box. Then choose **Save
   connection**. PreFlight validates the candidate again, clears the PAT field
   after a successful save and shows the connection as **Active**.
4. From a work item in that project, assign a requirement to **PreFlight**.

Users with Jira issue access can receive analysis derived from the configured
repository without supplying their own GitHub credentials. PreFlight sends
issue requirements and relevant repository evidence to the LiteLLM gateway.
With the checked-in configuration, LiteLLM sends those requests to OpenRouter
and OpenRouter routes them to an eligible model endpoint. Retention depends on
the gateway configuration, the OpenRouter workspace and the endpoint's policy.
Generated analysis may be posted to Jira and remains visible according to
Jira permissions. Withdrawing consent blocks subsequent PreFlight access to
the delegation, including clarification replies and saved task results.
Previously published Jira content remains visible.

| To do this | In PreFlight repository settings |
| --- | --- |
| Rotate a PAT | Keep the same repository, enter the new PAT, test it, and choose **Rotate PAT**. Existing consent carries over. Revoke the prior token in GitHub after the replacement works. A failed save leaves the previous configuration usable. |
| Change repositories | Enter the new owner or name and its PAT. Test, explicitly accept consent for the new repository and save. Existing workflows keep their original repository binding. |
| Stop delegated analysis | Choose **Withdraw consent**. PreFlight keeps the connection and encrypted PAT so an administrator can explicitly **Grant consent** again. |
| Remove the connection | Choose **Disconnect repository** and confirm. PreFlight retires the grant and removes the connection and its unused credential. Revoke the token in GitHub when it is no longer needed. Reconnecting creates a fresh connection and requires consent. |
| Resolve a concurrent edit | Choose **Refresh settings**, review the current state and make the change again. |

## Backend and Forge setup

Use a separate database, encryption keys and HTTPS remote for each Forge
environment. Supply managed settings through the backend process environment.

| Variable | Purpose |
| --- | --- |
| `FORGE_APP_ID` | Required. Full app ARI from the Forge developer console and manifest. |
| `FORGE_ENVIRONMENT_TYPE` | Set `DEVELOPMENT`, `STAGING` or `PRODUCTION` to require the corresponding signed Forge environment. |
| `FORGE_INSTALLATION_IDS` | Leave unset for independently installed managed tenants. An optional managed allowlist restricts rollout. Forge operator mode requires a nonempty allowlist. |
| `DATABASE_URL` | Required. Named PostgreSQL database, using `postgresql+asyncpg://`. Use a separate database from `preflight_test_day10`. |
| `PREFLIGHT_CREDENTIAL_KEYS` | Required. JSON mapping key versions to base64-encoded 32-byte AES keys. Keep keys in the backend secret store. |
| `PREFLIGHT_CREDENTIAL_ACTIVE_KEY_VERSION` | Required. Version used for new credentials. Retain the earlier keys while any encrypted records use them. |
| `LLM_BASE_URL`, `LITELLM_MASTER_KEY` | Required for analysis. Configure the model proxy and provider separately from repository onboarding. |
| `LLM_MODEL`, `LLM_FALLBACK_MODEL`, `LLM_MAX_OUTPUT_TOKENS` | Managed launch uses `preflight-default`, `preflight-fallback` and an output token default of `8192`. The production launcher accepts an environment override for the token limit. See [model limits and fallback](../docs/developer-guide.md#model-limits-and-fallback). |
| `OPENROUTER_API_KEY` | LiteLLM container only. PreFlight authenticates to LiteLLM with `LITELLM_MASTER_KEY`. |
| `PREFLIGHT_REMOTE_BASE_URL` | Forge manifest variable set in the CLI process environment. Use the public HTTPS URL of the corresponding backend. |

For a fresh development backend, set the connection string for a dedicated
development database. Set the model variables using your secret configuration.
If starting with an empty credential store, the following command generates
an initial key. Reuse the stored key on later runs.

```sh
export PREFLIGHT_CREDENTIAL_KEYS="$(printf '{"1":"%s"}' "$(openssl rand -base64 32)")"
export PREFLIGHT_CREDENTIAL_ACTIVE_KEY_VERSION=1
```

From the repository root, set the public HTTPS URL for your development proxy.
Point the proxy to `127.0.0.1:9999`, forward the FIT and Forge OAuth headers,
disable buffering for the A2A SSE route and exclude request bodies and
authorization headers from logs and traces. Use one backend worker per database.

```sh
export PREFLIGHT_REMOTE_BASE_URL='https://your-development-remote.example'
export FORGE_APP_ID='ari:cloud:ecosystem::app/dea894e4-5e07-48eb-a08e-a707028a6bae'
export FORGE_ENVIRONMENT_TYPE=DEVELOPMENT
export LLM_MODEL=preflight-default
export LLM_FALLBACK_MODEL=preflight-fallback
export LLM_MAX_OUTPUT_TOKENS=8192
unset FORGE_INSTALLATION_IDS

uv sync --locked --python 3.12
uv run --locked alembic upgrade head
uv run --locked alembic current
env -u GEMINI_API_KEY -u OPENROUTER_API_KEY uv run --locked preflight-a2a \
  --auth-mode forge --repository-mode managed \
  --persistence postgres --output-profile jira --max-iterations 8 --host 127.0.0.1 --port 9999 \
  --advertised-url "${PREFLIGHT_REMOTE_BASE_URL%/}/"
```

Alembic reports `0006_onboarding_revision (head)`. Revisions
`0004_repository_configuration` and `0005_repository_consent` create the
configuration and consent model. Revision `0006_onboarding_revision` adds a
project configuration version, preserving existing connections and grants.
Apply migrations before starting the new worker.

In another shell, use Node.js 24, authenticate the Forge CLI and set the same
development remote URL. Run the commands from the Forge app directory after
obtaining deployment approval.

```sh
cd integrations/preflight
export PREFLIGHT_REMOTE_BASE_URL='https://your-development-remote.example'
export PREFLIGHT_JIRA_DEV_SITE='your-development-site.atlassian.net'

npm ci
npm test
npm audit --omit=dev
forge lint
forge deploy --non-interactive --environment development --approve MAJOR_VERSION_RULE

# Install on a fresh development site
forge install --non-interactive --site "$PREFLIGHT_JIRA_DEV_SITE" \
  --product jira --environment development

# Upgrade an existing development installation instead
forge install --non-interactive --upgrade --site "$PREFLIGHT_JIRA_DEV_SITE" \
  --product jira --environment development

forge install list --environment development
```

The manifest declares remote storage for end-user data. Forge may require
major-version approval for that change or a new remote URL. Review the upgrade
reported by `forge lint` before passing `--approve MAJOR_VERSION_RULE`. The Jira
site administrator must approve the resulting app permissions during installation
or upgrade. Existing scopes cover live Jira checks (`read:app-user-token`,
`read:jira-user`, `read:jira-work`). The remote declares compute and storage.
This deployment uses a single remote region.
[Forge Remote upgrade rules](https://developer.atlassian.com/platform/forge/manifest-reference/remotes/#major-version-upgrades)

For a production release, repeat the migration and backend setup using the
production secrets, database and URL, and set `FORGE_ENVIRONMENT_TYPE=PRODUCTION`.
After approval, deploy with `--environment production`. To share the app with
judges, enable distribution for the registered app in the Forge developer
console and share its installation link with Jira site administrators. Their
project administrators can onboard without a backend configuration change.
[Forge app distribution](https://developer.atlassian.com/platform/forge/distribute-your-apps/)

## Backend contract

The Jira project settings module uses UI Kit and Forge Bridge `invokeRemote`.
The backend verifies the FIT signature, issuer, times, app ID, audience and
installation, and checks the signed settings context. It uses Jira
`/rest/api/3/myself` to match the app-user token's active account to the signed
principal and Jira `/rest/api/3/mypermissions` to require
`ADMINISTER_PROJECTS` for the exact signed project ID. The browser sends
repository input, consent acceptance and revision preconditions. Installation
and project identity come from the verified FIT, and administrator authority
comes from Jira. [Forge Remote contract](https://developer.atlassian.com/platform/forge/remote/essentials/)
and [Jira permissions API](https://developer.atlassian.com/cloud/jira/platform/rest/v3/api-group-permissions/#api-rest-api-3-mypermissions-get).

| Method and path | Behavior |
| --- | --- |
| `GET /forge/repository/status` | Returns project, repository, consent and revision metadata. |
| `POST /forge/repository/test` | Checks the candidate PAT using fixed GitHub REST and read-only MCP endpoints. |
| `POST /forge/repository/save` | Revalidates the PAT, encrypts it and commits provisioning, connection and consent together. |
| `POST /forge/repository/grant` | Grants the current policy for the displayed connection after explicit acceptance. |
| `POST /forge/repository/withdraw` | Withdraws the exact grant displayed by the administrator. |
| `POST /forge/repository/disconnect` | Retires the connection and removes unreferenced credentials. |

The first valid save provisions the installation and project. A suspended
installation stays suspended. Writes serialize against the verified
installation and compare the project-scoped revision so stale submissions
cannot reactivate or overwrite newer settings. The Jira app never retrieves a
stored PAT. The backend keeps consent records and workflow bindings when a
connection changes or is disconnected.

## Recreate the development LiteLLM container

Run these steps from the repository root during the approved integration test.
The pin below is the LiteLLM `v1.108.32` LTS image tested with the checked-in
config. Pull it and run the network-isolated regression first. Use the
gateway's actual image and config for this check if the deployment uses a
different build. Treat missing verification of either privacy flag as a release
blocker for private repository processing. The test uses fake keys and mounts
only the interception fixture and gateway config.
[LiteLLM LTS release](https://docs.litellm.ai/release_notes/v1.108.32/v1-108-32),
[LiteLLM image signature verification](https://docs.litellm.ai/docs/proxy/docker_image_security).

```sh
export PREFLIGHT_LITELLM_IMAGE='ghcr.io/berriai/litellm@sha256:82cf850efed986f1ccef9a0b1d4c05b142636a33c13fca14e740fe7d0e1ce735'
docker pull "$PREFLIGHT_LITELLM_IMAGE"
PREFLIGHT_TEST_LITELLM_IMAGE="$PREFLIGHT_LITELLM_IMAGE" \
  uv run --locked pytest tests/test_litellm_proxy.py
```

The recreation command assumes the development container is named
`preflight-litellm`. If your existing gateway uses a different container name,
set `PREFLIGHT_LITELLM_CONTAINER` to that name before running the command.
Ensure port 4000 is reserved for this development gateway. The launcher reads
the two gateway secrets from the shell or root `.env`, then passes only those
two secrets to Docker by variable name. The `.env` file is never mounted in
the container. Leave gateway verbose logging and payload callbacks disabled.

```sh
uv run --locked python - <<'PY'
import os
import subprocess
from pathlib import Path

from dotenv import dotenv_values

dotenv = dotenv_values('.env')
secrets = {}
for name in ('OPENROUTER_API_KEY', 'LITELLM_MASTER_KEY'):
    value = os.environ.get(name) or dotenv.get(name)
    if not value:
        raise SystemExit(f'Missing {name}')
    secrets[name] = value

image = os.environ['PREFLIGHT_LITELLM_IMAGE']
container = os.environ.get('PREFLIGHT_LITELLM_CONTAINER', 'preflight-litellm')
config = Path('infrastructure/litellm/config.yaml').resolve(strict=True)
existing = subprocess.run(
    ['docker', 'container', 'inspect', container],
    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False,
)
if existing.returncode == 0:
    subprocess.run(['docker', 'stop', container], check=True)
    subprocess.run(['docker', 'rm', container], check=True)

os.execvpe('docker', [
    'docker', 'run', '--detach', '--name', container, '--pull=never',
    '--publish', '127.0.0.1:4000:4000',
    '--mount', f'type=bind,src={config},dst=/gateway-config.yaml,readonly',
    '--env', 'OPENROUTER_API_KEY', '--env', 'LITELLM_MASTER_KEY',
    '--env', 'LITELLM_LOG=CRITICAL', '--env', 'LITELLM_LOCAL_MODEL_COST_MAP=True',
    image, '--config', '/gateway-config.yaml', '--host', '0.0.0.0', '--port', '4000',
], os.environ | secrets)
PY
curl -fsS --retry 10 --retry-connrefused http://127.0.0.1:4000/health/liveliness
```

### Usage, credits and privacy

The development account has $5 in prepaid credit before live testing. Check
the current balance and any per-key spending limit before testing. Keep auto
top-up disabled for a fixed prepaid test allowance, or explicitly review the
recharge threshold, amount and payment method before enabling it. Compare
PreFlight's `llm.usage` entries with OpenRouter activity after each smoke test.
OpenRouter may reject a request on balance, key limit or in-flight spend.
[OpenRouter pricing and top-up](https://openrouter.ai/pricing),
[OpenRouter API limits](https://openrouter.ai/docs/api/reference/limits).

The default worker permits 2 active rounds. Each can use up to 500000 input
tokens, 65536 completion tokens and USD 0.25 in reported plus estimated cost.
The [environment variable table](../docs/developer-guide.md#model-limits-and-fallback)
lists the settings, pricing overrides and existing timeout and request-count
limits. Review the rates against the OpenRouter endpoints actually used.
PreFlight has no cross-process or tenant spending quota. Provider-side retries,
provider accounting, pricing changes and interrupted requests can cause wallet
charges to differ from the application estimate, including amounts billed
after PreFlight stops waiting. See the [runtime limitations](technical-debt.md#model-availability-and-usage).

The interceptor verifies that both aliases send `require_parameters: true`
and `data_collection: deny` on the outgoing OpenRouter request. It also verifies
that a silent upstream trips the investigation gateway timeout and that both
aliases accept the longer finalization timeout. Review actual endpoint eligibility,
workspace settings and tenant authorization before private repository use.
Check Zero Data Retention separately if the repository requires it. For
projects with existing grants, review whether those authorizations cover
OpenRouter and its eligible providers, and obtain fresh consent wherever the
previous approval did not cover this processing. The updated disclosure appears
after the normal Forge app rollout.
[OpenRouter privacy controls](https://openrouter.ai/docs/guides/features/zdr).

OpenRouter lists February 9, 2027 as the retirement date for GPT-5 Nano.
Revalidate an approved alternate before that date if fallback is still needed.
[GPT-5 Nano availability](https://openrouter.ai/openai/gpt-5-nano).

## Restart the existing development backend

Use the installed Forge development version 4 and its existing remote URL,
PostgreSQL database, Jira installation and credential encryption keys. Check
that the database is on `0006_onboarding_revision (head)`. The backend can use
the existing Forge integration and database schema for the development smoke
test.

From the repository root in the backend shell, load the existing managed
environment using its normal secret loader. Use the current HTTPS tunnel or
reverse proxy and keep SSE buffering disabled. Stop the old PreFlight worker
and wait for it to exit before starting the sole replacement worker.

```sh
uv sync --locked --python 3.12
env -u GEMINI_API_KEY -u OPENROUTER_API_KEY uv run --locked alembic current
export LLM_BASE_URL=http://127.0.0.1:4000/v1
export LLM_MODEL=preflight-default
export LLM_FALLBACK_MODEL=preflight-fallback
export LLM_MAX_OUTPUT_TOKENS=8192
export FORGE_ENVIRONMENT_TYPE=DEVELOPMENT
env -u GEMINI_API_KEY -u OPENROUTER_API_KEY uv run --locked preflight-a2a \
  --auth-mode forge --repository-mode managed \
  --persistence postgres --output-profile jira --max-iterations 8 --host 127.0.0.1 --port 9999 \
  --advertised-url "${PREFLIGHT_REMOTE_BASE_URL%/}/"
```

Keep the existing rollout allowlist setting, including an unset value if the
installation uses self-service onboarding. To leave fallback disabled, export
`LLM_FALLBACK_MODEL=` before starting the worker. Managed startup reads its
process environment and does not load `.env`.

## Live verification

With explicit approval to spend prepaid credit, verify both aliases against a
disposable repository. Use a shell with `LITELLM_MASTER_KEY` set by the usual
secret loader and keep provider debug logging disabled. Check that each result has
`repository_evidence_status: available` and a validated structured analysis.

```sh
(
  smoke_repo="$(mktemp -d)" || exit 1
  trap 'rm -f "$smoke_repo/README.md"; rmdir "$smoke_repo"' EXIT
  printf '%s\n' '# PreFlight smoke repository' 'Fixture service publishes version 1.' > "$smoke_repo/README.md"
  for alias in preflight-default preflight-fallback; do
    printf '%s\n' 'Read README.md and analyze a requirement to publish version 2. Cite README.md.' |
      env -u GEMINI_API_KEY -u OPENROUTER_API_KEY PYTHON_DOTENV_DISABLED=1 \
        LLM_BASE_URL=http://127.0.0.1:4000/v1 LLM_MODEL="$alias" LLM_FALLBACK_MODEL= \
        uv run --locked preflight --repo "$smoke_repo" --max-iterations 3 --trace-tools || exit 1
  done
)
```

Verify that requests without a FIT fail after deploying the development remote.

```sh
curl -sS -o /dev/null -w 'Settings HTTP %{http_code}\n' \
  "${PREFLIGHT_REMOTE_BASE_URL%/}/forge/repository/status"
curl -sS -o /dev/null -w 'Agent Card HTTP %{http_code}\n' \
  "${PREFLIGHT_REMOTE_BASE_URL%/}/.well-known/agent-card.json"
```

Expect HTTP 401 on both routes. Use Jira to verify authenticated traffic.

1. Install on an independent development site with the managed allowlist unset.
   As a project administrator, confirm the correct project and **Disconnected**
   status. Verify that a user without project administration cannot configure
   the repository or use a different project's settings.
2. Try an expired or inaccessible PAT, then a valid repository-restricted
   token. Confirm only the second test succeeds. Save with consent and reload
   the page. Verify the connection is active and the PAT field is blank.
3. Assign a work item to PreFlight as an ordinary user with issue access.
   Verify the repository-aware analysis is delivered in Jira. For a task with
   clarifications, rotate the PAT and reply on the same task. Check that a user
   without issue access cannot retrieve the task through PreFlight.
4. Try replacing the PAT with an invalid one and confirm existing analysis
   still works. Withdraw consent and verify that new requests, replies and
   retrieval through PreFlight are denied while already-published Jira content
   remains visible. Explicitly re-grant consent and retry.
5. Replace the repository and confirm Jira asks for a new acceptance.
   Disconnect, then verify that the page shows **Disconnected** and new
   assignments fail closed. Confirm a second Jira installation has its own
   independent state.
6. Inspect backend and Forge logs for sanitized errors. Keep request
   credential material out of diagnostics while verifying delivery. For
   recovery verification, restart the sole backend worker during a disposable
   run, check retry guidance and resume a previously persisted prompt.

### Retest stream recovery and model availability

1. Use a disposable work item in the configured development project. Verify
   **Test connection** still passes the GitHub read and scoped search. Assign
   the item to PreFlight and confirm the backend emits working and Jira
   displays the completed analysis or a clarification prompt.
2. On the development reverse proxy, close only the initial SSE response after
   its first task frame while the analysis is running. Keep subsequent RPCs
   routed to the same worker. Confirm the next authorized `SubscribeToTask`
   starts with the same task ID and current status. Verify the stream ends with
   the final status, or that Jira reads the saved terminal result via
   `GetTask` if it reconnects after the task ended. Check that Jira leaves
   **Thinking** and that the backend recorded only one analysis for the task.
3. During a separate disposable run, withdraw its consent or replace its
   repository and grant consent to the new binding. The existing subscription
   should close before sending further analysis content. Check that an
   ordinary user without issue access, or a user from a second installation,
   cannot reconnect to that task. Restore the desired development binding and
   consent before the next assignment.
4. Let a subscription reach 30 seconds or the opening FIT expiry if earlier.
   Check that the stream closes and that the next request carries fresh
   credentials. During a development restart, verify a saved clarification
   prompt is still available and an interrupted run reports failure with
   guidance to submit a new task.
5. Validate a configured alternate with the CLI smoke test in
   [model limits and fallback](../docs/developer-guide.md#model-limits-and-fallback).
   In isolated development fault testing, return a synthetic 503 for model
   alias `preflight-default` at the gateway and let the approved alternate
   answer. Confirm successful Jira delivery and a single alternate for the
   affected turn. Then return a synthetic failure for the alternate and
   confirm Jira shows the primary failure's retry guidance. Restore the normal
   development gateway route after the test. Use the mocked regression suite
   to cover these failures when there is no approved alternate.

After a GitHub rename or transfer, reconnect with the new owner and repository
name and review consent. Repository routing uses GitHub owner and name.
Withdrawing consent or disconnecting blocks subsequent authorization. A run
already using a credential can finish internally, and previously delivered
output remains subject to Jira permissions.
