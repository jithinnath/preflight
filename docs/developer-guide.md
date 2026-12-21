# PreFlight developer guide

PreFlight takes a software requirement and returns a repository-aware analysis with implementation steps, acceptance criteria, edge cases and test scenarios. It examines a local or GitHub repository with read-only tools, can discover tools from a local MCP server, and uses a separate model request to produce structured JSON.

For the hosted Jira workflow, see the [Codegeist judge setup guide](judge-setup.md).

## Setup

Use Python 3.12 and [uv](https://docs.astral.sh/uv/). The repository tools require a POSIX filesystem API, as provided by macOS and Linux.

```sh
uv sync --locked --python 3.12
cp .env.example .env
```

Use the project's root `.env` or your deployment secret store for configuration.
PreFlight connects to `LLM_BASE_URL` using `LITELLM_MASTER_KEY` and the
`LLM_MODEL` alias. LiteLLM uses its own `OPENROUTER_API_KEY` to authenticate to
OpenRouter. Inject the provider key only into the gateway and keep both keys
out of version control. Start the pinned local proxy using the
[development runbook](../notes/repository-onboarding.md#recreate-the-development-litellm-container).
For a hosted proxy, use its HTTPS URL and configured model aliases.

| LiteLLM alias | Checked-in OpenRouter model |
| --- | --- |
| `preflight-default` | `deepseek/deepseek-v4.1-flash-1214` |
| `preflight-fallback` | `openai/gpt-5-nano` |

### Model limits and fallback

PreFlight makes one primary request per model turn. The OpenAI client and
LiteLLM proxy both have retries disabled. Keep one deployment per alias,
disable automatic gateway fallback chains and leave `drop_params: false` so
unsupported options surface as errors. Each checked-in deployment uses a
25-second upstream HTTP timeout for investigation. For structured
finalization, PreFlight sends a LiteLLM request timeout of 55 seconds when the
full 60-second attempt is available. The finalization gateway timeout and
attempt limit decrease when less round time remains. The gateway timeout bounds
individual HTTP operations such as reads. PreFlight enforces the attempt's
wall-clock limit.
[LiteLLM routing settings](https://docs.litellm.ai/docs/router/api_reference/configuration)

Enable the checked-in alternate in PreFlight with `LLM_MODEL=preflight-default`
and `LLM_FALLBACK_MODEL=preflight-fallback`. Use one gateway and a key authorized
for both aliases. Leave `LLM_FALLBACK_MODEL` empty when fallback is disabled.
Both routes must be approved for the same data and support function calling,
`max_completion_tokens`, strict `json_schema` output and mixed-model tool
history. PreFlight replays assistant text, function call IDs, names and arguments,
and tool results using OpenAI-compatible message fields. Provider-specific
reasoning blocks and signatures are excluded from the replay.

Both LiteLLM aliases request OpenRouter routing with `require_parameters: true`
and `data_collection: deny`. Verify forwarding for the exact gateway build and
configuration before processing private repositories. Review the OpenRouter
workspace's privacy settings and the eligible endpoints' policies. Zero Data
Retention is a separate setting. [OpenRouter provider routing](https://openrouter.ai/docs/guides/routing/provider-selection),
[OpenRouter retention controls](https://openrouter.ai/docs/guides/features/zdr).

PreFlight can make one alternate attempt per turn on a connection error, timeout,
HTTP 408, 500, 502, 503 or 504. A 429 qualifies when its structured error code
or type indicates a transient rate limit, or it carries a valid `Retry-After`
and has no recognized quota error code. Known quota, authentication and request
validation failures stop immediately. PreFlight honors `Retry-After` in seconds
or HTTP-date form and skips fallback when the wait exceeds five seconds. When
both attempts fail, Jira receives fixed guidance for the primary failure.
Diagnostics record the category, attempt number and elapsed milliseconds.
Request failures also record the phase, HTTP status and timeout source when
available.

| PreFlight environment variable | Default | Scope and allowed range |
| --- | --- | --- |
| `LLM_REQUEST_TIMEOUT_SECONDS` | 30 | Wall-clock limit per investigation attempt, 1–120 seconds. |
| `LLM_FINALIZATION_TIMEOUT_SECONDS` | 60 | Wall-clock limit per structured-finalization attempt on either model, 1–120 seconds. The attempt cannot outlast the round deadline. |
| `LLM_ANALYSIS_TIMEOUT_SECONDS` | 180 | Per analysis round, including MCP setup and cleanup, tool calls, model requests and Retry-After waits. 1–600 seconds. |
| `LLM_MAX_PRIMARY_REQUESTS` | 16 | Primary model calls per analysis round, 2–64. Reserves one call for finalization and caps investigation even if `--max-iterations` is higher. |
| `LLM_MAX_FALLBACK_ATTEMPTS` | 4 | Alternate calls per analysis round, 0–16. |
| `LLM_MAX_OUTPUT_TOKENS` | 4096 | Requested completion tokens per gateway attempt, 256–32768. |
| `LLM_MAX_ANALYSIS_INPUT_TOKENS` | 500000 | Cumulative input tokens per round, 1–10000000. |
| `LLM_MAX_ANALYSIS_COMPLETION_TOKENS` | 65536 | Cumulative completion tokens per round, 256–2097152. |
| `LLM_MAX_ANALYSIS_COST_USD` | 0.25 | Round limit for reported spend plus estimated spend, 0.000001–100 USD. |
| `LLM_MAX_CONCURRENT_ANALYSES` | 2 | Concurrent rounds per process, 1–64. Excess requests fail with a capacity message. |
| `LLM_PRIMARY_INPUT_USD_PER_MTOK` | 0.50 | Primary input estimate in USD per million tokens. |
| `LLM_PRIMARY_OUTPUT_USD_PER_MTOK` | 2.00 | Primary output estimate in USD per million tokens. |
| `LLM_FALLBACK_INPUT_USD_PER_MTOK` | 0.10 | Fallback input estimate in USD per million tokens. |
| `LLM_FALLBACK_OUTPUT_USD_PER_MTOK` | 0.80 | Fallback output estimate in USD per million tokens. |

The request-count limits allow up to 20 gateway attempts per round. Input,
completion and cost limits may stop a round sooner. PreFlight estimates input
from UTF-8 serialized messages, tool definitions and the output schema. It
reserves that estimate plus the maximum affordable completion allowance and
requires room for at least 256 completion tokens. Reported token usage and
`usage.cost` replace their corresponding estimates after each response. When
cost is missing, estimates price all prompt tokens at the uncached rate. Failed
or interrupted attempts without usage are charged their estimates. Reasoning
and cached input tokens are tracked as subsets of reported totals.

Investigation keeps enough projected input, completion and cost for a primary
structured finalization request using the latest affordable evidence. It also
leaves the lesser of one finalization timeout and half the round timeout for
finalization. Fallback uses the time, request allowance and inference budget
left after settling the primary attempt. A Retry-After wait must fit within
the existing round deadline. If another investigation attempt or a new tool
reply would exceed the available budget, finalization uses the evidence that
fits and produces a provisional result. Genuine blocking questions still
pause the task.
Clarification replies start a fresh round with a fresh budget. If finalization
cannot produce a valid result, the existing failure path applies.

Sanitized `llm.usage` events record usage, latency, failure categories and
request counts. `llm.budget_exhausted` identifies the phase, dimension, requested
reservation and limit. Token and cost events separate reported consumption,
estimated consumption, in-flight reservations and any allowance held for
finalization. Estimated prices are
operator settings in the range 0.000001–1000 USD per million tokens. Review
them for your actual routed endpoints. Application limits cannot guarantee
provider billing, particularly after failures and interrupted requests. See
the [runtime limitations](../notes/technical-debt.md#model-availability-and-usage).

## CLI

```sh
uv run preflight --repo /path/to/repository
uv run preflight --repo /path/to/repository --max-iterations 8 < requirement.txt
```

The CLI defaults to the current directory and 15 investigation model turns. Interactive input accepts one line. Redirected input can span multiple lines. JSON goes to stdout, with prompts and errors on stderr. Exit status is 0 when structured analysis is produced, 1 for input, configuration or analysis failures, and 2 for invalid CLI arguments.

The JSON contains `investigation_status`, `investigation_iterations`,
`repository_evidence_status` and `analysis`. A turn can contain multiple tool
calls. Finalization has its own primary request slot and shares the round's usage budget.

| Investigation status | Meaning |
| --- | --- |
| `completed` | The model returned a conclusion and the run met its repository evidence requirement, if configured. |
| `incomplete` | The model returned a conclusion before required repository evidence was available. The analysis is provisional. |
| `max_iterations` | The last allowed turn requested tools. Their replies are included in finalization, and the analysis is provisional. |
| `budget_exhausted` | Investigation stopped to preserve the time or inference allowance for finalization. The analysis is provisional and uses the repository evidence that fit. |

The CLI requires repository evidence. `repository_evidence_status` is
`available` after a successful repository evidence result, and `unavailable`
until then. In GitHub mode a download status alone, an unsupported or empty
file response, or a search with no hits leaves evidence unavailable.
Programmatic runs can set
`repository_evidence_required=False` on `AgentRunner` to report `not_required`.
A successful calculator call leaves the repository evidence status unchanged.
Available evidence can still be irrelevant or insufficient to support the analysis.

Add `--trace-tools` to emit one JSON event per attempted registered tool call to
stderr. Each event contains the investigation iteration, registered name, source,
outcome and elapsed milliseconds. Trace events omit arguments, results and
unregistered model-supplied names. The structured analysis still goes to stdout.

### Clarification question JSON

The CLI and the standard A2A JSON artifact now return objects in
`analysis.clarification_questions`. Earlier versions returned strings. Each
object has five required keys. An empty array still means there are no questions.

| Key | Meaning |
| --- | --- |
| `id` | A stable identifier for the published question. It starts with a lowercase ASCII letter and contains up to 64 lowercase ASCII letters, digits, hyphens or underscores. IDs are unique within each analysis. |
| `question` | The question to ask. |
| `blocking` | A JSON boolean indicating that the answer materially affects engineering and the current evidence offers no safe assumption. |
| `rationale` | The engineering impact of leaving the question unresolved. |
| `suggested_default` | A suggested answer when defensible, or JSON `null`. |

Update consumers that expect string items to read each object's `question`
field. The finalizer requires the new shape. Legacy nonempty string arrays fail
validation. The final A2A Markdown analysis displays the question ID,
classification, rationale and any suggested default.

### Opt in to a local MCP server

Start the configured LLM proxy, then run this smoke test from the project root.
The bundled calculator starts on demand over stdio.

```sh
printf '%s\n' 'Inspect the repository README and use calc__multiply to calculate 125 * 48. Include the result in the analysis.' |
  uv run --locked preflight --repo . --trace-tools --mcp-stdio calc tests/fixtures/calculator_mcp_server.py
```

Look for successful `local` and `mcp:calc` events on stderr. The calculation
should appear as `6000` in the structured analysis if the model uses the
calculator, and a successful repository call should set
`repository_evidence_status` to `available`. Supply `--mcp-stdio NAME PYTHON_SCRIPT` to use another trusted
local Python server. PreFlight starts the script with the current environment's
Python interpreter in isolated mode (`-I`). Omit the flag for the local-only CLI.
The currently locked MCP Python SDK is 2.3.0.

### Inspect a GitHub repository

```sh
uv run --locked preflight --github-repo owner/repository --max-iterations 15 --trace-tools
```

GitHub mode requires an explicit `owner/repo` and uses only
`github__get_file_contents` and `github__search_code`, discovered from the
[official GitHub MCP server](https://github.com/github/github-mcp-server).
Use this mode on its own. `--repo` and `--mcp-stdio` are for local runs.

Set `GITHUB_PERSONAL_ACCESS_TOKEN` in the shell or the project’s `.env`. Use a
PAT with read access to the target repository and permissions for the operations
you need. `GITHUB_MCP_URL` defaults to `https://api.githubcopilot.com/mcp/` and
accepts only that exact URL. PreFlight requests the `repos` toolset in read-only
mode. Both authorized tools can provide repository evidence.

For code search, use simple terms, quoted phrases and filters such as
`language:Python` or `path:src`. PreFlight inserts a single repository qualifier.
It accepts one matching qualifier and rejects other repository qualifiers,
`org:` and `user:` scopes, Boolean operators, negation, regexes and escaping.
Use unquoted repository-relative path prefixes such as `path:src/server`.
Absolute paths, empty or traversal segments, wildcards and quoted path filters
are rejected. The resulting query is limited to 256 characters. Pagination
requires whole numbers and the optional sort value is `indexed`.

#### Live GitHub MCP smoke test

Configure the LLM settings from [Setup](#setup) and start the proxy if you use
the local configuration. Run from the project root in Bash or Zsh with a PAT
that can read the public example repository.

```sh
uv sync --locked --python 3.12
printf 'GitHub PAT: ' >&2
read -rs GITHUB_PERSONAL_ACCESS_TOKEN
printf '\n' >&2
export GITHUB_PERSONAL_ACCESS_TOKEN
export GITHUB_MCP_URL=https://api.githubcopilot.com/mcp/
smoke_json="$(mktemp)"
printf '%s\n' 'Use github__get_file_contents to read README.md. Include the exact README line that introduces remote server configuration and cite README.md. Use github__search_code to search for StreamableHTTP and cite a matching file if any.' |
  uv run --locked preflight --github-repo github/github-mcp-server --max-iterations 15 --trace-tools > "$smoke_json"
unset GITHUB_PERSONAL_ACCESS_TOKEN
uv run --locked python -m json.tool "$smoke_json"
```

Look for a successful `github__get_file_contents` trace event on stderr and
`"repository_evidence_status": "available"` in the JSON. Compare the quoted
line with the repository README. A search with no hits can reflect the token’s
permissions or GitHub’s code indexing. An investigation that uses its full turn
budget still proceeds to provisional finalization. A failed GitHub session
termination, SDK shutdown, or HTTP client closure emits a warning on stderr
and preserves the analysis JSON.

## A2A server

Configure the model as described in [Setup](#setup). The default
`--repository-mode operator` requires one repository selected at startup.
Choose `--auth-mode local` for local development or `--auth-mode forge` for
commercial Atlassian Cloud.

### Output profiles

Set `--output-profile` at startup. The setting applies to every task served by
that instance. Request text, metadata and client output preferences have no
effect on the profile. Choose the profile independently of `--auth-mode`.

| Profile | Agent Card output modes | Successful task responses |
| --- | --- | --- |
| `standard` (default) | `application/json`, `text/markdown` | Markdown completion message and `requirement-analysis` JSON artifact |
| `jira` | `text/markdown` | Markdown completion message only |

Both profiles use the same structured analysis to produce the full Markdown in
`status.message.parts[0].text`. A successful `GetTask` returns the saved task
with that completion message. In `standard`, the task also includes the
`requirement-analysis` artifact. In `jira`, there is no analysis artifact.
The same profile applies to the completed task returned by a blocking
`SendMessage` and to events emitted by `SendStreamingMessage`.

### Local development

```sh
uv run --locked preflight-a2a --auth-mode local --repo . --max-iterations 8
```

For GitHub, use `--github-repo owner/repository` and the PAT and endpoint settings
from [GitHub mode](#inspect-a-github-repository). Local development is the default
mode. It accepts unauthenticated requests from loopback peers and defaults to
`127.0.0.1:9999`. Use `--host` to choose a loopback address and `--port` to
change the port. Keep this mode off public proxies and tunnels.

In a second shell, discover the Agent Card, submit a plain-text requirement and
retrieve the saved task. The `SendMessage` call waits for analysis by default.

```sh
curl --fail-with-body -sS http://127.0.0.1:9999/.well-known/agent-card.json

response=$(curl --fail-with-body -sS http://127.0.0.1:9999/ \
  -H 'Content-Type: application/json' -H 'A2A-Version: 1.0' \
  -d '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{
    "messageId":"preflight-smoke-1","role":"ROLE_USER","parts":[{"text":
    "Read docs/developer-guide.md and plan how to document the existing CLI smoke tests."}]
  }}}')
printf '%s\n' "$response"
task_id=$(printf '%s\n' "$response" | uv run --locked python -c \
  'import json, sys; print(json.load(sys.stdin)["result"]["task"]["id"])')

curl --fail-with-body -sS http://127.0.0.1:9999/ \
  -H 'Content-Type: application/json' -H 'A2A-Version: 1.0' \
  -d "{\"jsonrpc\":\"2.0\",\"id\":2,\"method\":\"GetTask\",\"params\":{\"id\":\"$task_id\"}}"
```

In `standard`, the `requirement-analysis` artifact contains the same analysis
envelope as the CLI under `parts[0].data`. An A2A task reaches
`TASK_STATE_COMPLETED` when the analysis is delivered. Read
`investigation_status`, `repository_evidence_status` and
`artifact.metadata.provisional` to determine whether it is provisional.
For polling, set `params.configuration.returnImmediately` to `true` and use
`GetTask` or `CancelTask` with the returned ID.

When analysis finds blocking questions, the task pauses in
`TASK_STATE_INPUT_REQUIRED` with a Markdown message listing the questions and
their stable IDs. To answer, send another `SendMessage` or
`SendStreamingMessage` with the original `message.taskId` and a fresh
`message.messageId`. If supplied, `message.contextId` must match the task.
A single question accepts a plain-text reply. For multiple questions, send one
answer per line, for example `1: 15 minutes` and `delivery-channel: Email`.
Incomplete or ambiguous replies return the active questions again. Each
reply must answer the full set for the current round.

The task and context IDs stay the same throughout the workflow. Analysis
connections close between rounds. After two clarification rounds, remaining
blockers appear under **Unresolved blockers** in the provisional completion.
The `standard` profile also sets `artifact.metadata.round_limit_reached` to
`true`. The `jira` profile delivers the clarification and final analysis in
Markdown.

Use `SendStreamingMessage` to follow the task over Server-Sent Events. `-N`
disables curl's output buffering so events appear as they arrive.

```sh
curl --fail-with-body -NsS http://127.0.0.1:9999/ \
  -H 'Content-Type: application/json' -H 'Accept: text/event-stream' -H 'A2A-Version: 1.0' \
  -d '{"jsonrpc":"2.0","id":3,"method":"SendStreamingMessage","params":{"message":{
    "messageId":"preflight-stream-smoke-1","role":"ROLE_USER","parts":[{"text":
    "Read docs/developer-guide.md and plan how to document the existing CLI smoke tests."}]
  }}}'
```

A valid request emits a `task` in `TASK_STATE_SUBMITTED`, then a `statusUpdate`
in `TASK_STATE_WORKING`. On success, `standard` emits an `artifactUpdate` with
the complete `requirement-analysis` artifact and its provisional metadata.
Both profiles finish a clarification round with a `statusUpdate` in
`TASK_STATE_INPUT_REQUIRED` or deliver the final Markdown analysis in
`TASK_STATE_COMPLETED`. Follow-up streams use the original task ID.
An analysis failure ends with `TASK_STATE_FAILED` and a generic error message.
Use the ID from the first event with `GetTask` to retrieve the saved task.

### Forge authentication

Jira work-item assignments send a plain-text instruction alongside a structured
A2A `data` part. PreFlight requires nonblank text and adds the work-item context
from `data.issue.id`, `data.issue.fields.key`, `summary`, and `description`, plus
`data.invocationType` when present. Jira sends the description as plain text.
The data part can omit `mediaType` or use `application/json`. PreFlight ignores
unknown fields, account IDs and malformed context values, and rejects binary and
URL parts. Text-only clients use the same plain-text input as before. The
work-item context is untrusted analysis input. Repository selection and runtime
settings come from server startup configuration, and Forge authorization comes
from the verified invocation token. See the
[Atlassian invocation payload reference](https://developer.atlassian.com/platform/forge/remote-agents-in-jira/).

In Forge operator mode, set `FORGE_APP_ID` and `FORGE_INSTALLATION_IDS` in the
environment or in the project's `.env`. The first is the full app ARI and the
second is a comma-separated allowlist of full installation ARIs. Each allowed
installation can analyze the startup repository and access only its own tasks.
For independent Jira installations, follow the [managed onboarding guide](../notes/repository-onboarding.md).

#### Bootstrap an existing development installation

1. Copy the registered app's full `ari:cloud:ecosystem::app/<uuid>` from the
   Forge developer console into `FORGE_APP_ID`. Confirm it matches the app in
   the Forge manifest.
2. In that app's directory, run `forge install list --environment development`
   with the authenticated Forge CLI and `PREFLIGHT_REMOTE_BASE_URL` set to the
   development HTTPS remote. Match the installation row to your
   development environment, Jira site and product. Copy the **Installation ID**
   into `FORGE_INSTALLATION_IDS` as `ari:cloud:ecosystem::installation/<uuid>`.
   If the CLI shows only the UUID, prepend `ari:cloud:ecosystem::installation/`.
   This command queries Forge installation metadata and requires no PreFlight
   request or repository analysis. See [Forge install list](https://developer.atlassian.com/platform/forge/cli-reference/install-list/).
3. Start PreFlight in Forge mode with the Jira output profile. After a reinstall,
   repeat the lookup, replace the old installation ID and restart the server.

```sh
uv run --locked preflight-a2a --auth-mode forge --output-profile jira --repo . --max-iterations 8 \
  --advertised-url https://preflight.example.com/
```

The listener defaults to `127.0.0.1:9999`. Point an HTTPS reverse proxy at it and
set `--advertised-url` to the external URL registered for the Forge remote.
Forward the request's `Authorization` header and disable buffering for SSE.
Configure the proxy and any request tracing to omit Authorization and
`x-forge-oauth-*` headers.

Forge mode requires a fresh `Authorization: Bearer <FIT>` on every request,
including Agent Card discovery, task listing and SSE subscriptions. It verifies
`RS256` signatures against Atlassian's commercial JWKS and checks the
`forge/invocation-token` issuer, the audience, expiration, not-before time and
`app.id`. Missing or invalid FITs receive HTTP 401. A valid FIT from an
installation outside a configured allowlist receives HTTP 403. Operator mode
checks token expiration at admission. Managed stream limits are described in
[Managed repository backend](#managed-repository-backend).
Operator mode uses the Forge user OAuth token only when the temporary Jira
authorization probe is enabled. See
[Forge Remote essentials](https://developer.atlassian.com/platform/forge/remote/essentials/)
and [Integrate remote agents with Jira](https://developer.atlassian.com/platform/forge/remote-agents-in-jira/).

The process caches signing keys for five minutes. A new key ID can trigger an
early refresh. Unknown-key refreshes and failed fetches have a ten-second
cooldown. Each JWKS fetch has a five-second deadline. Verification fails closed
when no usable cached key or refreshed key is available.

#### Trusted Jira context and live verification

Use the existing development installation with `appUserToken` enabled and the
`read:app-user-token` and `read:jira-work` scopes. With the Forge and model
settings already configured, start the server and use the HTTPS URL registered
for that installation's remote.

```sh
uv run --locked preflight-a2a --auth-mode forge --output-profile jira --repo . --max-iterations 8 \
  --advertised-url https://preflight.example.com/ --jira-auth-probe
```

Forward `x-forge-oauth-user` through the HTTPS proxy alongside `Authorization`
and exclude both headers from proxy logs and tracing. Assign a Jira work item to
the agent. An INFO event named `jira.authorization_probe` with
`outcome="confirmed"` and `http_status=200` confirms that Jira returned the
requested issue ID and a valid project ID. The event reports only the outcome
and HTTP status.

The probe runs once for an initial `ISSUE_ASSIGNMENT` before the A2A worker
starts. It appends the Jira REST path to the signed `app.tenantApiBaseUrl` and
accepts only the HTTPS commercial Jira API gateway paths on `api.atlassian.com`
and single-label `*.atlassian.net` hosts. The request has a five-second deadline
and a 64 KiB response limit. Analysis proceeds after success or failure using
the operator-selected repository. Omit `--jira-auth-probe` to turn it off.

Consumers can depend on the `JiraContextAuthorizer` protocol in
`preflight.a2a.jira_authorization`. Call `authorize(issue_id)` before the SDK
starts its worker with the candidate ID from an initial issue assignment or an
issue ID loaded from a trusted task binding. `ForgeJiraContextAuthorizer`
consumes the current request's Forge user credential once and returns an
immutable `AuthorizedJiraContext` with the verified installation owner ID, issue
ID and project ID. `JiraAuthorizationError.failure` distinguishes unavailable
context, denied access, transient failures and malformed responses.

Managed mode uses this adapter for initial assignments and reauthorizes the
persisted Jira issue before the SDK reads an existing task. GitHub access
requires a configured repository and explicit administrator consent.
See [Calling Atlassian app APIs from a remote](https://developer.atlassian.com/platform/forge/remote/calling-product-apis/).

#### Diagnostic logging

Start the Forge server with debug diagnostics using your registered remote URL.

```sh
uv run --locked preflight-a2a --auth-mode forge --output-profile jira --repo . --max-iterations 8 \
  --advertised-url https://preflight.example.com/ --log-level debug
```

PreFlight writes one JSON object per diagnostic event to stderr. The default
`info` level shows FIT outcomes, JSON-RPC requests and error codes, requirement
extraction, executor and task lifecycle events, and HTTP status and duration.
Rejections for an unsupported part or media type include the first offending
part's zero-based index and its protobuf content variant. `debug` adds wire
shape and parsed message diagnostics, plus model iteration and tool execution
metadata. Use `warning`, `error` or `critical` to reduce output. Uvicorn access
logs are disabled because URLs can carry sensitive data.

Parsed message diagnostics report the total part count and whether text and
structured data coexist. They include content variants, text lengths and
blankness, metadata names, and structured data paths for up to 32 parts. Data
paths use arrays of field names and zero-based list indices. Each data part is
limited to 32 inspected entries and four path segments. Metadata inspection
is limited to 32 names per message or part. Logged names use ASCII letters,
digits, underscores and hyphens, start with a letter or underscore, and have
at most 64 characters.

Use `trace_id` to follow an HTTP request through the executor and runner. The
request, message, task and context IDs are pseudonymized with a process-local
key. A task ID can correlate a later polling or cancellation request until the
server restarts. Unknown part field names are counted. Diagnostics omit
headers, FITs, body and artifact contents, tool arguments and results, and
exception messages and tracebacks. The duration includes FIT verification and,
for SSE, the lifetime of the open response stream.

For a live Jira rendering investigation, add `--wire-diagnostics` to the same
server command and keep the log level at `info` or `debug`. Match
`wire.response_start`, `wire.sse_frame`, and `wire.response_end` to `rpc.request`
using `trace_id`. Use `rpc.request` to check whether Jira chose streaming or
polling. The wire logs report allowlisted response header values and flags,
frame timing and size, event and part shapes, task state, text lengths, and
pseudonymized protocol IDs. They omit the text itself, raw header and body
values, and all credentials. Inspection stops after 32 data frames per request
and is limited to 256 KiB per frame and eight parts per message or artifact.
Keepalive comments count toward the end summary without using a data frame slot.

These records describe serialized bytes handed to Uvicorn. They can show
whether the application handed off the completion frame and response terminator,
or saw a disconnect before the terminator. Uvicorn can report a disconnect
during normal response termination. It adds HTTP/1.1 transfer framing after the
ASGI boundary, and a successful handoff does not confirm that ngrok or Jira
received the bytes.

Authorization is installation-wide. The server supports commercial Atlassian
Cloud, and push notifications are disabled. The server operator selects the
repository and MCP endpoint. A2A defaults to `--persistence memory` and loses
task and workflow state on restart. PostgreSQL mode is described below.

## Architecture

- The CLI uses `asyncio.run()` to run one analysis. The A2A adapter uses the
  SDK's request handler and PreFlight's configured task store to manage each request.
  Both entry points use the same runtime composition, which owns the tool
  registry, model client and any MCP connections for each analysis. `LLMClient` uses
  `AsyncOpenAI` for investigation and validates structured finalization with
  Pydantic. The runtime applies the per-round deadline and caps investigation
  turns. `LLMClient` bounds gateway attempts and validates alternate responses
  with the same contracts.
- The registry validates JSON Schema tool definitions at registration. The
  executor validates model-generated arguments against those schemas before
  awaiting each tool's injected handler. Repository handlers also run the
  original Pydantic validation and normalization, then move blocking filesystem
  operations to worker threads.
- Stdio and Streamable HTTP manage transport and SDK session lifetimes. Shared
  MCP tool code uses the SDK's typed request interface to discover paginated
  definitions at startup and register them atomically in the existing registry.
  Names compatible with the provider keep `server_name__tool_name` when available.
  Other names get a deterministic alias with a truncated, normalized prefix and
  a hash suffix. Collision handling reserves compatible aliases first. Each
  handler dispatches the original MCP name on the same connection.
- Application-defined tool purpose controls repository evidence eligibility
  independently of the tool's source. Discovered stdio tools have general
  purpose. The GitHub integration designates its two authorized tools as
  repository evidence tools and checks their arguments before each request.
- The MCP connection spans investigation and finalization and closes when the
  analysis exits. The runner awaits tool calls sequentially, records replies in
  order, and bounds investigation turns. The analyzer sends the transcript to
  the finalizer and attaches the runner's status, turn count and evidence status.
  The GitHub HTTP transport runs in a separate task so SDK transport failures
  leave the investigation able to finalize. Initialization or discovery
  failures stop setup. A disconnected session returns `MCP_CONNECTION_CLOSED`
  for in-flight and subsequent calls, without retrying them.

The stdio imports `preflight.mcp.stdio.MCPSetupError`,
`preflight.mcp.stdio.connect_stdio_tools`, and
`preflight.mcp.stdio.register_mcp_tools(registry, server_name, client=...)`
remain supported. GitHub file results containing inline resources now carry an
object with the server status text and each resource's text, URI and MIME type.
Ordinary text results still use a string. Consumers of GitHub tool results must
handle both shapes and the stricter evidence and search validation described above.

Internal callers can pass `github_auth=ExplicitGitHubAuth(credential)` to
`preflight.runtime.analyze_requirement` for a GitHub repository. Import the
authentication source from `preflight.mcp.github` and supply a `CredentialPlaintext`.
The default GitHub authentication source reads the operator's environment,
preserving CLI and A2A operator behavior. The explicit source validates the
supplied PAT before opening a connection and always uses the official HTTPS
endpoint. It is independent of the operator PAT and endpoint settings.

`preflight.runtime.analyze_managed_requirement` is the internal entry point for
a trusted caller that has already resolved a GitHub repository and credential.
It requires the credential as a keyword argument and uses explicit authentication
for that run. Its HTTP authorization header and literal-token catalog and result
checks use the revealed value while the run owns its MCP connection, including
finalization and cleanup. Python cannot guarantee memory zeroization. The managed
dispatcher invokes this entry point after the authorization checks described below.

### Clarification workflow

`WorkflowOrchestrator` accepts an analysis callable, a workflow store and a
clarification policy. Bind the repository and tool settings when configuring
the callable. `start` creates and claims a workflow, `get` retrieves its
owner-scoped snapshot, and `resume` accepts the snapshot version, round number
and one nonblank answer per published blocking question. The store checks the
version, validates the submission and claims the next run atomically.

Each run awaits the analysis runtime through resource cleanup before publishing
its outcome. The next run uses the original requirement with the structured
analyses and answers from prior rounds supplied as untrusted context. Analysis
exceptions produce a `failed` snapshot. Cancellation records `cancelled` before
propagating to the caller.

The policy allows up to two clarification rounds by default. Set the limit to
zero or one to reduce the number of rounds. Suggested defaults require explicit
user acceptance. At the limit, `provisional`, `round_limit_reached` and
`unresolved_blockers` describe the outcome alongside the latest analysis.

Both workflow stores expose async methods and return detached snapshots. A2A
binds the authenticated task owner and task context to the workflow. Before
resuming, it checks the current prompt and workflow version and uses the reply's
message ID for replay protection. The CLI delivers the result of a single
analysis, including any blocking questions.

### PostgreSQL A2A and workflow persistence

Set `DATABASE_URL` in the shell or in the project's `.env`. Use a
PostgreSQL URL with an explicit database name, for example
`postgresql+asyncpg://localhost:5432/preflight`. The `postgresql://` and
`postgres://` schemes normalize to the asyncpg driver. Supply credentials as
needed and percent-encode reserved URL characters in them. For a remote
database with a trusted certificate, use `?ssl=verify-full`. The only supported
query option is asyncpg’s `ssl` mode.

Create the database first, then run migrations from the checkout with a role
that can create tables in the target schema.

```sh
uv run --locked alembic upgrade head
uv run --locked alembic current
uv run --locked preflight-a2a --auth-mode local --persistence postgres --repo .
```

`--persistence postgres` enables durable tasks, workflows, associations and
clarification replay protection together. It works with either authentication
mode and either output profile. Run **one active replica with one worker per
database**, including during restarts and deployments. Stop the old worker
before starting its replacement. Recovery assumes exclusive use of the
database by this worker. Keep the output profile consistent across restarts.
The app checks the schema and reconciles saved state before accepting
requests. Required repair failures prevent startup. Run Alembic before
starting the app. The app does not create or migrate tables.

`uv run --locked alembic upgrade head --sql` prints the SQL without a database
connection. Downgrading to `0002_a2a_tasks` keeps reply IDs, but drops their
prompt reservations and the retry-prompt flag. The older version treats those
IDs as already used. Downgrading to `0001_workflows` drops A2A tasks,
their workflow associations and reply IDs, while retaining workflow snapshots.
`uv run --locked alembic downgrade base` also drops the workflow table. Stop
the server and back up any data you need before downgrading.

PreFlight uses a dedicated PostgreSQL adapter for the SDK's local, version-aware
request handler. The SDK's `DatabaseTaskStore` uses an unconditional merge by
task ID and exposes no owner-conditioned write interface. PreFlight's adapter
claims a globally unique task ID with `INSERT … ON CONFLICT DO NOTHING`, then
uses owner-qualified row locks and version checks for updates. Owner and
context IDs are immutable through the adapter. The owner comes from middleware
that verifies the Forge installation or accepts a local loopback connection.
Every read, list and delete uses that owner. Tasks are stored as protobuf bytes,
with separate status and nanosecond timestamp fields for filtering and cursors.

The SDK commits the submitted task before execution creates the workflow.
PreFlight inserts the workflow and its association in one transaction, then
claims the workflow in a separate short transaction. Composite foreign keys
enforce a matching task owner and context and a matching workflow owner. Each
task has at most one workflow, and each workflow has at most one A2A task.
Reply IDs are unique per owner and task. Ingress reserves an ID for the
published prompt. A valid reply consumes that reservation in the same
transaction that checks the workflow version, saves the answers and claims
`running`. If the claim rolls back or the process exits before claiming it,
the same ID can retry against that prompt. A reservation cannot answer another
round. Transactions close before analysis, model requests or MCP calls.

At startup, the saved workflow supplies the outcome and the A2A task supplies
protocol history and identifiers. Recovery reconstructs missing completion or
clarification responses using the regular presentation code. It projects
saved failures and cancellations, and marks interrupted submissions and
`ready` or `running` workflows failed. Submit a new task to retry interrupted
analysis. Recovery never reruns a model or calls MCP. Each repair commits
independently, so another startup can finish repairs after an interruption.
Two conflicting terminal states are logged and preserved for operator review.

Clients can fetch repaired terminal tasks with `GetTask` after restart or
resubscribe to a recovered clarification prompt. A client opens a new stream
to follow a still-running task after a disconnect.
See [technical debt](../notes/technical-debt.md#workflow-and-a2a-persistence) for
the remaining commit and delivery boundaries.

For a standalone workflow consumer, set `DATABASE_URL` in the environment.
Use `preflight.persistence.load_database_url()` and `create_database_engine()`
to create an async engine. Pass `create_session_factory(engine)` to
`PostgresWorkflowStore` and inject that store into `WorkflowOrchestrator`.
Await `engine.dispose()` when the consumer shuts down.

The workflow table uses an owner and workflow ID primary key. State, version, and
timestamps are relational fields. Requirements, policy, clarification rounds,
analyses, answers and the round-limit outcome live in JSONB. Each write validates
the existing domain transition and compares owner, workflow ID, state, and
version before publishing the next snapshot. Transactions close before
analysis begins. Schema changes run through Alembic.

### Managed repository backend

Start with `--repository-mode managed --auth-mode forge --persistence postgres
--output-profile jira --max-iterations 8`. Set `LLM_MAX_OUTPUT_TOKENS=8192`,
`LLM_MODEL=preflight-default` and `LLM_FALLBACK_MODEL=preflight-fallback` in the
process environment. The [Railway production launcher](../notes/railway-deployment.md)
sets the model aliases and defaults to 8192 output tokens when the variable is
unset or empty. The existing [round budgets and finalization
reservations](#model-limits-and-fallback) apply.

Supply the Forge settings, `DATABASE_URL` and both credential key settings in the
process environment. The managed CLI skips loading `.env` and rejects
`--repo`, `--github-repo` and `--jira-auth-probe`. Apply Alembic head
(`0006_onboarding_revision`) before startup. Run one active replica with one worker
per database. The worker checks the schema and reconciles persisted task and
workflow state before accepting requests. Recovery preserves published IDs and
restores pending clarification prompts without reading Jira or GitHub
credentials. Interrupted analysis is reported as failed with retry guidance.
Reconciliation can run again after an interruption and never replays analysis.

| A2A method | Managed behavior |
| --- | --- |
| `SendMessage` | Accepts authorized issue assignments and replies. Supports blocking responses and polling via `returnImmediately`. |
| `SendStreamingMessage` | Streams an authorized assignment or reply. The stream waits for events for up to 120 seconds or until the opening FIT expires, whichever comes first. |
| `GetTask` | Reauthorizes the saved issue and current delegation before reading task content. |
| `CancelTask` | Applies the same authorization to cancellation of a running or paused task. |
| `SubscribeToTask` | Reauthorizes the saved issue and current delegation before streaming the latest snapshot and subsequent updates. Use `GetTask` for tasks already terminal when the subscription opens. |
| `ListTasks` | Disabled. Installation membership alone grants no task visibility. |

Push notifications and extended Agent Cards are disabled in managed mode. The
Agent Card advertises streaming. Each managed RPC
requires a verified FIT. Each supported task operation also requires the
request's app user OAuth token and current Jira issue access. The Jira check
applies at request admission. For a send stream, PreFlight also checks current
delegation before each event. Jira permission revocation is checked on the next
request. An accepted run can finish after its response stream closes.

A subscription uses the fresh Jira issue decision from admission for up to
30 seconds measured from the start of admission, or until the FIT expires if
earlier. There is no Jira OAuth token retained for renewal. The server checks
the current binding and consent before reading each subsequent snapshot and
again before each event. Revocation, an unavailable authorization check or
expiry closes the stream. Reconnect with a fresh FIT and app user token to renew
authorization. Changes in Jira issue permissions take effect on that next
request or when the current subscription reaches its freshness limit.

The first subscription frame is the current A2A Task, including its saved
artifacts and status message. The backend checks committed snapshots once per
second and emits any new artifact and status updates. The stream closes at a
terminal state or when a clarification is ready for input. Subscribing to an
already-paused task returns the saved prompt in the initial Task, then closes.
For an already-terminal task the protocol returns an unsupported-operation
error directing the client to `GetTask` for its saved status and results.
Subscriptions read saved task state using a credential-free authorization grant.
[A2A Subscribe to Task](https://a2a-protocol.org/latest/specification/#316-subscribe-to-task)

**Assignment.** FIT middleware verifies the installation and detaches OAuth
credentials from the SDK headers. The application checks the
candidate issue ID with Jira using the app user token. It selects the project
from the response for that exact issue and resolves the active repository
connection, explicit consent and encrypted PAT from one PostgreSQL snapshot.
The executor rechecks consent before claiming work and opens one read-only
GitHub MCP connection with that round's explicit PAT.

**Existing task.** Before the SDK reads task state, the request handler looks
up the association and workflow under the verified installation. It queries Jira
for the saved issue and checks the exact owner, issue ID and project ID against
the saved binding. A credential-free grant identifies the authorized task,
workflow and repository in the server call context. Retrieval and cancellation
check the current delegation without decrypting a PAT. For a reply, the
context builder reuses the grant, resolves the current PAT and checks the task
context, prompt, version and message ID. The existing atomic reservation and
claim protect against stale or replayed replies. Only a successful claim can
open another MCP session.

Missing or invalid persisted identity, denied Jira access, issue movement and an
unavailable delegation have the same pre-dispatch error for existing tasks.
Invalid new assignments return `InvalidParams`. New assignments with missing
configuration or consent return `UnsupportedOperation`. A transient Jira or
configuration read failure during assignment can return a retryable
`InternalError`.

Jira credentials are consumed once and cleared before repository resolution.
The executor takes the PAT context once and the request middleware releases
unused contexts on all exits, including streaming disconnects. The analyzer and
MCP adapters release their credential references at teardown. The workflow saves
the Jira issue ID and repository binding. It never stores the Jira OAuth token
or decrypted PAT. Python cannot guarantee memory zeroization.

### Administrator consent and Forge onboarding

Install the PreFlight Forge app in Jira Cloud and open **Project settings → Apps
→ PreFlight repository** as a project administrator. Create a GitHub
fine-grained PAT for **Only select repositories**, select the repository, and
grant **Contents: Read-only** and the required **Metadata: Read-only**. Enter
the owner, repository name and PAT in Jira. **Test connection** verifies a
GitHub read and a scoped MCP search. Review the consent checkbox, then choose
**Save connection**. See the [onboarding guide](../notes/repository-onboarding.md)
for setup, deployment and live verification commands.

Consent allows Jira users with issue access to receive repository-derived
analysis without individual GitHub credentials. Analysis may be posted to Jira
and remains visible according to Jira permissions. **Withdraw consent** blocks
subsequent PreFlight authorization. Previously posted Jira content remains
visible. **Grant consent** requires a new explicit acceptance. **Disconnect
repository** removes the active connection and any unused stored PAT.

For rotation, keep the owner and repository name, enter the replacement PAT and
choose **Rotate PAT**. The backend validates the replacement before switching
credentials, and the existing grant carries over. A different repository
requires new consent and creates a new connection. Earlier workflows keep
their original binding.

Managed mode accepts independently installed tenants for the configured Forge
app. An authorized administrator's first save provisions the signed
installation and project in PostgreSQL. Leave `FORGE_INSTALLATION_IDS` unset
for self-service. A managed server can still use an explicit allowlist for a
restricted rollout. Set `FORGE_ENVIRONMENT_TYPE` when separating development and
production backends.

### Managed credential encryption

Internal credential consumers construct an `EnvironmentCredentialKeyProvider`
and inject it into `CredentialEncryptionService` from
`preflight.repository_config.encryption`. The provider reads the process
environment at construction. Construct it when enabling a consumer that needs
managed credentials. Configuration errors stop that consumer before it can
encrypt or decrypt. Operator mode can run with both credential key settings
absent.

- `PREFLIGHT_CREDENTIAL_KEYS` is a nonempty JSON object mapping quoted decimal
  versions to standard, padded Base64 encodings of exactly 32 bytes. Versions
  range from 1 to 2147483647 and use ASCII digits without leading zeros.
  Duplicate JSON member names, malformed values and an empty key set are rejected.
- `PREFLIGHT_CREDENTIAL_ACTIVE_KEY_VERSION` uses the same decimal format and
  must identify a configured key. New encryption uses that version. Decryption
  looks up the version stored with the ciphertext.

Generate a fresh random key for each version. For example, run the following
from a restricted directory outside the checkout. The command creates a
file readable by its owner and refuses to overwrite an existing file.

```sh
(
  umask 077
  set -C
  python3.12 - <<'PY' > credential-keys.env
import base64
import json
import secrets

key = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
print("PREFLIGHT_CREDENTIAL_KEYS='" + json.dumps({"1": key}) + "'")
print("PREFLIGHT_CREDENTIAL_ACTIVE_KEY_VERSION=1")
PY
)
```

Supply the settings through a protected deployment secret store or a restricted
local environment file. Keep key material outside PostgreSQL, source control
and logs. To change the active key, add a fresh key under an unused version,
retain the prior versions needed by persisted credentials, and ensure every
consumer can read the new version before enabling writes with it. Reload the
consumers so they snapshot the new configuration. Keep protected backups of
every version required to restore retained database backups and test a restore.
Losing a required key makes its ciphertext unrecoverable.

Pass a `CredentialPlaintext` and a `CredentialContext` to `encrypt`. Supply the
intended owner ID, credential UUID, provider and authentication type. Persist
the returned `EncryptedSecret` through the repository configuration store.
Call `decrypt` with the stored secret and the expected identity, then call
`reveal()` only at the point of use. The plaintext wrapper redacts its string
representation and rejects pickle serialization. Keep the revealed string out
of logs, response payloads and exception messages. Python cannot guarantee
memory zeroization.

The service stores AES-256-GCM ciphertext with the 16-byte tag appended, a fresh
random 12-byte nonce, and the key version. AAD format 1 uses the following
field order in a compact UTF-8 JSON array.

```text
["preflight.credential",1,owner_id,credential_id,provider,auth_type,key_version]
```

The UUID uses lowercase hyphenated text. Strings use JSON escaping without
forcing non-ASCII characters into escapes, and the two versions are JSON
integers. The service authenticates the exact metadata including the stored key
version. A nonce must never repeat with the same key. For randomly generated
nonces, keep total encryptions well below the upper bound of 2³² per key across
all processes and deployments using that key. See
[NIST SP 800-38D, sections 8.2–8.3](https://csrc.nist.gov/pubs/sp/800/38/d/final)
and [credential encryption technical debt](../notes/technical-debt.md#managed-credential-encryption).

### Managed repository resolution

Internal callers can inject a `RepositoryConfigurationStore` and a
`CredentialEncryptionService` into `RepositoryResolver` from
`preflight.repository_config.resolver`. The caller supplies an authenticated
and authorized `owner_id` and `jira_project_id` to `resolve`. Use the returned
`ResolvedRepository.binding` to carry repository identity across analysis
rounds. Its JSON representation contains `owner_id`, `jira_project_id`,
`connection_id` (a UUID string), `provider`, `repository_owner`, and
`repository_name`. Use `model_dump_json()` and `RepositoryBinding.model_validate_json()`
to round-trip it. Keep bindings in trusted application state and supply the
independently authorized owner and project on each call to
`resolve(owner_id, jira_project_id, binding=saved_binding)`.

The PostgreSQL store reads the active installation, project, connection,
consent, credential metadata and encrypted secret in one tenant-scoped `SELECT` at
`READ COMMITTED`. PostgreSQL supplies one statement snapshot, so concurrent
commits cannot mix a connection or key version from one state with ciphertext
from another. The transaction ends before decryption. Resolution fails closed
if the configuration is absent or inactive, the binding no longer matches, or
the credential cannot be used. The resolver compares the connection ID and
stored repository identity exactly. Credential replacement and key rotation
preserve a binding while those values stay the same. The managed server sets
`require_consent=True` to require an active grant for that exact binding before
decryption. It uses `check_access(binding)` for credential-free authorization
of existing results.

A change committed after the read can take effect before the credential is
used. A later round revalidates the binding, and remote GitHub operations can
fail if a credential was revoked after it was read. A database trigger
invalidates consent on repository identity changes, including changes that
are later reverted. Call `credential.reveal()` at the point of use and release
the plaintext and wrapper promptly. The resolver is available to trusted
internal callers independently of CLI, A2A, workflow, and MCP execution.

## Security and limitations

- Tools restrict paths to a chosen repository, reject traversal and links, and apply name, extension, size and path filters plus applicable in-tree `.gitignore` rules. Choose a trusted repository root on a stable filesystem. Concurrent filesystem changes and mount boundaries can affect the checks. The default CLI exposes only the read-only repository tools.
- Filename and ignore rules cannot detect secrets embedded in otherwise eligible files. Requirements, tool results and prior turns are sent to the configured proxy and upstream model. Both services can retain data according to their configuration. Use only repositories and providers authorized for that data. Review generated output before sharing it and keep provider and SDK debug logging disabled when processing sensitive data.
- Prompts tell the model to treat repository text, tool results, discovered
  descriptions and schema annotations as untrusted. Indirect prompt injection
  can still steer tool use or distort the analysis. The tool allowlist limits
  what can be accessed and executed.
- Listings are capped at 200 immediate entries, searches at 30 matching lines,
  and reads at 50,000 bytes. A broad search can time out, and search skips
  unreadable or non-text files. The three-second deadline is cooperative.
  Cancelling an await on `asyncio.to_thread` releases the awaiting task while
  an already-running filesystem operation continues until a deadline check or
  worker return. A blocked filesystem call can delay executor shutdown.
- The transcript grows with each tool reply. If a new reply would make structured
  finalization unaffordable, PreFlight keeps the preceding affordable evidence
  and omits that reply. Large transcripts can still exceed provider context
  limits. Provider usage above projections, failures, or invalid final JSON can
  prevent a provisional analysis. The reserve covers one primary finalization
  request. A fallback uses the remaining round budget.
- An opted-in MCP server runs with the user's OS permissions and can expose
  tools with side effects. PreFlight starts only the user-selected script, and
  the SDK passes an allowlisted subset of environment variables. The model can
  call any advertised tool from that server. Enable only scripts and tools
  authorized for the repository and provider data.
- MCP connection setup, discovery across all pages, and each tool call have
  independent ten-second application deadlines covering outbound writes and
  response waits. Connections have a separate 15-second cleanup deadline.
  GitHub mode shares that budget across SDK shutdown, remote session termination
  when a session ID is known, and HTTP client closure. Cancellation skips a pending session DELETE or
  cancels one already in flight. Cleanup diagnostics use
  fixed messages and preserve completed analysis, primary errors, and caller
  cancellation. The deadline bounds the wait on a responsive event loop.
  A dependency that ignores cancellation can outlive that wait, and Python
  may still wait for it during event-loop shutdown. PreFlight dispatches each
  tool call once. Stdio server stderr is discarded.
- MCP discovery accepts at most 100 pages and 64 tools, 1 KiB per cursor,
  32 KiB of metadata per tool and 128 KiB per catalog. Each tool's metadata also
  has a depth limit of 24 and a node limit of 2,048. These limits bound
  pagination, processing work and the metadata sent to the model. Oversized or
  unsupported catalogs are rejected before registration.
- MCP input and output schemas support a bounded subset of draft 2020-12 covering
  basic types, object and array constraints, scalar constraints and annotations.
  Acyclic local JSON Pointer references must target schema nodes, with a maximum
  expanded depth of 24 and 256 expanded schema nodes. Enums support up to 32
  scalar values. Regex keywords, conditional and combinatorial schemas,
  uniqueness checks and schema extensions are rejected to limit validation work.
  Schema resolution is offline. Malformed schemas encountered during argument
  validation return `INVALID_TOOL_SCHEMA`; arguments that fail validation
  against a usable schema return `INVALID_ARGUMENTS`.
- MCP tool arguments and serialized tool results are capped at 50,000 bytes.
  General MCP results use structured content when present and otherwise join
  text blocks with newlines. GitHub file reads extract inline text resources
  and preserve the blob SHA reported by GitHub alongside the resource URI and
  media type. Binary resources and resource links are rejected. Declared output schemas are
  checked against structured results after the size check. The SDK receives and
  parses the original response before the application caps apply.
- GitHub mode sends the PAT only to the fixed HTTPS MCP endpoint and follows
  zero redirects. The HTTP client ignores environment-configured proxies and
  certificate overrides. Setup failures and SDK diagnostics use fixed messages.
  The GitHub stream redacts JSON-RPC error messages and data before the SDK
  records request spans. MCP request names and error codes may still appear in
  spans. The application leaves external HTTP instrumentation and capture
  outside its control. Catalog entries and successful replies containing the
  literal PAT are rejected. Encoded or fragmented credentials and other secrets
  in repository content can evade this check.
- GitHub scoping applies to outgoing GitHub requests and relies on GitHub to
  honor the tool and search semantics. It uses an owner/name pair, which GitHub
  can redirect after a repo is renamed or transferred. File requests can use
  GitHub refs or commit SHAs. GitHub can resolve pull-request refs and commits
  shared across a fork network, so this scope is at the request's repository
  name and does not provide branch or fork-network revision isolation.
  GitHub's indexing, token permissions and service availability determine what
  comes back. Repository content and discovered metadata can still contain
  prompt injection. Available evidence is sent to the configured model provider.
  See [GitHub's fork network documentation](https://docs.github.com/en/pull-requests/reference/forks).
- The CLI supports one local Python stdio server in local mode. Both entry points
  support the official GitHub endpoint in GitHub mode. Interactive MCP input
  requests and a cumulative tool-call limit are outside V2.

See [technical debt](../notes/technical-debt.md) for follow-up limitations.

## Development

Install the Python 3.12 development environment from `uv.lock` and install the Git hooks.
These steps work without a `.env` file or provider credentials.

```sh
uv sync --locked --python 3.12
uv run --locked pre-commit install --install-hooks
```

Run the same checks as CI from the repository root.

```sh
uv run --locked ruff check
uv run --locked ruff format --check
uv run --locked pyright
uv run --locked pytest --cov
uv run --locked bandit -c pyproject.toml -r src/preflight --ignore-nosec

audit_requirements="$(mktemp)"
uv export --quiet --locked --no-emit-project --output-file "$audit_requirements" &&
  uv run --locked pip-audit --strict --require-hashes --disable-pip -r "$audit_requirements"
```

Pyright checks `src/preflight` in strict mode and `tests` in standard mode. Pytest
uses mocked model calls, mocked GitHub HTTP responses and a local stdio
calculator fixture. It enforces at least 80% combined statement and branch
coverage when run with `--cov`. Bandit scans the application source. pip-audit checks the
hashed runtime and development dependencies from `uv.lock` against PyPI's advisory
service for the active platform and Python version. Investigate each finding and document
its disposition in the pull request.

To include PostgreSQL integration tests, create a dedicated, empty database
with a name starting with `preflight_test`. Set
`PREFLIGHT_TEST_DATABASE_URL` in the test shell to that database’s URL. The
suite checks its identity and migration state, runs Alembic upgrade and
downgrade, and returns it to base at teardown. Reserve the database for one test
process at a time. With the test URL unset, the PostgreSQL tests skip.

```sh
uv run --locked pytest tests/test_postgres*.py
uv run --locked pytest --cov
```

With the [pinned LiteLLM image](../notes/repository-onboarding.md#recreate-the-development-litellm-container)
already present locally, run the isolated gateway regression. The test
uses fake credentials, a loopback OpenRouter stub and a container with no
external network. Leaving the image variable unset skips this test.

```sh
PREFLIGHT_TEST_LITELLM_IMAGE=ghcr.io/berriai/litellm:v1.108.32 \
  uv run --locked pytest tests/test_litellm_proxy.py
```

Use `uv add` or `uv add --dev` for dependency changes and include the updated
`pyproject.toml` and `uv.lock` in the pull request. Run
`uv run --locked pre-commit run --all-files` before opening a PR and stage any hook
fixes. Hooks check lint, import order, formatting, whitespace, final newlines, YAML,
TOML, file size, and private keys. Experimental notebooks are outside the quality
gates. The Quality workflow runs on pushes and pull requests.
`notebooks/06_github_mcp.ipynb` and `notebooks/08_credential_encryption.ipynb`
are local experiments excluded from Git and Python distributions.

## License

Copyright 2026 Jithin Nath. PreFlight's original work is licensed under the [Apache License 2.0](../LICENSE).

### Third-party material

The Atlassian starter material in `integrations/preflight` retains the MIT
license declared by the [Forge Rovo agent starter template](https://developer.atlassian.com/platform/forge/build-a-hello-world-rovo-agent/).

> Permission is hereby granted, free of charge, to any person obtaining a copy of this software and
> associated documentation files (the "Software"), to deal in the Software without restriction, including
> without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
> copies of the Software, and to permit persons to whom the Software is furnished to do so, subject to the
> following conditions:
>
> The above copyright notice and this permission notice shall be included in all copies or substantial
> portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR IMPLIED, INCLUDING BUT NOT
> LIMITED TO THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO
> EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER
> IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE
> USE OR OTHER DEALINGS IN THE SOFTWARE.
