"""CrowSpeak conversation engine: UI-agnostic; takes input, yields events."""

from ._version import __version__
from .analyzers import AnalysisError, Analyzer, AnalyzerContext, CorrectionsAnalyzer
from .conversation import Conversation
from .conversation_types import Message, Role
from .corrections import CATEGORIES, SEVERITIES, CorrectionItem, Corrections
from .engine import Engine
from .errors import ConstraintError, QueueFull, UnsupportedSchemaVersion
from .events import (
    AnalyzerError,
    ConversationEvent,
    CorrectionsReady,
    EngineError,
    Event,
    ExpressionChange,
    LearnerMessage,
    ParticipantJoined,
    ParticipantLeft,
    SelectorError,
    SessionStarted,
    TranscriptDelta,
    TurnCompleted,
    TurnFinished,
    TurnSkipped,
    TurnStarted,
)
from .expression import EXPRESSIONS
from .features import Features
from .feed import Feed
from .generators import GenerationError, Generator, GeneratorContext
from .jev_selector import JevError, JevSpeakerSelector
from .learner_store import InMemoryLearnerStore, LearnerStore
from .llm.base import JSONProvider, LLMProvider
from .llm.factory import (
    ProviderConfig,
    build_provider,
    providers_from_config,
    speaker_selector_from_env,
)
from .llm.providers import JOB_CORRECTIONS, JOB_NPC, ProviderError, Providers
from .npc import Npc
from .prefs import InteractionPrefs
from .proficiency import Proficiency
from .profile import LanguageProfile, Target
from .relationships import InMemoryRelationshipStore, Relationship, RelationshipStore
from .session import Learner, Session
from .speakers import RuleSpeakerSelector, SpeakerRequest, SpeakerSelector, SpokenLine

__all__ = [
    "JevError",
    "JevSpeakerSelector",
    "speaker_selector_from_env",
    "RuleSpeakerSelector",
    "SelectorError",
    "SpeakerRequest",
    "SpeakerSelector",
    "SpokenLine",
    "Feed",
    "QueueFull",
    "LearnerMessage",
    "ParticipantJoined",
    "ParticipantLeft",
    "TurnFinished",
    "TurnSkipped",
    "TurnStarted",
    "__version__",
    "AnalysisError",
    "Analyzer",
    "AnalyzerContext",
    "AnalyzerError",
    "CATEGORIES",
    "CorrectionItem",
    "Corrections",
    "CorrectionsAnalyzer",
    "CorrectionsReady",
    "JOB_CORRECTIONS",
    "JOB_NPC",
    "JSONProvider",
    "ProviderError",
    "ProviderConfig",
    "Providers",
    "SEVERITIES",
    "ConstraintError",
    "Conversation",
    "ConversationEvent",
    "EXPRESSIONS",
    "Engine",
    "EngineError",
    "Event",
    "ExpressionChange",
    "Features",
    "GenerationError",
    "Generator",
    "GeneratorContext",
    "InMemoryLearnerStore",
    "InMemoryRelationshipStore",
    "InteractionPrefs",
    "LLMProvider",
    "LanguageProfile",
    "Learner",
    "LearnerStore",
    "Message",
    "Npc",
    "Proficiency",
    "Relationship",
    "RelationshipStore",
    "Role",
    "Session",
    "SessionStarted",
    "Target",
    "TranscriptDelta",
    "TurnCompleted",
    "UnsupportedSchemaVersion",
    "build_provider",
    "providers_from_config",
]
