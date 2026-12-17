"""Send one opt-in, billable request through the company model factory."""

from __future__ import annotations

import asyncio
import os


async def main() -> None:
    surface = os.environ["BEDROCK_TEST_SURFACE"]
    endpoint, api = surface.split("-", 1)
    mode = os.environ.get("BEDROCK_TEST_MODE", "text")
    stream = os.environ.get("BEDROCK_TEST_STREAM") == "1"
    # Reasoning can count against the completion budget before a tool call.
    budget = 512 if mode == "tool" and api in {"chat", "responses"} else 128
    key = os.getenv("AWS_BEARER_TOKEN_BEDROCK")
    if endpoint not in {"runtime", "mantle"} or api not in {
        "chat",
        "responses",
        "messages",
        "invoke",
        "converse",
    }:
        raise ValueError("Select one Bedrock API")
    tools = []
    content: str | list[str | dict] = "Reply only OK."
    if mode == "tool":
        content = "Call locate now with city Paris. Return only the tool call."
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "locate",
                    "description": "Locate a city",
                    "parameters": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                        "required": ["city"],
                    },
                },
            }
        ]
    if mode == "image":
        # A synthetic 48 by 48 blue PNG.
        png = "iVBORw0KGgoAAAANSUhEUgAAADAAAAAwCAIAAADYYG7QAAAAQUlEQVR4nO3OQQ0AMBAEofNvupWx8yBBAHf3YvYDISEhoZj9QEhISChmPxASEhKK2Q+EhISEYvYDISEhoZj9oB368AX3eWaj93YAAAAASUVORK5CYII="
        content = [
            {"type": "text", "text": "Reply in one word with the main color shown."},
            {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{png}"}},
        ]
    from langchain_core.messages import AIMessage, HumanMessage

    from onemancompany.agents.base import make_llm
    from onemancompany.core.config import settings

    settings.default_api_provider = (
        "bedrock_mantle" if endpoint == "mantle" else "bedrock"
    )
    settings.default_llm_model = f"{api}/{os.environ['BEDROCK_TEST_MODEL']}"
    settings.default_api_base_url = ""
    settings.aws_region = "us-east-1"
    settings.aws_bearer_token_bedrock = key or ""
    client = make_llm()
    if tools:
        client = client.bind_tools(tools)
    request = [HumanMessage(content=content)]
    if stream:
        answer = None
        async for chunk in client.astream(request, max_tokens=budget):
            answer = chunk if answer is None else answer + chunk
    else:
        answer = await client.ainvoke(request, max_tokens=budget)
    if not isinstance(answer, AIMessage):
        raise TypeError("Expected an AI message")
    if mode == "tool":
        if not any(
            tc["name"] == "locate" and tc["args"].get("city") == "Paris"
            for tc in answer.tool_calls
        ):
            raise ValueError("Unexpected tool call")
    else:
        text = str(answer.content).lower()
        if ("blue" if mode == "image" else "ok") not in text or "<reasoning>" in text:
            raise ValueError("No expected visible answer")
    print("Bedrock check passed")


if __name__ == "__main__":
    asyncio.run(asyncio.wait_for(main(), timeout=60))
