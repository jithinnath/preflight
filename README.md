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

Configure the model as described in [Setup](#setup), then start the A2A 1.0
JSON-RPC server from the project root. Each instance requires one repository
selected by the operator at startup.

```sh
uv run --locked preflight-a2a --repo . --max-iterations 8
```

For GitHub, use `--github-repo owner/repository` and the PAT and endpoint settings
from [GitHub mode](#inspect-a-github-repository). The listener defaults to
`127.0.0.1:9999`. Use `--host` and `--port` to change the listener. The Agent Card
defaults to advertising the loopback URL and bind port. Use `--advertised-url`
to publish the client-facing JSON-RPC URL when using a reverse proxy.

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

The `requirement-analysis` artifact contains the same analysis envelope as the
CLI under `parts[0].data`. An A2A task reaches `TASK_STATE_COMPLETED` when the
analysis is delivered. Read `investigation_status`, `repository_evidence_status`
and `artifact.metadata.provisional` to determine whether it is provisional.
For polling, set `params.configuration.returnImmediately` to `true` and use
`GetTask` or `CancelTask` with the returned ID. Send each requirement as a new
task.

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
in `TASK_STATE_WORKING`. On success, an `artifactUpdate` carries the complete
`requirement-analysis` artifact and its provisional metadata, followed by a
`statusUpdate` in `TASK_STATE_COMPLETED`. An analysis failure ends with
`TASK_STATE_FAILED` and a generic error message. Use the ID from the first
event with `GetTask` to retrieve the stored task. The stream carries task
lifecycle events and the final analysis as a single artifact.

The server is single-process and holds tasks and artifacts in memory until
restart. It has no built-in client authentication, so every caller with access
to the listener can request analysis of the selected repository and access task
data. Keep it on loopback for trusted clients, or enforce authentication, access
control and TLS at a trusted proxy before exposing it. Requests cannot change the
repository or the MCP endpoint. Push notifications are disabled.

## Architecture

- The CLI uses `asyncio.run()` to run one analysis. The A2A adapter uses the
  SDK's request handler and task store to manage the lifecycle of each request.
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

Use `uv add` or `uv add --dev` for dependency changes and include the updated
`pyproject.toml` and `uv.lock` in the pull request. Run
`uv run --locked pre-commit run --all-files` before opening a PR and stage any hook
fixes. Hooks check lint, import order, formatting, whitespace, final newlines, YAML,
TOML, file size, and private keys. Experimental notebooks are outside the quality
gates. The Quality workflow runs on pushes and pull requests.
`notebooks/06_github_mcp.ipynb` is a local learning notebook. Git ignores it and
the release build excludes it from source and wheel distributions.
