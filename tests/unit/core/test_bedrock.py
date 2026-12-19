"""Offline Bedrock requests, including SDK authentication and employee isolation."""

import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from onemancompany.core import bedrock, config


@pytest.fixture
def aws(monkeypatch):
    pytest.importorskip("langchain_aws")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "test-access")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "test-session")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.delenv("AWS_BEARER_TOKEN_BEDROCK", raising=False)
    settings = config.Settings(
        default_api_provider="bedrock", default_api_base_url="", aws_region="us-east-1",
        aws_bearer_token_bedrock="", default_llm_model="us.amazon.nova-lite-v1:0",
    )
    monkeypatch.setattr(config, "settings", settings)
    return settings


def test_converse_signing_and_client_local_keys(aws, monkeypatch):
    from botocore.awsrequest import AWSResponse
    from botocore.httpsession import URLLib3Session

    from onemancompany.agents import base

    requests = []

    def send(self, request):
        requests.append(request)
        payload = json.dumps({
            "output": {"message": {"role": "assistant", "content": [{"text": "hello"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 2, "outputTokens": 1, "totalTokens": 3},
            "metrics": {"latencyMs": 5},
        }).encode()
        return AWSResponse(request.url, 200, {"content-type": "application/json"},
                           SimpleNamespace(stream=lambda: [payload]))

    monkeypatch.setattr(URLLib3Session, "send", send)
    signed = base.make_llm()
    aws.aws_bearer_token_bedrock = "company-key"
    company = base.make_llm()
    employee = config.EmployeeConfig(
        name="Tester", role="Engineer", skills=[],
        api_provider="bedrock", api_key="employee-key", llm_model=aws.default_llm_model,
    )
    monkeypatch.setattr(base, "employee_configs", {"employee": employee})
    individual = base.make_llm("employee")
    for client in (signed, company, individual, company):
        assert client.invoke("hi").content == "hello"
    assert os.environ.get("AWS_BEARER_TOKEN_BEDROCK") is None
    for request in requests:
        assert request.url.startswith("https://bedrock-runtime.us-east-1.amazonaws.com/model/us.amazon.")
        assert request.url.endswith("/converse")
        assert json.loads(request.body)["messages"][0]["role"] == "user"
    auth = [request.headers["Authorization"] for request in requests]
    assert b"/us-east-1/bedrock/aws4_request" in auth[0]
    assert requests[0].headers["X-Amz-Security-Token"] == b"test-session"
    assert auth[1:] == ["Bearer company-key", "Bearer employee-key", "Bearer company-key"]


@pytest.mark.parametrize("api_key", ["mantle-key", ""])
async def test_mantle_chat_and_probe(aws, monkeypatch, api_key):
    from onemancompany.agents import base
    from onemancompany.core.auth_verify import probe_chat

    aws.default_api_provider = "bedrock_mantle"
    aws.aws_bearer_token_bedrock = api_key
    aws.default_llm_model = "openai.gpt-oss-20b"
    calls = []

    async def handle(self, request):
        calls.append(request)
        return httpx.Response(200, json={
            "id": "test", "model": aws.default_llm_model, "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "hello"}, "finish_reason": "stop"}],
        })

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    assert (await base.make_llm().ainvoke("hi")).content == "hello"
    ok, message = await probe_chat("bedrock_mantle", api_key, aws.default_llm_model)
    assert ok, message
    assert len(calls) == 2
    for request in calls:
        assert str(request.url) == "https://bedrock-mantle.us-east-1.api.aws/v1/chat/completions"
        assert json.loads(request.content)["model"] == "openai.gpt-oss-20b"
        if api_key:
            assert request.headers["authorization"] == "Bearer mantle-key"
        else:
            assert "/us-east-1/bedrock-mantle/aws4_request" in request.headers["authorization"]
            assert request.headers["x-amz-security-token"] == "test-session"


def test_company_role_does_not_inherit_an_imported_employees_endpoint(aws, monkeypatch):
    from langchain_aws import ChatBedrockConverse

    from onemancompany.agents import base
    from onemancompany.core import heartbeat

    employee = config.EmployeeConfig(
        name="Tester", role="Engineer", skills=[], api_provider="custom",
        api_base_url="https://old.example/v1", llm_model="old-model",
    )
    monkeypatch.setattr(base, "employee_configs", {"employee": employee})
    client = base.make_llm("employee")
    assert isinstance(client, ChatBedrockConverse)
    assert client.client.meta.endpoint_url == "https://bedrock-runtime.us-east-1.amazonaws.com"
    employee.api_provider = "bedrock"
    monkeypatch.setattr(heartbeat, "settings", aws)
    monkeypatch.setattr(heartbeat, "employee_configs", {"employee": employee})
    assert not heartbeat.check_needs_setup("employee")


def test_refuse_non_aws_bases():
    with pytest.raises(ValueError, match="endpoint"):
        bedrock.build_bedrock_model("bedrock", "model", "test-key", "https://example.com")
    with pytest.raises(ValueError, match="Region"):
        bedrock.regional_endpoint("bedrock_mantle", "us-east-1.example/path")


def test_company_credentials_require_explicit_provider_and_extra(aws, monkeypatch):
    with pytest.raises(ValueError, match="company default"):
        bedrock.build_bedrock_model("bedrock_mantle", "example", "")
    monkeypatch.setitem(sys.modules, "langchain_aws", None)
    with pytest.raises(RuntimeError, match="uv sync --extra bedrock"):
        bedrock.build_bedrock_model("bedrock", aws.default_llm_model, "")


async def test_hosted_bedrock_tool_round_trip_uses_current_project(aws, monkeypatch, tmp_path):
    """A real agent tool resolves its workspace locally and replies to the original call."""
    from langchain_core.messages import HumanMessage

    from onemancompany.agents import base
    from onemancompany.agents import product_workspace_tools as tools
    from onemancompany.core import product, project_archive, vessel

    aws.default_llm_model = "responses/us.openai.gpt-5.4"
    aws.aws_bearer_token_bedrock = "company-key"
    requests = []

    async def handle(_self, request):
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            output = [{"type": "function_call", "call_id": "call-1",
                       "name": "promote_to_product", "arguments": "{}"}]
        else:
            output = [{"type": "message", "content": [{"type": "output_text", "text": "Resolve conflict"}]}]
        return httpx.Response(200, json={"status": "completed", "output": output})

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    workspace = tmp_path / "product" / "workspace"
    worktree = tmp_path / "project" / config.PRODUCT_WORKTREE_DIR_NAME
    workspace.mkdir(parents=True)
    worktree.mkdir(parents=True)
    monkeypatch.setattr(config, "PRODUCTS_DIR", tmp_path)
    monkeypatch.setattr(config, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(project_archive, "load_named_project", lambda _: {"product_id": "p1"})
    monkeypatch.setattr(product, "find_slug_by_product_id", lambda _: "product")
    promote = MagicMock(return_value={
        "status": "conflict",
        "conflicts": [{"file": "intro.md", "your_version": "draft", "product_version": "published"}],
    })
    monkeypatch.setattr(tools.pw, "promote", promote)
    model = base.make_llm().bind_tools([tools.promote_to_product], tool_choice="promote_to_product")
    prompt = HumanMessage(content="Promote this project")
    first = await model.ainvoke([prompt])
    [call] = first.tool_calls
    assert call["name"] == "promote_to_product"
    context = SimpleNamespace(_running_node=SimpleNamespace(project_id="project"))
    monkeypatch.setattr(vessel, "_current_vessel", SimpleNamespace(get=lambda: context))
    result = await tools.promote_to_product.ainvoke(call)
    promote.assert_called_once_with(workspace, worktree, "project", abort=False)
    second = await base.make_llm().ainvoke([prompt, first, result])
    assert second.content == "Resolve conflict"
    assert requests[0]["tool_choice"] == {"type": "function", "name": "promote_to_product"}
    output = requests[1]["input"][-1]
    assert output["type"] == "function_call_output" and output["call_id"] == "call-1"
    assert all(text in output["output"] for text in ("intro.md", "draft", "published"))


@pytest.mark.parametrize("provider,key", [("bedrock", ""), ("bedrock_mantle", "test-key")])
def test_bedrock_wizard(monkeypatch, provider, key):
    from InquirerPy import inquirer

    from onemancompany.onboard import _step_llm

    def prompt(result):
        return SimpleNamespace(execute=lambda: result)

    inputs = iter(["eu-west-1", "example.model-v1:0"])
    monkeypatch.setattr(inquirer, "select", lambda **kwargs: prompt(provider))
    monkeypatch.setattr(inquirer, "secret", lambda **kwargs: prompt(key))
    monkeypatch.setattr(inquirer, "text", lambda **kwargs: prompt(next(inputs)))
    assert _step_llm(MagicMock()) == (
        provider, key, "example.model-v1:0", bedrock.regional_endpoint(provider, "eu-west-1"), "",
    )
