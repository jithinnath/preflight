#!/bin/sh
set -eu

: "${PORT:?Set the runtime PORT}"
: "${PREFLIGHT_REMOTE_BASE_URL:?Set the public PreFlight HTTPS URL}"
case "$PREFLIGHT_REMOTE_BASE_URL" in
    https://?*) ;;
    *) echo 'PREFLIGHT_REMOTE_BASE_URL must use HTTPS.' >&2; exit 1 ;;
esac

export FORGE_ENVIRONMENT_TYPE=PRODUCTION PYTHON_DOTENV_DISABLED=1
export LLM_FINALIZATION_TIMEOUT_SECONDS="${LLM_FINALIZATION_TIMEOUT_SECONDS:-60}"
export LLM_MAX_OUTPUT_TOKENS="${LLM_MAX_OUTPUT_TOKENS:-8192}"
export LLM_MODEL=preflight-default LLM_FALLBACK_MODEL=preflight-fallback
unset FORGE_INSTALLATION_IDS GITHUB_PERSONAL_ACCESS_TOKEN

exec preflight-a2a --auth-mode forge --repository-mode managed \
    --persistence postgres --output-profile jira --max-iterations 8 \
    --host :: --port "$PORT" --advertised-url "${PREFLIGHT_REMOTE_BASE_URL%/}/"
