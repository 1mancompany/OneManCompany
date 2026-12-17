"""HTTPX transport for Bedrock-backed Chat Completions clients.

Adapt before signing and before the SDK parses a reply. No AWS credential
material is included in the model ID or the serialized conversation.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator

import httpx

from .bedrock_wire import Route, Stream


def _prepare(
    request: httpx.Request, base: str, iam: bool
) -> tuple[httpx.Request, Route | None, bool]:
    urls = {base + "/chat/completions", base + "/responses", base + "/models"}
    if str(request.url) not in urls or request.headers["host"] != request.url.host:
        raise ValueError("Bedrock request left its configured endpoint")

    token = None
    if not iam:
        token = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if not token:
            raise ValueError("Missing Bedrock API key")

    if request.method == "GET" and request.url.path.endswith("/models"):
        route = Route(base, "catalog")
        url = str(request.url)
        data = b""
        headers = route.headers(token, False)
        stream = passthrough = True
    else:
        original = json.loads(request.content)
        route = Route(base, original["model"])
        stream = bool(original.get("stream"))
        passthrough = request.url.path.endswith("/responses")
        if passthrough:
            url = str(request.url)
            payload = {**original, "model": route.model, "store": False}
            headers = Route(base, "responses/" + route.model).headers(token, stream)
        else:
            url = route.url(stream)
            payload = route.payload(original)
            headers = route.headers(token, stream)
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()

    headers["Accept-Encoding"] = "identity"
    if iam:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        from botocore.session import get_session

        credentials = get_session().get_credentials()
        if credentials is None:
            raise ValueError("No AWS credentials available for Bedrock")
        aws = AWSRequest(method=request.method, url=url, data=data, headers=headers)
        SigV4Auth(
            credentials.get_frozen_credentials(), route.service, route.region
        ).add_auth(aws)
        headers.update(aws.headers.items())
    aws_request = httpx.Request(
        request.method,
        url,
        headers=headers,
        content=data,
        extensions=request.extensions,
    )
    return aws_request, None if passthrough else route, stream


class _AsyncEvents(httpx.AsyncByteStream):
    def __init__(self, response: httpx.Response, route: Route) -> None:
        self.response = response
        self.decoder = Stream(route)

    async def __aiter__(self) -> AsyncIterator[bytes]:
        async for data in self.response.aiter_bytes():
            for event in self.decoder.feed(data):
                yield event
        yield self.decoder.end()

    async def aclose(self) -> None:
        await self.response.aclose()


class AsyncBedrockTransport(httpx.AsyncBaseTransport):
    def __init__(
        self, base: str, *, iam: bool, inner: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.base = base.rstrip("/")
        self.iam = iam
        self.inner = inner or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        if self.iam:
            prepared, route, stream = await asyncio.to_thread(
                _prepare, request, self.base, True
            )
        else:
            prepared, route, stream = _prepare(request, self.base, False)
        response = await self.inner.handle_async_request(prepared)
        if not response.is_success or route is None:
            return response
        if stream:
            return httpx.Response(
                response.status_code,
                headers={"Content-Type": "text/event-stream"},
                stream=_AsyncEvents(response, route),
            )
        await response.aread()
        data = response.json()
        if data.get("error"):
            return response
        return httpx.Response(response.status_code, json=route.completion(data))

    async def aclose(self) -> None:
        await self.inner.aclose()


class _Events(httpx.SyncByteStream):
    def __init__(self, response: httpx.Response, route: Route) -> None:
        self.response = response
        self.decoder = Stream(route)

    def __iter__(self) -> Iterator[bytes]:
        for data in self.response.iter_bytes():
            yield from self.decoder.feed(data)
        yield self.decoder.end()

    def close(self) -> None:
        self.response.close()


class BedrockTransport(httpx.BaseTransport):
    def __init__(
        self, base: str, *, iam: bool, inner: httpx.BaseTransport | None = None
    ) -> None:
        self.base = base.rstrip("/")
        self.iam = iam
        self.inner = inner or httpx.HTTPTransport()

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        request.read()
        prepared, route, stream = _prepare(request, self.base, self.iam)
        response = self.inner.handle_request(prepared)
        if not response.is_success or route is None:
            return response
        if stream:
            return httpx.Response(
                response.status_code,
                headers={"Content-Type": "text/event-stream"},
                stream=_Events(response, route),
            )
        response.read()
        data = response.json()
        if data.get("error"):
            return response
        return httpx.Response(response.status_code, json=route.completion(data))

    def close(self) -> None:
        self.inner.close()
