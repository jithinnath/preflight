import json

import pytest
from pydantic import ValidationError

from preflight.models import ClarificationQuestion, Requirement, RequirementAnalysis


def test_requirement_preserves_description():
    description = "Allow password resets.\nSend a link by email."
    assert Requirement(description=description).model_dump() == {"description": description}


@pytest.mark.parametrize("payload", [{}, {"description": None}, {"description": 42}])
def test_requirement_rejects_missing_or_non_string_description(payload):
    with pytest.raises(ValidationError) as exc:
        Requirement.model_validate(payload)

    assert exc.value.errors()[0]["loc"] == ("description",)


@pytest.mark.parametrize("description", ["", " \t\n"])
def test_requirement_rejects_blank_description(description):
    with pytest.raises(ValidationError, match="Requirement description cannot be blank"):
        Requirement(description=description)


def test_analysis_forbids_extra_fields_in_json_and_schema(analysis_payload):
    analysis_payload["unexpected"] = "extra"
    with pytest.raises(ValidationError) as exc:
        RequirementAnalysis.model_validate_json(json.dumps(analysis_payload))

    (error,) = exc.value.errors()
    assert error["loc"] == ("unexpected",)
    assert error["type"] == "extra_forbidden"
    assert RequirementAnalysis.model_json_schema()["additionalProperties"] is False


def test_analysis_round_trips_and_accepts_empty_lists(analysis_payload):
    analysis_payload["assumptions"] = []
    analysis_payload["edge_cases"] = []

    analysis = RequirementAnalysis.model_validate(analysis_payload)

    assert RequirementAnalysis.model_validate_json(analysis.model_dump_json()) == analysis
    assert analysis.model_dump() == analysis_payload


@pytest.mark.parametrize(
    ("field", "value", "location"),
    [
        ("summary", 42, ("summary",)),
        ("assumptions", "One assumption", ("assumptions",)),
        ("test_scenarios", [42], ("test_scenarios", 0)),
    ],
)
def test_analysis_rejects_wrong_field_types(analysis_payload, field, value, location):
    analysis_payload[field] = value
    with pytest.raises(ValidationError) as exc:
        RequirementAnalysis.model_validate(analysis_payload)

    assert exc.value.errors()[0]["loc"] == location


def test_analysis_requires_all_fields(analysis_payload):
    with pytest.raises(ValidationError) as exc:
        RequirementAnalysis.model_validate({})

    assert {error["loc"] for error in exc.value.errors()} == {
        (field,) for field in analysis_payload
    }


def test_clarification_schema_uses_required_nullable_default_and_strict_objects():
    schema = RequirementAnalysis.model_json_schema()
    item = schema["$defs"]["ClarificationQuestion"]
    assert schema["properties"]["clarification_questions"]["items"] == {
        "$ref": "#/$defs/ClarificationQuestion"
    }
    assert item["additionalProperties"] is False
    assert set(item["required"]) == {"id", "question", "blocking", "rationale", "suggested_default"}
    assert item["properties"]["suggested_default"]["anyOf"] == [
        {"type": "string"},
        {"type": "null"},
    ]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("id", "Reset Link Expiry"),
        ("id", "a" * 65),
        ("question", " \n"),
        ("blocking", "true"),
        ("rationale", ""),
        ("suggested_default", "\t"),
        ("unexpected", "extra"),
    ],
)
def test_clarification_rejects_invalid_fields(analysis_payload, field, value):
    question = analysis_payload["clarification_questions"][0] | {field: value}
    with pytest.raises(ValidationError) as exc:
        ClarificationQuestion.model_validate(question)
    assert exc.value.errors()[0]["loc"] == (field,)


def test_analysis_rejects_duplicate_ids_and_legacy_strings(analysis_payload):
    question = analysis_payload["clarification_questions"][0]
    analysis_payload["clarification_questions"].append(question | {"blocking": False})
    with pytest.raises(ValidationError, match="IDs must be unique"):
        RequirementAnalysis.model_validate(analysis_payload)

    analysis_payload["clarification_questions"] = [question["question"]]
    with pytest.raises(ValidationError) as exc:
        RequirementAnalysis.model_validate_json(json.dumps(analysis_payload))
    assert exc.value.errors()[0]["loc"] == ("clarification_questions", 0)
