"""Choosing which NPC replies in a group.

This is only the decision of who speaks next (or nobody); the reply itself is generated
by the NPC job's model. It is not consulted for one learner with one NPC.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from .npc import Npc


@dataclass(frozen=True)
class SpokenLine:
    speaker_id: str
    speaker_name: str
    text: str


@dataclass(frozen=True)
class SpeakerRequest:
    # Recent lines, oldest first; the last one is the learner message to answer.
    lines: tuple[SpokenLine, ...]
    # The NPCs who could answer it: everyone present, including any who won't understand
    # the language (they can still react to it).
    npcs: tuple[Npc, ...]


class SpeakerSelector(Protocol):
    async def select(self, request: SpeakerRequest) -> str | None:
        """The id of the NPC (from `request.npcs`) who should reply, or None for nobody.
        Implementations that call a network service do their own retries; an exception
        means no one replies."""


class RuleSpeakerSelector:
    """The built-in stand-in, deterministic and offline: the NPC named first in the
    message, else whoever spoke most recently, else the first NPC. It never picks nobody
    and cannot tell being mentioned from being addressed."""

    async def select(self, request: SpeakerRequest) -> str | None:
        if not request.npcs:
            return None
        text = request.lines[-1].text if request.lines else ""
        named = [
            (match.start(), npc.id)
            for npc in request.npcs
            if (
                match := re.search(
                    rf"(?<![A-Za-z]){re.escape(npc.name)}(?![A-Za-z])", text, re.IGNORECASE
                )
            )
        ]
        if named:
            return min(named)[1]
        present = {npc.id for npc in request.npcs}
        for line in reversed(request.lines):
            if line.speaker_id in present:
                return line.speaker_id
        return request.npcs[0].id
