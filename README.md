# PreFlight V2

PreFlight takes a software requirement and returns a repository-aware analysis with implementation steps, acceptance criteria, edge cases and test scenarios. It examines a local or GitHub repository with read-only tools, can discover tools from a local MCP server, and uses a separate model request to produce structured JSON.

## Setup

Use Python 3.12 and [uv](https://docs.astral.sh/uv/). The repository tools require a POSIX filesystem API, as provided by macOS and Linux.

```sh
uv sync --locked --python 3.12
cp .env.example .env
```

Set `LLM_BASE_URL`, `LLM_MODEL` and `LITELLM_MASTER_KEY` in the shell or in the project's `.env`. The key authenticates PreFlight to the LiteLLM proxy. The proxy also needs `GEMINI_API_KEY` to authenticate to Gemini. Keep both keys out of version control.

For a local proxy, export the two keys in the proxy process's environment and run this command from the project root. Use the model alias and URL from `.env.example`.

```sh
uvx --from 'litellm[proxy]' litellm --config infrastructure/litellm/config.yaml --port 4000
```

The checked-in proxy configuration routes `preflight-default` to Gemini. The configured provider must support OpenAI-compatible function calling and JSON-schema response formatting. For a hosted proxy, use its HTTPS URL and configured model alias.

## CLI

```sh
uv run preflight --repo /path/to/repository
uv run preflight --repo /path/to/repository --max-iterations 8 < requirement.txt
```

The CLI defaults to the current directory and 15 investigation model turns. Interactive input accepts one line. Redirected input can span multiple lines. JSON goes to stdout, with prompts and errors on stderr. Exit status is 0 when structured analysis is produced, 1 for input, configuration or analysis failures, and 2 for invalid CLI arguments.

The JSON contains `investigation_status`, `investigation_iterations`,
`repository_evidence_status` and `analysis`. A turn can contain multiple tool
calls. Finalization uses one separate model request outside the investigation budget.

| Investigation status | Meaning |
| --- | --- |
| `completed` | The model returned a conclusion and the run met its repository evidence requirement, if configured. |
| `incomplete` | The model returned a conclusion before required repository evidence was available. The analysis is provisional. |
| `max_iterations` | The last allowed turn requested tools. Their replies are included in finalization, and the analysis is provisional. |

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

Configure the model as described in [Setup](#setup). Each A2A 1.0 JSON-RPC
server instance requires one repository selected by the operator at startup.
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
    "Read README.md and plan how to document the existing CLI smoke tests."}]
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
    "Read README.md and plan how to document the existing CLI smoke tests."}]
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

Set `FORGE_APP_ID` and `FORGE_INSTALLATION_IDS` in the environment or in the
project's `.env`. The first is the full app ARI and the second is a comma-separated
allowlist of full installation ARIs. Forge mode refuses to start unless both
settings are valid. Each allowed installation can analyze the same repository
selected at startup, and each installation can access only its own tasks.

#### Bootstrap an existing development installation

1. Copy the registered app's full `ari:cloud:ecosystem::app/<uuid>` from the
   Forge developer console into `FORGE_APP_ID`. Confirm it matches the app in
   the Forge manifest.
2. In that app's directory, run `forge install list --environment development`
   with the authenticated Forge CLI. Match the installation row to your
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
installation outside the allowlist receives HTTP 403. Tokens are checked when
requests arrive, so a stream can finish after its opening token expires.
The server does not use Forge OAuth tokens. See
[Forge Remote essentials](https://developer.atlassian.com/platform/forge/remote/essentials/)
and [Integrate remote agents with Jira](https://developer.atlassian.com/platform/forge/remote-agents-in-jira/).

The process caches signing keys for five minutes. A new key ID can trigger an
early refresh. Unknown-key refreshes and failed fetches have a ten-second
cooldown. Each JWKS fetch has a five-second deadline. Verification fails closed
when no usable cached key or refreshed key is available.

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
  Pydantic. It retains the OpenAI SDK's existing request retry behavior.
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

Clients can poll with `GetTask` after restart. Persisted task reconciliation
does not guarantee delivery over a previously disconnected Jira SSE stream.
See [technical debt](notes/technical-debt.md#workflow-and-a2a-persistence) for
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
- Iteration limits bound inference turns. They do not bound the number of tool calls in a turn or total context size. The transcript is replayed in full, so large results can increase model cost or exceed its context. Provider failures or invalid final JSON can still prevent a provisional analysis from being produced.
- An opted-in MCP server runs with the user's OS permissions and can expose
  tools with side effects. PreFlight starts only the user-selected script, and
  the SDK passes an allowlisted subset of environment variables. The model can
  call any advertised tool from that server. Enable only scripts and tools
  authorized for the repository and provider data.
- MCP connection setup, discovery across all pages, and each tool call have
  independent ten-second application deadlines covering outbound writes and
  response waits. Connections have a separate 15-second cleanup deadline.
  GitHub mode shares that budget across SDK shutdown, remote session termination
  when a session ID is known, and HTTP client closure. Cleanup diagnostics use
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
  requests and aggregate token and tool-call budgets are outside V2.

See [technical debt](notes/technical-debt.md) for follow-up limitations.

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

Use `uv add` or `uv add --dev` for dependency changes and include the updated
`pyproject.toml` and `uv.lock` in the pull request. Run
`uv run --locked pre-commit run --all-files` before opening a PR and stage any hook
fixes. Hooks check lint, import order, formatting, whitespace, final newlines, YAML,
TOML, file size, and private keys. Experimental notebooks are outside the quality
gates. The Quality workflow runs on pushes and pull requests.
`notebooks/06_github_mcp.ipynb` is a local learning notebook. Git ignores it and
the release build excludes it from source and wheel distributions.
