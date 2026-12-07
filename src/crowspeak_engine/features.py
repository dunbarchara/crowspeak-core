"""Optional engine capabilities, set per learner and overridable per conversation.

Features are additive and opt-in: a consumer that sets nothing gets the simplest contract
(plain text, no extra events, no extra prompt text). Like `InteractionPrefs`, a value is
set on the learner as a default and may be overridden per conversation; `None`
means "not set here, fall through". Expression also depends on the NPC: it defaults on
when the NPC supports it. Corrections default off. Flags are read at the start of each turn, so
changing one applies from the next turn.
"""

from __future__ import annotations

from dataclasses import dataclass

from .npc import Npc


@dataclass(frozen=True)
class Features:
    # Ask the NPC for expression tags and emit ExpressionChange events.
    expression: bool | None = None
    # Run the corrections analyzer on learner messages and emit CorrectionsReady events.
    corrections: bool | None = None

    def to_dict(self) -> dict:
        return {"expression": self.expression, "corrections": self.corrections}

    @classmethod
    def from_dict(cls, data: dict) -> Features:
        return cls(expression=data.get("expression"), corrections=data.get("corrections"))


@dataclass(frozen=True)
class ResolvedFeatures:
    expression: bool = False
    corrections: bool = False


def resolve_features(npc: Npc, *features: Features | None) -> ResolvedFeatures:
    """Merge feature layers, ordered most specific first (conversation, then learner).
    Unset flags fall back to the natural default: expression on if `npc` supports it,
    corrections off."""
    given = [f for f in features if f is not None]

    def pick(name: str, default: bool) -> bool:
        return next((v for f in given if (v := getattr(f, name)) is not None), default)

    return ResolvedFeatures(
        expression=pick("expression", npc.supports_expression),
        corrections=pick("corrections", False),
    )
