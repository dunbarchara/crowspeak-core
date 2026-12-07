"""Relationships: the durable record between one learner and one NPC.

Conversations come and go; a relationship keeps what outlives them: the learner's
per-NPC choices and the history of every message whose audience included both of them.
Resume looks conversations up here, in stored data, never in live session objects, so a
persistent store can support it later.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from .conversation_types import Message
from .features import Features
from .prefs import InteractionPrefs


@dataclass
class Relationship:
    learner_id: str
    npc_id: str
    # This learner's overrides for this NPC (they sit above the learner's own defaults).
    prefs: InteractionPrefs | None = None
    features: Features | None = None
    # Every message whose audience includes both ids, oldest first, across conversations.
    history: list[Message] = field(default_factory=list)


class RelationshipStore(Protocol):
    def get(self, learner_id: str, npc_id: str) -> Relationship | None:
        """The stored relationship, or None if the pair has never been saved."""

    def save(self, relationship: Relationship) -> None:
        """Store `relationship`, replacing any existing one for the same pair."""


class InMemoryRelationshipStore:
    """Holds relationships for the life of the process. Nothing is persisted."""

    def __init__(self) -> None:
        self._data: dict[tuple[str, str], Relationship] = {}

    def get(self, learner_id: str, npc_id: str) -> Relationship | None:
        return self._data.get((learner_id, npc_id))

    def save(self, relationship: Relationship) -> None:
        self._data[(relationship.learner_id, relationship.npc_id)] = relationship
