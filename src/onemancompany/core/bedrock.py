"""Regional Amazon Bedrock clients shared by hosted agents and connection checks."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from langchain_core.language_models import BaseChatModel


PROVIDERS = {"bedrock", "bedrock_mantle"}
_REGION = r"[a-z]{2}(?:-[a-z0-9]+)+-\d+"


def regional_endpoint(provider: str, region: str) -> str:
    if not re.fullmatch(_REGION, region):
        raise ValueError("Enter an AWS Region such as us-east-1.")
    if provider == "bedrock_mantle":
        return f"https://bedrock-mantle.{region}.api.aws/v1"
    return f"https://bedrock-runtime.{region}.amazonaws.com"


def build_bedrock_model(
    provider: str,
    model: str,
    api_key: str,
    base_url: str = "",
    *,
    temperature: float | None = None,
    timeout: float = 300,
) -> BaseChatModel:
    from onemancompany.core.config import settings

    if not api_key and settings.default_api_provider != provider:
        raise ValueError(
            "Select Bedrock as the company default to use AWS credentials."
        )
    if not base_url and settings.default_api_provider == provider:
        base_url = settings.default_api_base_url
    base_url = base_url.rstrip("/") or regional_endpoint(
        provider, settings.aws_region or settings.aws_default_region or "us-east-1"
    )
    pattern = (
        rf"https://bedrock-mantle\.({_REGION})\.api\.aws/(?:openai/)?v1"
        if provider == "bedrock_mantle"
        else rf"https://bedrock-runtime\.({_REGION})\.amazonaws\.com"
    )
    match = re.fullmatch(pattern, base_url)
    if not match:
        raise ValueError(
            "The Bedrock endpoint must match the selected AWS service and Region."
        )
    region = match.group(1)

    try:
        # Keep the native LangChain Converse client for Runtime by default.
        # Other APIs share LangChain's tool and image codecs.
        prefix, separator, _ = model.partition("/")
        if provider == "bedrock_mantle" or (
            separator and prefix in {"chat", "invoke", "messages", "responses"}
        ):
            import httpx
            from langchain_openai import ChatOpenAI
            from openai import AsyncOpenAI, OpenAI

            from .bedrock_transport import AsyncBedrockTransport, BedrockTransport

            if provider == "bedrock":
                base_url += "/openai/v1"
            # A placeholder satisfies the SDK constructor for IAM. Both transports
            # build the final AWS headers from scratch on each attempt.
            key = api_key or "aws-sigv4"
            sync = OpenAI(
                base_url=base_url,
                api_key=key,
                timeout=timeout,
                http_client=httpx.Client(
                    transport=BedrockTransport(base_url, iam=not api_key)
                ),
            )
            asynchronous = AsyncOpenAI(
                base_url=base_url,
                api_key=key,
                timeout=timeout,
                http_client=httpx.AsyncClient(
                    transport=AsyncBedrockTransport(base_url, iam=not api_key)
                ),
            )
            return ChatOpenAI(
                model=model,
                base_url=base_url,
                api_key=None,
                client=sync.chat.completions,
                async_client=asynchronous.chat.completions,
                root_client=sync,
                root_async_client=asynchronous,
                use_responses_api=False,
                stream_usage=True,
                temperature=temperature,
            )

        import boto3
        from botocore import UNSIGNED
        from botocore.config import Config
        from langchain_aws import ChatBedrockConverse
    except ImportError as exc:
        raise RuntimeError(
            "Install the Bedrock extra with uv sync --extra bedrock."
        ) from exc

    # LangChain's api_key option writes to os.environ. Give each employee a
    # separate session instead, including for streamed tool calls.
    session = boto3.Session(region_name=region)
    config = Config(
        signature_version=UNSIGNED if api_key else "v4",
        read_timeout=timeout,
        ignore_configured_endpoint_urls=True,
    )
    if api_key:

        def add_token(request, **_kwargs):
            request.headers["Authorization"] = f"Bearer {api_key}"

        session.events.register("before-send.bedrock-runtime", add_token)
        session.events.register("before-send.bedrock", add_token)
    return ChatBedrockConverse(
        model=model.removeprefix("converse/"),
        region_name=region,
        temperature=temperature,
        api_key=None,
        client=session.client("bedrock-runtime", config=config, endpoint_url=base_url),
        bedrock_client=session.client("bedrock", config=config),
    )
