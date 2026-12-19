"""No-network protocol checks for Bedrock text, image input, tools and streaming."""

import base64
import json
import struct
from zlib import crc32

import pytest

from onemancompany.core.bedrock_wire import Route, Stream

RUNTIME = "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1"
MANTLE = "https://bedrock-mantle.us-east-1.api.aws/v1"


@pytest.mark.parametrize("model", ["converse/us.amazon.nova-lite-v1:0", "invoke/us.amazon.nova-lite-v1:0"])
def test_nova_preserves_text_and_tool_identity(model):
    route = Route(RUNTIME, model)
    payload = route.payload({"messages": [{"role": "user", "content": "Where?"}]})
    if route.api == "invoke":
        assert payload["schemaVersion"] == "messages-v1"
    tool = {"toolUseId": "t1", "name": "locate", "input": {"city": "Paris"}}
    reply = route.completion({
        "output": {"message": {"content": [{"text": "Checking"}, {"toolUse": tool}]}},
        "stopReason": "tool_use",
    })
    choice = reply["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] == "Checking"
    call = choice["message"]["tool_calls"][0]
    assert call["id"] == "t1"
    assert json.loads(call["function"]["arguments"]) == tool["input"]


def test_messages_preserves_tool_call_and_truncation_reason():
    result = Route(MANTLE, "messages/anthropic.claude-haiku-4-5").completion({
        "content": [{"type": "tool_use", "id": "t2", "name": "lookup", "input": {}}],
        "stop_reason": "max_tokens",
    })
    choice = result["choices"][0]
    assert choice["finish_reason"] == "length"
    assert choice["message"]["tool_calls"][0]["id"] == "t2"


def test_responses_distinguishes_refusal_from_failed_generation():
    route = Route(MANTLE, "responses/openai.gpt-oss-20b")
    reply = route.completion({
        "status": "incomplete",
        "incomplete_details": {"reason": "content_filter"},
        "output": [{"type": "message", "content": [{"refusal": "declined"}]}],
    })
    assert reply["choices"][0]["message"]["content"] == "declined"
    assert reply["choices"][0]["finish_reason"] == "content_filter"
    with pytest.raises(ValueError, match="did not complete"):
        route.completion({"status": "failed"})


@pytest.mark.parametrize(
    "model", ["openai.gpt-5.4", "openai.gpt-6.2-astra", "openai.gpt-oss-20b"]
)
def test_mantle_selects_the_openai_path_per_model(model: str) -> None:
    prefix = MANTLE if "gpt-oss" in model else MANTLE.replace("/v1", "/openai/v1")
    for api, path in [("chat", "chat/completions"), ("responses", "responses")]:
        route = Route(MANTLE, f"{api}/{model}")
        assert route.url(False) == route.url(True) == f"{prefix}/{path}"


@pytest.mark.parametrize(
    ("base", "api", "suffix"),
    [
        (RUNTIME, "chat", "/chat/completions"),
        (RUNTIME, "responses", "/responses"),
        (RUNTIME, "messages", "/anthropic/v1/messages"),
        (RUNTIME, "invoke", "/invoke-with-response-stream"),
        (RUNTIME, "converse", "/converse-stream"),
        (MANTLE, "chat", "/chat/completions"),
        (MANTLE, "responses", "/responses"),
        (MANTLE, "messages", "/anthropic/v1/messages"),
    ],
)
def test_multimodal_tool_history(base, api, suffix):
    route = Route(base, f"{api}/us.anthropic.claude-haiku-4-5-20251001-v1:0")
    request = {
        "model": "unused",
        "stream": True,
        "max_tokens": 120,
        "messages": [
            {"role": "system", "content": "be concise"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Where?"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64,YWJj"},
                    },
                ],
            },
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "t1",
                        "type": "function",
                        "function": {"name": "locate", "arguments": '{"city":"Paris"}'},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "t1", "content": "result"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "locate",
                    "description": "Locate a city",
                    "parameters": {"type": "object"},
                },
            }
        ],
    }
    payload = route.payload(request)
    assert route.url(True).endswith(suffix)
    for value in ["be concise", "Where?", "YWJj", "locate", "t1", "Paris", "result"]:
        assert value in json.dumps(payload)
    headers = route.headers("test-token", True)
    if api == "messages":
        assert headers["x-api-key"] == "test-token" and "Authorization" not in headers
        assert headers["anthropic-version"] == "2023-06-01"
    else:
        assert headers["Authorization"] == "Bearer test-token"
    if api == "responses":
        assert payload["store"] is False and payload["max_output_tokens"] == 120
    if api in {"converse", "invoke"}:
        assert "model" not in payload and "stream" not in payload


def test_arn_and_api_selection():
    profile = "arn:aws:bedrock:us-east-1:123456789012:inference-profile/my-profile:0"
    assert (
        Route(RUNTIME, "converse/" + profile)
        .url(False)
        .endswith("profile%2Fmy-profile%3A0/converse")
    )
    assert (
        Route(MANTLE.replace("/v1", "/openai/v1"), "responses/model")
        .url(False)
        .endswith("/openai/v1/responses")
    )
    with pytest.raises(ValueError):
        Route(MANTLE, "invoke/anthropic.claude-haiku-4-5")
    for model in ("invoke/", "invoke/openai.gpt-oss-20b", "invoke/" + profile,
                  "invoke/" + profile.replace("my-profile", "us.openai.gpt-oss-20b")):
        with pytest.raises(ValueError):
            Route(RUNTIME, model)
    nova = Route(RUNTIME, "invoke/" + profile.replace("my-profile", "us.amazon.nova-lite-v1"))
    assert nova.payload({"messages": []})["schemaVersion"] == "messages-v1"
    for host in [
        "http://example.org",
        RUNTIME.replace(".amazonaws.com", ".amazonaws.com.evil.test"),
        MANTLE + "/../bad",
    ]:
        with pytest.raises(ValueError):
            Route(host, "chat/test")


def _frame(kind, payload):
    def field(k, v):
        return bytes([len(k)]) + k + b"\x07" + struct.pack(">H", len(v)) + v

    headers = field(b":message-type", b"event") + field(b":event-type", kind.encode())
    data = json.dumps(payload).encode()
    prelude = struct.pack(">II", 16 + len(headers) + len(data), len(headers))
    message = prelude + struct.pack(">I", crc32(prelude)) + headers + data
    return message + struct.pack(">I", crc32(message))


@pytest.mark.parametrize("api", ["converse", "invoke", "messages", "responses", "chat"])
def test_stream_handles_arbitrary_network_boundaries(api):
    if api in {"invoke", "converse"}:
        pytest.importorskip("botocore")
    route = Route(RUNTIME, api + "/us.anthropic.claude-example")
    if api == "converse":
        data = _frame("contentBlockDelta", {"delta": {"text": "你好"}})
        data += _frame("messageStop", {"stopReason": "end_turn"})
    else:
        events = [
            {
                "type": "content_block_delta",
                "delta": {"type": "text_delta", "text": "你好"},
            },
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
        if api == "responses":
            events = [
                {"type": "response.output_text.delta", "delta": "你好"},
                {
                    "type": "response.completed",
                    "response": {
                        "status": "completed",
                        "usage": {"input_tokens": 1, "output_tokens": 2},
                    },
                },
            ]
        if api == "chat":
            events = [
                {"choices": [{"delta": {"content": "你好"}, "finish_reason": "stop"}]}
            ]
        if api == "invoke":
            data = b"".join(
                _frame(
                    "chunk",
                    {"bytes": base64.b64encode(json.dumps(e).encode()).decode()},
                )
                for e in events
            )
        else:
            data = b"".join(
                b"data: " + json.dumps(e, ensure_ascii=False).encode() + b"\r\n\r\n"
                for e in events
            )
    decoder = Stream(route)
    chunks = [
        json.loads(out[6:])
        for n in range(len(data))
        for out in decoder.feed(data[n : n + 1])
    ]
    assert chunks[0]["choices"][0]["delta"]["content"] == "你好"
    assert decoder.end().endswith(b"data: [DONE]\n\n")
    with pytest.raises(ValueError, match="before its final event"):
        Stream(route).end()


def test_responses_stream_keeps_call_id_and_index():
    decoder = Stream(Route(MANTLE, "responses/example"))
    events = [
        {
            "type": "response.output_item.added",
            "item": {"type": "function_call", "name": "lookup", "call_id": "call-a"},
            "output_index": 2,
        },
        {
            "type": "response.function_call_arguments.delta",
            "output_index": 2,
            "delta": "{}",
        },
        {"type": "response.completed", "response": {"status": "completed"}},
    ]
    calls = [
        json.loads(out[6:])["choices"][0]["delta"]["tool_calls"][0]
        for event in events
        for out in decoder.feed(f"data: {json.dumps(event)}\n\n".encode())
    ]
    assert calls[0]["id"] == "call-a"
    assert calls[0]["index"] == calls[1]["index"] == 0
    assert calls[1]["function"]["arguments"] == "{}"
    assert b'"finish_reason": "tool_calls"' in decoder.end()


def test_runtime_gpt_oss_reasoning_never_enters_the_answer():
    route = Route(RUNTIME, "chat/openai.gpt-oss-20b-1:0")
    value = route.completion(
        {"choices": [{"message": {"content": "<reasoning>fixture</reasoning>answer"}}]}
    )
    assert value["choices"][0]["message"]["content"] == "answer"
    decoder = Stream(route)
    chunks = []
    for text in ["<reas", "oning>fixture</reas", "oning>answer"]:
        event = {"choices": [{"delta": {"content": text}}]}
        chunks.extend(decoder.feed(f"data: {json.dumps(event)}\n\n".encode()))
    assert b"fixture" not in b"".join(chunks) and b"answer" in b"".join(chunks)


def test_truncated_reasoning_is_preserved_in_regular_and_streamed_output():
    route = Route(RUNTIME, "chat/openai.gpt-oss-20b-1:0")
    partial = "<reasoning>unfinished"
    reply = route.completion({"choices": [{"message": {"content": partial}}]})
    assert reply["choices"][0]["message"]["content"] == partial
    decoder = Stream(route)
    event = {"choices": [{"delta": {"content": partial}, "finish_reason": "length"}]}
    chunks = list(decoder.feed(f"data: {json.dumps(event)}\n\n".encode()))
    chunks.extend(decoder.feed(b'data: {"usage":{"prompt_tokens":2}}\n\ndata: [DONE]\n\n'))
    output = b"".join(chunks) + decoder.end()
    assert output.count(partial.encode()) == 1
    assert b'"finish_reason": "length"' in output


def test_messages_merge_user_parts_and_honor_forced_tool_choice():
    route = Route(MANTLE, "messages/anthropic.claude-haiku-4-5")
    chat = {
        "messages": [{"role": "system", "content": [{"text": "be brief"}]},
                     {"role": "user", "content": "a"}, {"role": "user", "content": "b"}],
        "tools": [{"type": "function", "function": {"name": "lookup"}}],
        "tool_choice": "required",
    }
    body = route.payload(chat)
    assert body["system"] == "be brief"
    assert [part["text"] for part in body["messages"][0]["content"]] == ["a", "b"]
    assert body["tool_choice"] == {"type": "any"}
    chat["tool_choice"] = {"type": "function", "function": {"name": "lookup"}}
    assert route.payload(chat)["tool_choice"] == {"type": "tool", "name": "lookup"}
    chat["messages"] = [{"role": "user", "content": [{"image_url": "https://example.com/a.png"}]}]
    with pytest.raises(ValueError, match="inline"):
        route.payload(chat)


def test_responses_schema_and_stream_error():
    route = Route(MANTLE, "responses/openai.gpt-5.4")
    schema = {"name": "answer", "schema": {"type": "object"}}
    body = route.payload({"messages": [], "response_format": {"type": "json_schema", "json_schema": schema}})
    assert body["text"]["format"] == {"type": "json_schema", **schema}
    with pytest.raises(ValueError, match="error event"):
        list(Stream(route).feed(b'data: {"type":"response.failed"}\n\n'))
