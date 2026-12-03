"""A conversation between one learner and one Npc."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections import deque
from typing import TYPE_CHECKING

from .analyzers import AnalyzerContext, CorrectionsAnalyzer, Turn
from .conversation_types import Message, Role
from .corrections import Corrections
from .errors import QueueFull
from .events import (
    AnalyzerError,
    CorrectionsReady,
    EngineError,
    Event,
    ExpressionChange,
    LearnerMessage,
    ParticipantLeft,
    TranscriptDelta,
    TurnCompleted,
    TurnFinished,
    TurnSkipped,
    TurnStarted,
)
from .expression import DEFAULT_EXPRESSION, EXPRESSIONS, Expression, ExpressionTagParser
from .features import Features, ResolvedFeatures, resolve_features
from .llm.providers import JOB_NPC, Providers
from .npc import Npc
from .prefs import InteractionPrefs, resolve_prefs
from .prompts import build_system_prompt
from .relationships import Relationship

if TYPE_CHECKING:
    from .session import Learner, Session

# How many earlier messages the analyzer sees as context (it reviews only the newest one).
ANALYZER_HISTORY = 4
# The most learner messages a conversation holds while a reply is in progress.
MAX_WAITING = 5


@dataclasses.dataclass(frozen=True)
class _Turn:
    message: Message


def npc_context(history: list[Message], npc_id: str) -> list[Message]:
    """The messages shown to the model when `npc_id` replies: the current conversation,
    limited to what that NPC witnessed. Older conversations are not included (relationship
    memory is a later mechanic); this is the one place to change that."""
    return [m for m in history if npc_id in m.audience]


class Conversation:
    """Owns the transcript and turn queue for one learner/Npc pair. The learner's defaults
    come from the (world-level) Session it belongs to; the per-NPC overrides and the
    durable history live on the learner's `Relationship` with this NPC.

    `send_text` only submits: replies run one at a time in a task the conversation owns,
    and everything that happens arrives on the learner's feed. A message sent during a
    reply waits for it (and its corrections) and is answered as a response to the whole
    reply; there is no interruption.

    A conversation is active until its last learner is removed with `remove_participant`
    (walking away or leaving). It can then be resumed through `Session.converse`.
    """

    def __init__(
        self,
        session: Session,
        learner_id: str,
        npc: Npc,
        providers: Providers,
        conversation_id: str | None = None,
        history: list[Message] | None = None,
    ) -> None:
        self.conversation_id = conversation_id or str(uuid.uuid4())
        self.session = session
        self.learner_id = learner_id
        self.npc = npc
        # Everyone present, by id. Messages sent now are visible to exactly these.
        self.participants: list[str] = [learner_id, npc.id]
        self.history: list[Message] = history if history is not None else []
        self._providers = providers
        self._llm = providers.for_job(JOB_NPC, "stream")  # fail at converse(), not mid-turn
        self._last_learner = session.learner(learner_id)
        self._current: _Turn | None = None  # the turn in flight
        self._waiting: deque[_Turn] = deque()
        self._worker: asyncio.Task | None = None
        self.resolve()  # fail fast on constraint violations

    @property
    def learner(self) -> Learner:
        # A reply still in flight outlives a learner who left, so keep the last one seen.
        self._last_learner = self.session.learners.get(self.learner_id, self._last_learner)
        return self._last_learner

    @property
    def active(self) -> bool:
        """False once the learner (or the NPC) has been removed."""
        return self.learner_id in self.participants and self.npc.id in self.participants

    @property
    def busy(self) -> bool:
        """True while a turn is in flight (and so possibly others are waiting)."""
        return self._current is not None

    @property
    def pending(self) -> list[Message]:
        """Learner messages still waiting their turn. Not yet in `history`."""
        return [t.message for t in self._waiting]

    @property
    def worker(self) -> asyncio.Task | None:
        """The task running this conversation's turns, if one is running."""
        return self._worker if self._worker is not None and not self._worker.done() else None

    @property
    def relationship(self) -> Relationship:
        return self.session.relationship(self.learner_id, self.npc.id)

    @property
    def prefs(self) -> InteractionPrefs | None:
        return self.relationship.prefs

    def set_prefs(self, prefs: InteractionPrefs | None) -> None:
        """Override the learner's prefs for this NPC (kept on their relationship)."""
        resolve_prefs(self.learner.language, self.npc, prefs, self.learner.prefs)
        rel = self.relationship
        rel.prefs = prefs
        self.session.save_relationship(rel)

    @property
    def features(self) -> Features | None:
        return self.relationship.features

    def set_features(self, features: Features | None) -> None:
        """Override the learner's feature defaults for this NPC; applies next turn."""
        rel = self.relationship
        rel.features = features
        self.session.save_relationship(rel)

    def remove_participant(self, participant_id: str) -> None:
        """Take someone out of the conversation (the exit hook: a learner walks away or
        leaves). Their relationship keeps the history. Once no learner (or no NPC) is left
        the conversation is inactive and `Session.converse` may resume it within the resume
        window.

        A reply already in flight still finishes and is saved. Waiting messages that can
        no longer be answered are dropped (`TurnSkipped`)."""
        if participant_id not in self.participants:
            raise KeyError(f"{participant_id!r} is not in this conversation")
        while self._waiting:
            turn = self._waiting.popleft()
            self._publish(TurnSkipped(message_id=turn.message.id, **self._ids(self.learner_id)))
        self._publish(ParticipantLeft(**self._ids(participant_id)))
        self.participants.remove(participant_id)
        if not self.active:
            self.session.close_conversation(self)

    def resolved_features(self) -> ResolvedFeatures:
        return resolve_features(self.npc, self.features, self.learner.features)

    def resolve(self) -> tuple[str, str]:
        """The (input_language, response_language) currently in effect."""
        learner = self.learner
        return resolve_prefs(learner.language, self.npc, self.prefs, learner.prefs)

    def system_prompt(self) -> str:
        input_lang, response_lang = self.resolve()
        return build_system_prompt(
            self.learner.language,
            self.npc,
            input_lang,
            response_lang,
            expressions=EXPRESSIONS if self.resolved_features().expression else (),
        )

    def to_api_messages(self) -> list[dict]:
        messages = [{"role": "system", "content": self.system_prompt()}]
        # With expression on, send the model its own tagged output so it keeps following
        # the tag format; otherwise send clean text so it never sees tags.
        tagged = self.resolved_features().expression
        messages.extend(
            {"role": m.role, "content": (m.raw or m.content) if tagged else m.content}
            for m in npc_context(self.history, self.npc.id)
        )
        return messages

    # ---- history ---------------------------------------------------------------------

    def _new_message(
        self,
        role: Role,
        author_id: str,
        content: str,
        audience: frozenset[str] | None = None,
        **kw: object,
    ) -> Message:
        return Message(
            role=role,
            content=content,
            author_id=author_id,
            audience=frozenset(self.participants) if audience is None else audience,
            conversation_id=self.conversation_id,
            timestamp=self.session.now(),
            **kw,  # type: ignore[arg-type]
        )

    def _in_relationship(self, message: Message) -> bool:
        return self.learner_id in message.audience and self.npc.id in message.audience

    def _record(self, message: Message) -> None:
        """Append to the transcript and to the relationship if its audience includes both."""
        self.history.append(message)
        if self._in_relationship(message):
            rel = self.relationship
            rel.history.append(message)
            self.session.save_relationship(rel)

    def _discard(self, message: Message) -> None:
        """Roll `message` back out of the transcript and the relationship."""
        self.history[:] = [m for m in self.history if m.id != message.id]
        rel = self.relationship
        rel.history[:] = [m for m in rel.history if m.id != message.id]
        self.session.save_relationship(rel)

    def _ids(self, speaker_id: str) -> dict:
        return {
            "session_id": self.session.session_id,
            "conversation_id": self.conversation_id,
            "speaker_id": speaker_id,
        }

    def _corrections_analyzer(self) -> CorrectionsAnalyzer | None:
        """The analyzer to run on a learner message this turn, or None if not applicable."""
        if not self.resolved_features().corrections:
            return None
        if self.resolve()[0] != self.learner.target.language:
            return None  # the learner isn't expected to write in their target language
        # Raises ProviderError (a ValueError) if the job's provider can't return JSON.
        return CorrectionsAnalyzer(self._providers.for_job(CorrectionsAnalyzer.name, "json"))

    def _attach_corrections(self, message_id: str, corrections: Corrections) -> None:
        # (not found: the turn was rolled back; nothing to attach to)
        for messages in (self.history, self.relationship.history):
            for i, m in enumerate(messages):
                if m.id == message_id:
                    messages[i] = dataclasses.replace(m, corrections=corrections)
        self.session.save_relationship(self.relationship)

    def _start_analysis(
        self, analyzer: CorrectionsAnalyzer, message: Message, earlier: list[Message]
    ) -> asyncio.Task:
        learner = self.learner
        turns: tuple[Turn, ...] = tuple(
            ("LEARNER" if m.role == "user" else "NPC", m.content)
            for m in earlier[-ANALYZER_HISTORY:]
            if m.role != "system"
        )
        context = AnalyzerContext(
            text=message.content,
            history=turns,
            target_language=learner.target.language,
            native_language=learner.language.native,
            proficiency=learner.target.proficiency,
        )

        async def run() -> Corrections:
            result = await analyzer.analyze(context)
            self._attach_corrections(message.id, result)
            return result

        return asyncio.create_task(run())

    # ---- turns -----------------------------------------------------------------------

    async def send_text(self, learner_id: str, text: str) -> str:
        """Submit a learner message and return its id; the reply arrives on the feed.

        Problems known now raise and nothing is accepted: KeyError (not a participant),
        RuntimeError (ended conversation or closed session), ConstraintError,
        ProviderError (corrections on with no JSON-capable provider) and QueueFull.
        """
        self.session.check_open()
        if not self.active:
            raise RuntimeError("this conversation has ended; call Session.converse to resume it")
        if learner_id != self.learner_id or learner_id not in self.participants:
            raise KeyError(f"learner {learner_id!r} is not in this conversation")
        self.resolve()
        self._corrections_analyzer()
        if len(self._waiting) >= MAX_WAITING:
            raise QueueFull(f"{MAX_WAITING} messages are already waiting for a reply")

        turn = _Turn(self._new_message("user", learner_id, text))
        self._publish(LearnerMessage(message=turn.message, **self._ids(learner_id)))
        if self._current is None:
            self._current = turn
            self._worker = asyncio.create_task(self._work())
        else:
            self._waiting.append(turn)
        return turn.message.id

    async def _work(self) -> None:
        try:
            while self._current is not None:
                message = self._current.message
                try:
                    await self._run_turn(message)
                except Exception as e:  # never stall the queue
                    self._discard_unanswered(message)
                    self._publish(
                        EngineError(
                            message=f"{type(e).__name__}: {e}",
                            message_id=message.id,
                            **self._ids(self.npc.id),
                        )
                    )
                self._publish(TurnFinished(message_id=message.id, **self._ids(self.npc.id)))
                self._current = self._waiting.popleft() if self._waiting else None
        finally:
            self._current = None
            self._waiting.clear()
            self.session.conversation_idle(self)

    def _discard_unanswered(self, message: Message) -> None:
        """Roll back a learner message that never got any reply."""
        if self.history and self.history[-1].id == message.id:
            self._discard(message)

    def _publish(self, event: Event) -> None:
        self.session.publish(self.learner_id, event)

    async def _run_turn(self, user_message: Message) -> None:
        """Reply to one learner message, publishing events as they happen. Settings are
        read now, at the start of the turn."""
        analyzer = self._corrections_analyzer()
        earlier = list(self.history)
        self._record(user_message)
        # Whoever could see the message sees the reply, even if they walk away meanwhile.
        audience = user_message.audience
        ids = self._ids(self.npc.id)
        self._publish(TurnStarted(message_id=user_message.id, **ids))
        analysis = (
            self._start_analysis(analyzer, user_message, earlier) if analyzer is not None else None
        )
        try:
            if not await self._reply(user_message, audience):
                return  # failed and rolled back; the corrections are moot
            if analyzer is not None and analysis is not None:
                await self._report_corrections(analyzer.name, analysis, user_message.id)
        finally:
            if analysis is not None and not analysis.done():
                analysis.cancel()

    async def _reply(self, user_message: Message, audience: frozenset[str]) -> bool:
        """Stream the NPC's reply. False if the provider failed."""
        ids = self._ids(self.npc.id)
        chunks: list[str] = []  # clean text, tags stripped
        raw_chunks: list[str] = []  # as the model produced it
        # Read once per turn. The parser always runs so stray tags never reach the
        # client, but events are only emitted when the feature is on.
        emit_expression = self.resolved_features().expression
        parser = ExpressionTagParser()
        expressed = False  # with expression on, every turn gets one before its first text

        def render(items: list[str | Expression]) -> None:
            nonlocal expressed
            for item in items:
                if isinstance(item, Expression):
                    if emit_expression:
                        expressed = True
                        self._publish(ExpressionChange(label=item.label, **ids))
                    continue
                if emit_expression and not expressed:
                    expressed = True
                    self._publish(ExpressionChange(label=DEFAULT_EXPRESSION, **ids))
                chunks.append(item)
                self._publish(TranscriptDelta(text=item, role="assistant", **ids))

        def reply_message(**kw: object) -> Message:
            return self._new_message(
                "assistant",
                self.npc.id,
                "".join(chunks),
                raw="".join(raw_chunks),
                audience=audience,
                **kw,
            )

        try:
            async for delta in self._llm.stream(self.to_api_messages()):
                raw_chunks.append(delta)
                render(parser.feed(delta))
            render(parser.finish())
        except asyncio.CancelledError:
            # Only session shutdown cancels a turn: keep what arrived, if anything.
            if chunks:
                self._record(reply_message(interrupted=True))
            else:
                self._discard(user_message)
            raise
        except Exception as e:
            self._discard(user_message)
            self._publish(EngineError(message=str(e), message_id=user_message.id, **ids))
            return False

        if emit_expression and not expressed:  # reply with no text at all
            self._publish(ExpressionChange(label=DEFAULT_EXPRESSION, **ids))
        message = reply_message()
        self._record(message)
        self._publish(TranscriptDelta(text="", role="assistant", final=True, **ids))
        self._publish(TurnCompleted(message=message, **ids))
        return True

    async def _report_corrections(
        self, analyzer_name: str, analysis: asyncio.Task, message_id: str
    ) -> None:
        ids = self._ids(self.learner_id)
        timeout = self.session.corrections_timeout
        try:
            corrections = await asyncio.wait_for(analysis, timeout)
        except Exception as e:
            reason = f"timed out after {timeout:g} s" if isinstance(e, TimeoutError) else str(e)
            self._publish(
                AnalyzerError(analyzer=analyzer_name, message_id=message_id, message=reason, **ids)
            )
        else:
            self._publish(CorrectionsReady(message_id=message_id, corrections=corrections, **ids))
