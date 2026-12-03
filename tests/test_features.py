from crowspeak_engine import Features, LanguageProfile, Npc
from crowspeak_engine.features import ResolvedFeatures, resolve_features


def npc(**kw):
    return Npc(id="n", name="N", persona="", language=LanguageProfile(native="ja"), **kw)


def test_default_is_everything_off():
    assert resolve_features(npc()) == ResolvedFeatures(expression=False)
    assert resolve_features(npc(), None, Features()) == ResolvedFeatures(expression=False)


def test_most_specific_set_value_wins():
    conversation, learner = Features(expression=False), Features(expression=True)
    assert resolve_features(npc(), conversation, learner).expression is False
    assert resolve_features(npc(), Features(), learner).expression is True  # unset falls through
    assert resolve_features(npc(), None, learner).expression is True


def test_expression_defaults_on_when_the_npc_supports_it():
    expressive = npc(supports_expression=True)
    assert resolve_features(expressive).expression is True
    assert resolve_features(expressive, None, Features(expression=False)).expression is False
    assert resolve_features(npc(), None, Features(expression=True)).expression is True


def test_corrections_stay_opt_in_whatever_the_npc_supports():
    assert resolve_features(npc(supports_expression=True)).corrections is False
    assert resolve_features(npc(), None, Features(corrections=True)).corrections is True
