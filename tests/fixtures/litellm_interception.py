"""Run inside the LiteLLM image with networking disabled except for loopback."""

import json
import os
import subprocess
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
from threading import Thread
from time import monotonic, sleep
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

MASTER_KEY = "sk-test-gateway-only"
PROVIDER_KEY = "test-provider-only"
RECEIVED = []
TOOLS = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
SCHEMA = {
    "type": "json_schema",
    "json_schema": {
        "name": "Summary",
        "strict": True,
        "schema": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
            "additionalProperties": False,
        },
    },
}
ALIASES = {
    "preflight-default": "deepseek/deepseek-v4.1-flash-1214",
    "preflight-fallback": "openai/gpt-5-nano",
}
USAGE = {
    "prompt_tokens": 20,
    "completion_tokens": 10,
    "total_tokens": 30,
    "completion_tokens_details": {"reasoning_tokens": 4},
    "prompt_tokens_details": {"cached_tokens": 3},
    "cost": 0.000019,
}


class OpenRouterStub(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        RECEIVED.append(
            (self.path, self.headers.get("Authorization") == f"Bearer {PROVIDER_KEY}", payload)
        )
        transient_error = payload["messages"][0]["content"] == "Simulate upstream 503."
        if transient_error:
            body = {"error": {"message": "synthetic failure", "code": 503}}
        else:
            tool_call = {
                "id": "call_sample",
                "type": "function",
                "function": {"name": "read_file", "arguments": "{}"},
            }
            has_tools = bool(payload.get("tools"))
            message = {
                "role": "assistant",
                "reasoning_details": [{"type": "reasoning.text", "text": "synthetic"}],
            }
            if has_tools:
                message.update(content=None, tool_calls=[tool_call])
            else:
                message.update(content='{"summary":"Synthetic result"}')
            body = {
                "id": "chatcmpl-synthetic",
                "object": "chat.completion",
                "created": 1,
                "model": payload["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "tool_calls" if has_tools else "stop",
                        "message": message,
                    }
                ],
                "usage": USAGE,
            }
        encoded = json.dumps(body).encode()
        self.send_response(503 if transient_error else 200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def gateway_request(alias, messages, **options):
    request = Request(
        "http://127.0.0.1:4000/v1/chat/completions",
        data=json.dumps(
            {"model": alias, "messages": messages, "max_completion_tokens": 4096, **options}
        ).encode(),
        headers={"Authorization": f"Bearer {MASTER_KEY}", "Content-Type": "application/json"},
    )
    with urlopen(request, timeout=20) as response:
        return json.load(response)


def verify_upstream(index, alias):
    assert len(RECEIVED) == index + 1, "Each gateway call must send exactly one upstream request."
    path, authenticated, payload = RECEIVED[index]
    assert path == "/api/v1/chat/completions"
    assert authenticated
    assert payload["model"] == ALIASES[alias]
    assert payload.get("max_completion_tokens", payload.get("max_tokens")) == 4096
    assert payload.get("provider", {}).get("require_parameters") is True, (
        "Missing require_parameters."
    )
    assert payload.get("provider", {}).get("data_collection") == "deny", "Missing data_collection."
    return payload


def verify_gateway():
    initial = [{"role": "user", "content": "Read the synthetic file."}]
    index = 0
    for primary, alternate in (tuple(ALIASES), tuple(reversed(ALIASES))):
        response = gateway_request(primary, initial, tools=TOOLS, tool_choice="auto")
        first = verify_upstream(index, primary)
        assert first["tools"] == TOOLS and first["tool_choice"] == "auto"
        message = response["choices"][0]["message"]
        calls = message["tool_calls"]
        history = [
            *initial,
            {"role": "assistant", "tool_calls": calls},
            {"role": "tool", "content": "Synthetic tool result.", "tool_call_id": calls[0]["id"]},
            {"role": "user", "content": "Finalize the synthetic analysis."},
        ]
        final = gateway_request(alternate, history, response_format=SCHEMA)
        second = verify_upstream(index + 1, alternate)
        assert second["response_format"] == SCHEMA
        assert second["messages"][1]["tool_calls"] == calls
        assert "reasoning_details" not in second["messages"][1]
        assert second["messages"][2]["tool_call_id"] == calls[0]["id"]
        assert json.loads(final["choices"][0]["message"]["content"]) == {
            "summary": "Synthetic result"
        }
        for gateway in (response, final):
            assert gateway["usage"]["cost"] == USAGE["cost"]
            assert gateway["usage"]["completion_tokens_details"]["reasoning_tokens"] == 4
            assert gateway["usage"]["prompt_tokens_details"]["cached_tokens"] == 3
        index += 2

    for alias in ALIASES:
        try:
            gateway_request(alias, [{"role": "user", "content": "Simulate upstream 503."}])
        except HTTPError as exc:
            assert exc.code == 503
        else:
            raise AssertionError("An upstream 503 should surface through the gateway.")
        verify_upstream(index, alias)
        index += 1


def main():
    with ThreadingHTTPServer(("127.0.0.1", 0), OpenRouterStub) as stub:
        thread = Thread(target=stub.serve_forever, daemon=True)
        thread.start()
        env = {
            **os.environ,
            "OPENROUTER_API_BASE": f"http://127.0.0.1:{stub.server_port}/api/v1",
            "OPENROUTER_API_KEY": PROVIDER_KEY,
            "LITELLM_MASTER_KEY": MASTER_KEY,
            "LITELLM_LOG": "CRITICAL",
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        }
        with subprocess.Popen(
            ["litellm", "--config", "/test-config.yaml", "--host", "127.0.0.1", "--port", "4000"],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ) as proxy:
            try:
                deadline = monotonic() + 35
                while monotonic() < deadline and proxy.poll() is None:
                    try:
                        with urlopen("http://127.0.0.1:4000/health/liveliness", timeout=1):
                            break
                    except URLError:
                        sleep(0.2)
                else:
                    raise AssertionError("The isolated LiteLLM proxy failed to start.")
                verify_gateway()
                print(f"OpenRouter forwarding verified with LiteLLM {version('litellm')}.")
            finally:
                proxy.terminate()
                stub.shutdown()


if __name__ == "__main__":
    main()
