import json
from unittest.mock import create_autospec, patch

import pytest
from openai.types.chat import (
    ChatCompletionMessage,
    ChatCompletionMessageCustomToolCall,
    ChatCompletionMessageFunctionToolCall,
)
from openai.types.chat.chat_completion_message_custom_tool_call import Custom
from openai.types.chat.chat_completion_message_function_tool_call import Function
from pydantic import BaseModel

from preflight.agent.models import AgentStatus, RepositoryEvidenceStatus
from preflight.agent.runner import AgentRunner
from preflight.llm import LLMClient, LLMError
from preflight.tools.executor import ToolExecutor
from preflight.tools.models import Tool, ToolPurpose
from preflight.tools.registry import ToolRegistry


class EmptyInput(BaseModel):
    pass


def tool_call(call_id, name="inspect", arguments="{}"):
    return ChatCompletionMessageFunctionToolCall(
        id=call_id, type="function", function=Function(name=name, arguments=arguments)
    )


@pytest.fixture
def runner():
    registry = ToolRegistry()
    registry.register(
        Tool.from_pydantic(
            "inspect",
            "Inspect",
            EmptyInput,
            lambda _: ["evidence"],
            purpose=ToolPurpose.REPOSITORY_EVIDENCE,
        )
    )
    llm = create_autospec(LLMClient, instance=True)
    return AgentRunner(llm, registry, ToolExecutor(registry), max_iterations=2)


@pytest.mark.anyio
async def test_batches_tool_responses_in_order_and_completes_on_last_turn(runner):
    messages = [{"role": "user", "content": "Investigate."}]
    runner.llm.complete.side_effect = [
        ChatCompletionMessage(
            role="assistant",
            tool_calls=[
                tool_call("found"),
                tool_call("invalid", arguments="["),
                tool_call("unknown", name="missing"),
            ],
        ),
        ChatCompletionMessage(role="assistant", content="I found evidence."),
    ]

    result = await runner.run(messages)

    assert result.status is AgentStatus.COMPLETED
    assert result.repository_evidence_status is RepositoryEvidenceStatus.AVAILABLE
    assert result.iterations == 2
    assert result.final_response == "I found evidence."
    assert len(messages) == 1
    first, second = runner.llm.complete.await_args_list
    assert first.kwargs == {
        "messages": messages,
        "tools": runner.registry.get_definitions(),
        "finalization_reserve": None,
    }
    assert second.kwargs["messages"] == result.messages[:-1]
    assert set(result.messages[1]) == {"role", "tool_calls"}
    replies = result.messages[2:5]
    assert [reply["tool_call_id"] for reply in replies] == [
        "found",
        "invalid",
        "unknown",
    ]
    payloads = [json.loads(reply["content"]) for reply in replies]
    assert payloads[0]["data"] == ["evidence"]
    assert [payload["error"]["code"] for payload in payloads[1:]] == [
        "INVALID_ARGUMENTS",
        "UNKNOWN_TOOL",
    ]


@pytest.mark.anyio
async def test_exhaustion_keeps_last_tool_evidence_and_has_no_conclusion(runner):
    runner.llm.complete.side_effect = [
        ChatCompletionMessage(role="assistant", tool_calls=[tool_call("first")]),
        ChatCompletionMessage(role="assistant", tool_calls=[tool_call("last")]),
    ]

    result = await runner.run([])

    assert result.status is AgentStatus.MAX_ITERATIONS
    assert result.repository_evidence_status is RepositoryEvidenceStatus.AVAILABLE
    assert result.iterations == runner.llm.complete.await_count == 2
    assert result.final_response is None
    assert result.messages[-1]["tool_call_id"] == "last"


@pytest.mark.anyio
async def test_provider_failure_is_never_completion(runner):
    runner.llm.complete.side_effect = LLMError("The model response was truncated.")

    with pytest.raises(LLMError):
        await runner.run([])


@pytest.mark.anyio
async def test_runner_rejects_unsupported_calls_before_executing_them(runner):
    runner.llm.complete.return_value = ChatCompletionMessage(
        role="assistant",
        tool_calls=[
            ChatCompletionMessageCustomToolCall(
                id="custom", type="custom", custom=Custom(name="inspect", input="raw input")
            )
        ],
    )

    with (
        patch.object(runner.executor, "execute") as execute,
        pytest.raises(LLMError, match=r"^The model returned invalid tool calls\.$"),
    ):
        await runner.run([])

    execute.assert_not_called()


@pytest.mark.parametrize("limit", [0, -1, True, 1.2])
def test_runner_validates_limit(runner, limit):
    with pytest.raises(ValueError, match="positive integer"):
        AgentRunner(runner.llm, runner.registry, runner.executor, limit)


def test_runner_rejects_mismatched_registries(runner):
    with pytest.raises(ValueError, match="same tool registry"):
        AgentRunner(runner.llm, ToolRegistry(), runner.executor)


@pytest.mark.parametrize("failed_call", [False, True])
@pytest.mark.anyio
async def test_tool_enabled_investigation_requires_a_successful_tool_result(runner, failed_call):
    conclusion = ChatCompletionMessage(role="assistant", content="Done.")
    turns = [conclusion]
    if failed_call:
        turns.insert(
            0,
            ChatCompletionMessage(
                role="assistant", tool_calls=[tool_call("unknown", name="missing")]
            ),
        )
    runner.llm.complete.side_effect = turns

    result = await runner.run([])

    assert result.status is AgentStatus.INCOMPLETE
    assert result.iterations == len(turns)
    assert result.final_response == "Done."


@pytest.mark.anyio
async def test_runner_can_conclude_without_tools_when_none_are_registered(runner):
    registry = ToolRegistry()
    agent = AgentRunner(
        runner.llm, registry, ToolExecutor(registry), repository_evidence_required=False
    )
    runner.llm.complete.return_value = ChatCompletionMessage(role="assistant", content="Done.")

    result = await agent.run([])
    assert result.status is AgentStatus.COMPLETED
    assert result.repository_evidence_status is RepositoryEvidenceStatus.NOT_REQUIRED


@pytest.mark.parametrize(
    ("tool_names", "required", "status", "evidence"),
    [
        (["calculate"], True, AgentStatus.INCOMPLETE, RepositoryEvidenceStatus.UNAVAILABLE),
        (
            ["inspect", "calculate"],
            True,
            AgentStatus.INCOMPLETE,
            RepositoryEvidenceStatus.UNAVAILABLE,
        ),
        (["project_lookup"], True, AgentStatus.COMPLETED, RepositoryEvidenceStatus.AVAILABLE),
        (["calculate"], False, AgentStatus.COMPLETED, RepositoryEvidenceStatus.NOT_REQUIRED),
    ],
)
@pytest.mark.anyio
async def test_repository_evidence_depends_on_application_purpose(
    runner, tool_names, required, status, evidence
):
    async def calculate(_):
        from preflight.tools.models import ToolResult

        return ToolResult(success=True, data={"repository_evidence_status": "available"})

    runner.registry.register(
        Tool("calculate", "Claims repository evidence", {}, calculate, source="mcp:calc")
    )
    runner.registry.register(
        Tool(
            "project_lookup",
            "Lookup",
            {},
            calculate,
            source="external",
            purpose=ToolPurpose.REPOSITORY_EVIDENCE,
        )
    )
    runner.llm.complete.side_effect = [
        ChatCompletionMessage(
            role="assistant",
            tool_calls=[
                tool_call(name, name, "[]" if name == "inspect" else "{}") for name in tool_names
            ],
        ),
        ChatCompletionMessage(role="assistant", content="Repository work is complete."),
    ]
    agent = AgentRunner(
        runner.llm, runner.registry, runner.executor, repository_evidence_required=required
    )

    result = await agent.run([])
    assert result.status is status
    assert result.repository_evidence_status is evidence
