# crowspeak_engine: design and rationale

This records how the engine foundation is shaped and why. It covers the restructure of the flat prototype scripts into the `crowspeak_engine` package (task: "Restructure flat scripts into a crowspeak_engine package with an Engine boundary"). For the product-level picture, see `docs/crowspeak_architecture_strategy.md` in the workspace root.

## 1. Goal

Clients (the reference CLI now, the R3F 3D frontend later via the gateway) should be **thin consumers**. The engine takes user input and yields events. It never prints, never calls `input()`, and never reads the environment.

Before the restructure, `chat.py` owned everything: env config at import time, the LLM call, terminal prompts, the loop, and error rollback. Nothing could be reused by a second client.

## 2. Guiding principles

1. **Flexible by default, rigid by opt-in.** Learners should engage however they like and change settings whenever they like. Rules like "this NPC speaks no English" are real features, but they are explicit constraint fields, never built-in assumptions. A constraint field is nullable and defaults to unrestricted.
2. **Text is first-class; voice is layered on top.** The text path (`send_text`) is a complete path, not a fallback. Voice will add `send_audio` in front of the same pipeline and emit the same events.
3. **Events are domain events, not view models.** Clients decide how to render them. The same stream must serve a terminal and a WebGL client without engine changes.
4. **Build the seams, not the systems.** Where we know the future shape (multiple NPCs, Groups, voice), we leave a seam. We don't build the machinery yet.

## 3. Domain model

```
Engine ──creates──> Session            world-level, one per load-in
                      ├─ learner: Learner          (LanguageProfile + id)
                      ├─ prefs: InteractionPrefs   (session defaults)
                      └─ conversations: {npc_id -> Conversation}

Conversation                            learner <-> one Npc
                      ├─ npc: Npc                  (persona + LanguageProfile + constraints)
                      ├─ prefs: InteractionPrefs   (per-conversation override)
                      └─ history: list[Message]    (per-Npc; resumes if you return)
```

This is the model as built. Section 12 records the direction we decided to move to (a dynamic session, durable relationships, ephemeral conversations), which is not implemented yet.

### Glossary

Use these terms consistently in code, docs and tasks.

| Term | Meaning |
|---|---|
| **Learner** | The human practicing one language, as a party in a session: a `LanguageProfile` plus an id (one study track; planned to also carry persisted defaults and declared data, see section 8). The engine has no accounts, so it never says "user". |
| **User** | An account in a wrapper app (login, billing, a `users` table). Not an engine concept. A user maps to a Learner at the app boundary. |
| **NPC** | The character the learner talks to: persona, `LanguageProfile`, optional constraints. |
| **Speaker** | Only the generic "whoever is talking", as in `speaker_id` (an NPC id, or the learner's id). It never means the NPC or the NPC's LLM. |
| **NPC reply** | The conversational LLM call that plays the NPC and streams its answer. Replaces the earlier "speaker" wording. |
| **Analyzer** | A separate, structured-JSON LLM call that reviews the learner's input and runs beside the NPC reply (corrections now; vocab tracking and others later). It never speaks to the learner as a character. |
| **Role** | `system` / `user` / `assistant` on `Message`: the OpenAI-protocol field, which keeps its wire names. `user` means the learner's messages there. It never names an LLM assignment; that is a **Job**. |
| **Provider** | A backend adapter: vendor or endpoint, credentials and client (`AzureOpenAIProvider`, `LocalOpenAIProvider`). Implements `LLMProvider`, and optionally `JSONProvider`. See section 8. |
| **Job** | The named piece of work a provider is assigned: `npc`, an analyzer's or generator's name (`corrections`, later `vocab`, `daily_tasks`), or any string a consumer defines. A job resolves to a provider through the registry, falling back to the default. |
| **Model** | The deployment or model name inside a provider (an Azure deployment, an Ollama tag). Not a registry layer: it is a provider constructor argument, so two models are two provider instances. |
| **Session / Conversation** | As built: world-level state for one learner, and one learner-NPC pairing with its history (see below). The target model (section 12) makes the session a container for many learners and NPCs and the conversation an ephemeral encounter. |
| **Relationship** | Target model (section 12): the durable record between one learner and one NPC: history, per-NPC prefs, wrapper-owned state and notes. What the relationship means (for example stranger to friend) is the wrapper's. |

### Why Session is world-level and does not live inside Conversation

The original design had a `Conversation` owning a `Session`. That fits a single chat, but not the sandbox we are building toward. There, the user loads in once with their language config and then walks up to many NPCs, each with their own persona, level and history, while the learner's config stays the same throughout. So:

- **Session** holds what is true for the whole play-through: the learner and default preferences.
- **Conversation** holds what is true for one learner-NPC pairing: the NPC and the history. `session.converse(learner_id, npc_id)` is get-or-create for that pair, so walking away and coming back resumes the same conversation.

The old `session.py` mixed both lifetimes, since it held both the user's config and one chat's history. That was the flaw this split fixes.

### `LanguageProfile`: one shape for learner and NPC

```python
Target(language: str, proficiency: Proficiency)
LanguageProfile(native: str, target: Target | None)
```

The learner and every NPC use the same shape. The language and its level live in one `Target`, so a target without a level (or the reverse) cannot be built; the only rule left is that `target.language` must differ from `native`. A learner additionally must have a target (checked in `Learner`, which exposes it as the non-optional `Learner.target`). An NPC may have none (a native speaker) or one (a non-native).

This is what makes scenarios like "a non-native, beginner NPC the learner has to catch mistakes from" expressible with no special cases. The plumbing is generic, and only the prompt content for deliberate mistakes is missing (see section 9).

## 4. Interaction preferences

`InteractionPrefs(learner_input_language, npc_response_language)` are free-form language codes. **Any combination is valid**: English in and Japanese out, Japanese in and English out, the same language both ways, or a third language. Learners switch modes for real reasons: practicing listening means responses in the target language, while practicing speaking may mean responses in the native language, to confirm they were understood.

Resolution runs most specific first: **conversation, then learner, then natural default**. Preferences are mutable mid-session (`Session.set_learner_defaults`, `Conversation.set_prefs`).

Natural defaults:
- Input: the learner's native language (their target if the NPC doesn't understand the native one).
- Response: the learner's target language if the NPC knows it. Otherwise the NPC's native language.

The engine does **not** check preferences against the parties' languages by default. The original code did (both had to be the native or target language), and we removed it deliberately.

## 5. Constraints as opt-in features

An `Npc` may set `understands` and/or `speaks` (a `frozenset` of language codes). `None`, the default, means unrestricted. When set, they apply in two places:

- **Config time:** creating a conversation or calling `set_prefs` raises `ConstraintError` if the resolved input or response language is outside the set. A client can surface that error in its UI. `Session.set_learner_defaults` is atomic: if any of the learner's existing conversations can't accommodate the new defaults, nothing changes.
- **Prompt time:** the NPC is told what it can't understand or speak, so it responds in character.

The natural defaults respect constraints. An NPC that only understands Japanese works out of the box, and the learner is simply expected to speak Japanese. Only an explicit preference that contradicts the constraint raises. This gives the "no English at all" NPC as a normal feature without making it a rule of the system.

## 6. Personas as a first-class feature

`Npc` carries `id`, `name`, `persona` (free text), `language`, and the optional constraints. Specifying personas is meant to be a core capability of the engine, but the barrier to entry stays minimal: `Npc.default(native_language)` is a generic partner who natively speaks the learner's target language; add it with `session.add_npc` to get talking. `supports_expression` says whether the NPC can show expressions (off unless set).

The prompt is composed in `prompts.py`. **The persona says who the NPC is; the language profiles say how they speak.** A persona is the first line of the prompt, and the language rules follow it, so a persona can't remove the language calibration. A conduct rule follows too: converse naturally, never teach or correct unless asked directly, and reply in plain text (no markdown). The NPC is never cast as a teacher, because feedback on the learner's language comes from analyzers (section 7), not from the character.

Calibration (`proficiency_adapters.get_adapter`, unchanged) is applied depending on who is speaking what:
- NPC speaking its own non-native target: calibrate to the **NPC's** level, so a beginner NPC talks like a beginner.
- NPC speaking the learner's target: calibrate to the **learner's** level (the accommodating partner, as before).
- Replying in a language that is neither (e.g. the learner's native language): no calibration.

## 7. Events and the turn loop

```python
feed = session.subscribe(learner_id)                  # the only way events arrive
await conversation.send_text(learner_id, "こんにちは")  # submits only; returns the message id
async for event in feed:
    ...
```

Each conversation runs one turn at a time in a task it owns. A message sent during a reply is published at once, waits for the reply and its corrections (15 s timeout), and is answered as a response to the whole reply; at most 5 wait (`QueueFull`). A failed reply does not stall the queue. Problems known at submit time raise from `send_text`; later ones arrive on the feed. A feed carries only its learner's conversations and replays nothing. `session.wait_idle()` waits for all turns; `session.close()` cancels them and ends the feeds.

| Event | Meaning |
|---|---|
| `ParticipantJoined`, `ParticipantLeft` | `speaker_id` entered or was removed from a conversation. |
| `LearnerMessage(message)` | A learner message was accepted, possibly still waiting. |
| `TurnStarted(message_id)` | The NPC began replying to that message. |
| `TurnSkipped(message_id, kept)` | No reply is coming: a waiting message dropped because its author left (`kept=False`), or a group message no NPC answers (`kept=True`). |
| `SelectorError(message_id, message)` | Choosing a speaker in a group failed, so nobody replies. |
| `TurnFinished(message_id)` | Nothing more follows for that message. |
| `TranscriptDelta(text, role, final)` | A streamed piece of the reply. One extra event with `final=True` closes the stream. |
| `ExpressionChange(label)` | Only with the `expression` feature on. How the NPC is delivering what follows. Always precedes the turn's first text (`neutral` if the model emitted no tag); may recur mid-reply. |
| `TurnCompleted(message)` | The full assistant message, after it has been added to history. |
| `CorrectionsReady(message_id, corrections)` | Only with the `corrections` feature on (designed, task 4b). Feedback on the learner's message `message_id`, after `TurnCompleted`. |
| `AnalyzerError(analyzer, message_id, message)` | An analyzer failed. Non-fatal: the conversation is unaffected. Distinct from `EngineError` so wrappers can tell them apart. |
| `EngineError(message, recoverable, message_id, rolled_back)` | The provider failed. In a one-on-one that learner message was rolled back; in a group it stays. |
| `SessionStarted` | Built by `session.start_event()`. It is not published to feeds, so a gateway can send it when a client connects. |

Conversation events carry `session_id`, `conversation_id` and `speaker_id` (the NPC id, or the learner's id; learner and NPC ids share one namespace), so one client can multiplex many conversations in a single session. That is the concrete payoff of the Session/Conversation split.

Walking away (`remove_participant`) or leaving does not cancel a reply: it finishes and is saved to history, and waiting messages that can no longer be answered are dropped. Only `session.close()` cuts a reply short; the partial text is kept as a `Message(..., interrupted=True)`, or the learner message is rolled back if nothing had arrived.

**NPC output and expression tags (opt-in feature).** With `Features(expression=True)` the NPC replies in plain streamed text with inline tags from a closed vocabulary (`EXPRESSIONS`: neutral, happy, sad, angry, surprised, thinking), e.g. `[happy] ¡Hola! [thinking] ¿Y tú?`. `ExpressionTagParser` (`expression.py`) strips them incrementally (a tag may split across deltas) and the conversation turns them into `ExpressionChange` events, so clients and TTS adapters only ever see clean text. With the feature off (the default) the prompt has no tag instruction, no `ExpressionChange` is emitted, stray tags are still stripped, and the model is sent clean history. Unknown word-like tags are dropped and logged; other bracketed text is kept. `Message.content` is the clean text and `Message.raw` the tagged text, which is what is sent back to the LLM so it keeps following the format. This applies to the NPC's reply only: other LLM calls (corrections, teaching) use structured JSON. Alternatives not chosen, kept as pivot options: JSON schema with the expression before the text; function calling such as `set_expression(label)`; post-hoc metadata events; native TTS cue passthrough (a variant done in the TTS adapter); neutral voice with animation-only emotion. See the Macro task "Add structured NPC output".

**Features.** `Features` (`features.py`) holds opt-in capabilities and layers like `InteractionPrefs`: a learner default (`Learner.features`, changed with `set_learner_defaults`) and a per-conversation override (`converse(..., features=)`, `Conversation.set_features`); `None` falls through. The unset default is off, except that `expression` defaults on when the NPC `supports_expression`. Flags are read at the start of each turn, so a change applies from the next turn. This is done in the engine (not by clients ignoring events) so a disabled feature costs no prompt tokens and no events. Voice will join as another field, but also needs STT/TTS adapters registered on the `Engine`; enabling it without one should fail fast. See the Macro task "Add engine feature toggles model".

**Corrections analyzer (designed, task 4b; not yet implemented).** The NPC never critiques, so feedback on the learner's own input comes from a separate analyzer LLM call that returns structured JSON. Decisions:

- **Scope.** Learner turns only; the NPC is not corrected. It runs only when `Features.corrections` is on (default off) and the resolved input language is the learner's target language. Analyzer input is `(speaker, text)`, where the speaker is the learner or an NPC, so a future "spot the NPC's mistakes" analyzer is not blocked.
- **Parallel, off the critical path.** The call starts when the learner's message is added and runs alongside the reply. After `TurnCompleted`, the turn publishes `CorrectionsReady` or `AnalyzerError` and then ends. If the consumer disconnects, the analysis still finishes and is attached to history; it is cancelled if the turn is rolled back after a speaker error.
- **Input.** The learner message plus the last 2-4 turns of history, each marked NPC or LEARNER, the target and native language (region codes such as `es-MX`) and the CEFR level. No persona. It analyzes the clean `Message.content`, and for voice that will be the transcript.
- **Output.** `Corrections(language, original, corrected, is_correct, items, praise?, more)`. Each item has `original` (a quoted substring), `suggestion`, `span`, `category`, `severity`, `explanation`, `explanation_language` and an optional `confidence`. Categories are a closed set (grammar, vocabulary, spelling, naturalness, punctuation, accents); severity is `error` or `suggestion`. The model returns the quoted substring and the engine computes `span`, because models count offsets badly. Explanations default to the learner's native language.
- **Shown vs. folded.** The model is asked to list *every* mistake, including missing accents and punctuation; it does not limit or prioritise. The engine decides what a learner sees first. `items` holds the main points: errors first, then by category (grammar before accents), capped per level (`MAX_ITEMS`). `more` holds everything else: the categories folded at that level (`FOLDED_CATEGORIES`: `accents` and `punctuation` at A1-A2, nothing from B1) plus anything over the cap. Nothing is dropped, so every edit in `corrected` has an item in `items` or `more`. `is_correct` is true only when both are empty. Clients show a one-line hint for `more` and reveal it on demand (the CLI's `/review-more`). `corrected` is always the complete, correct text: a learner should never be shown a "fixed" version that still contains mistakes.
- **Level-aware.** A cap on items shown up front and gentler, simpler explanations at A1-A2; the model is told the level for tone, not to suppress findings. Valid regional variants (for example Mexican *ustedes*, *carro*, *platicar*) must not be flagged. Accents, spelling and punctuation apply to text only; pronunciation needs audio and is a separate future analyzer.
- **History.** The result is stored on the learner's `Message.corrections` (`None` means not analyzed, an empty result means nothing found), in memory only. Prompt building ignores it, so the NPC never sees the grading. Database persistence comes later.
- **Failure.** Bad JSON or a provider error becomes a non-fatal `AnalyzerError` and never affects the conversation.
- **Providers.** Corrections is its own **Job** (`corrections`), so its provider is configurable independently of the NPC's (accuracy matters more than speed here). It needs the JSON-schema capability (`JSONProvider.complete_json`), which the registry checks per job (section 8).

`AgentAudioChunk` from the architecture doc is deliberately not defined yet, since the doc doesn't specify its schema and we'd be inventing it. `GrammarFeedback` is superseded by `Corrections` above.

**Async and streaming from the start.** The target pipeline is async STT to LLM to TTS, and streaming deltas are what the doc's `TranscriptDelta` implies. Adding these later would change every caller.

## 8. Boundaries

- **`LLMProvider`** (`llm/base.py`) is a small protocol: `stream(messages) -> AsyncIterator[str]`. The engine depends on that and nothing else. `AzureOpenAIProvider` is the first adapter and takes its configuration in its constructor; the adapters read no environment variables themselves. `LocalOpenAIProvider` (`llm/local.py`) targets any OpenAI-compatible local server such as Ollama. `llm/factory.py` builds either from a `ProviderConfig`, or from `LLM_*` environment variables as a convenience (callers are responsible for loading `.env`). Nothing is read at import time, so `import crowspeak_engine` never fails for lack of credentials. Both adapters share one streaming loop in `llm/_openai_stream.py`.
- **No terminal I/O, no environment reads in the engine.** `tests/test_boundary.py` enforces this. The only exception is `llm/factory.py`.
- **The CLI is separate** (`crowspeak_cli`): the prompts, printing, UTF-8 stdout fix for Windows, the `--persona` flag and the saved learner profile (`JsonFileLearnerStore`) all live there. It is deliberately minimal, because it is a reference client. It lives in this repo only and is not part of the published package.

### Providers, Jobs and Models

Status: **the registry, the config layer (including the env mapper), CLI support and the generator protocol are implemented**; the registry work belongs to the Macro epic ("Foundations: per-job LLM providers and installable engine package"). The CLI builds its engine from `providers_from_env()`, and `--debug` prints the provider and model serving each built-in job.

**Why.** Different LLM work wants different backends: a larger model for corrections, a cheap or local one for the NPC, and a consumer's own for jobs the engine doesn't know (for example generating a day's task scenarios). Each may point at a different endpoint or key per environment.

**Terms.** A **Provider** is a backend adapter, a **Job** is the named work it is assigned, and a **Model** is the deployment inside a provider (glossary, section 3). One provider instance can fill several jobs, and one job can be re-pointed at another provider without touching the engine.

**Jobs are plain strings, one per name.** `npc` for the NPC reply, an analyzer's `name` (`corrections`), a generator's name. There is no fixed category enum, so a consumer adds a job by using a new name. The built-in constants are `npc` and `corrections`.

**Registry.** `Providers(default, jobs={})` (`llm/providers.py`) is the single place that answers "which provider runs this job":

- `for_job(name, needs="stream" | "json")` returns `jobs[name]` if set, else `default`. If the result lacks the needed capability (`stream()` or `complete_json()`) it raises `ProviderError`, a `ValueError`, naming the job, the capability and the provider. This replaced the ad hoc `hasattr(..., "complete_json")` check in `Conversation._corrections_analyzer()`.
- `jobs` is copied and read-only, so changing the caller's dict afterwards doesn't change the registry.
- Resolution is most specific first (job, then default), the same layering as `InteractionPrefs` and `Features`.
- `Engine(providers=...)` is the full form. `Engine(llm, analyzer_llm=x)` stays as sugar for `Providers(default=llm, jobs={"corrections": x})`; giving both forms, or neither, is a `ValueError`.
- The NPC provider is resolved when a conversation is created (`converse()`), so a provider that can't stream fails there rather than mid-turn. Analyzer providers are resolved per turn, because `Features` can change between turns.
- An analyzer's `name` is its job name (`CorrectionsAnalyzer.name == JOB_CORRECTIONS`).

**Configuration is explicit first; env is a convenience.** A wrapper app owns where its config comes from (settings, a secrets store) and passes values in, so there are three levels, all ending in the same `Providers`:

1. **Adapters.** Construct `AzureOpenAIProvider(...)` / `LocalOpenAIProvider(...)` directly and pass `Providers(default=..., jobs=...)`. Nothing else is needed.
2. **Declarative config.** `ProviderConfig(kind, model, endpoint, api_key, api_version, reasoning_effort)` describes one provider; `build_provider(config)` builds it and `providers_from_config(default, jobs)` builds a registry. This reads no environment, supports a different endpoint or key per job, and keeps `api_key` out of `repr`.
3. **Environment mapper** (`llm/factory.py`, the only code in the engine that reads env), for the CLI, tests and local development:
   - `LLM_PROVIDER` selects the default provider (`azure` if unset). `provider_from_env()` is the single-provider shorthand.
   - `providers_from_env(jobs=("npc", "corrections"))` reads `LLM_<JOB>_PROVIDER`, `_MODEL`, `_ENDPOINT`, `_API_KEY`, `_API_VERSION` and `_REASONING_EFFORT` for each job it is given (job upper-cased, non-alphanumerics replaced by `_`, for example `LLM_CORRECTIONS_PROVIDER=azure`). The kind is the job's `_PROVIDER` or, if unset, the default's. Each override that is set replaces just that field; every other field comes from the kind's provider-level variables (`AZURE_OPENAI_*`, `LOCAL_LLM_*`). A job with none set falls back to the default.
   - So two jobs can target different Azure resources, keys, deployments and API versions: `LLM_CORRECTIONS_ENDPOINT`, `LLM_CORRECTIONS_API_KEY`, `LLM_CORRECTIONS_MODEL`, `LLM_CORRECTIONS_API_VERSION`. `LLM_REASONING_EFFORT` is the default effort for every provider, and `LLM_<JOB>_REASONING_EFFORT` overrides it per job; the effort is sent only when set, and no temperature or token limit is ever sent. With no API version, an Azure provider uses the resource's v1 route (`<endpoint>/openai/v1/`). `_ENDPOINT` means the Azure endpoint or the local base URL, matching `ProviderConfig.endpoint`; `_API_VERSION` applies to azure only. These are flat per-job overrides, not named profiles; anything richer uses level 2.
   - Jobs are named by the caller, not discovered, so a consumer-defined job is passed in `jobs=`.
   - Blank values count as unset. An unknown provider kind, or a missing Azure variable, raises `ValueError` naming the variable.
   - This makes the useful mixed setup expressible from env: a local NPC (`LLM_PROVIDER=local`) with corrections on Azure (`LLM_CORRECTIONS_PROVIDER=azure`). It stays subject to the testing policy: live Azure calls need explicit confirmation.

**Voice and translation (names reserved, nothing built).** `stt` and `tts` are jobs, but they are filled by their own protocols (`SpeechToText`, `TextToSpeech`), not `LLMProvider`. Those protocols are defined when the voice work starts, and enabling the voice feature without a provider for them fails fast (section 7). `translation` is an ordinary LLM job unless a non-LLM backend (a translation API) appears, in which case it gets its own protocol the same way.

**Non-conversation jobs.** Analyzers are turn-shaped (`AnalyzerContext`). Work that has no conversation, such as daily task scenarios, is a *generator* with its own job name that runs through the same registry. The protocol is implemented (`generators/`): a `Generator` has `name`, `job`, `schema`, `build_prompt(ctx)` and `parse(data, ctx)`, where `GeneratorContext` carries the whole `Learner` plus per-call `params`. `engine.generate(generator, learner, **params)` resolves `for_job(generator.job, "json")` (so a missing JSON capability raises `ProviderError`), calls `complete_json`, validates the reply against `schema` in the engine (`generators/validate.py`, a dependency-free JSON-schema subset), and returns `parse`'s result. Call, validation and parse failures raise `GenerationError`. A generator with no assigned provider uses the registry default, so a consumer-defined one needs no configuration. A built-in `ScenarioGenerator` is not built yet. Scheduling, caching and persistence of generated content belong to the wrapper app, not core.

### Learner profile and the engine/wrapper boundary

Status: **partly built.** `Learner` serializes (`to_dict` / `from_dict`, integer `schema_version`), carries the default `InteractionPrefs` and `Features`, and `LearnerStore` plus `InMemoryLearnerStore` exist. The declared fields (`goals`, `interests`, `wanted_vocabulary`) and the observed tier are still design only (Macro: "Define learner profile scope and the engine/wrapper boundary" and its follow-ups).

**Why.** A web wrapper loads a learner's context when they log in and expects changes they make (level, response language, features, wanted words) to survive the next login. The engine must make loading that context cheap and must use it well, without owning a database, accounts or retention.

**The split.** The same shape as providers: a definition in the engine, implementations outside it.

| Concern | Owner |
|---|---|
| Schema and meaning of the profile (what "wanted word" or a status means) | Engine |
| Use: profile fields shaping NPC prompts, generators and analyzers | Engine |
| Serialization (`to_dict` / `from_dict`) and a `LearnerStore` protocol with an in-memory implementation | Engine |
| Real storage, accounts, retention, deletion, multi-tenancy | Wrapper |
| Applying engine-emitted updates to stored state | Wrapper |
| Raw history (transcripts, past tasks) | Wrapper; the engine accepts summaries or recent context, never the raw log |

```python
learner = Learner.from_dict(row.profile)            # wrapper owns storage
tasks = await engine.generate(DailyTasks(count=5), learner)
```

**One `Learner` per target language.** A `Learner` is one study track: one `LanguageProfile` with a required target, plus that track's data. Vocabulary, level and error patterns are per language anyway. A wrapper maps one person (a *User*) onto as many learners as languages they study; the engine never sees that mapping. The learner `id` stays opaque.

**Tiers of profile data.** They differ in who writes them and how fast they change.

1. **Declared** (specified now): set by the learner or wrapper, stable.
   - `language` (`LanguageProfile`; regional variant is part of the language code, for example `es-MX`) and `id`.
   - Default `InteractionPrefs` and `Features` (see below).
   - `goals` and `interests`: short free-text lists.
   - `wanted_vocabulary`: terms in the target language the learner wants practised, each with an optional note or source.
   - `schema_version`.
2. **Observed** (principles fixed now, fields designed later): evolves, produced by analyzers.
   - Vocabulary seen, learning and known; recurring error patterns from corrections; topics already covered.
   - The engine emits observations as events (for example `VocabularyObserved`), like `CorrectionsReady`. The wrapper merges them into storage. There is no engine write-through, which also avoids concurrent sessions overwriting each other: deltas merge, whole-profile saves don't.
   - Reserved, not built: `last_seen` and a status enum (`new` / `learning` / `known`) on vocabulary entries. No scheduling or spaced repetition; that is a different product.
   - The follow-up tasks (vocabulary observation, error-pattern memory, topic history) size the details. Open there: what makes a word "known", how deltas merge, how the observed set is bounded.
3. **History**: wrapper-owned (above).

**Defaults live on the profile.** The persisted `InteractionPrefs` and `Features` defaults are per learner, so they belong on `Learner`; a user who changes them in a settings screen expects them kept. `Session` and `Conversation` hold overrides on top, extending the layering in section 4. Most specific wins:

1. conversation override
2. the learner's persisted defaults
3. engine natural defaults

`Session.set_learner_defaults` changes the learner's copy held by the session. Making a change persistent is a wrapper decision: it saves the learner. (There are no session-wide defaults any more.) The engine does not guess whether a mid-session change was meant to stick.

**Prompt budget.** The profile is never sent to the model wholesale. Each consumer takes a small, bounded selection (for example a few wanted words not yet used, preferring those near the learner's level), so token use stays flat as lists grow. A disabled feature costs no prompt tokens. The policy itself is designed in the learner-supplied vocabulary task.

**Serialized form.**
- `Learner.to_dict()` / `Learner.from_dict()` follow the `Corrections` pattern: additive and tolerant of missing optional keys. The language is `{"native": ..., "target": null | {"language": ..., "proficiency": ...}}`.
- An integer `schema_version` is written from the start. A payload with a newer version than the engine knows raises a clear error instead of silently dropping data; unknown extra keys within a known version are ignored.
- The engine still reads no environment or filesystem outside `llm/factory.py`; a `LearnerStore` implementation that does I/O lives in the wrapper.

**Privacy constraints for the open-source core.**
- Ids are opaque.
- The schema has no name, email or other PII fields.
- Free-text fields (`goals`, `interests`, wanted-word notes) are the learner's own content, so the engine neither logs them nor sends them anywhere except the prompt of that learner's own job.
- Deletion and retention are the wrapper's responsibility.

## 9. Package layout

```
src/crowspeak_engine/
  engine.py       Engine(llm | providers=).start_session()
  session.py      Session, Learner
  conversation.py Conversation: history, turn loop, rollback
  npc.py          Npc, Npc.default
  profile.py      LanguageProfile
  prefs.py        InteractionPrefs, resolve_prefs
  prompts.py      system-prompt composition
  events.py       domain events
  llm/            LLMProvider protocol, Azure + local adapters, env factory
                  providers.py: Providers, the Job registry
  proficiency*.py CEFR levels and per-language adapters (moved unchanged)
src/crowspeak_cli/  reference terminal client (repo only, not in the wheel)
tests/
```

Package naming: import `crowspeak_engine`, PyPI `crowspeak-engine`. The reference CLI (`crowspeak_cli`) is repo-only, run with `python -m crowspeak_cli` or `make cli`, and has no published name or command; one would be chosen if it were ever released. `crowspeak-core` remains the **repo** name only, since the repo contains the engine, gateway, CLI and protocol schemas. Naming the package after the repo would blur that boundary and force a rename when the gateway arrives.

### Public API and stability

The public API is the names in `crowspeak_engine.__all__` and `crowspeak_engine.llm.__all__`. Everything else, including underscore-prefixed modules such as `llm/_openai_stream.py` and any name imported from a submodule path, is internal and may change without notice.

- Explicit provider config is the primary way in: `ProviderConfig`, `build_provider` and `providers_from_config` are importable from `crowspeak_engine`, and the adapters (`AzureOpenAIProvider`, `LocalOpenAIProvider`) from `crowspeak_engine.llm`.
- `providers_from_env` and `provider_from_env` live in `crowspeak_engine.llm` only. They are conveniences for the CLI, tests and local development, not part of the top-level API.
- While the version is 0.x, a minor release may break the public API; patch releases do not. From 1.0 the usual semantic-versioning rules apply.
- The version is `crowspeak_engine.__version__`, read from `_version.py`; a release tag must equal it.

## 10. Alternatives we rejected

| Rejected | Why |
|---|---|
| Conversation owns Session | Wrong for a sandbox with many NPCs and one learner config. See section 3. |
| Validate prefs against native/target languages | Blocks legitimate modes (third languages, any input/response mix). Constraints belong on the NPC, opt-in. |
| Sync, non-streaming first pass | The end state is async and streaming, so it would mean rewriting every caller. |
| Keep a `chat.py` shim | The CLI should be minimal enough that a shim is redundant. |
| Build Group / multi-learner machinery now | Build the seams only. The target model is in section 12; scenarios C to E are designed for, not built. |
| Define all events in the architecture doc | Their schemas aren't specified yet. |
| Call the assignments "roles" | `Role` already means `system`/`user`/`assistant` on `Message`. We use **Job**. |
| Call them "slots", "tasks" or "domains" | "Slot" doesn't convey what the LLM is doing. "Task" collides with the R3F daily tasks. "Domain" is overloaded (domain model) and names the subject area, not the function. |
| A fixed set of job categories (`npc`, `analysis`, `generation`) | One shared `analysis` job would stop a corrections analyzer using a bigger model than a later vocab analyzer. Jobs are plain strings, one per analyzer or generator name. |
| Env vars as the primary configuration surface | A library shouldn't make its behaviour depend on ambient process state, and a wrapper pulls secrets from its own store. Configuration is explicit (adapters, `ProviderConfig`), and env is a mapper onto it in the factory. |
| Per-participant API keys inside a shared session | A shared NPC would be paid for by one participant, or each participant would get a different response. We assume a single payer (section 12). |
| Session-level or conversation-level language defaults | A session can hold learners and NPCs with different languages, and a conversation is a by-product of participants. Defaults belong to participants (section 12). |
| Identify a conversation by its participant set | Participants join and leave at different times, so the identity is ambiguous. Conversations are ephemeral and continuity lives in relationships (section 12). |
| NPC replies that carry translations | One generation should serve every participant. Translations are separate cached jobs (section 12). |
| The engine owning relationship semantics (friendship levels) | That is product logic. The engine persists a relationship and accepts wrapper notes; the wrapper owns the meaning (section 12). |

## 11. Known gaps and next steps

These are intentionally open and are the first things to discuss after this foundation:

- **Deliberate mistakes.** The "spot the beginner NPC's mistakes" game needs a behavior or role field on `Npc`, and probably a `GrammarFeedback` event. Today's adapters say "simplify", and realistic errors are new prompt content.
- **Voice.** `send_audio`, plus `AgentAudioChunk` and VAD/STT/TTS orchestration.
- **Corrections.** Designed (see section 7) but not yet implemented (task 4b). The Phase 1 latency target (under 1s) also needs measuring.
- **History growth.** History is replayed in full each turn, with no truncation or token budgeting.
- **Persistence.** Sessions and conversations are in-memory only. The learner profile boundary is designed (section 8, "Learner profile and the engine/wrapper boundary"): the engine owns the schema and a `LearnerStore` protocol, the wrapper owns storage. Serialization and the protocol are built; the declared vocabulary fields and observed data are not.
- **Gateway and protocol.** A wire format for events (WebSocket) and a place for `SessionStarted` to be sent.
- **Multi-provider job routing.** The `Providers` registry and per-job configuration (`ProviderConfig`, `providers_from_env`) are implemented, and the CLI builds from them and shows the provider and model per job under `--debug` (section 8, "Providers, Jobs and Models"). Nothing further is open for routing itself; the generator protocol is tracked separately below.
- **Non-conversation structured jobs (generators).** The `Generator` protocol and `engine.generate()` are implemented (section 8, "Non-conversation jobs"). Open: a built-in `ScenarioGenerator` that scales item count and difficulty by proficiency.
- **Dynamic sessions and relationships.** Decided, not built (section 12). A Macro spike settles the model before the session lifecycle and the protocol are built on it.
- **Spend visibility.** Usage records, pricing, a spend guard, and CLI `/cost` and `--budget` are designed (section 12), not built.

## 12. Direction: dynamic sessions, relationships and spend visibility

Status: **decided 2026-10-29, not built.** Sections 3 to 9 describe the code as it is. This section records where we are taking it and why, so the reasoning is not lost. It is tracked in Macro by the spike "Decide the session, participant and relationship model for dynamic groups" and the epic "Spend visibility and caps". The spike settles the open items below before any code changes.

### Why

The engine should be the easy way to run a session, not only a one-learner chat loop. Several wrappers (CLI, TUI, R3F, perhaps a shared multi-user world) would otherwise each reimplement joining, leaving and event fan-out. Single-learner use stays the simple special case of the same model.

### Model

```
Session        container and plumbing; no language of its own
 ├─ Learners        join and leave independently; own language, proficiency, prefs, features
 ├─ Npcs            added and removed at any time; own language profile, persona, constraints
 ├─ Relationships   (learner, npc): durable
 └─ Conversations   ephemeral encounters, created when participants interact
```

- The session holds no language defaults, and neither does a conversation. A conversation is the by-product of participants who each bring their own configuration. Preferences resolve from the participants: the learner's defaults, the learner's per-NPC choices (held on the relationship) and the NPC's constraints, over the engine's natural defaults. This replaces the four-layer order in section 8. `expression` is an NPC capability and `corrections` is a learner opt-in, so features split the same way.
- A session is not tied to one language pair. Mixed-language sessions are valid because configuration lives on the participants.

### Relationship

A `Relationship` is the durable record between one learner and one NPC (what we first called "pair memory").

| Engine owns | Wrapper owns |
|---|---|
| The key `(learner_id, npc_id)`, the history, per-NPC prefs, a `schema_version`, a `RelationshipStore` protocol with an in-memory implementation, and a bounded way to weave wrapper-supplied `notes` into the NPC prompt | What the relationship means (for example stranger to friend), progression rules and storage. An opaque `state` is persisted by the engine but not interpreted |

Data about the learner across every NPC (observed vocabulary, error patterns, topics covered) belongs to the Learner (section 8), not to a relationship. This is the same boundary as the learner profile: schema and store protocol in the engine, storage and meaning in the wrapper.

### Conversations and continuity

A conversation is an ephemeral encounter with its own id and a participant list; one-on-one is a group of two. It is not identified by its participant set. Continuity lives in relationships: a group encounter writes to each present learner's relationship with each present NPC, and a learner who returns later, alone or with others, resumes through their own relationships. An NPC that arrives while a learner is in a conversation joins that conversation. Separate parallel threads (for example texting another NPC) remain possible.

**History starts when you join (2026-11-28).** Each message records its audience: the participants present when it was sent, including the sender. A participant, learner or NPC, sees only the messages whose audience includes them, so leaving and rejoining needs no special case. A relationship's history receives each message whose audience includes both its learner and its NPC. The same message may appear in several relationships under one message id. This replaces the earlier idea of a 1:1 conversation as a thin handle over the relationship's history.

**NPC memory is not filtered by audience (decided 2026-11-28).** When replying, an NPC may draw on anything in its own history, including things the others present did not witness, as a person would. Filtering it would make the NPC visibly forget when someone joins. The audience rule still limits which messages a learner is shown, but an NPC may repeat or refer to earlier content. The platform is not a place for confidences and should be presented that way, especially for shared sessions. For now (decided), that context is the current conversation plus the NPC's history with the people present. Memory of absent learners is left for later.

- An NPC replies to one addressed learner message at a time and calibrates to that learner (level, prefs). It does not try to answer several learners at once.
- The transcript is visible to every participant in an encounter, so a learner overhears asides between others. Private whispers are out of scope.
- Silence is explicit. A turn emits a turn-started event, then either the reply or a turn-skipped event with a reason, so a client can tell a deliberate non-response from latency. Skipping starts as policy ("not addressed to this NPC"); letting the model choose silence comes later.
- Events reach each learner only through that learner's event feed (2026-11-28).

### Language and translation

An NPC reply is generated once. Translations are separate jobs, cached by `(message_id, language)`, one per distinct participant language and requested on demand. A translation is never part of the NPC prompt or reply. This extends the on-demand translation idea parked in the learner-assist triage task.

### Money: single payer and spend visibility

- One provider registry per engine or session serves everyone in it. There are no per-participant keys or mixed payers: if participants brought their own keys, one would pay for a shared NPC or each would get a different response. Per-language routing can come later, since jobs are plain strings.
- The engine does not decide who pays. It makes every call attributable and visible, because both commercial modes need that: a subscription where the backend pays, and a bring-your-own-key tier.
- Needed: a `UsageRecord` per LLM call (job, model, learner and NPC ids, message id, tokens in, out and cached, latency, status, `estimated`; no message content) delivered to a wrapper-implemented `UsageSink` and optionally as an event; caller-supplied pricing, never hard-coded; a `SpendLimiter` consulted before each call that blocks it and emits `BudgetExceeded` over a cap; `max_tokens` per job; and swapping a job's provider on a live session. Caps are approximate (they can overshoot by one call). The wrapper owns the ledger and the UI. Units stay generic so voice (seconds, characters) fits. Tracked in the Macro epic "Spend visibility and caps".

### Supported scenarios

| | Scenario | Decision |
|---|---|---|
| A | One learner, one NPC (CLI, TUI) | Build now |
| B | One learner, many NPCs, resumable (single-player R3F) | Build now |
| C | Many learners in one session, each with independent 1:1 conversations (shared world) | Design for it; build join/leave and per-learner event routing after the gateway |
| D | Learner-to-learner chat, with or without an NPC | Later |
| E | Group encounter: shared transcript, overhearing, per-learner translations | North star, not built |

Out of scope: NPC-to-NPC conversations, per-learner credentials, mixed payers, private whispers, and answering several learners with one collective reply.

### What changes in the code

Open until the spike is done: `Session` stops owning language defaults and a single learner; history moves out of today's `Conversation` into audience-tagged messages and `Relationship`; `converse` takes a learner id; join, leave and add-NPC operations and the learner event feed are added; turn ordering on each conversation; a `SessionStore` for long-running sessions; participant limits. The footprint today is about 21 `session.learner` references in `src` and about 60 `start_session`/`converse` call sites, mostly tests. Events already carry the learner id as `speaker_id` (done 2026-10-28), which is the seam for shared conversations.

### API sketch (proposed, spike step 1)

Status: **draft**, revised 2026-12-02. Stages 1 to 5 are built (stage 3: the learner feed and turn queue; stage 4: groups, `create_conversation`, `add_participant` and the `SpeakerSelector` interface with a rule-based stand-in; stage 5: the optional Jev selector): learner ids, `join`/`leave`/`add_npc`/`remove_npc`, learner defaults, and (stage 2) message author/audience/timestamp, in-memory `Relationship`s, `remove_participant`, and resume within the window (`start_session(resume_window=3600, clock=time.time)`). Behavior marked decided below is settled; exact names and signatures are still proposals. This is the shape of the calls only. The event vocabulary, the exact concurrency behavior and the migration plan are the spike's next steps. The sketch applies the frontend-agnostic test: the engine knows participants and relationships, never positions or distance. A wrapper that detects proximity just calls `converse(learner_id, npc_id)`.

#### Today, for contrast

`Engine.start_session(learner, prefs, features)` returns a `Session` that owns one `Learner`, session-wide `prefs` and `features`, and `conversations: dict[npc_id, Conversation]`. `Session.converse(npc)` gets or creates the conversation, and a `Conversation` owns its history. Preferences resolve conversation, then session, then learner, then natural default.

#### Proposed

```python
engine = Engine(providers=...)
session = engine.start_session()                  # a container; no learner, no language

session.join(learner)                             # Learner is unchanged: it carries its own prefs/features
session.leave(learner_id)
session.add_npc(npc)                              # Npc is unchanged
session.remove_npc(npc_id)

feed = session.subscribe(learner_id)              # the only way events reach this learner

conv = session.converse(learner_id, npc_id)       # get-or-create the active encounter
conv.add_participant(other_id)                    # a learner or an NPC joins this conversation
conv.remove_participant(other_id)
await conv.send_text(learner_id, text, to=npc_id) # submits only; results arrive on the feed

async for event in feed: ...                      # own turns and others', tagged by conversation_id

rel = session.relationship(learner_id, npc_id)    # durable record; loaded through the RelationshipStore
rel.prefs, rel.features, rel.notes, rel.state     # per-NPC choices and wrapper-owned data
```

Decisions this sketch makes:

1. **The learner id is always required (decided 2026-11-28).** There is no single-learner shortcut: `engine.start_session()` takes no learner, and `session.learner` is removed. The existing call sites and tests are rewritten. The API is designed for one or many learners and one or many NPCs.
2. **Session-wide prefs and features go away.** `Session.set_prefs` and `set_features` are removed, as are the `prefs`/`features` arguments to `start_session`. Their replacements are a learner's own defaults (changed with `session.set_learner_defaults`) and the per-NPC overrides on the relationship. Resolution becomes relationship, then learner, then natural default, always bounded by the NPC's constraints.
3. **Features split by who owns them.** `expression` is an NPC capability: on when the NPC supports it, unless the learner turns it off for that relationship. `corrections` is a learner opt-in, with a per-relationship override. `resolve_features` takes `(relationship, learner, npc)` instead of `(conversation, session, learner)`.
4. **Conversations have participant lists (decided 2026-11-28).** One-on-one is a group of two. Each message records its audience, as described under Conversations and continuity. `converse()` for a pair follows the resume rules decided 2026-12-02 below.
5. **One feed per learner (decided 2026-11-28).** The feed is the only way events arrive, so nothing is delivered twice. It carries the learner's own turns and every conversation they are part of, never other people's private ones. Each conversation event carries a `conversation_id`, so a client can sort parallel threads. `send_text` only submits; it no longer streams events back. Corrections go only to the author of the message. The CLI, TUI and tests are reworked to read the feed.
6. **Participant lifecycle events.** `join`, `leave`, `add_npc` and `remove_npc` each emit a session-level event (`ParticipantJoined`, `ParticipantLeft`, `NpcAdded`, `NpcRemoved`) to the subscribers. `SessionStarted` stays and loses its single `learner_id`. Leaving removes that learner from their active conversations, closes any left with no learner, and flushes their relationships to the store.
7. **Limits.** `start_session(max_learners=None, max_npcs=None)`; joining past a limit raises `SessionFull`. Unset means unlimited, which is today's behavior.

#### Turn ordering (decided 2026-11-28)

There is no interruption mechanic, for text or voice. A message sent while a reply is in progress is accepted and held until that reply finishes, then processed as a response to the full generated reply. Held messages are processed in order, and different conversations never wait on each other. NPCs hold no turn state, so two learners can talk to the same NPC in separate conversations at once.

This is an accepted limitation. Revisit it only if usage shows interruptions are common; measuring how often they happen is a possible later step. One option for then is to keep the full reply, record a cutoff reported by the client, and show the model only the text up to it. For voice, that depends on the client knowing how much audio played, with precision limited by what the speech provider reports.

Decided and built: the wait includes corrections (15 s timeout), and at most 5 messages wait.

#### Decided 2026-12-02: conversations, history and replies

- **Active conversations only.** Conversations here are in person. Texting threads are not built; when they are, they are private, with participants fixed at creation, and never mixed with active ones.
- **`converse(learner_id, npc_id)`** is for exactly that pair: return their active conversation, else resume their latest one-on-one within the resume window (same id), else start a new one. The exit hook is `conversation.remove_participant(learner_id)`; `session.leave` exits all of a learner's conversations. The resume window defaults to 1 hour, is configurable, and is measured from the last message (with an injectable clock for tests). A learner who leaves during a reply still gets the full reply saved to history; their waiting messages are dropped.
- **Messages carry author, audience and timestamp.** A relationship's history receives every message whose audience includes both its learner and its NPC; a learner sees only messages whose audience includes them. History starts when a participant joins.
- **NPC context** is the current conversation, limited to what that NPC witnessed (not filtered by audience otherwise). A new conversation after the window starts with no history, in the transcript or in model context. Relationship memory (summaries, retrieval) is a later mechanic; build the context in one function so it is easy to change.
- **Groups.** Joining is always explicit; `converse` never adds anyone. NPC-only set-piece conversations can exist and persist after the learner leaves. NPCs reply only to learner messages, never to each other. Not planned now: NPCs joining dynamically, NPC-to-NPC generation, multi-learner polish.
- **Replies.** One learner plus one NPC: the NPC replies, no decision call. Any larger conversation: a decision model always chooses one NPC or none (a name in the message is evidence, not a rule), behind a `SpeakerSelector` interface with a deterministic stand-in and a test fake first.
- **Waiting messages.** One turn at a time per conversation; the next waits for the reply and its corrections (a corrections failure or timeout emits an error and the queue continues). Waiting messages show in feeds immediately and enter model history after the reply. At most 5 wait per conversation. A failed reply does not clear the queue.
- **Settings resolution (interim):** conversation override, then learner, then natural default. `expression` is an NPC capability (on when supported unless the learner turns it off); `corrections` is a learner opt-in.

#### Groups as built (stage 4)

- `session.create_conversation(npc_ids)` makes a set piece; learners join with `add_participant`. Only learners can be added. It closes only when no NPC is left.
- A turn is a group turn when the message's audience is not exactly one learner and one NPC. The `speaker_selector` (`start_session(speaker_selector=, selector_timeout=5)`) then picks an NPC id or none from the last 10 lines. Every NPC present is a candidate, including one who won't understand the language: in a group or set piece, settings an NPC can't accommodate are ignored rather than raising, so it can react as a person who doesn't understand would. Its failure or timeout publishes `SelectorError` and nobody replies; retries belong inside an implementation.
- The built-in `RuleSpeakerSelector` is a stand-in: the NPC named first, else whoever spoke last, else the first. It never chooses nobody.
- `JevSpeakerSelector` (`crowspeak_engine.JevSpeakerSelector`) is the optional model-backed selector, using TypeSafe's System One ("Jev", pinned to `jev-1.14.0`). It is **opt-in because it sends the speaker names and lines of group conversations to a third party**; the engine never enables it by itself. Enable it with `start_session(speaker_selector=JevSpeakerSelector(key))`, or `speaker_selector_from_env()` (returns None unless `TYPESAFE_API_KEY` is set; optional `TYPESAFE_BASE_URL` and `TYPESAFE_SILENCE_THRESHOLD`).
  - One request, one `choice` question over the NPCs present plus an explicit `(nobody)` option. Nobody replies only if Jev gives `(nobody)` at least `silence_threshold` (default 0.6); otherwise the most likely NPC replies even when its own probability is low, so a conversation is not left hanging because no single NPC is clearly next. A separate yes/no "should anyone reply" question was tried and was worse (it went silent on lines that needed a reply).
  - Retries: 429, 502, 503, 504, 529 and connection errors, at most 2, with jittered backoff and a 4 s deadline (inside the session's 5 s `selector_timeout`); other 4xx errors are final. A failure raises `JevError`, which the engine reports as `SelectorError` (nobody replies, the message is kept). Error text never contains lines or the key.
  - Logging (`crowspeak_engine.jev_selector`, INFO): decision, probability of nobody, the top NPC's probability, model, latency, attempts and tokens; never message text.
  - Measured on 59 invented labelled group transcripts (es-MX and ja; `evals/selector/`): the stand-in was right on 78%, Jev on every case (59 of 59, including all 9 where only silence is right), with a median latency of about 75 ms and about 700 input tokens per call. The labels were written by the developer and are lenient (several NPCs acceptable for many cases), so treat this as a first check, not a guarantee.
- Prompts label lines with speaker names (`Learner.name`, optional) and tell the NPC who is present and whom it is answering. Reply language and level follow the learner who sent the message.
- Corrections in a group use only the learner's own defaults (no NPC is chosen when they start) and go only to the author.
- A reply that fails in a group does not roll back the learner's message.

#### To revisit for several learners

Nothing here matters with one learner per session.

- **Reply level.** Reply language and level follow whoever sent the message, which could be jarring when an advanced and a beginner learner share a group. Options: a configuration for the shared world (spawn into a beginner or advanced session), or everyone adopting the settings of the learner who created it.
- **Seeing others' corrections.** Corrections always use the sender's settings and are computed once. They are delivered live only to the author, but are stored on the message, so `history` already exposes them to a client that redraws. Decide whether to publish them to other learners (rendered apart from their own) or to hide them in `history_for`.

#### What stays out of the sketch

Per-learner translations are not designed, and multi-learner use is supported by the model but not polished. Translation jobs, usage events and `SessionStore` are covered by the Spend visibility epic and the next spike steps.
