# PreFlight contributor guide

Read `README.md` and `pyproject.toml` before editing. Preserve the V1 flow from
repository investigation through structured finalization. Keep repository tools
read-only and automated tests independent of live LLM providers.

## Quality gates

Use Python 3.12 and `uv sync --locked --python 3.12`. Manage dependency changes with uv
and update `pyproject.toml` and `uv.lock` together.

- Run `uv run --locked ruff check` and `uv run --locked ruff format --check`.
- Run `uv run --locked pyright`. Source checking is strict and test checking is standard.
- Run `uv run --locked pytest --cov`. The coverage gate is 80% with branch measurement enabled.
- Run `uv run --locked bandit -c pyproject.toml -r src/preflight --ignore-nosec`.
- Audit the hashed runtime and development dependency export with pip-audit as shown
  in the README. Investigate and document security findings.
- Install pre-commit with `uv run --locked pre-commit install --install-hooks` and
  validate changes with `uv run --locked pre-commit run --all-files`.

GitHub Actions runs the lint, format, type, test, and security checks on pushes and
pull requests. Experimental notebooks are excluded from the production quality gates.
