import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from openai import APIConnectionError
from openai.types.chat import (
    ChatCompletionFunctionToolParam,
    ChatCompletionMessage,
    ChatCompletionMessageParam,
)

from preflight.llm import LLMClient, LLMError
from preflight.models import RequirementAnalysis

TOOLS: list[ChatCompletionFunctionToolParam] = [
    {"type": "function", "function": {"name": "read_file"}}
]


@pytest.fixture
def openai(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://preflight.invalid/v1")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "test-only-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    constructor = Mock()
    constructor.return_value.chat.completions.create = AsyncMock()
    monkeypatch.setattr("preflight.llm.AsyncOpenAI", constructor)
    return constructor


def completion(content, *, finish_reason="stop", refusal=None, tool_calls=None):
    message = ChatCompletionMessage.model_construct(
        role="assistant", content=content, refusal=refusal, tool_calls=tool_calls
    )
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)])


@pytest.mark.anyio
async def test_generate_requests_schema_and_parses_response(openai, analysis_payload):
    create = openai.return_value.chat.completions.create
    create.return_value = completion(json.dumps(analysis_payload))
    messages: list[ChatCompletionMessageParam] = [
        {"role": "user", "content": "Analyze password reset."}
    ]

    result = await LLMClient().generate(messages, RequirementAnalysis)

    openai.assert_called_once_with(
        base_url="https://preflight.invalid/v1",
        api_key="test-only-key",
    )
    create.assert_awaited_once_with(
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
    assert result.model_dump() == analysis_payload


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (SimpleNamespace(choices=[]), "The model returned no choices."),
        (completion(None), "The model returned no response content."),
        (completion(" \n"), "The model returned no response content."),
        (completion("private model output"), "The model returned an invalid analysis."),
        (completion("{}"), "The model returned an invalid analysis."),
        (
            completion(None, refusal="private refusal text"),
            "The model refused the request.",
        ),
        (completion("{}", finish_reason="length"), "The model response was truncated."),
        (
            completion(None, finish_reason="content_filter"),
            "The model response was blocked by a content filter.",
        ),
        (
            completion("{}", finish_reason="tool_calls"),
            "The model did not finish its structured response.",
        ),
    ],
)
@pytest.mark.anyio
async def test_generate_reports_unusable_responses(openai, response, message):
    openai.return_value.chat.completions.create.return_value = response

    with pytest.raises(LLMError) as exc:
        await LLMClient().generate([], RequirementAnalysis)

    assert str(exc.value) == message


def test_client_reports_all_missing_settings_before_constructing_sdk(openai, monkeypatch):
    monkeypatch.delenv("LLM_BASE_URL")
    monkeypatch.setenv("LLM_MODEL", " ")

    with pytest.raises(LLMError) as exc:
        LLMClient()

    assert str(exc.value) == "Missing required environment variables: LLM_BASE_URL, LLM_MODEL"
    openai.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "preflight.invalid/v1",
        "https://user:secret@example.org/v1",
        "http://localhost:99999",
        "http://[broken",
        "http://example.org/?key=secret",
    ],
)
def test_rejects_invalid_base_url_without_exposing_it(openai, monkeypatch, url):
    monkeypatch.setenv("LLM_BASE_URL", url)

    with pytest.raises(LLMError, match=r"^LLM_BASE_URL must") as error:
        LLMClient()

    assert url not in str(error.value)
    openai.assert_not_called()


@pytest.mark.anyio
async def test_provider_failure_is_sanitized(openai):
    openai.return_value.chat.completions.create.side_effect = APIConnectionError(
        message="private provider detail", request=Mock(headers={})
    )

    with pytest.raises(LLMError, match=r"^The LLM provider request failed\.$"):
        await LLMClient().complete([])


def test_client_rejects_control_characters_in_credentials(openai, monkeypatch):
    monkeypatch.setenv("LITELLM_MASTER_KEY", "first\nsecond")

    with pytest.raises(LLMError, match=r"^LITELLM_MASTER_KEY contains invalid characters\.$"):
        LLMClient()

    openai.assert_not_called()


@pytest.mark.anyio
async def test_complete_requests_auto_tool_selection(openai):
    create = openai.return_value.chat.completions.create
    create.return_value = completion("Finished")
    assert (await LLMClient().complete([], TOOLS)).content == "Finished"

    create.assert_awaited_once_with(
        model="test-model", messages=[], tools=TOOLS, tool_choice="auto"
    )


def function_call(call_id: str = "c1", arguments: object = "{}"):
    return SimpleNamespace(
        type="function",
        id=call_id,
        function=SimpleNamespace(name="read_file", arguments=arguments),
    )


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(choices=[None]),
        SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=ChatCompletionMessage.model_construct(content="Done"),
                    finish_reason="stop",
                )
            ]
        ),
        completion("Finished", tool_calls={}),
        completion(["private non-text content"]),
        completion(" \n"),
        completion("Finished", finish_reason="private provider data"),
        completion("Finished", tool_calls=[function_call()]),
        completion("Finished", finish_reason="tool_calls"),
        completion(None, finish_reason="tool_calls", tool_calls=[function_call("")]),
        completion(None, finish_reason="tool_calls", tool_calls=[function_call(arguments={})]),
        completion(
            None,
            finish_reason="tool_calls",
            tool_calls=[function_call(), function_call()],
        ),
        completion(
            None,
            finish_reason="tool_calls",
            tool_calls=[SimpleNamespace(type="custom")],
        ),
    ],
)
@pytest.mark.anyio
async def test_complete_rejects_malformed_turns(openai, response):
    openai.return_value.chat.completions.create.return_value = response

    with pytest.raises(LLMError, match=r"^The model"):
        await LLMClient().complete([], TOOLS)


@pytest.mark.anyio
async def test_complete_leaves_json_argument_validation_to_executor(openai):
    call = function_call(arguments="invalid json")
    openai.return_value.chat.completions.create.return_value = completion(
        None, finish_reason="tool_calls", tool_calls=[call]
    )

    assert (await LLMClient().complete([], TOOLS)).tool_calls == [call]
