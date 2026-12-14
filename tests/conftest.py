import pytest


@pytest.fixture
def analysis_payload():
    return {
        "summary": "Allow users to reset their passwords.",
        "assumptions": ["Users have a verified email address."],
        "clarification_questions": [
            {
                "id": "reset-link-expiry",
                "question": "When should reset links expire?",
                "blocking": True,
                "rationale": "An existing security policy may require a specific expiry.",
                "suggested_default": None,
            }
        ],
        "implementation_steps": ["Send a time-limited reset link."],
        "acceptance_criteria": ["A valid link allows one password reset."],
        "edge_cases": ["A link has already been redeemed."],
        "test_scenarios": ["Redeem a valid reset link."],
    }


@pytest.fixture
def anyio_backend():
    return "asyncio"
