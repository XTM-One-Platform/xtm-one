# Copyright (c) 2025-2026 Filigran SAS
#
# This file is part of the XTM One Enterprise Edition ("EE") and is
# licensed under the XTM One Enterprise Edition License (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://github.com/XTM-One-Platform/xtm-one/blob/main/LICENSE
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.

"""The errors the model providers' SDKs raise, built by the SDKs themselves.

A test that hand-writes ``Exception("Error code: 503 - ...")`` tests a shape no
provider raises: the type, the status and the code are what the platform reads.
Each helper answers a request over a mock transport and returns what the SDK
raised.
"""

from __future__ import annotations

import json
from typing import Any

import anthropic
import httpx
import openai

_MESSAGES: list[Any] = [{"role": "user", "content": "hi"}]


def _raised(call: Any) -> Exception:
    try:
        call()
    except Exception as exc:
        return exc
    raise AssertionError("the SDK raised nothing")


def _client(sdk: Any, answer: Any) -> Any:
    return sdk(api_key="unused", max_retries=0, http_client=httpx.Client(transport=httpx.MockTransport(answer)))


def _anthropic(answer: Any) -> Exception:
    client = _client(anthropic.Anthropic, answer)
    return _raised(lambda: list(client.messages.create(model="m", max_tokens=5, messages=_MESSAGES, stream=True)))


def _openai(answer: Any) -> Exception:
    client = _client(openai.OpenAI, answer)
    return _raised(lambda: list(client.chat.completions.create(model="m", messages=_MESSAGES, stream=True)))


def _transport_failure(error: type[httpx.TransportError]) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        raise error("the network said no", request=request)

    return answer


def _event_stream(event: str | None, data: dict[str, Any]) -> Any:
    text = (f"event: {event}\n" if event else "") + f"data: {json.dumps(data)}\n\n"
    return lambda _: httpx.Response(200, headers={"content-type": "text/event-stream"}, text=text)


def anthropic_error(status: int, kind: str, message: str) -> Exception:
    body = {"type": "error", "error": {"type": kind, "message": message}}
    return _anthropic(lambda _: httpx.Response(status, json=body))


def anthropic_stream_error(kind: str, message: str) -> Exception:
    """An ``error`` event mid-stream: raised with the stream's own 200."""
    return _anthropic(_event_stream("error", {"type": "error", "error": {"type": kind, "message": message}}))


def anthropic_unreachable(error: type[httpx.TransportError] = httpx.ConnectError) -> Exception:
    return _anthropic(_transport_failure(error))


def openai_error(status: int, message: str, *, code: object = None, **fields: Any) -> Exception:
    body = {"error": {"message": message, "type": None, "param": None, "code": code, **fields}}
    return _openai(lambda _: httpx.Response(status, json=body))


def openai_page_error(status: int, page: str) -> Exception:
    """A proxy's own page instead of the API's JSON."""
    return _openai(lambda _: httpx.Response(status, text=page))


def openai_stream_error(message: str, *, code: object = None, **fields: Any) -> Exception:
    """An ``error`` object mid-stream: raised with no HTTP status."""
    return _openai(_event_stream(None, {"error": {"message": message, "code": code, **fields}}))


def openai_unreachable(error: type[httpx.TransportError] = httpx.ConnectError) -> Exception:
    return _openai(_transport_failure(error))


def gateway_upstream_error(upstream: str, *, retryable: bool) -> Exception:
    """The AI Gateway's 502 for what the upstream provider answered."""
    message = f"the upstream returned status {upstream}"
    return openai_error(502, message, code="provider_error", retryable=retryable)


def gemini_error(status: int, name: str, message: str) -> Exception:
    from google.genai import errors

    kind = errors.ServerError if status >= 500 else errors.ClientError
    return kind(status, {"error": {"code": status, "message": message, "status": name}})


def bedrock_error(status: int, code: str, message: str) -> Exception:
    from botocore.exceptions import ClientError  # type: ignore[import-untyped]

    error: Exception = ClientError(
        {"Error": {"Code": code, "Message": message}, "ResponseMetadata": {"HTTPStatusCode": status}},
        "Converse",
    )
    return error


def bedrock_stream_error(code: str, message: str) -> Exception:
    """An exception event of a Converse stream: botocore reads every one as a 400."""
    from botocore.exceptions import EventStreamError

    error: Exception = EventStreamError(
        {"Error": {"Code": code, "Message": message}, "ResponseMetadata": {"HTTPStatusCode": 400}},
        "ConverseStream",
    )
    return error
