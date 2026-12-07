import sys

from dotenv import load_dotenv
from openai import APIError
from pydantic import ValidationError

from preflight.analyzer import RequirementAnalyzer
from preflight.llm import LLMClient, LLMError
from preflight.models import Requirement


def main() -> int:
    load_dotenv()
    try:
        requirement = Requirement(description=input("Enter your requirement: "))
    except ValidationError:
        print("Error: Enter a non-blank requirement.", file=sys.stderr)
        return 1
    except EOFError:
        print("Error: No requirement was provided.", file=sys.stderr)
        return 1

    try:
        analysis = RequirementAnalyzer(LLMClient()).analyze(requirement)
    except LLMError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except APIError:
        print("Error: The LLM provider request failed.", file=sys.stderr)
        return 1
    except ValidationError:
        print("Error: The model returned an invalid analysis.", file=sys.stderr)
        return 1

    print(analysis.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
