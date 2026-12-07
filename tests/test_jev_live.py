"""Live Jev check. Costs a fraction of a cent; opt-in only: `pytest -m live`.
Needs TYPESAFE_API_KEY in the environment."""

import os

import pytest

from crowspeak_engine import JevSpeakerSelector, LanguageProfile, Npc, SpeakerRequest, SpokenLine

pytestmark = pytest.mark.live


async def test_jev_picks_the_named_npc():
    key = os.environ.get("TYPESAFE_API_KEY")
    if not key:
        pytest.skip("TYPESAFE_API_KEY is not set")
    haru = Npc("haru", "Haru", "You are Haru, a baker.", LanguageProfile(native="ja"))
    kenji = Npc("kenji", "Kenji", "You are Kenji, a fisherman.", LanguageProfile(native="ja"))
    selector = JevSpeakerSelector(key)
    try:
        chosen = await selector.select(
            SpeakerRequest(
                (SpokenLine("sam", "Sam", "Haru, is the bread fresh today?"),), (haru, kenji)
            )
        )
    finally:
        await selector.aclose()

    assert chosen == "haru"
