"""Eval harness: runs the engine's own task code with only the model swapped.

    uv run python evals/harness.py npc          # NPC replies through the engine
    uv run python evals/harness.py corrections  # corrections analyzer
    uv run python evals/harness.py --dry-run npc

Every request (model, effort, timings, token usage, errors) is appended to
evals/results/requests.jsonl; one line per case run goes to evals/results/<phase>.jsonl.
Runs are resumable: finished (case, setup, run) keys are skipped. A spend cap stops the run.
Requests are sequential and never retried, so latencies are honest. Not packaged.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).parent
RESULTS = HERE / "results"
REQUESTS = RESULTS / "requests.jsonl"

# Prices in dollars per million tokens: (input, cached input, output). Reasoning tokens
# count as output. The baseline price is an assumption (not supplied), used for the cap only.
SOL, TERRA, LUNA = (2.0, 0.1, 10.0), (1.0, 0.05, 5.0), (0.1, 0.01, 0.5)
BASELINE_PRICE = (2.5, 0.25, 15.0)


@dataclass(frozen=True)
class Setup:
    name: str
    model: str
    effort: str | None
    price: tuple[float, float, float]


def _setup(model_name: str, label: str, price, efforts) -> list[Setup]:
    return [Setup(f"{label}-{e}", model_name, e, price) for e in efforts]


BASELINE = Setup("baseline-gpt-5.4", "gpt-5.4", None, BASELINE_PRICE)
NPC_SETUPS = (
    [BASELINE]
    + _setup("gpt-6-luna", "luna", LUNA, ["none", "low", "medium"])
    + _setup("gpt-6.1-terra", "terra", TERRA, ["none", "low", "medium"])
    + _setup("gpt-6.2-sol", "sol", SOL, ["low", "medium"])
)
# Cheap to expensive, so a spend cap cuts the costly ones, not the cheap ones.
CORRECTIONS_SETUPS = (
    _setup("gpt-6-luna", "luna", LUNA, ["none", "low", "medium", "high"])
    + _setup("gpt-6.1-terra", "terra", TERRA, ["none", "low", "medium", "high"])
    + [BASELINE]
    + _setup("gpt-6.2-sol", "sol", SOL, ["low", "medium"])
)


LONG_SETUPS = [
    s
    for s in NPC_SETUPS
    if s.name
    in {
        "luna-none",
        "luna-low",
        "luna-medium",
        "terra-none",
        "terra-low",
        "terra-medium",
        "sol-low",
    }
]
V2_SETUPS = [
    s
    for s in CORRECTIONS_SETUPS
    if s.name
    in {
        "luna-none",
        "luna-low",
        "luna-medium",
        "terra-none",
        "terra-low",
        "terra-medium",
        "sol-low",
        "sol-medium",
    }
]
SETUPS = {
    "npc": NPC_SETUPS,
    "corrections": CORRECTIONS_SETUPS,
    "npc-long": LONG_SETUPS,
    "corrections-v2": V2_SETUPS,
    # Same cases as v2 after the prompt change that stops flagging acceptable choices.
    "corrections-v3": [
        s
        for s in V2_SETUPS
        if s.name in {"luna-none", "luna-low", "luna-medium", "terra-none", "terra-low"}
    ],
}
RUNS = {"corrections-v3": 3, "npc": 2, "corrections": 1, "npc-long": 2, "corrections-v2": 3}


def cost_of(usage: dict | None, price: tuple[float, float, float]) -> float:
    if not usage:
        return 0.0
    prompt = usage.get("prompt_tokens") or 0
    cached = usage.get("cached_tokens") or 0
    out = usage.get("completion_tokens") or 0
    return ((prompt - cached) * price[0] + cached * price[1] + out * price[2]) / 1e6


def spent() -> float:
    if not REQUESTS.exists():
        return 0.0
    return sum(json.loads(line).get("cost", 0.0) for line in REQUESTS.read_text().splitlines())


class Recorder:
    """Wraps a provider's client so each request is timed, its usage captured, and its
    errors recorded. Retries are off, so a failed request is one visible failure."""

    def __init__(self, setup: Setup, label: dict) -> None:
        self.setup = setup
        self.label = label

    def attach(self, provider) -> None:
        client = provider._client.with_options(max_retries=0)
        create = client.chat.completions.create
        recorder = self

        async def recorded(**kwargs):
            stream = bool(kwargs.get("stream"))
            if stream:
                kwargs.setdefault("stream_options", {"include_usage": True})
            record = {
                "t": time.time(),
                **recorder.label,
                "setup": recorder.setup.name,
                "model": kwargs["model"],
                "effort": kwargs.get("reasoning_effort"),
                "stream": stream,
                "messages": kwargs["messages"],
            }
            started = time.perf_counter()
            try:
                response = await create(**kwargs)
                if stream:
                    return recorder._watch(response, record, started)
                recorder._finish(
                    record, started, response.usage, response.choices[0].message.content
                )
                return response
            except Exception as e:
                record["error"] = f"{type(e).__name__}: {str(e)[:300]}"
                recorder._finish(record, started, None, None)
                raise

        client.chat.completions.create = recorded  # type: ignore[method-assign]
        provider._client = client

    async def _watch(self, response, record, started):
        text, first, usage = [], None, None
        try:
            async for chunk in response:
                if chunk.usage:
                    usage = chunk.usage
                if chunk.choices and chunk.choices[0].delta.content:
                    first = first or time.perf_counter() - started
                    text.append(chunk.choices[0].delta.content)
                yield chunk
        except BaseException as e:
            record["error"] = f"{type(e).__name__}: {str(e)[:300]}"
            raise
        finally:
            record["ttft"] = first
            self._finish(record, started, usage, "".join(text))

    def _finish(self, record, started, usage, output) -> None:
        record["total"] = time.perf_counter() - started
        record["output"] = output
        details = getattr(usage, "completion_tokens_details", None)
        prompt_details = getattr(usage, "prompt_tokens_details", None)
        record["usage"] = (
            None
            if usage is None
            else {
                "prompt_tokens": usage.prompt_tokens,
                "completion_tokens": usage.completion_tokens,
                "reasoning_tokens": getattr(details, "reasoning_tokens", None),
                "cached_tokens": getattr(prompt_details, "cached_tokens", None),
            }
        )
        record["cost"] = cost_of(record["usage"], self.setup.price)
        RESULTS.mkdir(exist_ok=True)
        with REQUESTS.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")


def make_provider(setup: Setup, label: dict):
    from crowspeak_engine import ProviderConfig, build_provider

    provider = build_provider(
        ProviderConfig(
            kind="azure",
            endpoint=os.environ["AZURE_OPENAI_ENDPOINT"],
            api_key=os.environ["AZURE_OPENAI_API_KEY"],
            model=setup.model,
            reasoning_effort=setup.effort,
        )
    )
    Recorder(setup, label).attach(provider)
    return provider


# --- NPC replies, through the engine ---------------------------------------------------


def _learner(spec: dict, learner_id: str, prefs: dict | None):
    from crowspeak_engine import InteractionPrefs, LanguageProfile, Learner, Proficiency, Target

    return Learner(
        LanguageProfile(
            native=spec["native"], target=Target(spec["target"], Proficiency(spec["level"]))
        ),
        id=learner_id,
        name=spec.get("name"),
        prefs=InteractionPrefs(prefs["input"], prefs["response"]) if prefs else None,
    )


def _npc(spec: dict):
    from crowspeak_engine import LanguageProfile, Npc

    def fs(v):
        return None if v is None else frozenset(v)

    return Npc(
        id="npc",
        name=spec["name"],
        persona=spec["persona"],
        language=LanguageProfile(native=spec["native"]),
        understands=fs(spec["understands"]),
        speaks=fs(spec["speaks"]),
        supports_expression=spec["expression"],
    )


async def run_npc(case: dict, setup: Setup, run: int, phase: str = "npc") -> dict:
    from crowspeak_engine import (
        Engine,
        EngineError,
        ExpressionChange,
        InMemoryRelationshipStore,
        Message,
        Providers,
        Relationship,
        TranscriptDelta,
        TurnCompleted,
        TurnFinished,
    )

    label = {"phase": phase, "case": case["id"], "run": run}
    provider = make_provider(setup, label)
    session = Engine(providers=Providers(default=provider)).start_session(
        relationships=(store := InMemoryRelationshipStore())
    )
    kind = case.get("kind")
    group = kind == "group"
    set_piece = kind in ("group", "setpiece")
    learner = _learner(case["learner"], "ana", case["prefs"])
    npc = _npc(case["npc"])
    learners = [learner]
    session.join(learner)
    if group:
        learners.append(_learner(case["learner2"], "ben", None))
        session.join(learners[1])
    session.add_npc(npc)
    if case["history"]:
        now = time.time()
        seeded = [
            Message(
                role=role,
                content=text,
                author_id=learner.id if role == "user" else npc.id,
                audience=frozenset({learner.id, npc.id}),
                conversation_id="seed",
                timestamp=now - 600 + i,
            )
            for i, (role, text) in enumerate(case["history"])
        ]
        store.save(Relationship(learner.id, npc.id, history=seeded))
    if set_piece:
        conv = session.create_conversation([npc.id])
        for member in learners:
            conv.add_participant(member.id)
    if group:
        sends = [(learners[0 if who == "Ana" else 1].id, text) for who, text in case["messages"]]
    else:
        if not set_piece:
            conv = session.converse(learner.id, npc.id)
        sends = [(learner.id, case["message"])]
    feed = session.subscribe(learner.id)

    replies = []
    for sender, text in sends:
        started = time.perf_counter()
        await conv.send_text(sender, text)
        reply = {
            "ttft": None,
            "total": None,
            "text": "",
            "raw": "",
            "expressions": [],
            "error": None,
        }
        async for event in feed:
            if isinstance(event, ExpressionChange):
                reply["expressions"].append(event.label)
            elif isinstance(event, TranscriptDelta) and not event.final and event.text:
                if reply["ttft"] is None:
                    reply["ttft"] = time.perf_counter() - started
            elif isinstance(event, TurnCompleted):
                reply["text"] = event.message.content
                reply["raw"] = event.message.raw or event.message.content
            elif isinstance(event, EngineError):
                reply["error"] = event.message
            elif isinstance(event, TurnFinished):
                reply["total"] = time.perf_counter() - started
                break
        replies.append(reply)
    await session.close()
    return {"phase": phase, "case": case["id"], "setup": setup.name, "run": run, "replies": replies}


# --- corrections ----------------------------------------------------------------------


async def run_corrections(case: dict, setup: Setup, run: int, phase: str = "corrections") -> dict:
    from crowspeak_engine import AnalysisError, AnalyzerContext, CorrectionsAnalyzer, Proficiency

    label = {"phase": phase, "case": case["id"], "run": run}
    analyzer = CorrectionsAnalyzer(make_provider(setup, label))
    context = AnalyzerContext(
        text=case["text"],
        history=tuple((who, text) for who, text in case["history"]),
        target_language=case["target"],
        native_language=case["native"],
        proficiency=Proficiency(case["level"]),
    )
    started = time.perf_counter()
    try:
        result = (await analyzer.analyze(context)).to_dict()
        error = None
    except AnalysisError as e:
        result, error = None, str(e)[:300]
    return {
        "phase": phase,
        "case": case["id"],
        "setup": setup.name,
        "run": run,
        "total": time.perf_counter() - started,
        "result": result,
        "error": error,
    }


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("phase", choices=list(SETUPS))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--cap", type=float, default=1.8, help="stop when total spend reaches this")
    parser.add_argument("--runs", type=int, default=None)
    parser.add_argument(
        "--concurrency", type=int, default=1, help="parallel requests (1 keeps latency clean)"
    )
    parser.add_argument("--only", help="comma-separated setup names")
    args = parser.parse_args()

    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))
    npc_phase = args.phase.startswith("npc")
    cases = json.loads((HERE / f"cases_{args.phase.replace('-', '_')}.json").read_text())
    setups = SETUPS[args.phase]
    if args.only:
        wanted = set(args.only.split(","))
        setups = [s for s in setups if s.name in wanted]
    runs = args.runs or RUNS[args.phase]
    out = RESULTS / f"{args.phase}.jsonl"
    RESULTS.mkdir(exist_ok=True)
    done = set()
    if out.exists():
        for line in out.read_text().splitlines():
            r = json.loads(line)
            done.add((r["case"], r["setup"], r["run"]))
    todo = [
        (c, s, r)
        for r in range(runs)
        for s in setups
        for c in cases
        if (c["id"], s.name, r) not in done
    ]
    print(
        f"{len(todo)} case runs to do ({len(done)} done); spent so far ${spent():.3f}, cap ${args.cap}"
    )
    if args.dry_run:
        for s in setups:
            print(f"  {s.name}: {sum(1 for c, st, _ in todo if st is s)} runs")
        return
    run_fn = run_npc if npc_phase else run_corrections
    sem = asyncio.Semaphore(args.concurrency)
    finished = 0
    stop = False

    async def one(case: dict, setup: Setup, run: int) -> None:
        nonlocal finished, stop
        async with sem:
            if stop or spent() >= args.cap:
                if not stop:
                    print(f"STOP: spend cap ${args.cap} reached (${spent():.3f})")
                stop = True
                return
            result = await run_fn(case, setup, run, args.phase)
        with out.open("a", encoding="utf-8") as f:
            f.write(json.dumps(result, ensure_ascii=False) + "\n")
        finished += 1
        if finished % 25 == 0 or finished == len(todo):
            print(f"{finished}/{len(todo)} done; spent ${spent():.3f}", flush=True)

    await asyncio.gather(*(one(c, s, r) for c, s, r in todo))


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
