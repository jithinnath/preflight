import json
from unittest.mock import Mock, call

import pytest
from openai import APIConnectionError

from preflight.llm import LLMError
from preflight.main import main
from preflight.models import RequirementAnalysis


@pytest.fixture
def cli(monkeypatch):
    startup = Mock()
    startup.input.return_value = "Allow users to reset their passwords."
    monkeypatch.setattr("preflight.main.load_dotenv", startup.load_dotenv)
    monkeypatch.setattr("builtins.input", startup.input)
    monkeypatch.setattr("preflight.main.LLMClient", startup.client)
    return startup


def test_cli_loads_dotenv_and_prints_analysis(cli, analysis_payload, capsys):
    cli.client.return_value.generate.return_value = RequirementAnalysis.model_validate(
        analysis_payload
    )

    assert main() == 0

    cli.load_dotenv.assert_called_once_with()
    assert cli.mock_calls[0] == call.load_dotenv()
    captured = capsys.readouterr()
    assert json.loads(captured.out) == analysis_payload
    assert captured.err == ""


def test_cli_rejects_blank_input_without_calling_provider(cli, capsys):
    cli.input.return_value = " \t"

    assert main() == 1

    cli.client.assert_not_called()
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Error: Enter a non-blank requirement.\n"


def test_cli_reports_missing_configuration(cli, capsys):
    cli.client.side_effect = LLMError("Missing required environment variables: LLM_MODEL")

    assert main() == 1

    assert capsys.readouterr().err == "Error: Missing required environment variables: LLM_MODEL\n"


def test_cli_reports_end_of_input(cli, capsys):
    cli.input.side_effect = EOFError

    assert main() == 1

    cli.client.assert_not_called()
    assert capsys.readouterr().err == "Error: No requirement was provided.\n"


def test_cli_does_not_print_provider_error_details(cli, capsys):
    cli.client.return_value.generate.side_effect = APIConnectionError(
        message="private provider detail",
        request=Mock(headers={}),
    )

    assert main() == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Error: The LLM provider request failed.\n"


def test_cli_does_not_print_invalid_model_output(cli, capsys):
    def invalid_analysis(messages, output_schema):
        return output_schema.model_validate_json("private model output")

    cli.client.return_value.generate.side_effect = invalid_analysis

    assert main() == 1

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "Error: The model returned an invalid analysis.\n"
