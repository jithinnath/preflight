import os
from collections.abc import Sequence
from typing import Literal, TypedDict, TypeGuard, Unpack
from urllib.parse import urlsplit

from openai import APIError, AsyncOpenAI
from openai.types.chat import (
    ChatCompletionFunctionToolParam,
    ChatCompletionMessage,
    ChatCompletionMessageParam,
)
from openai.types.shared_params import ResponseFormatJSONSchema
from pydantic import BaseModel, ValidationError


class LLMError(Exception):
    """A configuration or response error safe to display to the user."""


class CompletionOptions(TypedDict, total=False):
    response_format: ResponseFormatJSONSchema
    tools: Sequence[ChatCompletionFunctionToolParam]
    tool_choice: Literal["auto"]


def _is_list(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, list)


class LLMClient:
    def __init__(self) -> None:
        settings = {
            name: os.getenv(name, "").strip()
            for name in ("LLM_BASE_URL", "LITELLM_MASTER_KEY", "LLM_MODEL")
        }

        missing = [name for name, value in settings.items() if not value]
        if missing:
            raise LLMError(f"Missing required environment variables: {', '.join(missing)}")

        base_url = settings["LLM_BASE_URL"]
        try:
            url = urlsplit(base_url)
            valid_url = (
                url.scheme in ("http", "https")
                and bool(url.hostname)
                and (url.port is None or url.port > 0)
                and url.username is None
                and url.query == url.fragment == ""
                and not any(char.isspace() or ord(char) < 32 for char in base_url)
            )
        except ValueError:
            valid_url = False
        if not valid_url:
            raise LLMError(
                "LLM_BASE_URL must be an HTTP(S) URL without credentials, a query or a fragment."
            )

        api_key = settings["LITELLM_MASTER_KEY"]
        if not api_key.isascii() or not api_key.isprintable():
            raise LLMError("LITELLM_MASTER_KEY contains invalid characters.")
        self.client = AsyncOpenAI(base_url=base_url, api_key=api_key)
        self.model = settings["LLM_MODEL"]

    async def aclose(self) -> None:
        await self.client.close()

    async def _choice(
        self, messages: Sequence[ChatCompletionMessageParam], **options: Unpack[CompletionOptions]
    ) -> tuple[Literal["stop", "tool_calls"], ChatCompletionMessage]:
        try:
            response = await self.client.chat.completions.create(
                model=self.model, messages=messages, **options
            )
        except (APIError, ValueError):
            raise LLMError("The LLM provider request failed.") from None

        # The SDK can construct response objects without validating provider payloads.
        choices: object = getattr(response, "choices", None)
        if not _is_list(choices) or not choices:
            raise LLMError("The model returned no choices.")

        choice: object = choices[0]
        reason: object = getattr(choice, "finish_reason", None)
        if reason == "length":
            raise LLMError("The model response was truncated.")
        if reason == "content_filter":
            raise LLMError("The model response was blocked by a content filter.")

        message: object = getattr(choice, "message", None)
        if not isinstance(message, ChatCompletionMessage):
            raise LLMError("The model returned an invalid assistant message.")
        calls: object = getattr(message, "tool_calls", None)
        if getattr(message, "role", None) != "assistant" or (
            calls is not None and not _is_list(calls)
        ):
            raise LLMError("The model returned an invalid assistant message.")
        if message.refusal:
            raise LLMError("The model refused the request.")
        if reason not in ("stop", "tool_calls"):
            raise LLMError("The model returned an unexpected finish reason.")
        return reason, message

    async def generate[Output: BaseModel](
        self, messages: Sequence[ChatCompletionMessageParam], output_schema: type[Output]
    ) -> Output:
        reason, message = await self._choice(
            messages,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": output_schema.__name__,
                    "schema": output_schema.model_json_schema(),
                    "strict": True,
                },
            },
        )
        if reason != "stop" or message.tool_calls or message.function_call:
            raise LLMError("The model did not finish its structured response.")
        content: object = getattr(message, "content", None)
        if not isinstance(content, str) or not content.strip():
            raise LLMError("The model returned no response content.")

        try:
            return output_schema.model_validate_json(content)
        except ValidationError:
            raise LLMError("The model returned an invalid analysis.") from None

    async def complete(
        self,
        messages: Sequence[ChatCompletionMessageParam],
        tools: Sequence[ChatCompletionFunctionToolParam] | None = None,
    ) -> ChatCompletionMessage:
        options: CompletionOptions = {"tools": tools, "tool_choice": "auto"} if tools else {}
        reason, message = await self._choice(messages, **options)
        content: object = getattr(message, "content", None)
        if message.function_call or (content is not None and not isinstance(content, str)):
            raise LLMError("The model returned an invalid assistant message.")

        calls = message.tool_calls
        if reason == "tool_calls" and tools and calls:
            ids: set[str] = set()
            for call in calls:
                function = getattr(call, "function", None)
                call_id = getattr(call, "id", None)
                name = getattr(function, "name", None)
                if (
                    getattr(call, "type", None) != "function"
                    or not isinstance(call_id, str)
                    or not call_id.strip()
                    or call_id in ids
                    or not isinstance(name, str)
                    or not name.strip()
                    or not isinstance(getattr(function, "arguments", None), str)
                ):
                    raise LLMError("The model returned invalid tool calls.")
                ids.add(call_id)
        elif reason != "stop" or calls or not isinstance(content, str) or not content.strip():
            raise LLMError("The model did not finish its investigation turn.")
        return message
