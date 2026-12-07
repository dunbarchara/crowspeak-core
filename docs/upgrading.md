# Upgrading

While the version is 0.x, a minor release may change the public API. This page lists what
changed and how to move your code.

## 0.1 to 0.2

0.2 turns the engine from "one learner, one conversation" into a session that holds several
learners and NPCs, delivers events on a feed, and keeps a record of each learner's history with
each NPC. It also adds support for the GPT-6 models and an optional model-backed speaker
selector. Almost every call you make to start and drive a conversation changed.

### The short version

0.1:

```python
learner = Learner(LanguageProfile(native="en", target=Target("es-MX", Proficiency.A2)))
conversation = engine.start_session(learner, features=Features(corrections=True)).converse(
    Npc.default(native_language="es-MX")
)
async for event in conversation.send_text("Hola"):
    ...
```

0.2:

```python
learner = Learner(
    LanguageProfile(native="en", target=Target("es-MX", Proficiency.A2)),
    features=Features(corrections=True),  # learner defaults live on the learner
)
session = engine.start_session()
session.join(learner)
npc = session.add_npc(Npc.default(native_language="es-MX"))
conversation = session.converse(learner.id, npc.id)
feed = session.subscribe(learner.id)  # the only way events arrive

await conversation.send_text(learner.id, "Hola")  # submits only; returns the message id
async for event in feed:
    ...  # until the TurnFinished for that message
await session.close()
```

### What changed

| 0.1 | 0.2 |
|---|---|
| `engine.start_session(learner, features=...)` | `engine.start_session()` is an empty container. Add people with `session.join(learner)` and `session.add_npc(npc)`; remove them with `leave` and `remove_npc`. |
| `session.converse(npc)` | `session.converse(learner_id, npc_id)`. Both must have joined. It returns the learner's active conversation with that NPC, or resumes their latest one within `resume_window` (default one hour from its last message) with the same conversation id, or starts a new one. |
| `async for event in conversation.send_text(text)` | `await conversation.send_text(learner_id, text)` only submits and returns the message id. Events arrive on `session.subscribe(learner_id)`, a feed you read with `async for`. A turn ends with `TurnFinished`, after the reply and any corrections (or after a 15 s wait for corrections). |
| One turn at a time, implied | Each conversation has a worker: one turn at a time, in order. Up to 5 messages can wait; one more raises `QueueFull`. Leaving a conversation mid-reply lets the reply finish and be saved. `await session.close()` is the only thing that cuts a reply short (the partial text is kept with `interrupted=True`). |
| `Features` and `InteractionPrefs` passed when starting a session | They are learner defaults: `Learner(prefs=..., features=...)`, changed with `session.set_learner_defaults(...)`, and overridable per conversation with `converse(learner_id, npc_id, prefs=..., features=...)`. Persisting a change is up to your wrapper. |
| Events carried `speaker_id="user"` for the learner | `speaker_id` is the learner's id. Events are addressed to everyone in the message's audience, so a learner's feed only carries what that learner may see. |
| Messages were `role` and `content` | `Message` also has `author_id`, `audience` (who could see it, fixed when created), `conversation_id` and `timestamp` (Unix epoch seconds, UTC). An NPC sees only what it witnessed. |
| No record between conversations | `Relationship` per (learner, NPC): the learner's per-NPC settings and the history of every message both could see, held by a `RelationshipStore`. Only an in-memory store ships; pass your own to `start_session(relationships=...)` to persist. |
| One learner, one NPC | Groups. Learners can join a set piece made with `session.create_conversation([npc_ids])` and `add_participant(learner_id)`. NPCs reply only to learners. A `SpeakerSelector` chooses who replies, or nobody. |
| `ConstraintError` for unsupported settings | Unchanged for one learner with one NPC: explicit settings the NPC cannot accommodate still raise. In groups and set pieces such settings are ignored, so an NPC can react as someone who does not understand. |

New events: `ParticipantJoined`, `ParticipantLeft`, `LearnerMessage`, `TurnStarted`,
`TurnSkipped`, `TurnFinished`, `SelectorError`. In a group, corrections go only to the learner
who wrote the message and use that learner's own defaults.

### Provider and model changes (additive)

- `ProviderConfig` and the env mapping gain `reasoning_effort` (`LLM_REASONING_EFFORT`,
  `LLM_<JOB>_REASONING_EFFORT`). It is sent only when set. No temperature or token limit is ever
  sent.
- **Azure default route.** With no `api_version`, the Azure provider now uses the resource's
  v1 route (`<endpoint>/openai/v1/`) instead of the dated `2024-12-01-preview` route. The GPT-6
  models need this. If you rely on a specific dated route, set `AZURE_OPENAI_API_VERSION`
  (or `ProviderConfig.api_version`) explicitly.
- The corrections prompt no longer flags acceptable choices (optional commas, a missing final
  full stop, a redundant pronoun, spaces between kana words), and NPCs are told the conduct rules
  hold whatever their persona says.
- New dependency `httpx` (it was already installed through `openai`); minimum `openai` is 1.60.
- Which models to use: [models.md](models.md).

### Optional: the Jev speaker selector

`JevSpeakerSelector` and `speaker_selector_from_env()` choose who replies in a group. It is off
unless you pass it to `start_session(speaker_selector=...)`, because it sends the names and
lines of group conversations to TypeSafe. See the selector section of
[engine-design.md](engine-design.md).
