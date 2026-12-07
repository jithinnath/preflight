import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from preflight.llm import LLMClient, LLMError
from preflight.models import RequirementAnalysis


@pytest.fixture
def openai(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://preflight.invalid/v1")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "test-only-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    constructor = Mock()
    monkeypatch.setattr("preflight.llm.OpenAI", constructor)
    return constructor


def completion(content, *, finish_reason="stop", refusal=None):
    message = SimpleNamespace(content=content, refusal=refusal)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)])


def test_generate_requests_schema_and_parses_response(openai, analysis_payload):
    create = openai.return_value.chat.completions.create
    create.return_value = completion(json.dumps(analysis_payload))
    messages = [{"role": "user", "content": "Analyze password reset."}]

    result = LLMClient().generate(messages, RequirementAnalysis)

    openai.assert_called_once_with(
        base_url="https://preflight.invalid/v1",
        api_key="test-only-key",
    )
    create.assert_called_once_with(
        model="test-model",
        messages=messages,
        response_format={
            "type": "json_schema",
            "json_schema": {
                "name": "RequirementAnalysis",
                "schema": RequirementAnalysis.model_json_schema(),
                "strict": True,
            },
        },
    )
    assert isinstance(result, RequirementAnalysis)
    assert result.model_dump() == analysis_payload


@pytest.mark.parametrize(
    ("content", "error_type"),
    [("invalid JSON", "json_invalid"), ("{}", "missing")],
)
def test_generate_rejects_invalid_content(openai, content, error_type):
    openai.return_value.chat.completions.create.return_value = completion(content)

    with pytest.raises(ValidationError) as exc:
        LLMClient().generate([], RequirementAnalysis)

    assert exc.value.errors()[0]["type"] == error_type


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (SimpleNamespace(choices=[]), "The model returned no choices."),
        (completion(None), "The model returned no response content."),
        (completion(" \n"), "The model returned no response content."),
        (
            completion(None, refusal="private refusal text"),
            "The model refused to analyze the requirement.",
        ),
        (completion("{}", finish_reason="length"), "The model response was truncated."),
        (
            completion(None, finish_reason="content_filter"),
            "The model response was blocked by a content filter.",
        ),
    ],
)
def test_generate_reports_unusable_responses(openai, response, message):
    openai.return_value.chat.completions.create.return_value = response

    with pytest.raises(LLMError) as exc:
        LLMClient().generate([], RequirementAnalysis)

    assert str(exc.value) == message


def test_client_reports_all_missing_settings_before_constructing_sdk(openai, monkeypatch):
    monkeypatch.delenv("LLM_BASE_URL")
    monkeypatch.setenv("LLM_MODEL", " ")

    with pytest.raises(LLMError) as exc:
        LLMClient()

    assert str(exc.value) == "Missing required environment variables: LLM_BASE_URL, LLM_MODEL"
    openai.assert_not_called()
