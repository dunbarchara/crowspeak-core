"""Compare the Jev speaker selector with the rule-based stand-in on labelled transcripts.

    uv run python evals/selector_eval.py standin       # offline, free
    uv run python evals/selector_eval.py run-jev       # live: 2 runs x every case (tiny cost)
    uv run python evals/selector_eval.py score         # thresholds, held-out accuracy, flips

Rule fixed before looking at any result (2026-12-07). Accuracy = share of cases where the
decision is in the case's acceptable set ("nobody" counts as an answer). Silence should be
rare and explicit, so two designs are compared:
  A  "reply" question: nobody only if its score is below a threshold in {0.1,...,0.5}.
  B  "nobody" is an option in the "who" question: nobody only if its probability reaches a
     threshold in {0.5,...,0.9}; otherwise the best NPC replies however low its probability.
Every third case is held out; each design's threshold is chosen on the other cases, ties
going to the more talkative value (lower A, higher B). Adopt a design only if held-out
accuracy beats the stand-in by 10 points, strict "nobody" cases are right at least 60% of the
time, and wrongful silence (nobody chosen where someone should reply) is at most 5% of the
cases that need a reply.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
RESULTS = HERE / "results"
A_THRESHOLDS = (0.1, 0.2, 0.3, 0.4, 0.5)
B_THRESHOLDS = (0.5, 0.6, 0.7, 0.8, 0.9)
NOBODY = "(nobody)"
RUNS = 2


def load():
    from crowspeak_engine import LanguageProfile, Npc, SpeakerRequest, SpokenLine

    data = json.loads((HERE / "selector" / "cases.json").read_text(encoding="utf-8"))
    casts = {
        name: [
            Npc(
                id=n["id"],
                name=n["name"],
                persona=n["persona"],
                language=LanguageProfile(native="ja" if name == "ja" else "es-MX"),
                understands=frozenset(n["understands"]) if n["understands"] else None,
            )
            for n in npcs
        ]
        for name, npcs in data["cast"].items()
    }
    cases = []
    for case in data["cases"]:
        npcs = casts[case["cast"]]
        by_name = {n.name: n.id for n in npcs}
        lines = tuple(
            SpokenLine(by_name.get(x["speaker"], x["speaker"].lower()), x["speaker"], x["text"])
            for x in case["lines"]
        )
        cases.append((case, SpeakerRequest(lines, tuple(npcs))))
    return cases


def held_out(index: int) -> bool:
    return index % 3 == 2


async def standin() -> None:
    from crowspeak_engine import RuleSpeakerSelector

    selector = RuleSpeakerSelector()
    out = {}
    for case, request in load():
        out[case["id"]] = await selector.select(request)
    RESULTS.mkdir(exist_ok=True)
    (RESULTS / "selector_standin.json").write_text(json.dumps(out, indent=1), encoding="utf-8")
    print(f"stand-in decisions saved for {len(out)} cases")


async def run_jev() -> None:
    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))
    import os

    from crowspeak_engine import JevSpeakerSelector

    selector = JevSpeakerSelector(os.environ["TYPESAFE_API_KEY"])
    path = RESULTS / "selector_jev.jsonl"
    RESULTS.mkdir(exist_ok=True)
    done = set()
    if path.exists():
        done = {(r["case"], r["run"]) for r in map(json.loads, path.read_text().splitlines())}
    for run in range(RUNS):
        for case, request in load():
            if (case["id"], run) in done:
                continue
            options = selector._options(request.npcs)
            started = time.perf_counter()
            row: dict = {"case": case["id"], "run": run}
            try:
                body = selector._body(request, options)
                criteria = body["questions"]["who"]["criteria"]
                body["questions"]["who_or_nobody"] = {
                    "type": "choice",
                    "instructions": (
                        "Which character should answer the last line? Pick NOBODY only if the "
                        "last line is clearly not meant for any of them or needs no response."
                    ),
                    "criteria": {
                        **criteria,
                        NOBODY: "Nobody answers: the line is not for any of the characters, or needs no response.",
                    },
                }
                data, attempts = await selector._post(body)
                answers = data["answers"]
                row |= {
                    "reply_score": answers["reply"]["noul"],
                    "who": options[answers["who"]["choice"]].id,
                    "probabilities": answers["who"]["probabilities"],
                    "who_or_nobody": answers["who_or_nobody"]["probabilities"],
                    "option_ids": {name: npc.id for name, npc in options.items()},
                    "attempts": attempts,
                    "input_tokens": data["usage"]["input_tokens"],
                    "output_tokens": data["usage"]["output_tokens"],
                }
            except Exception as e:  # recorded, not hidden
                row["error"] = f"{type(e).__name__}: {e}"
            row["latency"] = time.perf_counter() - started
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")
    await selector.aclose()
    print("done")


def pct(values: list[float], q: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * len(ordered) + 0.5) - 1))]


def score() -> None:
    cases = load()
    standin_decisions = json.loads((RESULTS / "selector_standin.json").read_text())
    rows = [json.loads(line) for line in (RESULTS / "selector_jev.jsonl").read_text().splitlines()]
    by_case: dict[str, dict[int, dict]] = {}
    for r in rows:
        by_case.setdefault(r["case"], {})[r["run"]] = r

    def ok(case: dict, decision: str | None) -> bool:
        return ("nobody" if decision is None else decision) in case["acceptable"]

    def decide_a(row: dict, threshold: float) -> str | None:
        if "error" in row:
            return "ERROR"
        return row["who"] if row["reply_score"] >= threshold else None

    def decide_b(row: dict, threshold: float) -> str | None:
        if "error" in row:
            return "ERROR"
        probs = row["who_or_nobody"]
        if probs.get(NOBODY, 0.0) >= threshold:
            return None
        best = max((k for k in probs if k != NOBODY), key=lambda k: probs[k])
        return row["option_ids"][best]

    designs = {"A": (decide_a, A_THRESHOLDS, "lower"), "B": (decide_b, B_THRESHOLDS, "higher")}
    indexed = list(enumerate(cases))
    train = [x for x in indexed if not held_out(x[0])]
    test = [x for x in indexed if held_out(x[0])]
    needs_reply = [x for x in indexed if "nobody" not in x[1][0]["acceptable"]]
    strict = [x for x in indexed if x[1][0]["acceptable"] == ["nobody"]]

    def acc(subset, decide) -> float:
        hits = [ok(case, decide(case)) for _, (case, _) in subset]
        return sum(hits) / max(1, len(hits))

    def mean_over_runs(subset, decide_row, threshold, metric) -> float:
        return (
            sum(
                metric(
                    subset, lambda case, run=run: decide_row(by_case[case["id"]][run], threshold)
                )
                for run in range(RUNS)
            )
            / RUNS
        )

    def silence(subset, decide) -> float:
        return sum(decide(case) is None for _, (case, _) in subset) / max(1, len(subset))

    standin_fn = lambda case: standin_decisions[case["id"]]  # noqa: E731
    standin_held = acc(test, standin_fn)
    lines = ["# Selector evaluation", ""]
    verdicts = {}
    for name, (decide_row, thresholds, tie) in designs.items():
        train_acc = {t: mean_over_runs(train, decide_row, t, acc) for t in thresholds}
        sign = -1 if tie == "lower" else 1  # ties go to the more talkative threshold
        best = max(thresholds, key=lambda t: (round(train_acc[t], 6), sign * t))
        held = mean_over_runs(test, decide_row, best, acc)
        strict_acc = mean_over_runs(strict, decide_row, best, acc)
        wrongful = mean_over_runs(needs_reply, decide_row, best, silence)
        lines += [
            f"## Design {name}: "
            + (
                "nobody if reply score is below t"
                if name == "A"
                else "nobody if P(nobody option) >= t"
            ),
            "",
            "| t | accuracy on training cases | silence where a reply was needed (all cases) |",
            "|---|---|---|",
        ]
        for t in thresholds:
            lines.append(
                f"| {t} | {train_acc[t] * 100:.0f}%{' (chosen)' if t == best else ''} | "
                f"{mean_over_runs(needs_reply, decide_row, t, silence) * 100:.0f}% |"
            )
        flips = sum(
            decide_row(by_case[c["id"]][0], best) != decide_row(by_case[c["id"]][1], best)
            for c, _ in cases
        )
        adopt = held >= standin_held + 0.10 and strict_acc >= 0.60 and wrongful <= 0.05
        verdicts[name] = (best, held, strict_acc, wrongful, flips, adopt)
        lines += [
            "",
            f"Chosen t = {best}: held-out accuracy {held * 100:.0f}% (stand-in {standin_held * 100:.0f}%), "
            f"strict 'nobody' right {strict_acc * 100:.0f}% (n={len(strict)}), wrongful silence {wrongful * 100:.0f}% "
            f"of {len(needs_reply)} cases that need a reply, decision flips between runs {flips}/{len(cases)}. "
            f"Adoption rule: {'MET' if adopt else 'NOT MET'}.",
            "",
        ]
    good = [r for r in rows if "error" not in r]
    lat = [r["latency"] * 1000 for r in good]
    lines += [
        f"Cases {len(cases)} ({len(test)} held out). Stand-in accuracy: all {acc(indexed, standin_fn) * 100:.0f}%, "
        f"strict 'nobody' {acc(strict, standin_fn) * 100:.0f}%.",
        f"Latency ms p50 {pct(lat, 0.5):.0f}, p95 {pct(lat, 0.95):.0f}; errors {len(rows) - len(good)}/{len(rows)}; "
        f"mean input tokens {sum(r['input_tokens'] for r in good) / len(good):.0f}, "
        f"output {sum(r['output_tokens'] for r in good) / len(good):.0f}.",
        "",
        "## By category (all cases)",
        "",
        "| category | n | A | B | stand-in |",
        "|---|---|---|---|---|",
    ]
    for cat in sorted({c["category"] for c, _ in cases}):
        sub = [x for x in indexed if x[1][0]["category"] == cat]
        cells = [
            f"{mean_over_runs(sub, designs[d][0], verdicts[d][0], acc) * 100:.0f}%" for d in "AB"
        ]
        lines.append(
            f"| {cat} | {len(sub)} | {cells[0]} | {cells[1]} | {acc(sub, standin_fn) * 100:.0f}% |"
        )
    lines += ["", "## Misses (run 0, chosen thresholds)", ""]
    for _, (case, _) in indexed:
        row = by_case[case["id"]][0]
        for name in "AB":
            decision = designs[name][0](row, verdicts[name][0])
            if not ok(case, decision):
                lines.append(
                    f"- {case['id']} ({case['category']}) design {name}: {case['lines'][-1]['text']!r} -> "
                    f"{decision or 'nobody'}; acceptable {case['acceptable']}"
                )
    (RESULTS / "selector_report.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


async def confirm() -> None:
    """Run the shipped JevSpeakerSelector (default settings) over every case once."""
    import os

    from dotenv import find_dotenv, load_dotenv

    load_dotenv(find_dotenv(usecwd=True))
    from crowspeak_engine import JevSpeakerSelector

    selector = JevSpeakerSelector(os.environ["TYPESAFE_API_KEY"])
    cases = load()
    hits, silent_wrong, strict_hits, strict_n, needs = 0, 0, 0, 0, 0
    misses = []
    held = [0, 0]
    for index, (case, request) in enumerate(cases):
        decision = await selector.select(request)
        good = ("nobody" if decision is None else decision) in case["acceptable"]
        hits += good
        if held_out(index):
            held[0] += good
            held[1] += 1
        if case["acceptable"] == ["nobody"]:
            strict_n += 1
            strict_hits += good
        if "nobody" not in case["acceptable"]:
            needs += 1
            silent_wrong += decision is None
        if not good:
            misses.append(f"{case['id']}: {case['lines'][-1]['text']!r} -> {decision or 'nobody'}")
    await selector.aclose()
    print(
        f"shipped selector ({selector.describe()}): accuracy {hits}/{len(cases)}, held-out {held[0]}/{held[1]}, "
        f"strict nobody {strict_hits}/{strict_n}, wrongful silence {silent_wrong}/{needs}"
    )
    print("\n".join(misses) or "no misses")


if __name__ == "__main__":
    command = sys.argv[1]
    if command == "score":
        score()
    else:
        asyncio.run({"standin": standin, "run-jev": run_jev, "confirm": confirm}[command]())
