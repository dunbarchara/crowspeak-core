"""Shared streaming loop for OpenAI-compatible chat-completions clients."""

from __future__ import annotations

from typing import AsyncIterator


def _effort(reasoning_effort: str | None) -> dict:
    """`reasoning_effort` is sent only when set, so models without it are never sent it.
    No temperature or token limit is ever sent: reasoning models reject temperature."""
    return {"reasoning_effort": reasoning_effort} if reasoning_effort else {}


async def stream_deltas(
    client, model: str, messages: list[dict], reasoning_effort: str | None = None
) -> AsyncIterator[str]:
    response = await client.chat.completions.create(
        model=model, messages=messages, stream=True, **_effort(reasoning_effort)
    )
    async for chunk in response:
        # Content-filter chunks arrive with no choices.
        if chunk.choices and chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content


async def complete_json(
    client, model: str, messages: list[dict], schema: dict, reasoning_effort: str | None = None
) -> str:
    """One non-streaming call whose reply must match `schema`; returns the JSON text."""
    response = await client.chat.completions.create(
        model=model,
        messages=messages,
        response_format={
            "type": "json_schema",
            "json_schema": {"name": "analysis", "schema": schema, "strict": True},
        },
        **_effort(reasoning_effort),
    )
    return response.choices[0].message.content or ""
