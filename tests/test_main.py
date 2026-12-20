import asyncio
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from openai.types.chat import (
    ChatCompletionMessage,
    ChatCompletionMessageFunctionToolCall,
)
from openai.types.chat.chat_completion_message_function_tool_call import Function

from preflight.llm import LLMError
from preflight.main import main
from preflight.models import RequirementAnalysis


@pytest.fixture
def cli(monkeypatch, tmp_path):
    startup = Mock()
    monkeypatch.setattr("preflight.main.load_dotenv", startup.load_dotenv)
    monkeypatch.setattr("preflight.runtime.LLMClient", startup.client)
    monkeypatch.setattr("sys.stdin", io.StringIO("Allow password resets.\nUse email.\n"))
    monkeypatch.chdir(tmp_path)
    startup.client.return_value.aclose = AsyncMock()
    startup.client.return_value.complete = AsyncMock()
    startup.client.return_value.generate = AsyncMock()
    startup.client.return_value.complete.return_value = ChatCompletionMessage(
        role="assistant", content="Investigation complete."
    )
    return startup


def test_cli_loads_dotenv_and_prints_analysis(cli, analysis_payload, capsys):
    cli.client.return_value.generate.return_value = RequirementAnalysis.model_validate(
        analysis_payload
    )

    assert main([]) == 0

    cli.client.return_value.aclose.assert_awaited_once()
    assert cli.mock_calls[0] == call.load_dotenv()
    messages = cli.client.return_value.complete.call_args.kwargs["messages"]
    assert messages[1]["content"] == "Allow password resets.\nUse email.\n"
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "investigation_status": "incomplete",
        "investigation_iterations": 1,
        "repository_evidence_status": "unavailable",
        "analysis": analysis_payload,
    }
    assert captured.err == ""


@pytest.mark.parametrize("limit", ["cli", "primary_request_budget"])
def test_cli_uses_selected_repo_and_finalizes_at_limit(
    cli, analysis_payload, tmp_path, capsys, monkeypatch, limit
):
    repo = tmp_path / "selected"
    repo.mkdir()
    (repo / "evidence.py").touch()
    client = cli.client.return_value
    client.complete.return_value = ChatCompletionMessage(
        role="assistant",
        tool_calls=[
            ChatCompletionMessageFunctionToolCall(
                id="list",
                type="function",
                function=Function(name="list_files", arguments='{"directory":"."}'),
            )
        ],
    )
    client.generate.return_value = RequirementAnalysis.model_validate(analysis_payload)

    if limit == "primary_request_budget":
        monkeypatch.setenv("LLM_MAX_PRIMARY_REQUESTS", "2")
    assert main(["--repo", str(repo), "--max-iterations", "1" if limit == "cli" else "15"]) == 0

    client.complete.assert_awaited_once()
    messages = client.generate.call_args.args[0]
    assert json.loads(messages[-2]["content"])["data"] == ["evidence.py"]
    result = json.loads(capsys.readouterr().out)
    assert result["investigation_status"] == "max_iterations"
    assert result["investigation_iterations"] == 1
    assert result["repository_evidence_status"] == "available"


def test_cli_analysis_deadline_closes_the_model_client(cli, monkeypatch, capsys):
    monkeypatch.setenv("LLM_ANALYSIS_TIMEOUT_SECONDS", "1")
    client = cli.client.return_value

    async def blocked(*args, **kwargs):
        await asyncio.Future()

    client.complete.side_effect = blocked
    client.generate.side_effect = blocked
    assert main([]) == 1
    client.aclose.assert_awaited_once()
    client.generate.assert_awaited_once()
    assert capsys.readouterr().err == "Error: LLM request failed (analysis_timeout).\n"


def test_cli_rejects_blank_input_without_calling_provider(cli, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", io.StringIO(" \t"))

    assert main([]) == 1

    cli.client.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Error: Enter a non-blank requirement.\n"


def test_cli_reports_missing_configuration(cli, capsys):
    cli.client.side_effect = LLMError("Missing required environment variables: LLM_MODEL")

    assert main([]) == 1

    assert capsys.readouterr().err == "Error: Missing required environment variables: LLM_MODEL\n"


def test_cli_reports_interactive_end_of_input(cli, monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)

    def end_of_input():
        raise EOFError

    monkeypatch.setattr("builtins.input", end_of_input)
    assert main([]) == 1

    cli.client.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.endswith("Error: No requirement was provided.\n")


@pytest.mark.parametrize(
    ("failure", "status", "message"),
    [
        (
            OSError("private input failure"),
            1,
            "Error: Could not read local input or configuration.",
        ),
        (KeyboardInterrupt(), 130, "\nError: Interrupted."),
    ],
)
def test_cli_reports_input_failures_without_invoking_the_provider(
    cli, monkeypatch, capsys, failure, status, message
):
    def fail_read():
        raise failure

    monkeypatch.setattr("sys.stdin.read", fail_read)

    assert main([]) == status
    cli.client.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"{message}\n"


def test_cli_rejects_invalid_root_without_printing_it(cli, capsys):
    assert main(["--repo", "private-missing-directory"]) == 1

    cli.client.assert_not_called()
    assert capsys.readouterr().err == "Error: Invalid repository directory.\n"


def test_cli_rejects_nonpositive_iteration_limit(cli, capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--max-iterations", "0"])

    assert exc.value.code == 2
    cli.client.assert_not_called()
    assert "--max-iterations must be positive" in capsys.readouterr().err


@pytest.mark.parametrize(
    "message",
    [
        "The LLM provider request failed.",
        "The model returned an invalid analysis.",
    ],
)
def test_cli_reports_safe_analysis_errors(cli, message, capsys):
    cli.client.return_value.generate.side_effect = LLMError(message)

    assert main([]) == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == f"Error: {message}\n"


@pytest.mark.parametrize("trace_tools", [False, True])
def test_cli_investigates_with_real_calculator_and_mocked_openai(
    monkeypatch, tmp_path, analysis_payload, capsys, trace_tools
):
    monkeypatch.setattr("preflight.main.load_dotenv", Mock())
    monkeypatch.setenv("LLM_BASE_URL", "https://preflight.invalid/v1")
    monkeypatch.setenv("LITELLM_MASTER_KEY", "test-only-key")
    monkeypatch.setenv("LLM_MODEL", "test-model")
    monkeypatch.setattr(
        "sys.stdin", io.StringIO("Find repository evidence and multiply 125 by 48.")
    )
    (tmp_path / "evidence.py").touch()

    def model_reply(reason, **kwargs):
        message = ChatCompletionMessage(role="assistant", **kwargs)
        return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=reason)])

    create = AsyncMock(
        side_effect=[
            model_reply(
                "tool_calls",
                tool_calls=[
                    ChatCompletionMessageFunctionToolCall(
                        id="repo",
                        type="function",
                        function=Function(name="list_files", arguments='{"directory":"."}'),
                    ),
                    ChatCompletionMessageFunctionToolCall(
                        id="calc",
                        type="function",
                        function=Function(name="calc__multiply", arguments='{"a":125,"b":48}'),
                    ),
                    *(
                        [
                            ChatCompletionMessageFunctionToolCall(
                                id="invalid",
                                type="function",
                                function=Function(
                                    name="read_file", arguments='{"secret":"private-argument"}'
                                ),
                            ),
                            ChatCompletionMessageFunctionToolCall(
                                id="unknown",
                                type="function",
                                function=Function(name="private-unregistered", arguments="{}"),
                            ),
                        ]
                        if trace_tools
                        else []
                    ),
                ],
            ),
            model_reply("stop", content="Found evidence.py and calculated 6000."),
            model_reply(
                "stop", content=json.dumps(analysis_payload | {"summary": "Calculated 6000."})
            ),
        ]
    )
    close = AsyncMock()
    monkeypatch.setattr(
        "preflight.llm.AsyncOpenAI",
        Mock(
            return_value=SimpleNamespace(
                chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=close
            )
        ),
    )
    server = Path(__file__).parent / "fixtures" / "calculator_mcp_server.py"

    args = ["--repo", str(tmp_path), "--mcp-stdio", "calc", str(server)]
    if trace_tools:
        args.append("--trace-tools")
    assert main(args) == 0

    first, second, final = [item.kwargs for item in create.await_args_list]
    assert [tool["function"]["name"] for tool in first["tools"]] == [
        "list_files",
        "search_code",
        "read_file",
        "calc__add",
        "calc__multiply",
    ]
    replies = [message for message in second["messages"] if message["role"] == "tool"]
    assert [message["tool_call_id"] for message in replies[:2]] == ["repo", "calc"]
    assert [json.loads(message["content"])["data"] for message in replies[:2]] == [
        ["evidence.py"],
        {"result": 6000},
    ]
    assert final["messages"][:-2] == second["messages"]
    assert final["response_format"]["type"] == "json_schema"
    close.assert_awaited_once()
    captured = capsys.readouterr()
    if trace_tools:
        events = [json.loads(line) for line in captured.err.splitlines()]
        assert [event.pop("duration_ms") >= 0 for event in events] == [True, True, True]
        assert events == [
            {"iteration": 1, "tool_name": "list_files", "source": "local", "outcome": "success"},
            {
                "iteration": 1,
                "tool_name": "calc__multiply",
                "source": "mcp:calc",
                "outcome": "success",
            },
            {"iteration": 1, "tool_name": "read_file", "source": "local", "outcome": "failure"},
        ]
        for marker in ("private", "evidence.py", "test-only-key"):
            assert marker not in captured.err
    else:
        assert captured.err == ""
    assert json.loads(captured.out) == {
        "investigation_status": "completed",
        "investigation_iterations": 2,
        "repository_evidence_status": "available",
        "analysis": analysis_payload | {"summary": "Calculated 6000."},
    }


def test_cli_reports_mcp_setup_failure_without_leaking_script_path(cli, capsys):
    assert main(["--mcp-stdio", "calc", "private-missing.py"]) == 1
    cli.client.return_value.complete.assert_not_called()
    cli.client.return_value.aclose.assert_awaited_once()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Error: Could not connect to the MCP server or register its tools.\n"
