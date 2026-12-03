"""A conversation between one learner and one Npc."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from typing import TYPE_CHECKING, AsyncIterator

from .analyzers import AnalyzerContext, CorrectionsAnalyzer, Turn
from .conversation_types import Message
from .corrections import Corrections
from .events import (
    AnalyzerError,
    CorrectionsReady,
    EngineError,
    Event,
    ExpressionChange,
    TranscriptDelta,
    TurnCompleted,
)
from .expression import DEFAULT_EXPRESSION, EXPRESSIONS, Expression, ExpressionTagParser
from .features import Features, ResolvedFeatures, resolve_features
from .llm.providers import JOB_NPC, Providers
from .npc import Npc
from .prefs import InteractionPrefs, resolve_prefs
from .prompts import build_system_prompt

if TYPE_CHECKING:
    from .session import Learner, Session

# How many earlier messages the analyzer sees as context (it reviews only the newest one).
ANALYZER_HISTORY = 4


class Conversation:
    """Owns the history and turn loop for one learner/Npc pair. The learner's defaults
    come from the (world-level) Session it belongs to."""

    def __init__(
        self,
        session: Session,
        learner_id: str,
        npc: Npc,
        providers: Providers,
        prefs: InteractionPrefs | None = None,
        features: Features | None = None,
    ) -> None:
        self.conversation_id = str(uuid.uuid4())
        self.session = session
        self.learner_id = learner_id
        self.npc = npc
        self.history: list[Message] = []
        self._providers = providers
        self._llm = providers.for_job(JOB_NPC, "stream")  # fail at converse(), not mid-turn
        self._prefs = prefs
        self._features = features
        self._analysis_tasks: set[asyncio.Task] = set()  # keeps tasks alive until done
        self.resolve()  # fail fast on constraint violations

    @property
    def learner(self) -> Learner:
        return self.session.learner(self.learner_id)

    @property
    def prefs(self) -> InteractionPrefs | None:
        return self._prefs

    def set_prefs(self, prefs: InteractionPrefs | None) -> None:
        resolve_prefs(self.learner.language, self.npc, prefs, self.learner.prefs)
        self._prefs = prefs

    @property
    def features(self) -> Features | None:
        return self._features

    def set_features(self, features: Features | None) -> None:
        """Override the learner's feature defaults for this conversation; applies next turn."""
        self._features = features

    def resolved_features(self) -> ResolvedFeatures:
        return resolve_features(self.npc, self._features, self.learner.features)

    def resolve(self) -> tuple[str, str]:
        """The (input_language, response_language) currently in effect."""
        learner = self.learner
        return resolve_prefs(learner.language, self.npc, self._prefs, learner.prefs)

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
            for m in self.history
        )
        return messages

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
        for i, m in enumerate(self.history):
            if m.id == message_id:
                self.history[i] = dataclasses.replace(m, corrections=corrections)
                return  # (not found: the turn was rolled back; nothing to attach to)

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
            # Attached here, not by the consumer, so it lands even if the consumer left.
            self._attach_corrections(message.id, result)
            return result

        task = asyncio.create_task(run())
        self._analysis_tasks.add(task)
        task.add_done_callback(self._analysis_tasks.discard)
        return task

    async def send_text(self, text: str) -> AsyncIterator[Event]:
        """Send a learner message and stream the Npc's reply as events."""
        analyzer = self._corrections_analyzer()  # may raise: fail before touching history
        user_message = Message(role="user", content=text)
        analysis = (
            self._start_analysis(analyzer, user_message, list(self.history)) if analyzer else None
        )
        self.history.append(user_message)
        ids = self._ids(self.npc.id)
        chunks: list[str] = []  # clean text, tags stripped
        raw_chunks: list[str] = []  # as the model produced it
        # Read once per turn. The parser always runs so stray tags never reach the
        # client, but events are only emitted when the feature is on.
        emit_expression = self.resolved_features().expression
        parser = ExpressionTagParser()
        expressed = False  # with expression on, every turn gets one before its first text

        def render(items: list[str | Expression]) -> list[Event]:
            nonlocal expressed
            events: list[Event] = []
            for item in items:
                if isinstance(item, Expression):
                    if emit_expression:
                        expressed = True
                        events.append(ExpressionChange(label=item.label, **ids))
                    continue
                if emit_expression and not expressed:
                    expressed = True
                    events.append(ExpressionChange(label=DEFAULT_EXPRESSION, **ids))
                chunks.append(item)
                events.append(TranscriptDelta(text=item, role="assistant", **ids))
            return events

        # True once the stream has settled one way or another (finished normally, or a
        # provider error was already handled below) — i.e. no cancellation cleanup needed.
        settled = False
        try:
            try:
                async for delta in self._llm.stream(self.to_api_messages()):
                    raw_chunks.append(delta)
                    for event in render(parser.feed(delta)):
                        yield event
                for event in render(parser.finish()):
                    yield event
                settled = True
            except Exception as e:
                self.history.pop()
                if analysis:
                    analysis.cancel()  # the message it was about is gone
                yield EngineError(message=str(e), recoverable=True, **ids)
                settled = True
                return
        finally:
            # Reached on cancellation (GeneratorExit / asyncio.CancelledError) mid-stream,
            # i.e. `settled` is still False because neither branch above ran to completion.
            # Can't yield an event here (the consumer, by definition, has stopped listening)
            # — just keep history coherent so a later reader can resume the conversation.
            if not settled:
                if chunks:
                    self.history.append(
                        Message(
                            role="assistant",
                            content="".join(chunks),
                            interrupted=True,
                            raw="".join(raw_chunks),
                        )
                    )
                else:
                    self.history.pop()
                    if analysis:
                        analysis.cancel()

        if emit_expression and not expressed:  # reply with no text at all
            yield ExpressionChange(label=DEFAULT_EXPRESSION, **ids)
        message = Message(role="assistant", content="".join(chunks), raw="".join(raw_chunks))
        self.history.append(message)
        yield TranscriptDelta(text="", role="assistant", final=True, **ids)
        yield TurnCompleted(message=message, **ids)

        if analyzer is not None and analysis is not None:
            learner_ids = self._ids(self.learner_id)
            try:
                # Shielded so a consumer that leaves here doesn't cancel the analysis.
                corrections = await asyncio.shield(analysis)
            except Exception as e:
                yield AnalyzerError(
                    analyzer=analyzer.name,
                    message_id=user_message.id,
                    message=str(e),
                    **learner_ids,
                )
            else:
                yield CorrectionsReady(
                    message_id=user_message.id, corrections=corrections, **learner_ids
                )
