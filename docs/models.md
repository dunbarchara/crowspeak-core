# Choosing models

The engine works with any OpenAI-compatible chat model. This page records what we measured on
the GPT-6 family served from Azure AI Foundry, so you can pick a starting point. It is a
snapshot (December 2026); re-run `evals/` before changing a default.

## Recommended setup

| Job | Deployment | `reasoning_effort` |
|---|---|---|
| NPC replies (`npc`) | `gpt-6-luna` | `none` |
| Corrections (`corrections`) | `gpt-6-luna` | `medium` |

```
LLM_PROVIDER=azure
AZURE_OPENAI_ENDPOINT=https://<resource>.cognitiveservices.azure.com/
AZURE_OPENAI_API_KEY=...
AZURE_OPENAI_DEPLOYMENT=gpt-6-luna
LLM_REASONING_EFFORT=none
LLM_CORRECTIONS_REASONING_EFFORT=medium
```

Leave `AZURE_OPENAI_API_VERSION` unset: the provider then uses the resource's v1 route, which
the GPT-6 models need. Streaming and strict `json_schema` output both work on all three models.

If you want more headroom for corrections, `gpt-6.1-terra` at `none` or `low` was at least as
precise in our runs, at roughly 7 times the cost.

## What we measured

Prices (per million tokens, input/output): Luna $0.10/$0.50, Terra $1/$5, Sol $2/$10.
Costs below are computed from recorded token usage, reasoning tokens included.

**NPC replies.** 13 short cases and 30 probes against 10 long relationship histories (A1 to
C1, Japanese and Spanish), two runs each, with every reply read blind.

- Rule checks (language, plain text, no teaching, valid expression tags) passed on every model.
- Remembering facts from the history, including the NPC's own earlier statements and a
  fact the learner later corrected: 95% to 100% on every model.
- Luna at `none` was the fastest to first token (median 0.72 s, against 0.81 s for Terra at
  `none`) at about a tenth of the cost ($0.06 against $0.58 per 1,000 replies).
- Sol was not better for conversation, and it rejects `none`.
- Higher effort bought nothing for conversation and added delay.

**Corrections.** 53 messages from A1 to C2 in Spanish (es-MX) and Japanese, three runs each,
every flag and explanation judged blind.

- Finding the labelled mistakes was not the hard part: 91% to 99% on every model and level.
- The difference was false alarms, such as flagging spaces in beginner kana text or optional
  commas. Before the prompt note "do not flag acceptable choices", Luna was wrong on about a
  fifth of its flags and Terra on almost none. After it, Luna at `medium` was 100% valid on
  its flags, 97% of its explanations were judged accurate, and its three runs agreed on every
  message. That is the setup recommended above.
- Luna at `none` was less reliable for corrections (it still flagged some correct messages);
  use `low` or `medium` there.
- Sol cost about twice Terra for no gain.

**Latency.** Time to first token for NPC replies is about 0.7 to 1.2 s depending on model
and effort, measured from a developer machine. A corrections request takes about 2 s at
`medium`; it runs alongside the reply, off the critical path.

## Caveats

- Quality was judged by a model (Claude Opus) reading blind, with labels that were themselves
  audited by the same model; treat percentages as rough, and re-check with your own cases.
- The cases are invented and small. Languages other than Japanese and es-MX were not tested.
- The engine gives NPCs no current date; a model may invent one when asked about "today".
- Persona text that demands markdown still wins over the engine's plain-text rule on most
  models. Keep personas free of formatting instructions.
