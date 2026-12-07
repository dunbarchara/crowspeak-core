"""Azure AI Foundry (Azure OpenAI) streaming provider."""

from __future__ import annotations

from typing import AsyncIterator

from openai import AsyncAzureOpenAI, AsyncOpenAI

from ._openai_stream import complete_json, stream_deltas


class AzureOpenAIProvider:
    """With no `api_version`, talks to the resource's v1 route (`<endpoint>/openai/v1/`),
    which needs no version and serves current models. With one, uses the dated route."""

    def __init__(
        self,
        *,
        endpoint: str,
        api_key: str,
        deployment: str,
        api_version: str | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        self._deployment = deployment
        self._endpoint = endpoint
        self._reasoning_effort = reasoning_effort
        self._client: AsyncOpenAI
        if api_version:
            self._client = AsyncAzureOpenAI(
                azure_endpoint=endpoint, api_key=api_key, api_version=api_version
            )
        else:
            self._client = AsyncOpenAI(
                base_url=f"{endpoint.rstrip('/')}/openai/v1/", api_key=api_key
            )

    def describe(self) -> str:
        effort = f" effort={self._reasoning_effort}" if self._reasoning_effort else ""
        return f"azure deployment={self._deployment} endpoint={self._endpoint}{effort}"

    async def stream(self, messages: list[dict]) -> AsyncIterator[str]:
        async for delta in stream_deltas(
            self._client, self._deployment, messages, self._reasoning_effort
        ):
            yield delta

    async def complete_json(self, messages: list[dict], schema: dict) -> str:
        return await complete_json(
            self._client, self._deployment, messages, schema, self._reasoning_effort
        )
