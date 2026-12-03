import pytest
from conftest import FakeLLM, new_session, talk

from crowspeak_engine import (
    Features,
    InMemoryRelationshipStore,
    InteractionPrefs,
    Message,
)
from crowspeak_engine.conversation import npc_context


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def timed(llm, learner, clock):
    """A session with a controllable clock and a one-hour window."""
    session = new_session(llm, learner, clock=clock, resume_window=3600)
    return session


async def say(conv, text="hi"):
    return [e async for e in conv.send_text(text)]


async def test_messages_record_author_audience_conversation_and_time(timed, learner, clock):
    conv = talk(timed)
    await say(conv)
    user, reply = conv.history
    pair = frozenset({learner.id, "default"})
    assert (user.author_id, reply.author_id) == (learner.id, "default")
    assert user.audience == reply.audience == pair
    assert user.conversation_id == reply.conversation_id == conv.conversation_id
    assert user.timestamp == reply.timestamp == clock.now


async def test_relationship_receives_the_one_on_one_history(timed, learner):
    conv = talk(timed)
    await say(conv)
    rel = timed.relationship(learner.id, "default")
    assert rel.history == conv.history and len(rel.history) == 2


async def test_walking_away_makes_the_conversation_inactive(timed, learner):
    conv = talk(timed)
    conv.remove_participant(learner.id)
    assert not conv.active and timed.conversations == {}
    with pytest.raises(RuntimeError, match="ended"):
        await say(conv)
    with pytest.raises(KeyError):
        conv.remove_participant(learner.id)


async def test_resume_inside_the_window_reuses_the_conversation(timed, learner, clock):
    conv = talk(timed)
    await say(conv)
    conv.remove_participant(learner.id)
    clock.now += 600
    again = talk(timed)
    assert again is not conv
    assert again.conversation_id == conv.conversation_id
    assert [m.content for m in again.history] == [m.content for m in conv.history]


async def test_resume_at_the_window_edge_but_not_past_it(timed, learner, clock):
    conv = talk(timed)
    await say(conv)
    sent = conv.history[-1].timestamp
    conv.remove_participant(learner.id)

    clock.now = sent + 3600  # exactly at the window: still resumes
    at_edge = talk(timed)
    assert at_edge.conversation_id == conv.conversation_id
    at_edge.remove_participant(learner.id)

    clock.now = sent + 3601  # past it: a new conversation, no history
    fresh = talk(timed)
    assert fresh.conversation_id != conv.conversation_id
    assert fresh.history == []


async def test_a_new_conversation_sends_the_model_nothing_from_before(timed, learner, clock, llm):
    old = talk(timed)
    await say(old, "old news")
    old.remove_participant(learner.id)
    clock.now += 7200
    fresh = talk(timed)
    await say(fresh, "hello again")
    sent = [m["content"] for m in llm.calls[-1] if m["role"] != "system"]
    assert sent == ["hello again"]
    # the old messages are still in the relationship
    assert len(timed.relationship(learner.id, "default").history) == 4


async def test_resume_does_not_duplicate_history(timed, learner, clock):
    conv = talk(timed)
    await say(conv)
    conv.remove_participant(learner.id)
    again = talk(timed)
    await say(again, "second")
    assert len(again.history) == 4
    assert len(timed.relationship(learner.id, "default").history) == 4


async def test_the_window_is_measured_from_the_last_message(timed, learner, clock):
    conv = talk(timed)
    await say(conv)
    clock.now += 3000
    await say(conv, "still here")
    conv.remove_participant(learner.id)
    clock.now += 3000  # 6000 s after the first message, 3000 after the last
    assert talk(timed).conversation_id == conv.conversation_id


async def test_active_conversation_is_returned_before_any_resume_logic(timed, clock):
    conv = talk(timed)
    clock.now += 10**6
    assert talk(timed) is conv


async def test_leave_exits_conversations_and_rejoining_resumes(timed, learner, clock):
    conv = talk(timed)
    await say(conv)
    timed.leave(learner.id)
    assert not conv.active and timed.conversations == {}
    timed.join(learner)
    assert talk(timed).conversation_id == conv.conversation_id


async def test_remove_npc_ends_conversations_and_keeps_history(timed, learner):
    conv = talk(timed)
    await say(conv)
    npc = timed.npcs["default"]
    timed.remove_npc("default")
    assert not conv.active and "default" not in timed.npcs
    timed.add_npc(npc)
    assert len(timed.converse(learner.id, "default").history) == 2


async def test_two_learners_have_separate_relationships_with_one_npc(timed, learner, clock):
    from test_session import another_learner

    other = timed.join(another_learner())
    mine = timed.converse(learner.id, "default")
    theirs = timed.converse(other.id, "default")
    await say(mine, "mine")
    assert theirs.history == []
    assert timed.relationship(other.id, "default").history == []
    assert len(timed.relationship(learner.id, "default").history) == 2


async def test_a_failed_turn_leaves_no_trace_in_the_relationship(learner):
    llm = FakeLLM(chunks=[], error=RuntimeError("boom"))
    session = new_session(llm, learner)
    conv = talk(session)
    await say(conv)
    assert conv.history == []
    assert session.relationship(learner.id, "default").history == []


def test_prefs_and_features_overrides_live_on_the_relationship(session, learner):
    conv = talk(session)
    conv.set_prefs(InteractionPrefs("ja", "en"))
    conv.set_features(Features(expression=True))
    rel = session.relationship(learner.id, "default")
    assert rel.prefs == InteractionPrefs("ja", "en") and rel.features == Features(expression=True)
    conv.remove_participant(learner.id)
    assert talk(session).resolve() == ("ja", "en")  # the override survives the conversation


def test_converse_arguments_set_the_overrides(session, learner):
    conv = talk(session, prefs=InteractionPrefs("ja", "ja"), features=Features(expression=True))
    assert conv.prefs == InteractionPrefs("ja", "ja") and conv.features == Features(expression=True)


def test_npc_context_is_what_the_npc_witnessed():
    seen = Message(role="user", content="a", audience=frozenset({"l", "n"}))
    missed = Message(role="user", content="b", audience=frozenset({"l", "m"}))
    assert npc_context([seen, missed], "n") == [seen]


async def test_custom_store_is_used(llm, learner):
    store = InMemoryRelationshipStore()
    session = new_session(llm, learner, relationships=store)
    await say(talk(session))
    assert len(store.get(learner.id, "default").history) == 2


def test_default_window_is_one_hour(llm, learner):
    assert new_session(llm, learner).resume_window == 3600
