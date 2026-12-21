import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    ("configured_tokens", "expected_tokens"), [(None, "8192"), ("", "8192"), ("16384", "16384")]
)
def test_production_launcher_output_token_limit(tmp_path, configured_tokens, expected_tokens):
    launcher = Path(__file__).resolve().parents[1] / "infrastructure/preflight-api/start.sh"
    entrypoint = tmp_path / "preflight-a2a"
    entrypoint.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$LLM_MAX_OUTPUT_TOKENS" "$LLM_FINALIZATION_TIMEOUT_SECONDS" '
        '"$LLM_ANALYSIS_TIMEOUT_SECONDS"\n',
        encoding="utf-8",
    )
    entrypoint.chmod(0o700)
    env = {
        "PATH": str(tmp_path),
        "PORT": "8080",
        "PREFLIGHT_REMOTE_BASE_URL": "https://preflight.invalid",
        "LLM_FINALIZATION_TIMEOUT_SECONDS": "90",
        "LLM_ANALYSIS_TIMEOUT_SECONDS": "240",
    }
    if configured_tokens is not None:
        env["LLM_MAX_OUTPUT_TOKENS"] = configured_tokens

    result = subprocess.run(
        ["/bin/sh", str(launcher)], env=env, capture_output=True, text=True, timeout=5, check=True
    )

    assert result.stdout.splitlines() == [expected_tokens, "90", "240"]
