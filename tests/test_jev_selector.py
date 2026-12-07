"""The Jev speaker selector against a mock transport: request shape, parsing, thresholds,
retries inside the deadline, and errors. No network."""

import json
import logging

import httpx
import pytest

from crowspeak_engine import (
    JevError,
    JevSpeakerSelector,
    LanguageProfile,
    Npc,
    SpeakerRequest,
    SpokenLine,
    speaker_selector_from_env,
)


def npc(id, name, persona="", **kw):
    return Npc(id=id, name=name, persona=persona, language=LanguageProfile(native="es-MX"), **kw)


HARU = npc("haru", "Haru", "You are Haru, a baker. You love bread.")
KENJI = npc("kenji", "Kenji", "You are Kenji, a fisherman.", understands=frozenset({"ja"}))
REQUEST = SpeakerRequest(
    lines=(
        SpokenLine("ana", "Ana", "Hola a todos"),
        SpokenLine("haru", "Haru", "¡Hola, Ana!"),
        SpokenLine("ana", "Ana", "¿Está fresco el pan?"),
    ),
    npcs=(HARU, KENJI),
)


def answer(nobody=0.05, haru=0.9, kenji=0.05):
    return {
        "model": "jev-1.14.0",
        "answers": {
            "who": {
                "type": "choice",
                "choice": "Haru",
                "confidence": haru,
                "probabilities": {"Haru": haru, "Kenji": kenji, "(nobody)": nobody},
            }
        },
        "usage": {"input_tokens": 300, "output_tokens": 40},
    }


class Clock:
    """A fake clock whose sleep advances it, so deadlines are testable without waiting."""

    def __init__(self):
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


def selector(handler, clock=None, **kw):
    clock = clock or Clock()
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return (
        JevSpeakerSelector("key-123", client=client, sleep=clock.sleep, clock=clock, **kw),
        clock,
    )


async def test_request_shape_and_a_reply():
    seen = []

    def handler(request):
        seen.append(
            (request.url.path, request.headers["authorization"], json.loads(request.content))
        )
        return httpx.Response(200, json=answer())

    sel, _ = selector(handler)
    assert await sel.select(REQUEST) == "haru"

    path, auth, body = seen[0]
    assert path == "/v1/systemone" and auth == "Bearer key-123"
    assert body["model"] == "jev-1.14.0"
    assert body["state"][-1] == {"speaker": "Ana", "text": "¿Está fresco el pan?"}
    assert [s["speaker"] for s in body["state"]] == ["Ana", "Haru", "Ana"]
    assert set(body["questions"]) == {"who"}
    who = body["questions"]["who"]
    assert who["type"] == "choice" and set(who["criteria"]) == {"Haru", "Kenji", "(nobody)"}
    assert who["criteria"]["Haru"] == "Haru: You are Haru, a baker."
    assert "Only understands ja" in who["criteria"]["Kenji"]


async def test_nobody_replies_only_when_that_option_is_clearly_likely():
    sel, _ = selector(lambda r: httpx.Response(200, json=answer(nobody=0.7, haru=0.2, kenji=0.1)))
    assert await sel.select(REQUEST) is None
    sel, _ = selector(lambda r: httpx.Response(200, json=answer(nobody=0.6, haru=0.3, kenji=0.1)))
    assert await sel.select(REQUEST) is None  # at the threshold
    sel, _ = selector(lambda r: httpx.Response(200, json=answer(nobody=0.59, haru=0.3, kenji=0.11)))
    assert await sel.select(REQUEST) == "haru"
    sel, _ = selector(
        lambda r: httpx.Response(200, json=answer(nobody=0.7, haru=0.2, kenji=0.1)),
        silence_threshold=0.8,
    )
    assert await sel.select(REQUEST) == "haru"


async def test_a_low_probability_speaker_still_replies_when_nobody_is_unlikely():
    """No clear next speaker is not a reason for silence: the best of several NPCs replies."""
    sel, _ = selector(lambda r: httpx.Response(200, json=answer(nobody=0.2, haru=0.3, kenji=0.5)))
    assert await sel.select(REQUEST) == "kenji"
    sel, _ = selector(lambda r: httpx.Response(200, json=answer(nobody=0.3, haru=0.35, kenji=0.35)))
    assert await sel.select(REQUEST) in {"haru", "kenji"}


async def test_options_fall_back_to_ids_when_names_clash():
    twin = npc("kenji2", "Haru", "You are another Haru.")
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        body = {
            "answers": {
                "who": {
                    "probabilities": {"haru": 0.1, "kenji2": 0.8, "(nobody)": 0.1},
                }
            }
        }
        return httpx.Response(200, json=body)

    sel, _ = selector(handler)
    assert await sel.select(SpeakerRequest(REQUEST.lines, (HARU, twin))) == "kenji2"
    assert set(seen[0]["questions"]["who"]["criteria"]) == {"haru", "kenji2", "(nobody)"}


async def test_no_candidates_means_nobody_without_a_request():
    def handler(request):
        raise AssertionError("no request expected")

    sel, _ = selector(handler)
    assert await sel.select(SpeakerRequest(REQUEST.lines, ())) is None


async def test_a_retryable_status_is_retried_with_backoff_then_succeeds():
    replies = [httpx.Response(429), httpx.Response(529), httpx.Response(200, json=answer())]
    sel, clock = selector(lambda r: replies.pop(0))

    assert await sel.select(REQUEST) == "haru"
    assert len(clock.sleeps) == 2
    assert 0.25 <= clock.sleeps[0] <= 0.32 and 0.5 <= clock.sleeps[1] <= 0.65


async def test_transport_errors_are_retried():
    calls = []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json=answer())

    sel, _ = selector(handler)
    assert await sel.select(REQUEST) == "haru"
    assert len(calls) == 2


async def test_gives_up_after_the_retries_without_leaking_anything():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503, text="Ana: ¿Está fresco el pan? key-123")

    sel, _ = selector(handler)
    with pytest.raises(JevError) as caught:
        await sel.select(REQUEST)
    assert len(calls) == 3  # one try and two retries
    assert "503" in str(caught.value)
    assert "key-123" not in str(caught.value) and "pan" not in str(caught.value)


async def test_a_client_error_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(400, json={"error": "bad"})

    sel, _ = selector(handler)
    with pytest.raises(JevError, match="rejected"):
        await sel.select(REQUEST)
    assert len(calls) == 1


async def test_the_deadline_stops_retries_early():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"retry-after": "3"})

    sel, clock = selector(handler, deadline=4.0)
    with pytest.raises(JevError, match="timed out"):
        await sel.select(REQUEST)
    assert len(calls) == 2  # the second wait (3 s more) would pass 4 s, so it stops
    assert clock.now < 4.0


@pytest.mark.parametrize(
    "body",
    [
        {"answers": {}},
        {"answers": {"who": {"probabilities": {"Haru": "high"}}}},
        {"answers": {"who": {"probabilities": {"(nobody)": 0.4, "Somebody": 0.6}}}},
    ],
)
async def test_unusable_answers_raise(body):
    sel, _ = selector(lambda r: httpx.Response(200, json=body))
    with pytest.raises(JevError):
        await sel.select(REQUEST)


async def test_a_body_that_is_not_json_raises():
    sel, _ = selector(lambda r: httpx.Response(200, text="<html>"))
    with pytest.raises(JevError, match="unreadable"):
        await sel.select(REQUEST)


async def test_logging_has_no_message_text(caplog):
    sel, _ = selector(lambda r: httpx.Response(200, json=answer()))
    with caplog.at_level(logging.INFO, logger="crowspeak_engine.jev_selector"):
        await sel.select(REQUEST)

    (record,) = caplog.records
    text = record.getMessage()
    assert "decision=reply" in text and "nobody_probability=0.05" in text
    assert "input_tokens=300" in text and "attempts=1" in text
    assert "pan" not in text and "key-123" not in text


def test_threshold_is_validated():
    with pytest.raises(ValueError):
        JevSpeakerSelector("k", silence_threshold=1.5)
    with pytest.raises(ValueError):
        JevSpeakerSelector("")


def test_from_env(monkeypatch):
    assert speaker_selector_from_env() is None  # the autouse fixture cleared the environment
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setenv("TYPESAFE_SILENCE_THRESHOLD", "0.7")
    selector_ = speaker_selector_from_env()
    assert isinstance(selector_, JevSpeakerSelector) and selector_.silence_threshold == 0.7
    assert "k" not in selector_.describe().replace("jev", "").replace("model", "")


async def test_in_a_group_conversation_an_error_means_nobody_replies():
    """End to end through the engine: a failing Jev gives SelectorError and keeps the message."""
    from conftest import FakeLLM, new_session

    from crowspeak_engine import Learner, Proficiency, SelectorError, Target

    ana = Learner(
        LanguageProfile(native="en", target=Target("es-MX", Proficiency.A2)), id="ana", name="Ana"
    )
    sel, _ = selector(lambda r: httpx.Response(400))
    llm = FakeLLM()
    session = new_session(llm, ana, default_npc=False, speaker_selector=sel)
    session.add_npc(HARU)
    session.add_npc(KENJI)
    conv = session.create_conversation(["haru", "kenji"])
    conv.add_participant("ana")
    feed = session.subscribe("ana")
    await conv.send_text("ana", "Hola")
    events = []
    async for event in feed:
        events.append(event)
        if type(event).__name__ == "TurnFinished":
            break
    assert any(isinstance(e, SelectorError) for e in events)
    assert llm.calls == [] and [m.content for m in conv.history] == ["Hola"]
