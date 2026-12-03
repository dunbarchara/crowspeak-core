import pytest
from conftest import new_session, talk

from crowspeak_engine import (
    ConstraintError,
    Engine,
    InteractionPrefs,
    LanguageProfile,
    Learner,
    Npc,
    Proficiency,
    Target,
)


def npc(id, **kw):
    return Npc(id=id, name=id, persona="p", language=LanguageProfile(native="ja"), **kw)


def another_learner(id="learner-2"):
    return Learner(LanguageProfile(native="fr", target=Target("ja", Proficiency.A1)), id=id)


def test_a_new_session_is_empty(llm):
    session = Engine(llm).start_session()
    assert session.learners == {} and session.npcs == {} and session.conversations == {}


def test_converse_is_get_or_create(session, learner):
    session.add_npc(npc("a"))
    session.add_npc(npc("b"))
    a = session.converse(learner.id, "a")
    assert session.converse(learner.id, "a") is a
    assert session.converse(learner.id, "b") is not a


def test_converse_needs_a_joined_learner_and_a_present_npc(session, learner):
    with pytest.raises(KeyError, match="no learner"):
        session.converse("nobody", "default")
    with pytest.raises(KeyError, match="no npc"):
        session.converse(learner.id, "ghost")


def test_default_npc_speaks_learners_target(session):
    conv = talk(session)
    assert conv.npc.language.native == "ja"
    assert talk(session) is conv


def test_two_learners_get_separate_conversations_with_one_npc(session, learner):
    other = session.join(another_learner())
    mine, theirs = session.converse(learner.id, "default"), session.converse(other.id, "default")
    assert mine is not theirs
    assert mine.conversation_id != theirs.conversation_id
    assert mine.learner is learner and theirs.learner is other


async def test_history_is_per_npc_and_survives_return(session, learner):
    session.add_npc(npc("a"))
    session.add_npc(npc("b"))
    a, b = session.converse(learner.id, "a"), session.converse(learner.id, "b")
    async for _ in a.send_text("hi"):
        pass
    assert len(a.history) == 2 and b.history == []
    assert len(session.converse(learner.id, "a").history) == 2


def test_join_and_add_npc_reject_taken_ids(session, learner):
    with pytest.raises(ValueError, match="already in use"):
        session.join(learner)
    with pytest.raises(ValueError, match="already in use"):
        session.add_npc(npc(learner.id))
    with pytest.raises(ValueError, match="already in use"):
        session.join(another_learner(id="default"))


def test_leave_removes_the_learner_and_only_their_conversations(session, learner):
    other = session.join(another_learner())
    session.converse(learner.id, "default")
    kept = session.converse(other.id, "default")
    session.leave(learner.id)
    assert learner.id not in session.learners
    assert list(session.conversations.values()) == [kept]
    session.join(learner)  # the id is free again
    with pytest.raises(KeyError):
        session.leave("nobody")


def test_remove_npc_drops_its_conversations(session, learner):
    session.add_npc(npc("a"))
    session.converse(learner.id, "a")
    keep = session.converse(learner.id, "default")
    session.remove_npc("a")
    assert "a" not in session.npcs
    assert list(session.conversations.values()) == [keep]
    with pytest.raises(KeyError):
        session.remove_npc("a")


def test_learner_defaults_apply_to_their_conversations_and_can_be_overridden(session, learner):
    session.add_npc(npc("a"))
    a = session.converse(learner.id, "a")
    session.set_learner_defaults(learner.id, InteractionPrefs("ja", "en"), None)
    assert a.resolve() == ("ja", "en")
    a.set_prefs(InteractionPrefs(None, "ja"))
    assert a.resolve() == ("ja", "ja")


def test_learner_defaults_do_not_touch_other_learners(session, learner):
    other = session.join(another_learner())
    mine = session.converse(learner.id, "default")
    theirs = session.converse(other.id, "default")
    before = theirs.resolve()
    session.set_learner_defaults(learner.id, InteractionPrefs("ja", "en"), None)
    assert mine.resolve() == ("ja", "en") and theirs.resolve() == before


def test_set_learner_defaults_is_atomic_on_constraint_error(session, learner):
    session.add_npc(npc("strict", understands=frozenset({"ja"})))
    session.converse(learner.id, "strict")
    session.set_learner_defaults(learner.id, InteractionPrefs("ja", "ja"), None)
    with pytest.raises(ConstraintError):
        session.set_learner_defaults(learner.id, InteractionPrefs("en", "ja"), None)
    assert session.learner(learner.id).prefs == InteractionPrefs("ja", "ja")


def test_new_session_helper_can_skip_the_default_npc(llm, learner):
    assert new_session(llm, learner, default_npc=False).npcs == {}
