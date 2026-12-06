"""`reasoning_effort` reaches the request when set and is absent otherwise; temperature and
token limits are never sent. A fake client captures the request; nothing touches the network."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from crowspeak_engine.llm import (
    JOB_CORRECTIONS,
    JOB_NPC,
    ProviderConfig,
    build_provider,
    providers_from_env,
)
from crowspeak_engine.llm.azure_openai import AzureOpenAIProvider
from crowspeak_engine.llm.local import LocalOpenAIProvider

AZURE = ProviderConfig(
    kind="azure", endpoint="https://x.services.ai.azure.com", api_key="k", model="gpt-6.1-terra"
)


class _Stream:
    def __aiter__(self):
        return self._chunks()

    async def _chunks(self):
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="hi"))])


class FakeClient:
    def __init__(self):
        self.requests: list[dict] = []
        message = SimpleNamespace(content="{}")
        self._reply = SimpleNamespace(choices=[SimpleNamespace(message=message)])
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.requests.append(kwargs)
        return _Stream() if kwargs.get("stream") else self._reply


async def _both(provider):
    """Run one streamed call and one JSON call; return the two requests."""
    provider._client = FakeClient()
    assert [d async for d in provider.stream([{"role": "user", "content": "x"}])] == ["hi"]
    await provider.complete_json([{"role": "user", "content": "x"}], {"type": "object"})
    return provider._client.requests


@pytest.mark.parametrize("config", [AZURE, ProviderConfig(kind="local")], ids=["azure", "local"])
async def test_effort_is_sent_on_both_paths_when_set(config):
    stream, json_call = await _both(build_provider(replace(config, reasoning_effort="low")))

    assert stream["reasoning_effort"] == "low"
    assert json_call["reasoning_effort"] == "low"


@pytest.mark.parametrize("config", [AZURE, ProviderConfig(kind="local")], ids=["azure", "local"])
async def test_effort_is_absent_when_unset_and_nothing_else_is_added(config):
    stream, json_call = await _both(build_provider(config))

    assert "reasoning_effort" not in stream and "reasoning_effort" not in json_call
    for request in (stream, json_call):
        assert not {"temperature", "max_tokens", "max_completion_tokens"} & request.keys()


async def test_json_requests_stay_strict_json_schema():
    _, json_call = await _both(build_provider(replace(AZURE, reasoning_effort="none")))

    assert json_call["response_format"]["type"] == "json_schema"
    assert json_call["response_format"]["json_schema"]["strict"] is True
    assert json_call["reasoning_effort"] == "none"


def test_azure_without_a_version_uses_the_v1_route():
    provider = build_provider(AZURE)

    assert isinstance(provider, AzureOpenAIProvider)
    assert str(provider._client.base_url) == "https://x.services.ai.azure.com/openai/v1/"


def test_azure_with_a_version_uses_the_dated_route():
    provider = build_provider(replace(AZURE, api_version="2025-03-01-preview"))

    assert provider._client._api_version == "2025-03-01-preview"


def test_describe_shows_the_effort_without_the_key():
    text = build_provider(replace(AZURE, api_key="sekrit", reasoning_effort="low")).describe()

    assert "effort=low" in text and "sekrit" not in text
    assert "effort" not in build_provider(AZURE).describe()


# --- environment mapping ---------------------------------------------------------------


def _azure_env(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "azure")
    monkeypatch.setenv("AZURE_OPENAI_ENDPOINT", "https://x.services.ai.azure.com")
    monkeypatch.setenv("AZURE_OPENAI_API_KEY", "k")
    monkeypatch.setenv("AZURE_OPENAI_DEPLOYMENT", "gpt-6.1-terra")


def test_env_default_effort_applies_to_every_job(monkeypatch):
    _azure_env(monkeypatch)
    monkeypatch.setenv("LLM_REASONING_EFFORT", "none")
    monkeypatch.setenv("LLM_CORRECTIONS_MODEL", "gpt-6.2-sol")

    providers = providers_from_env()

    assert providers.default._reasoning_effort == "none"
    assert providers.for_job(JOB_CORRECTIONS, "json")._reasoning_effort == "none"


def test_env_job_effort_overrides_the_default_for_that_job_only(monkeypatch):
    _azure_env(monkeypatch)
    monkeypatch.setenv("LLM_REASONING_EFFORT", "none")
    monkeypatch.setenv("LLM_CORRECTIONS_REASONING_EFFORT", "medium")

    providers = providers_from_env()

    assert providers.for_job(JOB_CORRECTIONS, "json")._reasoning_effort == "medium"
    assert providers.for_job(JOB_NPC)._reasoning_effort == "none"


def test_env_without_effort_leaves_it_unset(monkeypatch):
    _azure_env(monkeypatch)
    monkeypatch.setenv("LLM_PROVIDER", "local")

    provider = providers_from_env().default

    assert isinstance(provider, LocalOpenAIProvider)
    assert provider._reasoning_effort is None
