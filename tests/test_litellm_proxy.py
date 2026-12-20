import os
import subprocess
from pathlib import Path

import pytest


def test_litellm_openrouter_forwarding_and_timeouts():
    image = os.getenv("PREFLIGHT_TEST_LITELLM_IMAGE")
    if not image:
        pytest.skip("Set PREFLIGHT_TEST_LITELLM_IMAGE to a locally available LiteLLM image.")

    root = Path(__file__).resolve().parents[1]
    config = root / "infrastructure/litellm/config.yaml"
    launcher = root / "infrastructure/litellm/serve.py"
    fixture = root / "tests/fixtures/litellm_interception.py"
    completed = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--mount",
            f"type=bind,src={config},dst=/test-config.yaml,readonly",
            "--mount",
            f"type=bind,src={launcher},dst=/gateway-serve.py,readonly",
            "--mount",
            f"type=bind,src={fixture},dst=/litellm_interception.py,readonly",
            "--entrypoint",
            "python",
            image,
            "/litellm_interception.py",
        ],
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "OpenRouter forwarding verified" in completed.stdout
    assert "OpenRouter timeouts verified" in completed.stdout
