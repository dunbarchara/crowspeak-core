"""World-level session state: one learner, many conversations."""

from __future__ import annotations

import dataclasses
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field

from .conversation import Conversation
from .errors import UnsupportedSchemaVersion
from .events import SessionStarted
from .features import Features
from .llm.providers import Providers
from .npc import Npc
from .prefs import InteractionPrefs, resolve_prefs
from .profile import LanguageProfile, Target
from .relationships import InMemoryRelationshipStore, Relationship, RelationshipStore

SCHEMA_VERSION = 1

# Seconds after a one-on-one's last message during which `converse` resumes it.
DEFAULT_RESUME_WINDOW = 3600.0


@dataclass(frozen=True)
class Learner:
    """One study track: a target language plus its persisted defaults. `prefs` and
    `features` are the learner's defaults, under any session or conversation override."""

    language: LanguageProfile
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    prefs: InteractionPrefs | None = None
    features: Features | None = None

    def __post_init__(self) -> None:
        if self.language.target is None:
            raise ValueError("a learner must have a target language")

    @property
    def target(self) -> Target:
        """The language being learned. `__post_init__` guarantees there is one."""
        target = self.language.target
        if target is None:
            raise ValueError("a learner must have a target language")
        return target

    def to_dict(self) -> dict:
        return {
            "schema_version": SCHEMA_VERSION,
            "id": self.id,
            "language": self.language.to_dict(),
            "prefs": None if self.prefs is None else self.prefs.to_dict(),
            "features": None if self.features is None else self.features.to_dict(),
        }

    @classmethod
    def from_dict(cls, data: dict) -> Learner:
        version = data["schema_version"]
        if version > SCHEMA_VERSION:
            raise UnsupportedSchemaVersion(
                f"learner schema_version {version} is newer than the supported {SCHEMA_VERSION}"
            )
        prefs = data.get("prefs")
        features = data.get("features")
        return cls(
            language=LanguageProfile.from_dict(data["language"]),
            id=data["id"],
            prefs=None if prefs is None else InteractionPrefs.from_dict(prefs),
            features=None if features is None else Features.from_dict(features),
        )


class Session:
    """A dynamic container: learners and NPCs join and leave, and each learner/NPC pair
    gets its own conversation. Learner and NPC ids share one namespace, because events
    carry either as `speaker_id`.

    `conversations` holds the active ones, by conversation id. Ended conversations live
    on as history in the relationships (`relationships`) and can be resumed."""

    def __init__(
        self,
        providers: Providers,
        *,
        relationships: RelationshipStore | None = None,
        resume_window: float = DEFAULT_RESUME_WINDOW,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.session_id = str(uuid.uuid4())
        self._providers = providers
        self.relationships: RelationshipStore = relationships or InMemoryRelationshipStore()
        self.resume_window = resume_window
        self._clock = clock
        self.learners: dict[str, Learner] = {}
        self.npcs: dict[str, Npc] = {}
        self.conversations: dict[str, Conversation] = {}

    def now(self) -> float:
        """The session clock, in Unix epoch seconds (UTC, so time zones and travel never matter).
        Used for message timestamps and the resume window. Defaults to `time.time`."""
        return self._clock()

    def start_event(self) -> SessionStarted:
        return SessionStarted(session_id=self.session_id)

    def _check_new_id(self, id: str, what: str) -> None:
        if id in self.learners or id in self.npcs:
            raise ValueError(f"{what} id {id!r} is already in use in this session")

    def join(self, learner: Learner) -> Learner:
        """Add a learner. Raises ValueError if the id is taken by a learner or an NPC."""
        self._check_new_id(learner.id, "learner")
        self.learners[learner.id] = learner
        return learner

    def leave(self, learner_id: str) -> None:
        """Remove a learner, exiting all of their conversations. Their relationships and
        history stay in the store, so rejoining within the window resumes them."""
        self.learner(learner_id)
        for conv in self.conversations_of(learner_id):
            conv.remove_participant(learner_id)
        del self.learners[learner_id]

    def add_npc(self, npc: Npc) -> Npc:
        """Add an NPC. Raises ValueError if the id is taken by a learner or an NPC."""
        self._check_new_id(npc.id, "npc")
        self.npcs[npc.id] = npc
        return npc

    def remove_npc(self, npc_id: str) -> None:
        """Remove an NPC and end their conversations. Relationships keep the history."""
        self.npc(npc_id)
        for conv in [c for c in self.conversations.values() if npc_id in c.participants]:
            conv.remove_participant(npc_id)
        del self.npcs[npc_id]

    def learner(self, learner_id: str) -> Learner:
        try:
            return self.learners[learner_id]
        except KeyError:
            raise KeyError(f"no learner {learner_id!r} in this session") from None

    def npc(self, npc_id: str) -> Npc:
        try:
            return self.npcs[npc_id]
        except KeyError:
            raise KeyError(f"no npc {npc_id!r} in this session") from None

    def relationship(self, learner_id: str, npc_id: str) -> Relationship:
        """The learner's relationship with the NPC, created empty if there is none yet."""
        rel = self.relationships.get(learner_id, npc_id)
        if rel is None:
            rel = Relationship(learner_id, npc_id)
            self.relationships.save(rel)
        return rel

    def save_relationship(self, relationship: Relationship) -> None:
        self.relationships.save(relationship)

    def set_learner_defaults(
        self,
        learner_id: str,
        prefs: InteractionPrefs | None,
        features: Features | None,
    ) -> Learner:
        """Change a learner's default prefs and features. Atomic: raises ConstraintError,
        changing nothing, if one of their conversations' NPCs can't accommodate the prefs.
        Features apply from each conversation's next turn."""
        updated = dataclasses.replace(self.learner(learner_id), prefs=prefs, features=features)
        for conv in self.conversations_of(learner_id):
            resolve_prefs(updated.language, conv.npc, conv.prefs, prefs)
        self.learners[learner_id] = updated
        return updated

    def conversations_of(self, learner_id: str) -> list[Conversation]:
        return [c for c in self.conversations.values() if learner_id in c.participants]

    def close_conversation(self, conversation: Conversation) -> None:
        """Called by a conversation that has lost its last learner."""
        self.conversations.pop(conversation.conversation_id, None)

    def converse(
        self,
        learner_id: str,
        npc_id: str,
        prefs: InteractionPrefs | None = None,
        features: Features | None = None,
    ) -> Conversation:
        """The conversation between a learner and an NPC (both must have joined):
        their active one if there is one; else their latest one-on-one, resumed with the
        same id, if its last message is within the resume window; else a new one.

        `prefs` and `features`, if given, become this learner's overrides for this NPC.
        """
        learner = self.learner(learner_id)
        npc = self.npc(npc_id)
        conv = self._active_between(learner_id, npc_id)
        if conv is None:
            conv = self._resume(learner_id, npc)
        if conv is None:
            conv = Conversation(self, learner.id, npc, self._providers)
        if prefs is not None:
            conv.set_prefs(prefs)
        if features is not None:
            conv.set_features(features)
        self.conversations[conv.conversation_id] = conv
        return conv

    def _active_between(self, learner_id: str, npc_id: str) -> Conversation | None:
        pair = {learner_id, npc_id}
        for conv in self.conversations.values():
            if set(conv.participants) == pair:
                return conv
        return None

    def _resume(self, learner_id: str, npc: Npc) -> Conversation | None:
        """Rebuild the latest one-on-one from the relationship's stored history."""
        rel = self.relationships.get(learner_id, npc.id)
        if rel is None:
            return None
        pair = frozenset({learner_id, npc.id})
        last = next((m for m in reversed(rel.history) if m.audience == pair), None)
        if last is None or self.now() - last.timestamp > self.resume_window:
            return None
        history = [m for m in rel.history if m.conversation_id == last.conversation_id]
        return Conversation(self, learner_id, npc, self._providers, last.conversation_id, history)
