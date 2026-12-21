"""Single-turn, text-only model requests. The caller owns the HTTP client."""

import json
from collections.abc import Callable

import httpx

_RESPONSES = "https://api.openai.com/v1/responses"
_MAX_BYTES = 1 << 20
_TIMEOUT = httpx.Timeout(120, connect=10, write=15, pool=5)


class ModelError(RuntimeError):
    """A safe diagnostic, without request data or provider error bodies."""


def _send(http: httpx.Client, request: httpx.Request) -> dict:
    # A standalone request excludes default headers, cookies and query parameters.
    response = http.send(request, auth=None, stream=True, follow_redirects=False)
    try:
        if response.status_code != 200:
            raise ModelError(f"Model request failed with HTTP {response.status_code}")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise ModelError("Unexpected model response encoding")
        data = bytearray()
        for chunk in response.iter_bytes(chunk_size=16384):
            if len(data) + len(chunk) > _MAX_BYTES:
                raise ModelError("Model response exceeded the size limit")
            data.extend(chunk)
        result = json.loads(data)
        if not isinstance(result, dict) or result.get("error"):
            raise ModelError("Invalid model response")
        return result
    finally:
        response.close()


def _validate_prompt(model: str, token: str, instructions: str, content: str) -> None:
    if not token or not token.isascii() or not token.isprintable() or " " in token:
        raise ModelError("Invalid model credential")
    if not model.strip():
        raise ModelError("Invalid model")
    try:
        if len(instructions.encode()) + len(content.encode()) > _MAX_BYTES:
            raise ModelError("Model input exceeded the size limit")
    except UnicodeError:
        raise ModelError("Invalid model input") from None
    if len(token) >= 8 and (token in instructions or token in content or token in model):
        raise ModelError("Model credential detected in input")


def _post(http: httpx.Client, endpoint: str, headers: dict, payload: dict) -> dict:
    try:
        request = httpx.Request(
            "POST",
            endpoint,
            headers={"Accept-Encoding": "identity", **headers},
            json=payload,
            extensions={"timeout": _TIMEOUT.as_dict()},
        )
        return _send(http, request)
    except httpx.HTTPError:
        raise ModelError("Model connection failed") from None
    except (ValueError, TypeError, RecursionError):
        raise ModelError("Invalid model request or response") from None


def _tokens(value: object, *, minimum: int = 0) -> int:
    if type(value) is not int or value < minimum:
        raise ModelError("Missing or invalid token count")
    return value


def count_input(
    http: httpx.Client, *, model: str, token: str, instructions: str, content: str
) -> int:
    _validate_prompt(model, token, instructions, content)
    result = _post(
        http,
        _RESPONSES + "/input_tokens",
        {"Authorization": f"Bearer {token}"},
        {"model": model, "instructions": instructions, "input": content},
    )
    if result.get("object") != "response.input_tokens":
        raise ModelError("Invalid input count response")
    return _tokens(result.get("input_tokens"), minimum=1)


def _openai_text(result: dict) -> str:
    if result.get("status") != "completed" or result.get("incomplete_details"):
        raise ModelError("Model did not complete the response")
    parts = []
    for item in result["output"]:
        if item["type"] == "reasoning":
            continue
        if item["type"] != "message" or item.get("status") != "completed":
            raise ModelError("Unexpected or incomplete model output")
        for block in item["content"]:
            if block["type"] != "output_text":
                raise ModelError("Model refused the request or returned non-text output")
            if item.get("phase") != "commentary":
                parts.append(block["text"])
    return "".join(parts)


def _anthropic_text(result: dict) -> str:
    if result.get("stop_reason") != "end_turn":
        raise ModelError("Model declined the request or stopped before finishing")
    parts = []
    for block in result["content"]:
        if block["type"] in {"thinking", "redacted_thinking"}:
            continue
        if block["type"] != "text":
            raise ModelError("Unexpected non-text model output")
        parts.append(block["text"])
    return "".join(parts)


def generate(
    http: httpx.Client,
    *,
    provider: str,
    model: str,
    token: str,
    max_tokens: int,
    instructions: str,
    content: str,
    on_usage: Callable[[int, int], None] | None = None,
) -> str:
    _validate_prompt(model, token, instructions, content)
    if type(max_tokens) is not int or not 1 <= max_tokens <= 65536:
        raise ModelError("Invalid output token limit")
    if on_usage is not None and provider != "openai":
        raise ModelError("Usage metering requires OpenAI")

    if provider == "openai":
        endpoint = _RESPONSES
        headers = {"Authorization": f"Bearer {token}"}
        payload = {
            "model": model,
            "instructions": instructions,
            "input": content,
            "max_output_tokens": max_tokens,
            "store": False,
        }
        if on_usage is not None:
            payload["service_tier"] = "default"
            # No breakpoints means no cache-write charges on metered requests.
            payload["prompt_cache_options"] = {"mode": "explicit"}
        extract = _openai_text
    elif provider == "anthropic":
        endpoint = "https://api.anthropic.com/v1/messages"
        headers = {"x-api-key": token, "anthropic-version": "2026-10-21"}
        payload = {
            "model": model,
            "system": instructions,
            "messages": [{"role": "user", "content": content}],
            "max_tokens": max_tokens,
        }
        extract = _anthropic_text
    else:
        raise ModelError("Unsupported model provider")

    result = _post(http, endpoint, headers, payload)
    if on_usage is not None:
        usage = result.get("usage")
        if result.get("service_tier") != "default" or not isinstance(usage, dict):
            raise ModelError("Unverified service tier or token usage")
        # Incomplete and refused responses can still incur token charges.
        on_usage(_tokens(usage.get("input_tokens"), minimum=1), _tokens(usage.get("output_tokens")))

    try:
        text = extract(result).strip()
        if len(token) >= 8 and token in text:
            raise ModelError("Model credential detected in output")
        if not text or "\x00" in text or "\x1b" in text or len(text.encode()) > _MAX_BYTES:
            raise ModelError("Empty or invalid model output")
        return text
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        raise ModelError("Invalid model request or response") from None
