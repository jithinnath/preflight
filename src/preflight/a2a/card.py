from importlib.metadata import version

from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill

INPUT_MODE = "text/plain"
OUTPUT_MODE = "application/json"


def create_agent_card(advertised_url: str) -> AgentCard:
    return AgentCard(
        name="PreFlight",
        description="Analyzes software requirements against a server-configured repository.",
        version=version("preflight"),
        supported_interfaces=[
            AgentInterface(url=advertised_url, protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=False, push_notifications=False),
        default_input_modes=[INPUT_MODE],
        default_output_modes=[OUTPUT_MODE],
        skills=[
            AgentSkill(
                id="repository-requirement-analysis",
                name="Repository-aware requirement analysis",
                description=(
                    "Investigates the configured repository and returns an implementation plan, "
                    "acceptance criteria, edge cases and test scenarios."
                ),
                tags=[
                    "requirement analysis",
                    "implementation planning",
                    "acceptance criteria",
                    "edge cases",
                    "test scenarios",
                ],
                examples=["Plan email-based password resets for this repository."],
            )
        ],
    )
