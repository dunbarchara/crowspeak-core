"""A conversation: its participants, transcript and turn queue."""

from __future__ import annotations

import asyncio
import dataclasses
import uuid
from collections import deque
from typing import TYPE_CHECKING

from .analyzers import AnalyzerContext, CorrectionsAnalyzer, Turn
from .conversation_types import Message, Role
from .corrections import Corrections
from .errors import ConstraintError, QueueFull
from .events import (
    AnalyzerError,
    CorrectionsReady,
    EngineError,
    Event,
    ExpressionChange,
    LearnerMessage,
    ParticipantJoined,
    ParticipantLeft,
    SelectorError,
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
from .speakers import SpeakerRequest, SpokenLine

if TYPE_CHECKING:
    from .session import Learner, Session

# How many earlier messages the analyzer sees as context (it reviews only the newest one).
ANALYZER_HISTORY = 4
# The most learner messages a conversation holds while a reply is in progress.
MAX_WAITING = 5
# How many recent lines the speaker selector is shown.
SELECTOR_HISTORY = 10


@dataclasses.dataclass(frozen=True)
class _Turn:
    message: Message


def npc_context(history: list[Message], npc_id: str) -> list[Message]:
    """The messages shown to the model when `npc_id` replies: the current conversation,
    limited to what that NPC witnessed. Older conversations are not included (relationship
    memory is a later mechanic); this is the one place to change that."""
    return [m for m in history if npc_id in m.audience]


class Conversation:
    """Owns the transcript and turn queue of one conversation. Usually that is one learner
    with one NPC (from `Session.converse`); a group has more participants, such as a set
    piece from `Session.create_conversation` that learners join. Learner defaults come
    from the Session; per-NPC overrides and durable history live on each learner's
    `Relationship` with each NPC.

    `send_text` only submits: replies run one at a time in a task the conversation owns,
    and everything that happens arrives on the learners' feeds. A message sent during a
    reply waits for it (and its corrections) and is answered as a response to the whole
    reply; there is no interruption. With one learner and one NPC the NPC replies; in a
    group the session's speaker selector picks one NPC or nobody. NPCs only reply to
    learners, never to each other.

    `remove_participant` takes someone out (walking away or leaving). A conversation
    closes when no NPC is left, or no learner (unless it is a set piece, which waits for
    one). A closed one-on-one can be resumed through `Session.converse`.

    Properties and methods that speak of "the" learner or NPC need there to be only one;
    pass ids in a group.
    """

    def __init__(
        self,
        session: Session,
        providers: Providers,
        npcs: list[Npc],
        learner: Learner | None = None,
        conversation_id: str | None = None,
        history: list[Message] | None = None,
        set_piece: bool = False,
    ) -> None:
        self.conversation_id = conversation_id or str(uuid.uuid4())
        self.session = session
        self.set_piece = set_piece
        self.closed = False
        # Everyone present, by id. Messages sent now are visible to exactly these.
        self.participants: list[str] = [n.id for n in npcs]
        # Everyone who has ever been here, so a reply in flight can outlive a departure.
        self._npcs: dict[str, Npc] = {n.id: n for n in npcs}
        self._learners: dict[str, Learner] = {}
        if learner is not None:
            self.participants.insert(0, learner.id)
            self._learners[learner.id] = learner
        self.history: list[Message] = history if history is not None else []
        self._providers = providers
        self._llm = providers.for_job(JOB_NPC, "stream")  # fail now, not mid-turn
        self._current: _Turn | None = None  # the turn in flight
        self._waiting: deque[_Turn] = deque()
        self._worker: asyncio.Task | None = None
        if learner is not None and len(npcs) == 1 and not set_piece:
            self.resolve()  # fail fast on constraint violations

    # ---- participants ----------------------------------------------------------------

    @property
    def learner_ids(self) -> list[str]:
        """The learners present."""
        return [p for p in self.participants if p in self._learners]

    @property
    def npcs(self) -> list[Npc]:
        """The NPCs present."""
        return [self._npcs[p] for p in self.participants if p in self._npcs]

    @property
    def learner_id(self) -> str:
        ids = self.learner_ids or list(self._learners)
        if len(ids) != 1:
            raise ValueError(f"this conversation has {len(ids)} learners; say which one")
        return ids[0]

    @property
    def npc(self) -> Npc:
        npcs = self.npcs or list(self._npcs.values())
        if len(npcs) != 1:
            raise ValueError(f"this conversation has {len(npcs)} NPCs; say which one")
        return npcs[0]

    @property
    def learner(self) -> Learner:
        return self._profile(self.learner_id)

    def _profile(self, learner_id: str) -> Learner:
        # A reply still in flight outlives a learner who left, so keep the last one seen.
        learner = self.session.learners.get(learner_id, self._learners[learner_id])
        self._learners[learner_id] = learner
        return learner

    def speaker_name(self, participant_id: str) -> str:
        """What a participant is called in prompts."""
        if participant_id in self._npcs:
            return self._npcs[participant_id].name
        learner = self._profile(participant_id)
        if learner.name:
            return learner.name
        if len(self._learners) == 1:
            return "Learner"
        return f"Learner {list(self._learners).index(participant_id) + 1}"

    def is_pair(self, learner_id: str, npc: Npc) -> bool:
        """True if only this learner and this NPC have ever been in it (a one-on-one)."""
        return (
            not self.set_piece
            and list(self._learners) == [learner_id]
            and list(self._npcs.values()) == [npc]
        )

    def reopen(self, learner_id: str, npc_id: str) -> None:
        """Used by the session to bring back a one-on-one whose reply is still finishing."""
        self.participants = [learner_id, npc_id]
        self.closed = False

    def add_participant(self, learner_id: str) -> None:
        """A learner joins. Joining is always explicit, and they see history only from
        now on. (NPCs cannot be added to an existing conversation.)"""
        self.session.check_open()
        if self.closed:
            raise RuntimeError("this conversation has ended")
        learner = self.session.learner(learner_id)
        if learner_id in self.participants:
            raise ValueError(f"{learner_id!r} is already in this conversation")
        self.participants.append(learner_id)
        self._learners[learner_id] = learner
        self._publish(ParticipantJoined(**self._ids(learner_id)))

    def remove_participant(self, participant_id: str) -> None:
        """Take someone out of the conversation (the exit hook: a learner walks away or
        leaves). Relationships keep the history. The conversation closes when no NPC is
        left, or no learner (unless it is a set piece).

        A reply already in flight still finishes and is saved. A leaving learner's
        waiting messages are dropped (`TurnSkipped`), as are all of them on closing."""
        if participant_id not in self.participants:
            raise KeyError(f"{participant_id!r} is not in this conversation")
        present = frozenset(self.participants)
        remaining = [p for p in self.participants if p != participant_id]
        closing = not any(p in self._npcs for p in remaining) or (
            not self.set_piece and not any(p in self._learners for p in remaining)
        )
        dropped = [t for t in self._waiting if closing or t.message.author_id == participant_id]
        for turn in dropped:
            self._waiting.remove(turn)
            self._publish(
                TurnSkipped(message_id=turn.message.id, **self._ids(turn.message.author_id)),
                turn.message.audience,
            )
        self._publish(ParticipantLeft(**self._ids(participant_id)), present)
        self.participants.remove(participant_id)
        if closing:
            self.closed = True
            self.session.close_conversation(self)

    @property
    def active(self) -> bool:
        """False once the conversation has closed."""
        return not self.closed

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

    def history_for(self, participant_id: str) -> list[Message]:
        """The part of the transcript this participant witnessed."""
        return [m for m in self.history if participant_id in m.audience]

    # ---- settings --------------------------------------------------------------------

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

    def _pair(self, learner_id: str | None, npc_id: str | None) -> tuple[Learner, Npc]:
        learner = self._profile(learner_id or self.learner_id)
        return learner, self.npc if npc_id is None else self._npcs[npc_id]

    def resolved_features(
        self, learner_id: str | None = None, npc_id: str | None = None
    ) -> ResolvedFeatures:
        learner, npc = self._pair(learner_id, npc_id)
        rel = self.session.relationship(learner.id, npc.id)
        return resolve_features(npc, rel.features, learner.features)

    def resolve(self, learner_id: str | None = None, npc_id: str | None = None) -> tuple[str, str]:
        """The (input_language, response_language) currently in effect.

        One-on-one, settings the NPC can't accommodate raise ConstraintError. In a group or
        set piece nobody is excluded for that: the settings that don't fit are ignored, so
        the NPC can still be asked and react as someone who doesn't understand would."""
        learner, npc = self._pair(learner_id, npc_id)
        rel = self.session.relationship(learner.id, npc.id)
        try:
            return resolve_prefs(learner.language, npc, rel.prefs, learner.prefs)
        except ConstraintError:
            if not (self.set_piece or len(self.participants) > 2):
                raise
        try:
            return resolve_prefs(learner.language, npc)
        except ConstraintError:  # nothing the learner knows is understood
            speaks = min(npc.speaks) if npc.speaks else npc.language.native
            return learner.language.native, speaks

    def _labelled(self, learner_id: str, npc_id: str) -> bool:
        """Whether the model needs speaker names: anyone besides this pair is or was heard."""
        return len(self.participants) > 2 or any(
            m.author_id not in ("", learner_id, npc_id) for m in npc_context(self.history, npc_id)
        )

    def system_prompt(self, learner_id: str | None = None, npc_id: str | None = None) -> str:
        learner, npc = self._pair(learner_id, npc_id)
        input_lang, response_lang = self.resolve(learner.id, npc.id)
        others: list[str] = []
        if self._labelled(learner.id, npc.id):
            others = [self.speaker_name(p) for p in self.participants if p != npc.id]
        expression = self.resolved_features(learner.id, npc.id).expression
        return build_system_prompt(
            learner.language,
            npc,
            input_lang,
            response_lang,
            expressions=EXPRESSIONS if expression else (),
            group=others,
            speaker=self.speaker_name(learner.id) if others else None,
        )

    def to_api_messages(
        self, learner_id: str | None = None, npc_id: str | None = None
    ) -> list[dict]:
        """What the model sees when `npc_id` replies to `learner_id`."""
        learner, npc = self._pair(learner_id, npc_id)
        messages = [{"role": "system", "content": self.system_prompt(learner.id, npc.id)}]
        # With expression on, send the model its own tagged output so it keeps following
        # the tag format; otherwise send clean text so it never sees tags.
        tagged = self.resolved_features(learner.id, npc.id).expression
        labelled = self._labelled(learner.id, npc.id)
        for m in npc_context(self.history, npc.id):
            if m.role == "assistant" and m.author_id in ("", npc.id):
                content = (m.raw or m.content) if tagged else m.content
                messages.append({"role": "assistant", "content": content})
            else:
                content = (
                    f"{self.speaker_name(m.author_id)}: {m.content}" if labelled else m.content
                )
                messages.append({"role": "user", "content": content})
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

    def _relationships(self, message: Message) -> list[Relationship]:
        """Every learner/NPC relationship whose two members could both see `message`."""
        return [
            self.session.relationship(learner_id, npc_id)
            for learner_id in self._learners
            if learner_id in message.audience
            for npc_id in self._npcs
            if npc_id in message.audience
        ]

    def _record(self, message: Message) -> None:
        """Append to the transcript and to the relationships that witnessed it."""
        self.history.append(message)
        for rel in self._relationships(message):
            rel.history.append(message)
            self.session.save_relationship(rel)

    def _discard(self, message: Message) -> None:
        """Roll `message` back out of the transcript and the relationships."""
        self.history[:] = [m for m in self.history if m.id != message.id]
        for rel in self._relationships(message):
            rel.history[:] = [m for m in rel.history if m.id != message.id]
            self.session.save_relationship(rel)

    def _ids(self, speaker_id: str) -> dict:
        return {
            "session_id": self.session.session_id,
            "conversation_id": self.conversation_id,
            "speaker_id": speaker_id,
        }

    def _is_group(self, audience: frozenset[str]) -> bool:
        learners = sum(p in self._learners for p in audience)
        npcs = sum(p in self._npcs for p in audience)
        return learners != 1 or npcs != 1

    def _corrections_analyzer(
        self, learner_id: str, audience: frozenset[str]
    ) -> CorrectionsAnalyzer | None:
        """The analyzer to run on a learner message, or None if not applicable. In a group
        only the learner's own defaults apply, since no NPC is chosen yet."""
        learner = self._profile(learner_id)
        writes: str | None = None
        if self._is_group(audience):
            wanted = bool(learner.features and learner.features.corrections)
            writes = (
                learner.prefs and learner.prefs.learner_input_language
            ) or learner.language.native
        else:
            npc_id = next(p for p in audience if p in self._npcs)
            wanted = self.resolved_features(learner_id, npc_id).corrections
            if wanted:
                writes = self.resolve(learner_id, npc_id)[0]
        if not wanted or writes != learner.target.language:
            return None  # off, or the learner isn't expected to write in their target
        # Raises ProviderError (a ValueError) if the job's provider can't return JSON.
        return CorrectionsAnalyzer(self._providers.for_job(CorrectionsAnalyzer.name, "json"))

    def _attach_corrections(self, message_id: str, corrections: Corrections) -> None:
        # (not found: the turn was rolled back; nothing to attach to)
        message = next((m for m in self.history if m.id == message_id), None)
        if message is None:
            return
        updated = dataclasses.replace(message, corrections=corrections)
        self.history[:] = [updated if m.id == message_id else m for m in self.history]
        for rel in self._relationships(message):
            rel.history[:] = [updated if m.id == message_id else m for m in rel.history]
            self.session.save_relationship(rel)

    def _start_analysis(
        self, analyzer: CorrectionsAnalyzer, message: Message, earlier: list[Message]
    ) -> asyncio.Task:
        author = message.author_id
        learner = self._profile(author)
        group = self._is_group(message.audience)
        turns: tuple[Turn, ...] = tuple(
            (
                "LEARNER" if m.role == "user" else "NPC",
                f"{self.speaker_name(m.author_id)}: {m.content}" if group else m.content,
            )
            for m in [m for m in earlier if author in m.audience][-ANALYZER_HISTORY:]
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
        RuntimeError (ended conversation or closed session), ConstraintError (one-on-one
        only), ProviderError (corrections on with no JSON-capable provider) and QueueFull.
        """
        self.session.check_open()
        if not self.active:
            raise RuntimeError("this conversation has ended; call Session.converse to resume it")
        if learner_id not in self.learner_ids:
            raise KeyError(f"learner {learner_id!r} is not in this conversation")
        audience = frozenset(self.participants)
        if not self._is_group(audience):
            self.resolve(learner_id, self.npcs[0].id)
        self._corrections_analyzer(learner_id, audience)
        if len(self._waiting) >= MAX_WAITING:
            raise QueueFull(f"{MAX_WAITING} messages are already waiting for a reply")

        turn = _Turn(self._new_message("user", learner_id, text))
        self._publish(
            LearnerMessage(message=turn.message, **self._ids(learner_id)), turn.message.audience
        )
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
                    rolled_back = not self._is_group(message.audience) and (
                        bool(self.history) and self.history[-1].id == message.id
                    )
                    if rolled_back:
                        self._discard(message)
                    self._publish(
                        EngineError(
                            message=f"{type(e).__name__}: {e}",
                            message_id=message.id,
                            rolled_back=rolled_back,
                            **self._ids(message.author_id),
                        ),
                        message.audience,
                    )
                self._publish(
                    TurnFinished(message_id=message.id, **self._ids(message.author_id)),
                    message.audience,
                )
                self._current = self._waiting.popleft() if self._waiting else None
        finally:
            self._current = None
            self._waiting.clear()
            self.session.conversation_idle(self)

    def _publish(self, event: Event, audience: frozenset[str] | None = None) -> None:
        """Deliver to the feeds of the learners in `audience` (default: those present)."""
        for learner_id in self._learners:
            if learner_id in (self.participants if audience is None else audience):
                self.session.publish(learner_id, event)

    async def _run_turn(self, message: Message) -> None:
        """Answer one learner message, publishing events as they happen. Settings are
        read now, at the start of the turn."""
        author = message.author_id
        # Those who left while it waited don't witness the reply; whoever is here when the
        # turn starts does, even if they walk away during it.
        audience = message.audience
        if not self.closed:
            audience = (audience & frozenset(self.participants)) | {author}
        group = self._is_group(message.audience)
        analyzer = self._corrections_analyzer(author, message.audience)
        earlier = list(self.history)
        self._record(message)
        analysis = (
            self._start_analysis(analyzer, message, earlier) if analyzer is not None else None
        )
        try:
            candidates = [n for n in self._npcs.values() if n.id in audience]
            npc = await self._select(message, candidates) if group else candidates[0]
            if npc is None:
                self._publish(
                    TurnSkipped(message_id=message.id, kept=True, **self._ids(author)), audience
                )
            else:
                self._publish(TurnStarted(message_id=message.id, **self._ids(npc.id)), audience)
                if not await self._reply(message, npc, audience, group) and not group:
                    return  # rolled back; the corrections are moot
            if analyzer is not None and analysis is not None:
                await self._report_corrections(analyzer.name, analysis, message)
        finally:
            if analysis is not None and not analysis.done():
                analysis.cancel()

    async def _select(self, message: Message, candidates: list[Npc]) -> Npc | None:
        """Ask the session's speaker selector who answers in a group. A failure is
        reported and means nobody does."""
        if not candidates:
            return None
        eligible = {npc.id: npc for npc in candidates}
        lines = tuple(
            SpokenLine(m.author_id, self.speaker_name(m.author_id), m.content)
            for m in self.history[-SELECTOR_HISTORY:]
        )
        timeout = self.session.selector_timeout
        try:
            chosen = await asyncio.wait_for(
                self.session.speaker_selector.select(
                    SpeakerRequest(lines, tuple(eligible.values()))
                ),
                timeout,
            )
            if chosen is not None and chosen not in eligible:
                raise ValueError(f"selector chose {chosen!r}, which is not a candidate")
        except Exception as e:
            reason = f"timed out after {timeout:g} s" if isinstance(e, TimeoutError) else str(e)
            self._publish(
                SelectorError(
                    message_id=message.id, message=reason, **self._ids(message.author_id)
                ),
                message.audience,
            )
            return None
        return None if chosen is None else eligible[chosen]

    async def _reply(
        self, user_message: Message, npc: Npc, audience: frozenset[str], group: bool
    ) -> bool:
        """Stream `npc`'s reply. False if the provider failed. In a one-on-one a message
        that gets no reply text is rolled back; in a group it was heard, so it stays."""
        author = user_message.author_id
        ids = self._ids(npc.id)
        chunks: list[str] = []  # clean text, tags stripped
        raw_chunks: list[str] = []  # as the model produced it
        # Read once per turn. The parser always runs so stray tags never reach the
        # client, but events are only emitted when the feature is on.
        emit_expression = self.resolved_features(author, npc.id).expression
        parser = ExpressionTagParser()
        expressed = False  # with expression on, every turn gets one before its first text

        def send(event: Event) -> None:
            self._publish(event, audience)

        def render(items: list[str | Expression]) -> None:
            nonlocal expressed
            for item in items:
                if isinstance(item, Expression):
                    if emit_expression:
                        expressed = True
                        send(ExpressionChange(label=item.label, **ids))
                    continue
                if emit_expression and not expressed:
                    expressed = True
                    send(ExpressionChange(label=DEFAULT_EXPRESSION, **ids))
                chunks.append(item)
                send(TranscriptDelta(text=item, role="assistant", **ids))

        def reply_message(**kw: object) -> Message:
            return self._new_message(
                "assistant",
                npc.id,
                "".join(chunks),
                raw="".join(raw_chunks),
                audience=audience,
                **kw,
            )

        try:
            async for delta in self._llm.stream(self.to_api_messages(author, npc.id)):
                raw_chunks.append(delta)
                render(parser.feed(delta))
            render(parser.finish())
        except asyncio.CancelledError:
            # Only session shutdown cancels a turn: keep what arrived, if anything.
            if chunks:
                self._record(reply_message(interrupted=True))
            elif not group:
                self._discard(user_message)
            raise
        except Exception as e:
            if not group:
                self._discard(user_message)
            send(
                EngineError(
                    message=str(e), message_id=user_message.id, rolled_back=not group, **ids
                )
            )
            return False

        if emit_expression and not expressed:  # reply with no text at all
            send(ExpressionChange(label=DEFAULT_EXPRESSION, **ids))
        message = reply_message()
        self._record(message)
        send(TranscriptDelta(text="", role="assistant", final=True, **ids))
        send(TurnCompleted(message=message, **ids))
        return True

    async def _report_corrections(
        self, analyzer_name: str, analysis: asyncio.Task, message: Message
    ) -> None:
        """Deliver the corrections, to the message's author only."""
        author = message.author_id
        ids = self._ids(author)
        timeout = self.session.corrections_timeout
        event: Event
        try:
            corrections = await asyncio.wait_for(analysis, timeout)
        except Exception as e:
            reason = f"timed out after {timeout:g} s" if isinstance(e, TimeoutError) else str(e)
            event = AnalyzerError(
                analyzer=analyzer_name, message_id=message.id, message=reason, **ids
            )
        else:
            event = CorrectionsReady(message_id=message.id, corrections=corrections, **ids)
        self._publish(event, frozenset({author}))
