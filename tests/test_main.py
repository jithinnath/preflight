import io
import json
from unittest.mock import Mock, call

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
    monkeypatch.setattr("preflight.main.LLMClient", startup.client)
    monkeypatch.setattr("sys.stdin", io.StringIO("Allow password resets.\nUse email.\n"))
    monkeypatch.chdir(tmp_path)
    startup.client.return_value.complete.return_value = ChatCompletionMessage(
        role="assistant", content="Investigation complete."
    )
    return startup


def test_cli_loads_dotenv_and_prints_analysis(cli, analysis_payload, capsys):
    cli.client.return_value.generate.return_value = RequirementAnalysis.model_validate(
        analysis_payload
    )

    assert main([]) == 0

    assert cli.mock_calls[0] == call.load_dotenv()
    messages = cli.client.return_value.complete.call_args.kwargs["messages"]
    assert messages[1]["content"] == "Allow password resets.\nUse email.\n"
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "investigation_status": "incomplete",
        "investigation_iterations": 1,
        "analysis": analysis_payload,
    }
    assert captured.err == ""


def test_cli_uses_selected_repo_and_finalizes_at_limit(cli, analysis_payload, tmp_path, capsys):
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

    assert main(["--repo", str(repo), "--max-iterations", "1"]) == 0

    client.complete.assert_called_once()
    messages = client.generate.call_args.args[0]
    assert json.loads(messages[-2]["content"])["data"] == ["evidence.py"]
    result = json.loads(capsys.readouterr().out)
    assert result["investigation_status"] == "max_iterations"
    assert result["investigation_iterations"] == 1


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
