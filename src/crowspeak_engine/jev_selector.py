"""A speaker selector backed by TypeSafe's System One ("Jev").

Jev answers questions about a piece of state with calibrated probabilities and writes no
text. Here the state is the recent lines of a group conversation and the question is "who
should answer the last line?", with "nobody" as one of the options. Silence is rare and
explicit: nobody replies only if Jev gives that option at least `silence_threshold`;
otherwise the most likely NPC does, however low its own probability. The reply itself is
written by the NPC job's model; Jev only decides.

This sends the lines of the conversation (speaker names and text) to a third party, so it
is opt-in: pass an instance to `Engine.start_session(speaker_selector=...)`.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from .npc import Npc
from .speakers import SpeakerRequest

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "jev-1.14.0"  # pinned: a new version can shift probabilities
DEFAULT_BASE_URL = "https://api.typesafe.ai"
MAX_CHOICES = 255  # System One's limit on options in a choice question
RETRY_STATUSES = frozenset({429, 502, 503, 504, 529})
NOBODY = "(nobody)"  # the option meaning that no one answers


class JevError(Exception):
    """The selector could not decide. The message is safe to show: no lines, no key."""


def _first_sentence(text: str) -> str:
    text = " ".join(text.split())
    end = next((i for i, c in enumerate(text) if c in ".!?。！？"), None)
    return text if end is None else text[: end + 1]


def _describe(npc: Npc) -> str:
    text = f"{npc.name}: {_first_sentence(npc.persona)}".strip(": ")
    if npc.understands is not None:
        text += f" Only understands {', '.join(sorted(npc.understands))}."
    return text


class JevSpeakerSelector:
    """Chooses who replies in a group conversation, or nobody.

    `silence_threshold`: the probability (0 to 1) Jev must give "nobody" for no one to reply.
    `deadline`: seconds for the whole decision including retries; keep it under the
    session's `selector_timeout`. Only 429, 502, 503, 504, 529 and transport errors are
    retried (at most `max_retries` times, with jittered backoff); any other error is final.
    """

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_MODEL,
        base_url: str = DEFAULT_BASE_URL,
        silence_threshold: float = 0.6,
        deadline: float = 4.0,
        max_retries: int = 2,
        client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not api_key:
            raise ValueError("JevSpeakerSelector needs an api_key")
        if not 0.0 <= silence_threshold <= 1.0:
            raise ValueError("silence_threshold must be between 0 and 1")
        self._key = api_key
        self.model = model
        self._url = f"{base_url.rstrip('/')}/v1/systemone"
        self.silence_threshold = silence_threshold
        self.deadline = deadline
        self.max_retries = max_retries
        self._client = client or httpx.AsyncClient()
        self._sleep = sleep
        self._clock = clock

    def describe(self) -> str:
        return f"jev model={self.model} silence_threshold={self.silence_threshold:g}"

    async def aclose(self) -> None:
        await self._client.aclose()

    # ---- the request ---------------------------------------------------------------

    @staticmethod
    def _options(npcs: tuple[Npc, ...]) -> dict[str, Npc]:
        """Option names in the `who` question: the NPC's name, or its id if names clash."""
        names = [n.name for n in npcs]
        unique = len(set(names)) == len(names)
        return {(n.name if unique else n.id): n for n in npcs}

    def _body(self, request: SpeakerRequest, options: dict[str, Npc]) -> dict[str, Any]:
        state = [{"speaker": line.speaker_name, "text": line.text} for line in request.lines]
        criteria = {name: _describe(npc) for name, npc in options.items()}
        criteria[NOBODY] = (
            "Nobody answers: the last line is not meant for any of the characters, or needs "
            "no response."
        )
        return {
            "model": self.model,
            "state": state,
            "questions": {
                "who": {
                    "type": "choice",
                    "instructions": (
                        "This is a group conversation among learners and the characters "
                        "listed. Which character should answer the last line, as a person in "
                        "the room naturally would? Pick whoever it is addressed to, or "
                        f"whoever would naturally pick it up. Pick {NOBODY} only if the last "
                        "line is clearly not meant for any of them or needs no response."
                    ),
                    "criteria": criteria,
                }
            },
        }

    async def _post(self, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
        """POST with retries inside the deadline. Returns the JSON and the attempt count."""
        start = self._clock()
        attempt = 0
        while True:
            attempt += 1
            remaining = self.deadline - (self._clock() - start)
            if remaining <= 0:
                raise JevError(f"timed out after {self.deadline:g} s")
            problem: str
            retry_after: float | None = None
            try:
                response = await self._client.post(
                    self._url,
                    json=body,
                    headers={"Authorization": f"Bearer {self._key}"},
                    timeout=remaining,
                )
            except httpx.TransportError as e:
                problem = f"connection problem ({type(e).__name__})"
            else:
                if response.status_code == 200:
                    try:
                        return response.json(), attempt
                    except ValueError:
                        raise JevError("unreadable response") from None
                problem = f"status {response.status_code}"
                if response.status_code not in RETRY_STATUSES:
                    raise JevError(f"request rejected ({problem})")
                try:
                    retry_after = float(response.headers.get("retry-after", ""))
                except ValueError:
                    retry_after = None
            if attempt > self.max_retries:
                raise JevError(f"gave up after {attempt} attempts ({problem})")
            backoff = retry_after if retry_after is not None else 0.25 * 2 ** (attempt - 1)
            backoff *= 1 + random.random() * 0.25
            if self._clock() - start + backoff >= self.deadline:
                raise JevError(f"timed out after {self.deadline:g} s ({problem})")
            await self._sleep(backoff)

    # ---- the decision --------------------------------------------------------------

    async def select(self, request: SpeakerRequest) -> str | None:
        if not request.npcs:
            return None
        began = self._clock()
        options = self._options(request.npcs)
        data, attempts = await self._post(self._body(request, options))
        try:
            probabilities = {
                str(k): float(v) for k, v in data["answers"]["who"]["probabilities"].items()
            }
        except (KeyError, TypeError, ValueError, AttributeError):
            raise JevError("unexpected response shape") from None
        silence = probabilities.get(NOBODY, 0.0)
        candidates = {name: p for name, p in probabilities.items() if name in options}
        if not candidates:
            raise JevError("the answer named no character who is present")
        top = max(candidates, key=lambda name: candidates[name])
        chosen = None if silence >= self.silence_threshold else options[top].id
        usage = data.get("usage") or {}
        logger.info(
            "jev selector decision=%s nobody_probability=%.2f top_probability=%.2f model=%s "
            "latency_ms=%d attempts=%d input_tokens=%s output_tokens=%s",
            "nobody" if chosen is None else "reply",
            silence,
            candidates[top],
            data.get("model", self.model),
            (self._clock() - began) * 1000,
            attempts,
            usage.get("input_tokens"),
            usage.get("output_tokens"),
        )
        return chosen
