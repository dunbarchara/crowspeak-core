"""World-level session state: one learner, many conversations."""

from __future__ import annotations

import dataclasses
import uuid
from dataclasses import dataclass, field

from .conversation import Conversation
from .errors import UnsupportedSchemaVersion
from .events import SessionStarted
from .features import Features
from .llm.providers import Providers
from .npc import Npc
from .prefs import InteractionPrefs, resolve_prefs
from .profile import LanguageProfile, Target

SCHEMA_VERSION = 1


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
    carry either as `speaker_id`."""

    def __init__(self, providers: Providers) -> None:
        self.session_id = str(uuid.uuid4())
        self._providers = providers
        self.learners: dict[str, Learner] = {}
        self.npcs: dict[str, Npc] = {}
        # Keyed by (learner id, npc id).
        self.conversations: dict[tuple[str, str], Conversation] = {}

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
        """Remove a learner and their conversations."""
        self.learner(learner_id)
        del self.learners[learner_id]
        for key in [k for k in self.conversations if k[0] == learner_id]:
            del self.conversations[key]

    def add_npc(self, npc: Npc) -> Npc:
        """Add an NPC. Raises ValueError if the id is taken by a learner or an NPC."""
        self._check_new_id(npc.id, "npc")
        self.npcs[npc.id] = npc
        return npc

    def remove_npc(self, npc_id: str) -> None:
        """Remove an NPC and their conversations."""
        self.npc(npc_id)
        del self.npcs[npc_id]
        for key in [k for k in self.conversations if k[1] == npc_id]:
            del self.conversations[key]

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
        return [c for (lid, _), c in self.conversations.items() if lid == learner_id]

    def converse(
        self,
        learner_id: str,
        npc_id: str,
        prefs: InteractionPrefs | None = None,
        features: Features | None = None,
    ) -> Conversation:
        """Get or create the conversation between a learner and an NPC (both must have
        joined). `prefs` and `features` override the learner's defaults for a new
        conversation; for an existing one they are ignored."""
        learner = self.learner(learner_id)
        npc = self.npc(npc_id)
        existing = self.conversations.get((learner_id, npc_id))
        if existing is not None:
            return existing
        conv = Conversation(self, learner.id, npc, self._providers, prefs, features)
        self.conversations[(learner_id, npc_id)] = conv
        return conv
