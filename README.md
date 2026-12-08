# PreFlight V1

PreFlight takes a software requirement and returns a repository-aware analysis with implementation steps, acceptance criteria, edge cases and test scenarios. It examines a local repository with read-only tools and uses a separate model request to produce structured JSON.

## Setup

Use Python 3.12 and [uv](https://docs.astral.sh/uv/). The repository tools require a POSIX filesystem API, as provided by macOS and Linux.

```sh
uv sync --locked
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

The JSON contains `investigation_status`, `investigation_iterations` and `analysis`. A turn can contain multiple tool calls. Finalization uses one separate model request outside the investigation budget.

| Investigation status | Meaning |
| --- | --- |
| `completed` | The model returned a conclusion after at least one successful repository tool call. Individual gaps can still remain. |
| `incomplete` | The model returned a conclusion without a successful repository tool call. The analysis is provisional. |
| `max_iterations` | The last allowed turn requested tools. Their replies are included in finalization, and the analysis is provisional. |

## Architecture

- `main.py` composes the LLM client, repository tools, registry, executor, runner and analyzer.
- `LLMClient` uses the OpenAI SDK for investigation turns and validates structured finalization with Pydantic.
- `ToolRegistry` advertises named tools and their input schemas. `ToolExecutor` validates arguments and converts execution or serialization failures into safe tool replies.
- `AgentRunner` bounds investigation turns and records each assistant turn and its corresponding tool replies in order.
- `RepositoryTools` lists a directory, searches for literal text, and reads eligible UTF-8 files. Searches can be scoped to a repository-relative directory.
- `RequirementAnalyzer` provides the requirement, passes the investigation transcript to the finalizer and attaches the runner's status and turn count as deterministic metadata.

## Security and limitations

- Tools restrict paths to a chosen repository, reject traversal and links, and apply name, extension, size and path filters plus applicable in-tree `.gitignore` rules. There are no shell, write or network tools. Choose a trusted repository root on a stable filesystem. The checks are not an OS sandbox or a guarantee against concurrent filesystem changes or mount boundaries.
- Filename and ignore rules cannot detect secrets embedded in otherwise eligible files. Requirements, tool results and prior turns are sent to the configured proxy and upstream model. Both services can retain data according to their configuration. Use only repositories and providers authorized for that data. Review generated output before sharing it and keep provider and SDK debug logging disabled when processing sensitive data.
- Prompts tell the model to treat repository text as untrusted. Indirect prompt injection can still steer its searches or distort its analysis. The tool allowlist limits what can be accessed and executed, but neither prompts nor schema validation guarantee confidentiality or the accuracy of the final claims.
- Listings are capped at 200 immediate entries, searches at 30 matching lines, and reads at 50,000 bytes. The three-second per-operation deadline is cooperative. A broad search can time out, and search skips unreadable or non-text files. Scope searches to relevant directories for larger repositories.
- Iteration limits bound inference turns. They do not bound the number of tool calls in a turn or total context size. The transcript is replayed in full, so large results can increase model cost or exceed its context. Provider failures or invalid final JSON can still prevent a provisional analysis from being produced.
- Saved notebook output includes search timeouts and an unknown-tool error. These consumed investigation turns, and the traces do not establish the cause of both exhausted runs. Automated tests cover scoped search and turn handling. Live stopping behavior after the prompt changes has yet to be measured.
- Deferred work includes token and tool-call budgets, richer evidence tracking, stronger secret controls, and broader platform and provider compatibility. Automatic tool retries, configurable logging, MCP and A2A are outside V1.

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
uses mocked model calls and enforces at least 80% combined statement and branch coverage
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
