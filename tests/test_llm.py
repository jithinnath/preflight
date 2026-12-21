import asyncio
import json
import os
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx2
import pytest
from openai import APIConnectionError, APIStatusError, AsyncOpenAI
from openai.types.chat import (
    ChatCompletionFunctionToolParam,
    ChatCompletionMessage,
    ChatCompletionMessageParam,
)

from preflight.agent.models import AgentStatus, RepositoryEvidenceStatus
from preflight.agent.runner import AgentRunner
from preflight.llm import LLMClient, LLMError, LLMRequestError
from preflight.models import AnalysisFailure, Requirement, RequirementAnalysis
from preflight.prompts import INVESTIGATION_PROMPT
from preflight.runtime import analyze_requirement
from preflight.tools.executor import ToolExecutor
from preflight.tools.registry import ToolRegistry
from preflight.tools.repository import RepositoryTools, register_repository_tools
from preflight.usage import estimate_prompt
from preflight.workflow import WorkflowOrchestrator
from preflight.workflow.models import ClarificationAnswer, SubmitAnswers, WorkflowState
from preflight.workflow.orchestrator import ManagedAnalyzer
from preflight.workflow.policy import ClarificationPolicy
from preflight.workflow.store import InMemoryWorkflowStore

TOOLS: list[ChatCompletionFunctionToolParam] = [
    {"type": "function", "function": {"name": "read_file"}}
]


@pytest.fixture(autouse=True)
def isolate_llm_settings(monkeypatch):
    for name in tuple(os.environ):
        if name.startswith("LLM_"):
            monkeypatch.delenv(name)


@pytest.fixture
def openai(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "https://preflight.invalid/v1")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "test-only-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    constructor = Mock()
    constructor.return_value.close = AsyncMock()
    constructor.return_value.chat.completions.create = AsyncMock()
    monkeypatch.setattr("preflight.llm.AsyncOpenAI", constructor)
    return constructor


def completion(content, *, finish_reason="stop", refusal=None, tool_calls=None):
    message = ChatCompletionMessage.model_construct(
        role="assistant", content=content, refusal=refusal, tool_calls=tool_calls
    )
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)])


def usage_events(caplog):
    return diagnostic_events(caplog, "llm.usage")


def diagnostic_events(caplog, name):
    return [
        payload
        for record in caplog.records
        if record.name == "preflight.diagnostics"
        and (payload := json.loads(record.message))["event"] == name
    ]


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
        max_retries=0,
        timeout=30.0,
    )
    create.assert_awaited_once_with(
        model="test-model",
        messages=messages,
        max_completion_tokens=4096,
        timeout=60.0,
        extra_body={"timeout": 55.0},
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

    with pytest.raises(LLMRequestError, match=r"^LLM request failed \(unavailable\)\.$"):
        await LLMClient().complete([])


def provider_error(status, *, retry_after=None, code=None):
    response = httpx2.Response(
        status,
        headers={"retry-after": retry_after} if retry_after is not None else {},
        request=httpx2.Request("POST", "https://preflight.invalid/v1/chat/completions"),
    )
    return APIStatusError("private provider detail", response=response, body={"code": code})


@pytest.mark.anyio
async def test_fallback_preserves_tool_and_schema_options(
    openai, monkeypatch, analysis_payload, caplog
):
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "preflight-fallback")
    # Adding then subtracting this clock value rounds both configured durations.
    monkeypatch.setattr(asyncio.get_running_loop(), "time", lambda: 46.1)
    caplog.set_level("INFO")
    create = openai.return_value.chat.completions.create
    tool_call = SimpleNamespace(
        type="function", id="read", function=SimpleNamespace(name="read_file", arguments="{}")
    )
    create.side_effect = [
        provider_error(503),
        completion(None, finish_reason="tool_calls", tool_calls=[tool_call]),
        provider_error(429, retry_after="0"),
        completion(json.dumps(analysis_payload)),
    ]
    llm = LLMClient()
    assert (await llm.complete([], TOOLS)).tool_calls
    assert (await llm.generate([], RequirementAnalysis)).model_dump() == analysis_payload
    calls = [entry.kwargs for entry in create.await_args_list]
    assert [entry.pop("model") for entry in calls] == ["test-model", "preflight-fallback"] * 2
    assert calls[0] == calls[1] and calls[2] == calls[3]
    assert (calls[0]["timeout"], calls[0]["extra_body"]) == (30.0, None)
    assert (calls[2]["timeout"], calls[2]["extra_body"]) == (60.0, {"timeout": 55.0})
    assert "tools" in calls[1] and "response_format" in calls[3]
    assert "llm.fallback_response" in caplog.text and "elapsed_ms" in caplog.text
    assert "private provider detail" not in caplog.text


@pytest.mark.parametrize("backup", [provider_error(401), completion("{}")])
@pytest.mark.anyio
async def test_failed_fallback_preserves_primary_error(openai, monkeypatch, backup):
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "preflight-fallback")
    create = openai.return_value.chat.completions.create
    create.side_effect = [provider_error(503), backup]
    with pytest.raises(LLMRequestError) as error:
        await LLMClient().generate([], RequirementAnalysis)
    assert error.value.category is AnalysisFailure.UNAVAILABLE
    assert error.value.__context__ is None
    assert create.await_count == 2


@pytest.mark.parametrize(
    ("status", "code", "retry_after", "category"),
    [
        (401, None, "0", AnalysisFailure.AUTHENTICATION),
        (402, None, "0", AnalysisFailure.QUOTA),
        (422, None, "0", AnalysisFailure.INVALID_REQUEST),
        (429, "insufficient_quota", "0", AnalysisFailure.QUOTA),
        (429, None, None, AnalysisFailure.RATE_LIMIT),
        (503, None, "60", AnalysisFailure.UNAVAILABLE),
    ],
)
@pytest.mark.anyio
async def test_fallback_skips_permanent_or_out_of_budget_errors(
    openai, monkeypatch, status, code, retry_after, category
):
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "preflight-fallback")
    create = openai.return_value.chat.completions.create
    create.side_effect = provider_error(status, retry_after=retry_after, code=code)
    with pytest.raises(LLMRequestError) as error:
        await LLMClient().complete([])
    assert error.value.category is category
    create.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize("header", ["2", "Thu, 01 Jan 1970 00:00:02 GMT"])
async def test_retry_after_and_per_analysis_fallback_limit(openai, monkeypatch, header):
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "preflight-fallback")
    monkeypatch.setenv("LLM_MAX_FALLBACK_ATTEMPTS", "1")
    monkeypatch.setattr("preflight.llm.time", lambda: 0.0)
    sleep = AsyncMock()
    monkeypatch.setattr("preflight.llm.asyncio.sleep", sleep)
    create = openai.return_value.chat.completions.create
    create.side_effect = [
        provider_error(429, retry_after=header),
        completion("ready"),
        provider_error(503),
    ]
    llm = LLMClient()
    assert (await llm.complete([])).content == "ready"
    sleep.assert_awaited_once_with(2.0)
    with pytest.raises(LLMRequestError):
        await llm.complete([])
    assert create.await_count == 3


@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.anyio
async def test_client_wall_timeout_and_cancellation(openai, monkeypatch, cancel, caplog):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    monkeypatch.setenv("LLM_REQUEST_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "preflight-fallback")
    entered = asyncio.Event()

    async def complete(*, model, **kwargs):
        if model == "test-model":
            entered.set()
            await asyncio.Future()
        return completion("ready")

    create = openai.return_value.chat.completions.create
    create.side_effect = complete
    task = asyncio.create_task(LLMClient().complete([]))
    await entered.wait()
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        create.assert_awaited_once()
    else:
        assert (await task).content == "ready"
        assert create.await_count == 2
    failed = usage_events(caplog)[0]
    assert failed["failure_category"] == ("cancelled" if cancel else "timeout")
    assert failed["estimated_completion_tokens"] == 4096
    assert Decimal(failed["estimated_cost_usd"]) > 0


@pytest.mark.anyio
async def test_finalization_wall_timeout_settles_primary_before_fallback(
    openai, monkeypatch, analysis_payload, caplog
):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    monkeypatch.setenv("LLM_FINALIZATION_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "alternate")
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "8192")
    response = completion(json.dumps(analysis_payload))
    response.usage = SimpleNamespace(prompt_tokens=600, completion_tokens=300, cost=0.001)

    async def finalize(*, model, **kwargs):
        if model == "test-model":
            await asyncio.Future()
        return response

    create = openai.return_value.chat.completions.create
    create.side_effect = finalize
    async with asyncio.timeout(5):
        result = await LLMClient().generate([], RequirementAnalysis)
    assert result.model_dump() == analysis_payload
    assert [call.kwargs["model"] for call in create.await_args_list] == ["test-model", "alternate"]
    for call in create.await_args_list:
        assert call.kwargs["timeout"] == 1
        assert call.kwargs["extra_body"] == {"timeout": 0.5}
        assert call.kwargs["max_completion_tokens"] == 8192
    [failed, recovered] = usage_events(caplog)
    assert failed["failure_category"] == "timeout"
    [attempt_failure] = diagnostic_events(caplog, "llm.attempt_failed")
    assert (attempt_failure["phase"], attempt_failure["timeout_source"]) == (
        "finalization",
        "wall_clock",
    )
    prompt = failed["estimated_prompt_tokens"]
    assert failed["estimated_completion_tokens"] == 8192
    assert (
        Decimal(failed["estimated_cost_usd"])
        == (Decimal(prompt) * Decimal("0.50") + 8192 * Decimal("2.00")) / 1_000_000
    )
    assert recovered["round_prompt_tokens"] == prompt + 600
    assert recovered["round_completion_tokens"] == 8192 + 300
    assert recovered["round_reported_cost_usd"] == "0.001"
    assert Decimal(failed["round_outstanding_cost_usd"]) == 0
    assert Decimal(recovered["round_outstanding_cost_usd"]) == 0
    assert (recovered["primary_requests"], recovered["fallback_requests"]) == (1, 1)


@pytest.mark.anyio
@pytest.mark.parametrize("retry_after", ["0", "2"])
async def test_finalization_respects_round_deadline(
    openai, monkeypatch, tmp_path, caplog, retry_after
):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    monkeypatch.setenv("LLM_ANALYSIS_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("LLM_MAX_PRIMARY_REQUESTS", "2")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "alternate")

    async def complete(*, model, timeout, extra_body, response_format=None, **kwargs):
        if response_format is None:
            assert timeout == 30 and extra_body is None
            return read_file_response("README.md")
        assert 0 < timeout < 1
        assert extra_body == {"timeout": timeout / 2}
        if model == "test-model":
            raise provider_error(504, retry_after=retry_after)
        await asyncio.Future()

    (tmp_path / "README.md").write_text("Synthetic evidence")
    create = openai.return_value.chat.completions.create
    create.side_effect = complete
    async with asyncio.timeout(5):
        with pytest.raises(LLMRequestError) as error:
            await analyze_requirement(
                Requirement(description="Read README.md"), RepositoryTools(tmp_path), 8
            )
    retries = retry_after == "0"
    expected = AnalysisFailure.ANALYSIS_TIMEOUT if retries else AnalysisFailure.TIMEOUT
    assert error.value.category is expected
    assert [call.kwargs["model"] for call in create.await_args_list] == (
        ["test-model", "test-model", "alternate"] if retries else ["test-model", "test-model"]
    )
    assert "response_format" in create.await_args_list[1].kwargs
    last = usage_events(caplog)[-1]
    assert last["primary_requests"] == 2
    assert last["fallback_requests"] == int(retries)
    assert last["round_outstanding_prompt_tokens"] == 0
    if retries:
        assert create.await_args.kwargs["timeout"] < create.await_args_list[1].kwargs["timeout"]
        assert last["failure_category"] == "cancelled"
        assert last["estimated_completion_tokens"] == 4096


@pytest.mark.parametrize("value", ["0", "121", "invalid"])
def test_finalization_timeout_rejects_invalid_configuration(openai, monkeypatch, value):
    monkeypatch.setenv("LLM_FINALIZATION_TIMEOUT_SECONDS", value)
    with pytest.raises(LLMError, match="LLM_FINALIZATION_TIMEOUT_SECONDS must be an integer"):
        LLMClient()
    openai.assert_not_called()


@pytest.mark.anyio
async def test_expired_round_does_not_dispatch_finalization(openai):
    llm = LLMClient(deadline=asyncio.get_running_loop().time() - 1)
    with pytest.raises(LLMRequestError) as error:
        await llm.generate([], RequirementAnalysis)
    assert error.value.category is AnalysisFailure.ANALYSIS_TIMEOUT
    openai.return_value.chat.completions.create.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize("header", ["invalid", "Thu, 01 Jan 1970 00:00:02"])
async def test_finalization_retries_gateway_timeout_with_invalid_retry_after(
    openai, monkeypatch, analysis_payload, caplog, header
):
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "alternate")
    sleep = AsyncMock()
    monkeypatch.setattr("preflight.llm.asyncio.sleep", sleep)
    create = openai.return_value.chat.completions.create
    create.side_effect = [
        provider_error(504, retry_after=header),
        completion(json.dumps(analysis_payload)),
    ]

    result = await LLMClient().generate([], RequirementAnalysis)

    assert result.model_dump() == analysis_payload
    sleep.assert_awaited_once_with(0)
    [failure] = diagnostic_events(caplog, "llm.attempt_failed")
    assert (failure["phase"], failure["timeout_source"], failure["http_status"]) == (
        "finalization",
        "gateway",
        504,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("shared_limit", ["fallback_requests", "completion_tokens"])
async def test_finalization_rechecks_shared_limits_after_retry_wait(
    openai, monkeypatch, analysis_payload, shared_limit
):
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "alternate")
    response = completion(json.dumps(analysis_payload))
    timeout_error = provider_error(504, retry_after="2")
    create = openai.return_value.chat.completions.create
    if shared_limit == "fallback_requests":
        monkeypatch.setenv("LLM_MAX_FALLBACK_ATTEMPTS", "1")
        create.side_effect = [timeout_error, provider_error(503), response]
        expected = AnalysisFailure.TIMEOUT
        models = ["test-model", "test-model", "alternate"]
    else:
        monkeypatch.setenv("LLM_MAX_ANALYSIS_COMPLETION_TOKENS", "8192")
        create.side_effect = [timeout_error, response]
        expected = AnalysisFailure.INFERENCE_BUDGET
        models = ["test-model", "test-model"]
    llm = LLMClient()

    async def wait(delay):
        if delay == 2:
            assert (await llm.generate([], RequirementAnalysis)).model_dump() == analysis_payload

    monkeypatch.setattr("preflight.llm.asyncio.sleep", wait)
    with pytest.raises(LLMRequestError) as error:
        await llm.generate([], RequirementAnalysis)
    assert error.value.category is expected
    assert [call.kwargs["model"] for call in create.await_args_list] == models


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
        model="test-model",
        messages=[],
        max_completion_tokens=4096,
        timeout=30.0,
        extra_body=None,
        tools=TOOLS,
        tool_choice="auto",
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


@pytest.mark.anyio
@pytest.mark.parametrize("fail_investigation", [False, True])
async def test_analysis_wire_history_and_round_usage(
    monkeypatch, tmp_path, caplog, analysis_payload, fail_investigation
):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    monkeypatch.setenv("LLM_BASE_URL", "https://preflight.invalid/v1")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "test-only-key")
    monkeypatch.setenv("LLM_MODEL", "preflight-default")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "preflight-fallback")
    (tmp_path / "README.md").write_text("private fixture evidence")
    sent = []

    def respond(request):
        body = json.loads(request.content)
        if "response_format" in body:
            assert body["timeout"] == 55.0
            assert request.extensions["timeout"]["read"] == 60.0
        else:
            assert "timeout" not in body
            assert request.extensions["timeout"]["read"] == 30.0
        sent.append(body)
        if len(sent) == (1 if fail_investigation else 3):
            return httpx2.Response(503, json={"error": {"message": "private provider error"}})
        if len(sent) == (2 if fail_investigation else 1):
            message = {
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"README.md"}'},
                        "provider_specific_fields": {"signature": "private signature"},
                    }
                ],
                "reasoning": "private reasoning",
                "reasoning_details": [{"signature": "private reasoning details"}],
                "provider_specific_fields": {"thinking_blocks": ["private thinking"]},
            }
            reason = "tool_calls"
        else:
            reason = "stop"
            message = {
                "content": json.dumps(analysis_payload) if "response_format" in body else "Ready."
            }
        usage = {
            "prompt_tokens": 20,
            "completion_tokens": 10,
            "total_tokens": 30,
            "prompt_tokens_details": {"cached_tokens": 3},
            "completion_tokens_details": {"reasoning_tokens": 4},
            "cost": 0.000019,
        }
        return httpx2.Response(
            200,
            json={
                "choices": [{"message": {"role": "assistant", **message}, "finish_reason": reason}],
                "usage": usage,
            },
        )

    def client(**kwargs):
        return AsyncOpenAI(
            **kwargs, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond))
        )

    monkeypatch.setattr("preflight.llm.AsyncOpenAI", client)
    result = await analyze_requirement(
        Requirement(description="private fixture requirement"), RepositoryTools(tmp_path), 2
    )
    assert result.analysis.model_dump() == analysis_payload
    assert result.repository_evidence_status is RepositoryEvidenceStatus.AVAILABLE
    assert result.investigation_status is AgentStatus.COMPLETED
    p, f = "preflight-default", "preflight-fallback"
    assert [body["model"] for body in sent] == (
        [p, f, p, p] if fail_investigation else [p, p, p, f]
    )
    for body in sent[2 if fail_investigation else 1 :]:
        assert body["messages"][2] == {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "c1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"README.md"}'},
                }
            ],
        }
        reply = body["messages"][3]
        assert reply["role"] == "tool" and reply["tool_call_id"] == "c1"
        assert "private fixture evidence" in reply["content"]
    assert sent[-1]["response_format"]["json_schema"]["strict"] is True
    records = usage_events(caplog)
    failed = next(record for record in records if record["failure_category"] == "unavailable")
    last = records[-1]
    assert (last["primary_requests"], last["fallback_requests"]) == (3, 1)
    assert last["round_prompt_tokens"] == failed["estimated_prompt_tokens"] + 60
    assert last["round_completion_tokens"] == failed["estimated_completion_tokens"] + 30
    assert last["round_reported_reasoning_tokens"] == 12
    assert last["round_reported_cached_prompt_tokens"] == 9
    assert Decimal(last["round_reported_cost_usd"]) == Decimal("0.000057")
    assert Decimal(last["round_estimated_cost_usd"]) == Decimal(failed["estimated_cost_usd"])
    assert "private" not in caplog.text


@pytest.mark.anyio
@pytest.mark.parametrize(
    "usage",
    [
        None,
        SimpleNamespace(prompt_tokens="12", completion_tokens=-1, cost=float("nan")),
        SimpleNamespace(prompt_tokens=True, completion_tokens=10.0, cost=-1),
        SimpleNamespace(prompt_tokens=0, completion_tokens=0, cost=0),
    ],
)
async def test_missing_or_invalid_usage_keeps_reservation(openai, caplog, usage):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    response = completion("Done")
    response.usage = usage
    openai.return_value.chat.completions.create.return_value = response

    await LLMClient().complete([])

    [record] = usage_events(caplog)
    assert record["prompt_tokens"] is record["completion_tokens"] is None
    assert record["estimated_prompt_tokens"] > 0
    assert record["estimated_completion_tokens"] == 4096
    assert record["reported_cost_usd"] is None
    assert Decimal(record["estimated_cost_usd"]) > 0


@pytest.mark.anyio
async def test_partial_usage_and_prices_are_reconciled_by_attempt(openai, monkeypatch, caplog):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "preflight-fallback")
    monkeypatch.setenv("LLM_FALLBACK_INPUT_USD_PER_MTOK", "4")
    monkeypatch.setenv("LLM_FALLBACK_OUTPUT_USD_PER_MTOK", "8")
    response = completion("Done")
    response.usage = SimpleNamespace(
        prompt_tokens=100,
        completion_tokens=200,
        prompt_tokens_details=SimpleNamespace(cached_tokens=20),
        completion_tokens_details=SimpleNamespace(reasoning_tokens=190),
        cost="not a number",
    )
    openai.return_value.chat.completions.create.side_effect = [provider_error(503), response]

    await LLMClient().complete([])

    first, fallback = usage_events(caplog)
    assert fallback["round_completion_tokens"] == 4096 + 200
    assert fallback["round_prompt_tokens"] == first["estimated_prompt_tokens"] + 100
    assert Decimal(fallback["estimated_cost_usd"]) == Decimal("0.002")
    assert Decimal(fallback["round_estimated_cost_usd"]) == Decimal(
        first["estimated_cost_usd"]
    ) + Decimal("0.002")
    assert fallback["reported_cost_usd"] is None


@pytest.mark.anyio
@pytest.mark.parametrize("setting", ["input", "cost", "completion"])
async def test_budget_refuses_additional_calls_and_clamps_completion(openai, monkeypatch, setting):
    response = completion("Done")
    response.usage = SimpleNamespace(prompt_tokens=600, completion_tokens=300, cost=0.0005)
    if setting == "input":
        monkeypatch.setenv("LLM_MAX_ANALYSIS_INPUT_TOKENS", "600")
        limit = 4096
    elif setting == "cost":
        monkeypatch.setenv("LLM_MAX_ANALYSIS_COST_USD", "0.001")
        monkeypatch.setenv("LLM_PRIMARY_INPUT_USD_PER_MTOK", "1")
        monkeypatch.setenv("LLM_PRIMARY_OUTPUT_USD_PER_MTOK", "1")
        limit = 737
    else:
        monkeypatch.setenv("LLM_MAX_ANALYSIS_COMPLETION_TOKENS", "500")
        limit = 500
    create = openai.return_value.chat.completions.create
    create.return_value = response
    llm = LLMClient()
    await llm.complete([])
    with pytest.raises(LLMRequestError) as error:
        await llm.complete([])
    assert error.value.category is AnalysisFailure.INFERENCE_BUDGET
    create.assert_awaited_once_with(
        model="test-model", messages=[], max_completion_tokens=limit, timeout=30.0, extra_body=None
    )


@pytest.mark.anyio
async def test_failed_attempt_can_exhaust_budget_before_fallback(openai, monkeypatch):
    monkeypatch.setenv("LLM_MAX_ANALYSIS_COMPLETION_TOKENS", "4096")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "preflight-fallback")
    create = openai.return_value.chat.completions.create
    create.side_effect = provider_error(503)

    with pytest.raises(LLMRequestError) as error:
        await LLMClient().complete([])
    assert error.value.category is AnalysisFailure.INFERENCE_BUDGET
    create.assert_awaited_once()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("setting", "limit", "category"),
    [
        ("LLM_MAX_ANALYSIS_INPUT_TOKENS", "4000", AnalysisFailure.INFERENCE_BUDGET),
        ("LLM_MAX_ANALYSIS_COMPLETION_TOKENS", "4096", AnalysisFailure.INFERENCE_BUDGET),
        ("LLM_MAX_ANALYSIS_COST_USD", "0.005", AnalysisFailure.INFERENCE_BUDGET),
        ("LLM_MAX_FALLBACK_ATTEMPTS", "0", AnalysisFailure.TIMEOUT),
    ],
)
async def test_finalization_timeout_can_preclude_fallback(
    openai, monkeypatch, caplog, setting, limit, category
):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "alternate")
    monkeypatch.setenv(setting, limit)
    create = openai.return_value.chat.completions.create
    create.side_effect = provider_error(504)
    messages: list[ChatCompletionMessageParam] = [{"role": "user", "content": "x" * 1200}]

    with pytest.raises(LLMRequestError) as error:
        await LLMClient().generate(messages, RequirementAnalysis)

    assert error.value.category is category
    create.assert_awaited_once()
    [usage] = usage_events(caplog)
    assert (usage["primary_requests"], usage["fallback_requests"]) == (1, 0)
    assert usage["failure_category"] == "timeout"
    assert usage["estimated_prompt_tokens"] > 2000
    assert usage["round_outstanding_prompt_tokens"] == 0


@pytest.mark.anyio
@pytest.mark.parametrize("phase", ["investigation", "finalization"])
async def test_budget_projects_tools_and_schema_before_dispatch(openai, monkeypatch, phase):
    monkeypatch.setenv("LLM_MAX_ANALYSIS_INPUT_TOKENS", "500")
    llm = LLMClient()
    with pytest.raises(LLMRequestError) as error:
        if phase == "investigation":
            await llm.complete(
                [],
                [{"type": "function", "function": {"name": "read", "description": "é" * 100}}],
            )
        else:
            await llm.generate([], RequirementAnalysis)

    assert error.value.category is AnalysisFailure.INFERENCE_BUDGET
    openai.return_value.chat.completions.create.assert_not_awaited()


@pytest.mark.anyio
async def test_budget_truncation_has_explicit_failure_category(openai, monkeypatch):
    monkeypatch.setenv("LLM_MAX_ANALYSIS_COMPLETION_TOKENS", "300")
    create = openai.return_value.chat.completions.create
    create.return_value = completion("Partial", finish_reason="length")

    with pytest.raises(LLMRequestError) as error:
        await LLMClient().generate([], RequirementAnalysis)
    assert error.value.category is AnalysisFailure.INFERENCE_BUDGET
    assert create.await_args.kwargs["max_completion_tokens"] == 300


def read_file_response(*paths, turn=1):
    return completion(
        None,
        finish_reason="tool_calls",
        tool_calls=[
            function_call(f"read-{turn}-{index}", json.dumps({"path": path}))
            for index, path in enumerate(paths)
        ],
    )


def growing_repository(path):
    for index in range(13):
        (path / f"part{index}.py").write_text(
            "# private fixture evidence\n" + "value = 123456789  # fixture line\n" * 305
        )
    return RepositoryTools(path)


def growing_response(turn):
    response = read_file_response(f"part{turn - 1}.py", turn=turn)
    prompt = 45_517 if turn == 13 else 10_404 + 2927 * (turn - 1) + (5 if turn == 12 else 0)
    response.usage = SimpleNamespace(
        prompt_tokens=prompt,
        completion_tokens=390 if turn == 13 else 381,
        prompt_tokens_details=SimpleNamespace(
            cached_tokens=prompt - (3540 if turn == 13 else 3537)
        ),
        cost=0.00067332 if turn == 13 else 0.0006,
    )
    return response


@pytest.mark.anyio
async def test_reproduces_input_rejection_after_thirteen_growing_turns(
    openai, monkeypatch, tmp_path, caplog
):
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "8192")
    caplog.set_level("INFO", logger="preflight.diagnostics")
    registry = ToolRegistry()
    register_repository_tools(registry, growing_repository(tmp_path))
    create = openai.return_value.chat.completions.create
    create.side_effect = [growing_response(turn) for turn in range(1, 14)]
    agent = AgentRunner(LLMClient(), registry, ToolExecutor(registry), max_iterations=15)

    # Exercise the unprotected investigation path to reproduce the old behavior.
    with pytest.raises(LLMRequestError) as error:
        await agent.run(
            [
                {"role": "system", "content": INVESTIGATION_PROMPT},
                {"role": "user", "content": "Inspect the private fixture requirement."},
            ]
        )

    assert error.value.category is AnalysisFailure.INFERENCE_BUDGET
    assert create.await_count == 13
    assert create.await_args.kwargs["max_completion_tokens"] == 8192
    last = usage_events(caplog)[-1]
    assert last["prompt_tokens"] == 45_517
    assert last["round_prompt_tokens"] == 363_552
    assert last["round_completion_tokens"] == 4962
    assert last["round_reported_cached_prompt_tokens"] == 317_568
    assert Decimal(last["round_reported_cost_usd"]) == Decimal("0.00787332")
    assert Decimal(last["round_estimated_cost_usd"]) == 0
    assert last["fallback_requests"] == 0
    [rejection] = diagnostic_events(caplog, "llm.budget_exhausted")
    assert rejection["phase"] == "investigation"
    assert rejection["dimension"] == "input_tokens"
    assert rejection["consumed"] == rejection["reported"] == 363_552
    assert rejection["estimated"] == rejection["outstanding_reservation"] == 0
    assert rejection["finalization_reservation"] == 0
    assert rejection["limit"] == 500_000
    assert rejection["requested_reservation"] > 136_448
    assert "private" not in caplog.text


@pytest.mark.anyio
async def test_budget_limited_managed_workflow_preserves_blockers_and_resumes_with_fresh_budget(
    openai, monkeypatch, tmp_path, caplog, analysis_payload, managed_context_for
):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", "8192")
    repository = growing_repository(tmp_path)
    create = openai.return_value.chat.completions.create
    investigation_calls = 0

    def respond(*, messages, **options):
        nonlocal investigation_calls
        resumed = any("30 minutes" in (message.get("content") or "") for message in messages)
        if "response_format" in options:
            payload = analysis_payload | ({"clarification_questions": []} if resumed else {})
            response = completion(json.dumps(payload))
            response.usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=300, cost=0.001)
            return response
        if resumed:
            return read_file_response("part0.py")
        investigation_calls += 1
        return growing_response(investigation_calls)

    async def analyze(requirement):
        return await analyze_requirement(
            requirement, repository, max_iterations=1 if requirement.clarification_context else 15
        )

    create.side_effect = respond
    store = InMemoryWorkflowStore()
    workflow = WorkflowOrchestrator(analyze=analyze, store=store, policy=ClarificationPolicy())
    context = managed_context_for("owner")
    managed = ManagedAnalyzer(context.repository, analyze)
    parked = await workflow.start(
        "owner",
        "Inspect the private fixture requirement.",
        managed_context=context,
        managed_analyzer=managed,
    )
    assert parked.state is WorkflowState.AWAITING_ANSWERS
    assert 0 < investigation_calls < 13
    assert openai.call_count == 1
    first_finalization = create.await_args.kwargs
    assert first_finalization["max_completion_tokens"] == 8192
    assert "tools" not in first_finalization
    messages = first_finalization["messages"]
    assert sum(message["role"] == "tool" for message in messages) == investigation_calls
    assert "budget_exhausted" in messages[-1]["content"]
    assert "private fixture evidence" in messages[-2]["content"]
    result = parked.rounds[0].analysis
    assert result.investigation_status is AgentStatus.BUDGET_EXHAUSTED
    assert result.investigation_iterations == investigation_calls
    assert result.repository_evidence_status is RepositoryEvidenceStatus.AVAILABLE
    assert result.analysis.summary.startswith("Provisional analysis.")
    assert [question.id for question in parked.rounds[0].questions] == ["reset-link-expiry"]
    [rejection] = diagnostic_events(caplog, "llm.budget_exhausted")
    assert rejection["phase"] == "investigation"
    assert rejection["dimension"] == "input_tokens"
    assert rejection["finalization_reservation"] > 0
    assert (
        rejection["consumed"]
        + rejection["finalization_reservation"]
        + rejection["requested_reservation"]
        > rejection["limit"]
    )

    done = await workflow.resume(
        "owner",
        parked.id,
        expected_version=parked.version,
        managed_analyzer=managed,
        submission=SubmitAnswers(1, (ClarificationAnswer("reset-link-expiry", "30 minutes"),)),
    )

    assert done.id == parked.id
    assert done.state is WorkflowState.COMPLETED
    assert done.final_result is not None
    assert not done.final_result.analysis.blocking_questions
    assert openai.call_count == 2
    last_two = usage_events(caplog)[-2:]
    assert [record["primary_requests"] for record in last_two] == [1, 2]
    assert "30 minutes" in create.await_args.kwargs["messages"][2]["content"]
    assert "private" not in caplog.text


@pytest.mark.anyio
async def test_oversized_tool_reply_keeps_earlier_evidence_in_the_same_turn(
    openai, monkeypatch, tmp_path, analysis_payload, caplog
):
    monkeypatch.setenv("LLM_MAX_ANALYSIS_INPUT_TOKENS", "20000")
    (tmp_path / "README.md").write_text("First repository finding")
    (tmp_path / "large.py").write_text("#" * 40_000)
    create = openai.return_value.chat.completions.create
    create.side_effect = [
        read_file_response("README.md", "large.py", "skipped.py"),
        completion(json.dumps(analysis_payload)),
    ]
    trace = []

    result = await analyze_requirement(
        Requirement(description="Inspect files."), RepositoryTools(tmp_path), 5, trace=trace.append
    )

    assert result.investigation_status is AgentStatus.BUDGET_EXHAUSTED
    assert result.repository_evidence_status is RepositoryEvidenceStatus.AVAILABLE
    assert result.investigation_iterations == 1
    assert len(trace) == 2
    assert create.await_count == 2
    assistant, reply, _ = create.await_args.kwargs["messages"][2:]
    assert [call["id"] for call in assistant["tool_calls"]] == [reply["tool_call_id"]]
    assert "First repository finding" in reply["content"]
    [rejection] = diagnostic_events(caplog, "llm.budget_exhausted")
    assert rejection["operation"] == "projection"
    assert rejection["dimension"] == "input_tokens"


@pytest.mark.anyio
@pytest.mark.parametrize("after_investigation", [False, True])
async def test_unfundable_finalization_fails_workflow_safely(
    openai, monkeypatch, tmp_path, caplog, after_investigation
):
    monkeypatch.setenv("LLM_MAX_ANALYSIS_INPUT_TOKENS", "20000" if after_investigation else "500")
    create = openai.return_value.chat.completions.create
    response = completion("No tool evidence.")
    response.usage = SimpleNamespace(prompt_tokens=19_999, completion_tokens=380, cost=0)
    create.return_value = response

    async def analyze(requirement):
        return await analyze_requirement(requirement, RepositoryTools(tmp_path), 5)

    workflow = WorkflowOrchestrator(
        analyze=analyze, store=InMemoryWorkflowStore(), policy=ClarificationPolicy()
    )
    failed = await workflow.start("owner", "Private fixture requirement.")

    assert failed.state is WorkflowState.FAILED
    assert failed.failure_category is AnalysisFailure.INFERENCE_BUDGET
    assert failed.final_result is None
    assert not failed.rounds
    assert create.await_count == int(after_investigation)
    rejections = diagnostic_events(caplog, "llm.budget_exhausted")
    assert {rejection["phase"] for rejection in rejections} == {"finalization"}
    assert {rejection["dimension"] for rejection in rejections} == {"input_tokens"}
    assert "Private fixture requirement" not in caplog.text


@pytest.mark.anyio
async def test_utf8_budget_avoids_ascii_escape_cost_inflation(openai, monkeypatch):
    monkeypatch.setenv("LLM_PRIMARY_INPUT_USD_PER_MTOK", "1")
    monkeypatch.setenv("LLM_PRIMARY_OUTPUT_USD_PER_MTOK", "1")
    monkeypatch.setenv("LLM_MAX_ANALYSIS_COST_USD", "0.001")
    create = openai.return_value.chat.completions.create
    create.return_value = completion("Done")
    messages: list[ChatCompletionMessageParam] = [{"role": "user", "content": "é" * 140}]

    await LLMClient().complete(messages)

    expected_prompt = (
        256
        + 16
        + len(json.dumps((messages, {}), ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    )
    legacy_prompt = 256 + 16 + len(json.dumps((messages, {}), separators=(",", ":")))
    assert legacy_prompt + 256 > 1000
    assert create.await_args.kwargs["max_completion_tokens"] == 1000 - expected_prompt


@pytest.mark.anyio
async def test_rejected_fallback_does_not_use_attempt_allowance(openai, monkeypatch, caplog):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "alternate")
    monkeypatch.setenv("LLM_MAX_FALLBACK_ATTEMPTS", "1")
    messages: list[ChatCompletionMessageParam] = [{"role": "user", "content": "x" * 350}]
    long_prompt = estimate_prompt(messages, {})
    short_prompt = estimate_prompt([], {})
    monkeypatch.setenv("LLM_MAX_ANALYSIS_INPUT_TOKENS", str(long_prompt + 2 * short_prompt))
    create = openai.return_value.chat.completions.create
    create.side_effect = [provider_error(503), provider_error(503), completion("Recovered")]

    llm = LLMClient()
    with pytest.raises(LLMRequestError) as error:
        await llm.complete(messages)
    assert error.value.category is AnalysisFailure.INFERENCE_BUDGET

    # The same round has enough budget for two shorter attempts.
    assert (await llm.complete([])).content == "Recovered"
    assert [call.kwargs["model"] for call in create.await_args_list] == [
        "test-model",
        "test-model",
        "alternate",
    ]
    rejection = diagnostic_events(caplog, "llm.budget_exhausted")[-1]
    assert rejection["fallback"] is True
    assert rejection["reported"] == rejection["outstanding_reservation"] == 0
    assert rejection["estimated"] == long_prompt
    last = usage_events(caplog)[-1]
    assert last["fallback_requests"] == 1
    assert last["round_outstanding_prompt_tokens"] == 0
    assert last["round_estimated_prompt_tokens"] == long_prompt + 2 * short_prompt


@pytest.mark.anyio
@pytest.mark.parametrize(("max_output", "finalization_timeout"), [(4096, 60), (16_384, 90)])
async def test_investigation_fallback_cannot_spend_reserved_finalization_output(
    openai, monkeypatch, tmp_path, caplog, analysis_payload, max_output, finalization_timeout
):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    monkeypatch.setenv("LLM_FALLBACK_MODEL", "alternate")
    monkeypatch.setenv("LLM_MAX_OUTPUT_TOKENS", str(max_output))
    monkeypatch.setenv("LLM_MAX_ANALYSIS_COMPLETION_TOKENS", str(2 * max_output))
    monkeypatch.setenv("LLM_FINALIZATION_TIMEOUT_SECONDS", str(finalization_timeout))
    monkeypatch.setenv("LLM_ANALYSIS_TIMEOUT_SECONDS", "240")
    create = openai.return_value.chat.completions.create
    create.side_effect = [provider_error(503), completion(json.dumps(analysis_payload))]

    result = await analyze_requirement(
        Requirement(description="Inspect the repository."), RepositoryTools(tmp_path), 5
    )

    assert result.investigation_status is AgentStatus.BUDGET_EXHAUSTED
    assert result.repository_evidence_status is RepositoryEvidenceStatus.UNAVAILABLE
    assert result.analysis.blocking_questions
    assert [call.kwargs["model"] for call in create.await_args_list] == ["test-model"] * 2
    assert [call.kwargs["max_completion_tokens"] for call in create.await_args_list] == [
        max_output
    ] * 2
    investigation, finalization = (call.kwargs for call in create.await_args_list)
    assert investigation["timeout"] == 30
    assert investigation["extra_body"] is None
    assert finalization["timeout"] == finalization_timeout
    assert finalization["extra_body"] == {"timeout": finalization_timeout - 5}
    assert "response_format" in finalization
    [rejection] = diagnostic_events(caplog, "llm.budget_exhausted")
    assert rejection["phase"] == "investigation"
    assert rejection["dimension"] == "completion_tokens"
    assert rejection["fallback"] is True
    assert rejection["estimated"] == max_output
    assert rejection["outstanding_reservation"] == 0
    assert rejection["finalization_reservation"] == max_output
    assert rejection["requested_reservation"] == 256
    assert usage_events(caplog)[-1]["fallback_requests"] == 0


@pytest.mark.anyio
async def test_investigation_cannot_spend_reserved_finalization_cost(
    openai, monkeypatch, tmp_path, caplog, analysis_payload
):
    monkeypatch.setenv("LLM_MAX_ANALYSIS_COST_USD", "0.01")
    create = openai.return_value.chat.completions.create
    create.return_value = completion(json.dumps(analysis_payload))

    result = await analyze_requirement(
        Requirement(description="Inspect the repository."), RepositoryTools(tmp_path), 5
    )

    assert result.investigation_status is AgentStatus.BUDGET_EXHAUSTED
    assert result.investigation_iterations == 0
    create.assert_awaited_once()
    assert "response_format" in create.await_args.kwargs
    [rejection] = diagnostic_events(caplog, "llm.budget_exhausted")
    assert rejection["phase"] == "investigation"
    assert rejection["dimension"] == "cost_usd"
    assert Decimal(rejection["reported"]) == Decimal(rejection["estimated"]) == 0
    assert Decimal(rejection["finalization_reservation"]) + Decimal(
        rejection["requested_reservation"]
    ) > Decimal(rejection["limit"])


@pytest.mark.anyio
async def test_budget_diagnostics_separate_pending_from_settled_usage(openai, monkeypatch, caplog):
    caplog.set_level("INFO", logger="preflight.diagnostics")
    monkeypatch.setenv("LLM_MAX_ANALYSIS_INPUT_TOKENS", "500")
    entered = asyncio.Event()

    async def blocked(**kwargs):
        entered.set()
        await asyncio.Future()

    create = openai.return_value.chat.completions.create
    create.side_effect = blocked
    llm = LLMClient()
    pending = asyncio.create_task(llm.complete([]))
    try:
        async with asyncio.timeout(5):
            await entered.wait()
            with pytest.raises(LLMRequestError) as error:
                await llm.complete([])
        assert error.value.category is AnalysisFailure.INFERENCE_BUDGET
        [rejection] = diagnostic_events(caplog, "llm.budget_exhausted")
        assert rejection["reported"] == rejection["estimated"] == rejection["consumed"] == 0
        assert rejection["outstanding_reservation"] == rejection["requested_reservation"] == 263
    finally:
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    [settled] = usage_events(caplog)
    assert settled["round_outstanding_prompt_tokens"] == 0
    assert settled["round_estimated_prompt_tokens"] == 263
