import os

from openai import OpenAI


class LLMError(Exception):
    """A configuration or response error safe to display to the user."""


class LLMClient:

    def __init__(self):
        settings = {
            name: os.getenv(name, "")
            for name in ("LLM_BASE_URL", "LITELLM_MASTER_KEY", "LLM_MODEL")
        }
        missing = [name for name, value in settings.items() if not value.strip()]
        if missing:
            raise LLMError(f"Missing required environment variables: {', '.join(missing)}")

        self.client = OpenAI(
            base_url=settings["LLM_BASE_URL"],
            api_key=settings["LITELLM_MASTER_KEY"]
        )

        self.model = settings["LLM_MODEL"]

    def generate(self, messages, output_schema):

        response = self.client.chat.completions.create(
            model=self.model,
            messages=messages,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": output_schema.__name__,
                    "schema": output_schema.model_json_schema(),
                    "strict": True
                }
            }
        )

        if not response.choices:
            raise LLMError("The model returned no choices.")

        choice = response.choices[0]
        if choice.finish_reason == "length":
            raise LLMError("The model response was truncated.")
        if choice.message.refusal:
            raise LLMError("The model refused to analyze the requirement.")
        if choice.finish_reason == "content_filter":
            raise LLMError("The model response was blocked by a content filter.")

        content = choice.message.content
        if not content or not content.strip():
            raise LLMError("The model returned no response content.")

        return output_schema.model_validate_json(content)
