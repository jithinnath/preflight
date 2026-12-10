# PreFlight V2

PreFlight takes a software requirement and returns a repository-aware analysis with implementation steps, acceptance criteria, edge cases and test scenarios. It examines a local repository with read-only tools, can discover tools from a local MCP server, and uses a separate model request to produce structured JSON.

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
`available` after a successful call to a tool the application designates for
repository evidence, and `unavailable` until then. Programmatic runs can set
`repository_evidence_required=False` on `AgentRunner` to report `not_required`.
A successful calculator call leaves the repository evidence status unchanged.
Availability records a successful evidence-tool call. The evidence can still be
empty, irrelevant or insufficient to support the analysis.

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

## Architecture

- The CLI uses `asyncio.run()` to run one analysis. `LLMClient` uses
  `AsyncOpenAI` for investigation and validates structured finalization with
  Pydantic. It retains the OpenAI SDK's existing request retry behavior.
- The registry validates JSON Schema tool definitions at registration. The
  executor validates model-generated arguments against those schemas before
  awaiting each tool's injected handler. Repository handlers also run the
  original Pydantic validation and normalization, then move blocking filesystem
  operations to worker threads.
- The MCP adapter discovers paginated tool definitions at startup and registers
  the catalog atomically in the same registry as the repository tools. Names
  compatible with the provider keep `server_name__tool_name` when available.
  Other names get a deterministic alias with a truncated, normalized prefix and
  a hash suffix. Collision handling reserves compatible aliases first. Each
  handler dispatches the original MCP name on the same connection.
- Application-defined tool purpose controls repository evidence eligibility
  independently of the tool's source. Discovered stdio tools have general
  purpose. The application can designate tools from other sources as repository
  evidence tools.
- The MCP connection spans investigation and finalization and closes when the
  analysis exits. The runner awaits tool calls sequentially, records replies in
  order, and bounds investigation turns. The analyzer sends the transcript to
  the finalizer and attaches the runner's status, turn count and evidence status.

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
  response waits. SDK cancellation and subprocess cleanup can take additional
  bounded time. PreFlight dispatches each tool call once. SDK session and
  transport warnings are reduced to fixed messages, and server stderr is discarded.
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
  Results use structured content when present and otherwise join text blocks
  with newlines. Other content types are omitted. Declared output schemas are
  checked against structured results after the size check. The SDK receives and
  parses the original response before the application caps apply.
- The CLI supports one local Python stdio server per run, with discovery at
  startup. HTTP transport, GitHub MCP integration, A2A, interactive MCP input
  requests, and aggregate token and tool-call budgets are outside V2.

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
uses mocked model calls and a local stdio calculator fixture. It enforces at least 80% combined statement and branch coverage
when run with `--cov`. Bandit scans the application source. pip-audit checks the
hashed runtime and development dependencies from `uv.lock` against PyPI's advisory
service for the active platform and Python version. Investigate each finding and document
its disposition in the pull request.

Use `uv add` or `uv add --dev` for dependency changes and include the updated
`pyproject.toml` and `uv.lock` in the pull request. Run
`uv run --locked pre-commit run --all-files` before opening a PR and stage any hook
fixes. Hooks check lint, import order, formatting, whitespace, final newlines, YAML,
TOML, file size, and private keys. Experimental notebooks are outside the quality
gates. The Quality workflow runs on pushes and pull requests.
