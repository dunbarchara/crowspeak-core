"""Several participants: joining, set pieces, who replies, and what each one sees."""

import asyncio

import pytest
from conftest import FakeAnalyzerLLM, FakeLLM, new_session, settle, turn

from crowspeak_engine import (
    CorrectionsReady,
    EngineError,
    Features,
    InteractionPrefs,
    LanguageProfile,
    Learner,
    Npc,
    Proficiency,
    RuleSpeakerSelector,
    SelectorError,
    SpeakerRequest,
    SpokenLine,
    Target,
    TranscriptDelta,
    TurnCompleted,
    TurnSkipped,
)


def npc(id, name, **kw):
    return Npc(
        id=id, name=name, persona=f"You are {name}.", language=LanguageProfile(native="ja"), **kw
    )


class FakeSelector:
    """Returns the queued choices in turn (an Exception instance is raised)."""

    def __init__(self, *choices):
        self.choices = list(choices)
        self.requests: list[SpeakerRequest] = []

    async def select(self, request):
        self.requests.append(request)
        choice = self.choices.pop(0)
        if isinstance(choice, Exception):
            raise choice
        return choice


@pytest.fixture
def ana():
    return Learner(
        LanguageProfile(native="en", target=Target("ja", Proficiency.A2)), id="ana", name="Ana"
    )


@pytest.fixture
def ben():
    return Learner(
        LanguageProfile(native="fr", target=Target("ja", Proficiency.A1)), id="ben", name="Ben"
    )


def square(llm, learner, *choices, npcs=("haru", "kenji"), **kw):
    """A set piece of NPCs, joined by `learner`, with a fake selector."""
    selector = FakeSelector(*choices)
    session = new_session(llm, learner, default_npc=False, speaker_selector=selector, **kw)
    session.add_npc(npc("haru", "Haru"))
    session.add_npc(npc("kenji", "Kenji"))
    conv = session.create_conversation(list(npcs))
    conv.add_participant(learner.id)
    return session, conv, selector


def kinds(events):
    return [type(e) for e in events]


async def test_a_set_piece_waits_for_a_learner_and_stays_after_they_leave(ana):
    session = new_session(FakeLLM(), ana, default_npc=False)
    session.add_npc(npc("haru", "Haru"))
    session.add_npc(npc("kenji", "Kenji"))
    conv = session.create_conversation(["haru", "kenji"])
    assert conv.active and conv.history == [] and conv.learner_ids == []
    with pytest.raises(KeyError):
        await conv.send_text(ana.id, "hi")

    conv.add_participant(ana.id)
    await turn_in(conv, ana.id, "hi")
    conv.remove_participant(ana.id)

    assert conv.active and conv.conversation_id in session.conversations
    assert len(conv.history) == 2


async def turn_in(conv, learner_id, text):
    await conv.send_text(learner_id, text)
    await conv.session.wait_idle()


async def test_the_selector_picks_one_npc(ana):
    llm = FakeLLM(chunks=("はい",))
    session, conv, selector = square(llm, ana, "kenji")
    events = await turn(conv, "Haruさん?")

    assert [e.speaker_id for e in events if isinstance(e, TranscriptDelta)][0] == "kenji"
    assert conv.history[-1].author_id == "kenji"
    request = selector.requests[0]
    assert [n.id for n in request.npcs] == ["haru", "kenji"]
    assert request.lines[-1] == SpokenLine("ana", "Ana", "Haruさん?")
    assert llm.calls[0][0]["content"].startswith("You are Kenji.")


async def test_one_learner_and_one_npc_never_asks_the_selector(ana):
    selector = FakeSelector()
    session = new_session(FakeLLM(), ana, speaker_selector=selector)
    await turn(session.converse(ana.id, "default"), "hi")
    assert selector.requests == []


async def test_choosing_nobody_keeps_the_message(ana):
    llm = FakeLLM()
    session, conv, _ = square(llm, ana, None)
    events = await turn(conv, "hmm")
    assert kinds(events) == [TurnSkipped] and events[0].kept
    assert [m.content for m in conv.history] == ["hmm"]
    assert llm.calls == []
    assert [m.content for m in session.relationship(ana.id, "haru").history] == ["hmm"]


@pytest.mark.parametrize("bad", [RuntimeError("network down"), "stranger"])
async def test_a_selector_failure_is_reported_and_nobody_replies(ana, bad):
    llm = FakeLLM()
    session, conv, _ = square(llm, ana, bad, "haru")
    events = await turn(conv, "one")
    assert kinds(events) == [SelectorError, TurnSkipped]
    assert llm.calls == [] and len(conv.history) == 1
    await turn(conv, "two")  # the queue carries on
    assert conv.history[-1].author_id == "haru"


async def test_a_slow_selector_times_out(ana):
    class Hangs:
        async def select(self, request):
            await asyncio.Event().wait()

    session, conv, _ = square(FakeLLM(), ana)
    session.speaker_selector, session.selector_timeout = Hangs(), 0.01
    events = await turn(conv, "hi")
    assert isinstance(events[0], SelectorError) and "timed out" in events[0].message


async def test_prompts_name_speakers(ana):
    llm = FakeLLM(chunks=("うん",))
    session, conv, _ = square(llm, ana, "haru", "kenji")
    await turn(conv, "first")
    await turn(conv, "second")

    system, *rest = llm.calls[1]
    assert "group conversation with Haru, Ana" in system["content"]
    assert "replying to Ana" in system["content"]
    assert "Do not guess anyone's pronouns" in system["content"]
    assert rest == [
        {"role": "user", "content": "Ana: first"},
        {"role": "user", "content": "Haru: うん"},
        {"role": "user", "content": "Ana: second"},
    ]


async def test_a_joiner_sees_history_only_from_joining(ana, ben):
    session, conv, _ = square(FakeLLM(), ana, "haru", "haru")
    await turn(conv, "before")
    session.join(ben)
    conv.add_participant(ben.id)
    await turn_in(conv, ana.id, "after")

    assert [m.content for m in conv.history_for(ben.id)] == ["after", "Hello"]
    assert len(conv.history_for(ana.id)) == 4
    assert len(session.relationship(ben.id, "kenji").history) == 2
    assert len(session.relationship(ana.id, "kenji").history) == 4


async def test_all_learners_see_the_turn_but_only_the_author_gets_corrections(ana, ben):
    analyzer = FakeAnalyzerLLM()
    session, conv, _ = square(FakeLLM(), ana, "haru", analyzer_llm=analyzer)
    session.join(ben)
    conv.add_participant(ben.id)
    session.set_learner_defaults(
        ana.id, InteractionPrefs(learner_input_language="ja"), Features(corrections=True)
    )
    hers, his = session.subscribe(ana.id), session.subscribe(ben.id)
    await turn_in(conv, ana.id, "こんにちは")

    mine, theirs = kinds(hers.drain()), kinds(his.drain())
    assert TurnCompleted in mine and TurnCompleted in theirs
    assert CorrectionsReady in mine and CorrectionsReady not in theirs


async def test_corrections_still_arrive_when_nobody_replies(ana):
    learner = Learner(
        ana.language,
        id="ana",
        prefs=InteractionPrefs(learner_input_language="ja"),
        features=Features(corrections=True),
    )
    session, conv, _ = square(FakeLLM(), learner, None, analyzer_llm=FakeAnalyzerLLM())
    events = await turn(conv, "こんにちは")
    assert kinds(events) == [TurnSkipped, CorrectionsReady]


async def test_a_failed_reply_in_a_group_keeps_what_was_said(ana):
    session, conv, _ = square(FakeLLM(chunks=(), error=RuntimeError("boom")), ana, "haru")
    events = await turn(conv, "hi")
    error = next(e for e in events if isinstance(e, EngineError))
    assert not error.rolled_back and [m.content for m in conv.history] == ["hi"]


@pytest.mark.parametrize("understands", [frozenset({"ja"}), frozenset({"de"})])
async def test_an_npc_who_does_not_understand_can_still_be_asked(ana, understands):
    llm = FakeLLM(chunks=("え？",))
    session = new_session(llm, ana, default_npc=False, speaker_selector=FakeSelector("strict"))
    session.add_npc(npc("haru", "Haru"))
    session.add_npc(npc("strict", "Strict", understands=understands, speaks=understands))
    session.set_learner_defaults(ana.id, InteractionPrefs("en", "en"), None)
    conv = session.create_conversation(["haru", "strict"])
    conv.add_participant(ana.id)

    events = await turn(conv, "Where is the station?")

    assert [n.id for n in session.speaker_selector.requests[0].npcs] == ["haru", "strict"]
    assert TurnCompleted in kinds(events) and conv.history[-1].author_id == "strict"
    assert "You only understand" in llm.calls[0][0]["content"]


async def test_leaving_a_group_drops_only_the_leavers_waiting_messages(ana, ben):
    gate = asyncio.Event()

    class Slow:
        async def stream(self, messages):
            await gate.wait()
            yield "ok"

    session, conv, _ = square(Slow(), ana, "haru", "haru")
    session.join(ben)
    conv.add_participant(ben.id)
    await conv.send_text(ana.id, "a1")
    await conv.send_text(ana.id, "a2")
    await conv.send_text(ben.id, "b1")
    await settle()
    conv.remove_participant(ana.id)
    assert [m.content for m in conv.pending] == ["b1"]
    gate.set()
    await session.wait_idle()
    assert [m.content for m in conv.history] == ["a1", "ok", "b1", "ok"]
    # she saw b1 arrive before leaving, but not its reply
    assert [m.content for m in conv.history_for(ana.id)] == ["a1", "ok", "b1"]


async def test_removing_npcs_shrinks_then_closes(ana):
    session, conv, selector = square(FakeLLM(), ana)
    session.remove_npc("kenji")
    assert conv.active
    await turn(conv, "just us")  # shrunk to two: no selector
    assert selector.requests == [] and conv.history[-1].author_id == "haru"
    session.remove_npc("haru")
    assert not conv.active and session.conversations == {}


async def test_converse_never_joins_a_group(ana):
    session, conv, _ = square(FakeLLM(), ana)
    assert session.converse(ana.id, "haru") is not conv


async def test_an_open_set_piece_is_not_resumed_as_a_one_on_one(ana):
    session, conv, _ = square(FakeLLM(), ana, npcs=("haru",))
    await turn(conv, "hi")
    conv.remove_participant(ana.id)
    other = session.converse(ana.id, "haru")
    assert other.conversation_id != conv.conversation_id


def test_only_learners_can_be_added_and_only_once(ana):
    session, conv, _ = square(FakeLLM(), ana)
    with pytest.raises(ValueError, match="already"):
        conv.add_participant(ana.id)
    with pytest.raises(KeyError):
        conv.add_participant("haru")
    with pytest.raises(ValueError, match="2 NPCs"):
        _ = conv.npc
    with pytest.raises(ValueError):
        session.create_conversation([])


async def test_the_rule_selector():
    haru, kenji = npc("haru", "Haru"), npc("kenji", "Kenji")
    selector = RuleSpeakerSelector()

    async def pick(*lines):
        spoken = tuple(SpokenLine(who, who, text) for who, text in lines)
        return await selector.select(SpeakerRequest(spoken, (haru, kenji)))

    assert await pick(("ana", "kenji, and Haru?")) == "kenji"  # named first
    assert await pick(("kenji", "..."), ("ana", "really?")) == "kenji"  # spoke last
    assert await pick(("ana", "Harumi is here")) == "haru"  # nobody: the first NPC
