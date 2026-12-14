from importlib.metadata import version

from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    HTTPAuthSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)

from preflight.a2a.presentation import OutputProfile

INPUT_MODE = "text/plain"


def create_agent_card(
    advertised_url: str,
    *,
    forge: bool = False,
    output_profile: OutputProfile = OutputProfile.STANDARD,
) -> AgentCard:
    security = SecurityScheme(
        http_auth_security_scheme=HTTPAuthSecurityScheme(scheme="bearer", bearer_format="JWT")
    )
    return AgentCard(
        name="PreFlight",
        description="Analyzes software requirements against a server-configured repository.",
        version=version("preflight"),
        supported_interfaces=[
            AgentInterface(url=advertised_url, protocol_binding="JSONRPC", protocol_version="1.0")
        ],
        capabilities=AgentCapabilities(streaming=True, push_notifications=False),
        security_schemes={"forge": security} if forge else None,
        security_requirements=[SecurityRequirement(schemes={"forge": StringList()})]
        if forge
        else None,
        default_input_modes=[INPUT_MODE],
        default_output_modes=output_profile.output_modes,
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
