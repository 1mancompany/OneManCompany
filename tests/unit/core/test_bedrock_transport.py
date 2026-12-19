"""Exercise the HTTP adapters without network access or an AWS account."""

import json

import httpx
import pytest

from onemancompany.core.bedrock_transport import AsyncBedrockTransport, BedrockTransport

BASE = "https://bedrock-mantle.us-east-1.api.aws/v1"
AUTH = {"Authorization": "Bearer local-test"}
CHAT = {"model": "responses/openai.gpt-oss-20b", "messages": [{"role": "user", "content": "hi"}]}


def test_responses_tool_result_is_converted_back_to_chat():
    def handle(request):
        assert str(request.url) == f"{BASE}/responses"
        assert request.headers["authorization"] == "Bearer local-test"
        body = json.loads(request.content)
        assert body["model"] == "openai.gpt-oss-20b"
        assert body["store"] is False
        return httpx.Response(200, json={
            "status": "completed",
            "output": [
                {"type": "message", "content": [{"text": "Looking up"}]},
                {"type": "function_call", "call_id": "t1", "name": "lookup", "arguments": "{}"},
            ],
            "usage": {"input_tokens": 3, "output_tokens": 6},
        })

    transport = BedrockTransport(BASE, iam=False, inner=httpx.MockTransport(handle))
    with httpx.Client(transport=transport, headers=AUTH) as client:
        result = client.post(f"{BASE}/chat/completions", json=CHAT).json()
    choice = result["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] == "Looking up"
    assert choice["message"]["tool_calls"][0]["id"] == "t1"
    assert result["usage"]["total_tokens"] == 9


def test_reject_missing_keys_and_foreign_hosts_before_dispatch():
    def unexpected(_request):
        pytest.fail("Unexpected outbound request")

    transport = BedrockTransport(BASE, iam=False, inner=httpx.MockTransport(unexpected))
    with httpx.Client(transport=transport) as client:
        with pytest.raises(ValueError, match="Missing Bedrock API key"):
            client.post(f"{BASE}/chat/completions", json=CHAT)
        with pytest.raises(ValueError, match="configured endpoint"):
            client.get("https://example.org/models", headers=AUTH)


@pytest.mark.parametrize("model", ["openai.gpt-5.4", "responses/openai.gpt-5.4"])
def test_native_responses_use_hosted_model_path(model):
    def handle(request):
        assert request.url.path == "/openai/v1/responses"
        assert json.loads(request.content) == {"model": "openai.gpt-5.4", "input": "hi", "store": False}
        return httpx.Response(200, json={"output": []})

    transport = BedrockTransport(BASE, iam=False, inner=httpx.MockTransport(handle))
    with httpx.Client(transport=transport, headers=AUTH) as client:
        client.post(f"{BASE}/responses", json={"model": model, "input": "hi"})


def test_no_credentials_fails_before_dispatch(monkeypatch):
    session = pytest.importorskip("botocore.session")
    monkeypatch.setattr(session.Session, "get_credentials", lambda _self: None)
    inner = httpx.MockTransport(lambda _: pytest.fail("unexpected dispatch"))
    with (
        httpx.Client(transport=BedrockTransport(BASE, iam=True, inner=inner)) as client,
        pytest.raises(ValueError, match="No AWS credentials"),
    ):
        client.post(f"{BASE}/chat/completions", json=CHAT)


def test_native_endpoints_keep_response_shape_and_disable_storage():
    def handle(request):
        if request.method == "GET":
            assert request.url.path == "/v1/models"
            return httpx.Response(200, json={"data": [{"id": "m"}]})
        assert json.loads(request.content) == {"model": "m", "input": "hi", "store": False}
        return httpx.Response(200, json={"output": []})

    transport = BedrockTransport(BASE, iam=False, inner=httpx.MockTransport(handle))
    with httpx.Client(transport=transport, headers=AUTH) as client:
        assert client.get(f"{BASE}/models").json()["data"][0]["id"] == "m"
        body = {"model": "responses/m", "input": "hi", "store": True}
        assert client.post(f"{BASE}/responses", json=body).json() == {"output": []}


@pytest.mark.parametrize("status", [200, 403])
async def test_errors_pass_through_both_adapters(status):
    error = {"error": {"message": "denied"}}
    inner = httpx.MockTransport(lambda _request: httpx.Response(status, json=error))
    sync_transport = BedrockTransport(BASE, iam=False, inner=inner)
    async_transport = AsyncBedrockTransport(BASE, iam=False, inner=inner)
    url = f"{BASE}/chat/completions"
    with httpx.Client(transport=sync_transport, headers=AUTH) as client:
        sync_reply = client.post(url, json=CHAT)
    async with httpx.AsyncClient(transport=async_transport, headers=AUTH) as async_client:
        async_reply = await async_client.post(url, json=CHAT)
    for reply in (sync_reply, async_reply):
        assert reply.status_code == status
        assert reply.json() == error


async def test_sync_and_async_clients_agree_on_streamed_responses():
    def handle(request):
        assert request.headers["accept"] == "text/event-stream"
        return httpx.Response(200, content=(
            b'data: {"type":"response.output_text.delta","delta":"hello"}\n\n'
            b'data: {"type":"response.completed","response":{"status":"completed"}}\n\n'
        ))

    url = f"{BASE}/chat/completions"
    body = {**CHAT, "stream": True}
    sync_transport = BedrockTransport(BASE, iam=False, inner=httpx.MockTransport(handle))
    async_transport = AsyncBedrockTransport(BASE, iam=False, inner=httpx.MockTransport(handle))
    with httpx.Client(transport=sync_transport, headers=AUTH) as client:
        sync_reply = client.post(url, json=body)
    async with httpx.AsyncClient(transport=async_transport, headers=AUTH) as async_client:
        async_reply = await async_client.post(url, json=body)
    assert sync_reply.content == async_reply.content
    first, last, done = sync_reply.text.strip().split("\n\n")
    assert json.loads(first[6:])["choices"][0]["delta"] == {"content": "hello"}
    assert json.loads(last[6:])["choices"][0]["finish_reason"] == "stop"
    assert done == "data: [DONE]"
