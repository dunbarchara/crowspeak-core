# Evals

Benchmarks that run the engine's own task code with only the model swapped. Not packaged.
Calls cost real money (Azure): every run takes `--cap` (total dollars across all results) and
stops when it is reached.

```
uv run python evals/harness.py --dry-run corrections-v2     # what would run
uv run python evals/harness.py npc-long --cap 2.0
uv run python evals/harness.py corrections-v3 --cap 2.0 --concurrency 8
uv run python evals/score.py npc-long                       # reports + a blind sheet
```

Phases: `npc`, `npc-long` (relationship histories at A1 to C1), `corrections`,
`corrections-v2` (A1 to C2, three runs), `corrections-v3` (same cases after the prompt note
about acceptable choices). Cases are JSON files named `cases_<phase>.json`. Needs `.env` with
`AZURE_OPENAI_ENDPOINT` and `AZURE_OPENAI_API_KEY`.

- Requests run one at a time by default so latency is clean; `--concurrency` speeds things up
  but inflates latency and, with SDK retries off, can cause connect timeouts (rerun to fill).
- Raw requests (messages, usage including reasoning tokens, timings, errors) go to
  `evals/results/requests.jsonl`, which is gitignored along with all results. Prices are in
  `harness.py`; the baseline (gpt-5.4) price is an assumption.
- Blind grading: `score.py` writes sheets with setups hidden (`*_blind_review.md`,
  `npc_long_for_grading.md`, `corrections_<v>_flags.md`) and a key; grades come back as JSON
  and `score.py` folds them in. Grading so far was done by Claude Opus; labels were audited
  first.
