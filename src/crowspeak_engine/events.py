"""Domain events delivered on a learner's feed. Clients render these however they like."""

from __future__ import annotations

from dataclasses import dataclass

from .conversation_types import Message, Role
from .corrections import Corrections


@dataclass(frozen=True, kw_only=True)
class Event:
    session_id: str


@dataclass(frozen=True, kw_only=True)
class SessionStarted(Event):
    pass


@dataclass(frozen=True, kw_only=True)
class ConversationEvent(Event):
    conversation_id: str
    speaker_id: str  # whoever is talking: an npc id, or the learner's id


@dataclass(frozen=True, kw_only=True)
class ParticipantJoined(ConversationEvent):
    """`speaker_id` entered the conversation (a new, resumed or reopened one)."""


@dataclass(frozen=True, kw_only=True)
class ParticipantLeft(ConversationEvent):
    """`speaker_id` was removed from the conversation."""


@dataclass(frozen=True, kw_only=True)
class LearnerMessage(ConversationEvent):
    """A learner message was accepted. Published at once, even if it must wait its turn."""

    message: Message


@dataclass(frozen=True, kw_only=True)
class TurnStarted(ConversationEvent):
    """The NPC `speaker_id` is now replying to the learner message `message_id`."""

    message_id: str


@dataclass(frozen=True, kw_only=True)
class TurnSkipped(ConversationEvent):
    """The learner message `message_id` will get no reply. With `kept` False it is not in
    history either (it was still waiting when its author left); with `kept` True it was
    heard, but in a group no NPC answers it."""

    message_id: str
    kept: bool = False


@dataclass(frozen=True, kw_only=True)
class SelectorError(ConversationEvent):
    """Choosing who should reply in a group failed, so nobody does."""

    message_id: str
    message: str


@dataclass(frozen=True, kw_only=True)
class TurnFinished(ConversationEvent):
    """Nothing more will follow for the learner message `message_id`: the reply and any
    corrections are done, or have failed."""

    message_id: str


@dataclass(frozen=True, kw_only=True)
class TranscriptDelta(ConversationEvent):
    text: str
    role: Role
    final: bool = False


@dataclass(frozen=True, kw_only=True)
class ExpressionChange(ConversationEvent):
    """How the NPC is delivering what follows. Always precedes a turn's first text."""

    label: str


@dataclass(frozen=True, kw_only=True)
class TurnCompleted(ConversationEvent):
    message: Message


@dataclass(frozen=True, kw_only=True)
class EngineError(ConversationEvent):
    message: str
    recoverable: bool = True
    # The learner message whose turn failed. In a one-on-one it is rolled back out of
    # history (`rolled_back`); in a group others heard it, so it stays.
    message_id: str | None = None
    rolled_back: bool = True


@dataclass(frozen=True, kw_only=True)
class CorrectionsReady(ConversationEvent):
    """Feedback on the learner's message `message_id`. Follows that turn's TurnCompleted.
    Delivered only to the message's author."""

    message_id: str
    corrections: Corrections


@dataclass(frozen=True, kw_only=True)
class AnalyzerError(ConversationEvent):
    """An analyzer failed. Non-fatal: the conversation itself is unaffected."""

    analyzer: str
    message_id: str
    message: str
