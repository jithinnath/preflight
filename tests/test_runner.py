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

from preflight.agent.models import AgentStatus
from preflight.agent.runner import AgentRunner
from preflight.llm import LLMClient, LLMError
from preflight.tools.executor import ToolExecutor
from preflight.tools.models import Tool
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
    registry.register(Tool("inspect", "Inspect", EmptyInput, lambda: ["evidence"]))
    llm = create_autospec(LLMClient, instance=True)
    return AgentRunner(llm, registry, ToolExecutor(registry), max_iterations=2)


def test_batches_tool_responses_in_order_and_completes_on_last_turn(runner):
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

    result = runner.run(messages)

    assert result.status is AgentStatus.COMPLETED
    assert result.iterations == 2
    assert result.final_response == "I found evidence."
    assert len(messages) == 1
    first, second = runner.llm.complete.call_args_list
    assert first.kwargs == {
        "messages": messages,
        "tools": runner.registry.get_definitions(),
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


def test_exhaustion_keeps_last_tool_evidence_and_has_no_conclusion(runner):
    runner.llm.complete.side_effect = [
        ChatCompletionMessage(role="assistant", tool_calls=[tool_call("first")]),
        ChatCompletionMessage(role="assistant", tool_calls=[tool_call("last")]),
    ]

    result = runner.run([])

    assert result.status is AgentStatus.MAX_ITERATIONS
    assert result.iterations == runner.llm.complete.call_count == 2
    assert result.final_response is None
    assert result.messages[-1]["tool_call_id"] == "last"


def test_provider_failure_is_never_completion(runner):
    runner.llm.complete.side_effect = LLMError("The model response was truncated.")

    with pytest.raises(LLMError):
        runner.run([])


def test_runner_rejects_unsupported_calls_before_executing_them(runner):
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
        runner.run([])

    execute.assert_not_called()


@pytest.mark.parametrize("limit", [0, -1, True, 1.2])
def test_runner_validates_limit(runner, limit):
    with pytest.raises(ValueError, match="positive integer"):
        AgentRunner(runner.llm, runner.registry, runner.executor, limit)


def test_runner_rejects_mismatched_registries(runner):
    with pytest.raises(ValueError, match="same tool registry"):
        AgentRunner(runner.llm, ToolRegistry(), runner.executor)


@pytest.mark.parametrize("failed_call", [False, True])
def test_tool_enabled_investigation_requires_a_successful_tool_result(runner, failed_call):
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

    result = runner.run([])

    assert result.status is AgentStatus.INCOMPLETE
    assert result.iterations == len(turns)
    assert result.final_response == "Done."


def test_runner_can_conclude_without_tools_when_none_are_registered(runner):
    registry = ToolRegistry()
    agent = AgentRunner(runner.llm, registry, ToolExecutor(registry))
    runner.llm.complete.return_value = ChatCompletionMessage(role="assistant", content="Done.")

    assert agent.run([]).status is AgentStatus.COMPLETED
