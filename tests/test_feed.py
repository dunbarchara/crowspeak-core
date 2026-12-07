"""The learner feed, the turn queue, and what happens when someone leaves mid-reply."""

import asyncio

import pytest
from conftest import GOOD_ANALYSIS, FakeAnalyzerLLM, FakeLLM, GatedLLM, new_session, settle, talk
from test_session import another_learner

from crowspeak_engine import (
    CorrectionsReady,
    EngineError,
    Features,
    InteractionPrefs,
    LearnerMessage,
    ParticipantJoined,
    ParticipantLeft,
    QueueFull,
    TranscriptDelta,
    TurnCompleted,
    TurnFinished,
    TurnSkipped,
    TurnStarted,
)


@pytest.fixture
def gated():
    return GatedLLM()


@pytest.fixture
def session(gated, learner):
    return new_session(gated, learner)


def kinds(events):
    return [type(e) for e in events]


def contents(conv):
    return [m.content for m in conv.history]


async def test_a_turn_arrives_on_the_feed_in_order(learner):
    session = new_session(FakeLLM(), learner)
    feed = session.subscribe(learner.id)
    conv = talk(session)
    message_id = await conv.send_text(learner.id, "hi")
    await session.wait_idle()
    events = feed.drain()

    assert kinds(events) == [
        ParticipantJoined,
        LearnerMessage,
        TurnStarted,
        TranscriptDelta,
        TranscriptDelta,
        TranscriptDelta,
        TurnCompleted,
        TurnFinished,
    ]
    assert events[1].message.id == message_id
    assert {e.conversation_id for e in events} == {conv.conversation_id}


async def test_nothing_is_replayed_to_a_late_subscriber(learner):
    session = new_session(FakeLLM(), learner)
    await talk(session).send_text(learner.id, "hi")
    await session.wait_idle()
    assert session.subscribe(learner.id).drain() == []


async def test_feeds_only_carry_the_learners_own_conversations(learner):
    session = new_session(FakeLLM(), learner)
    other = session.join(another_learner())
    mine, theirs = session.subscribe(learner.id), session.subscribe(other.id)
    await session.converse(learner.id, "default").send_text(learner.id, "hi")
    await session.wait_idle()
    assert mine.drain() and theirs.drain() == []


async def test_closing_the_session_ends_feeds(session, learner):
    feed = session.subscribe(learner.id)
    await session.close()
    assert [e async for e in feed] == []
    with pytest.raises(RuntimeError, match="closed"):
        session.subscribe(learner.id)
    with pytest.raises(RuntimeError, match="closed"):
        talk(session)


async def test_only_a_participant_can_send(session, learner):
    with pytest.raises(KeyError):
        await talk(session).send_text("stranger", "hi")


async def test_a_waiting_message_is_shown_at_once_and_answers_the_full_reply(
    session, learner, gated
):
    feed = session.subscribe(learner.id)
    conv = talk(session)
    await conv.send_text(learner.id, "one")
    await settle()
    feed.drain()
    await conv.send_text(learner.id, "two")

    assert kinds(feed.drain()) == [LearnerMessage]
    assert contents(conv) == ["one"]
    assert [m.content for m in conv.pending] == ["two"]

    gated.gate.set()
    await session.wait_idle()

    assert contents(conv) == ["one", "Hello world", "two", "Hello world"]
    sent = [m["content"] for m in gated.calls[1] if m["role"] != "system"]
    assert sent == ["one", "Hello world", "two"]
    assert conv.pending == [] and not conv.busy


async def test_at_most_five_messages_wait(session, learner, gated):
    conv = talk(session)
    for i in range(6):  # one in flight, five waiting
        await conv.send_text(learner.id, str(i))
    with pytest.raises(QueueFull):
        await conv.send_text(learner.id, "too many")
    gated.gate.set()
    await session.wait_idle()
    assert len(conv.history) == 12


async def test_a_failed_reply_does_not_clear_the_queue(learner):
    class FailsOnce(FakeLLM):
        async def stream(self, messages):
            self.calls.append(messages)
            if len(self.calls) == 1:
                raise RuntimeError("boom")
            yield "ok"

    session = new_session(FailsOnce(), learner)
    feed = session.subscribe(learner.id)
    conv = talk(session)
    first = await conv.send_text(learner.id, "one")
    await conv.send_text(learner.id, "two")
    await session.wait_idle()

    assert [e.message_id for e in feed.drain() if isinstance(e, EngineError)] == [first]
    assert contents(conv) == ["two", "ok"]


async def test_the_next_turn_waits_for_corrections(es_learner):
    gate = asyncio.Event()
    npc = FakeLLM(chunks=("Hola",))
    analyzer = FakeAnalyzerLLM(result=GOOD_ANALYSIS, gate=gate)
    session = new_session(npc, es_learner, analyzer_llm=analyzer)
    feed = session.subscribe(es_learner.id)
    conv = talk(
        session,
        prefs=InteractionPrefs(learner_input_language="es-MX"),
        features=Features(corrections=True),
    )
    await conv.send_text(es_learner.id, "uno")
    await conv.send_text(es_learner.id, "dos")
    await settle()
    assert len(npc.calls) == 1  # the reply is done, but its corrections are not
    gate.set()
    await session.wait_idle()
    assert len(npc.calls) == 2
    assert len([e for e in feed.drain() if isinstance(e, CorrectionsReady)]) == 2


async def test_walking_away_mid_reply_still_saves_the_full_reply(session, learner, gated):
    feed = session.subscribe(learner.id)
    conv = talk(session)
    await conv.send_text(learner.id, "one")
    second = await conv.send_text(learner.id, "never answered")
    await settle()
    conv.remove_participant(learner.id)
    events = feed.drain()
    assert [e.message_id for e in events if isinstance(e, TurnSkipped)] == [second]
    assert ParticipantLeft in kinds(events)

    gated.gate.set()
    await session.wait_idle()

    assert contents(conv) == ["one", "Hello world"]
    assert not conv.history[-1].interrupted
    assert [m.content for m in session.relationship(learner.id, "default").history] == [
        "one",
        "Hello world",
    ]
    assert TurnCompleted in kinds(feed.drain())


async def test_coming_back_mid_reply_reopens_the_same_conversation(session, learner, gated):
    conv = talk(session)
    await conv.send_text(learner.id, "one")
    await settle()
    conv.remove_participant(learner.id)
    back = talk(session)
    assert back is conv and back.active
    await back.send_text(learner.id, "two")
    gated.gate.set()
    await session.wait_idle()
    assert contents(conv) == ["one", "Hello world", "two", "Hello world"]


async def test_leaving_the_session_mid_reply_still_saves_it(session, learner, gated):
    feed = session.subscribe(learner.id)
    conv = talk(session)
    await conv.send_text(learner.id, "one")
    session.leave(learner.id)  # before the worker has even started
    gated.gate.set()
    await session.wait_idle()
    assert contents(conv) == ["one", "Hello world"]
    assert feed.closed
