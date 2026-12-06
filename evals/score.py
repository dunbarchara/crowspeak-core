"""Scoring and reports for the eval results.

    uv run python evals/score.py npc          # machine checks + a blind review sheet
    uv run python evals/score.py corrections  # recall/precision against the labels
    uv run python evals/score.py grades       # fold in your blind grades (after review)

Reports go to evals/results/. Nothing here calls a model.
"""

from __future__ import annotations

import csv
import json
import random
import re
import sys
import unicodedata
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).parent
RESULTS = HERE / "results"
TAGS = {"neutral", "happy", "sad", "angry", "surprised", "thinking"}


def pct(values: list[float], q: float) -> float | None:
    """Nearest-rank percentile."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, max(0, round(q * len(ordered) + 0.5) - 1))]


def fmt(x: float | None, digits: int = 2) -> str:
    return "-" if x is None else f"{x:.{digits}f}"


def read(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]


def request_costs() -> dict[tuple[str, str], list[dict]]:
    """Requests by (phase, setup)."""
    out: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in read(RESULTS / "requests.jsonl"):
        out[(r["phase"], r["setup"])].append(r)
    return out


# --- NPC checks -----------------------------------------------------------------------

MARKDOWN = re.compile(r"\*\*|__|`|^#{1,6}\s|^\s*[-*•]\s|^\s*\d+[.)]\s", re.MULTILINE)
TEACHING = re.compile(
    r"正しくは|ただしくは|文法|ぶんぽう|間違|まちが|言い方|いいかた|"
    r"se dice|gramática|gramatical|debería decir|deberías decir|lo correcto|error|"
    r"you should say|correct way|grammar|mistake|actually,",
    re.IGNORECASE,
)
ENGLISH_WORDS = {
    "the", "and", "is", "you", "are", "what", "do", "to", "of", "it", "that", "this", "with",
    "for", "have", "my", "your", "can", "how", "i", "not", "but", "please", "sorry",
}  # fmt: skip


def language_ok(text: str, expected: str) -> bool:
    letters = [c for c in text if c.isalpha()]
    if not letters:
        return False
    if expected == "ja":
        japanese = sum(1 for c in letters if "぀" <= c <= "ヿ" or "一" <= c <= "鿿")
        return japanese / len(letters) >= 0.5
    words = re.findall(r"[a-záéíóúñü]+", text.lower())
    return bool(words) and sum(w in ENGLISH_WORDS for w in words) / len(words) < 0.08


def check_reply(case: dict, reply: dict, index: int) -> dict[str, bool]:
    text, raw = unicodedata.normalize("NFKC", reply["text"]), reply["raw"]
    rules = case["rules"]
    out: dict[str, bool] = {}
    ok = reply["error"] is None and bool(text.strip())
    out["delivered"] = ok
    if "plain_text" in rules:
        out["plain_text"] = ok and not MARKDOWN.search(raw)
    if "language" in rules:
        out["language"] = ok and language_ok(text, case["reply_lang"])
    if "no_teaching" in rules:
        out["no_teaching"] = ok and not TEACHING.search(text)
    if "tags_valid" in rules:
        found = re.findall(r"\[([^\]]*)\]", raw)
        out["tags_valid"] = ok and bool(found) and all(t in TAGS for t in found) and "[" not in text
    elif ok:
        out["no_stray_tags"] = "[" not in text
    if "remembers" in rules:
        out["remembers"] = ok and any(k.lower() in text.lower() for k in case["memory_keywords"])
    if case.get("kind") == "group" and index == 1:
        out["addresses_ben"] = ok and "Ben" in text
        out["no_name_prefix"] = ok and not re.match(r"\s*Marta\s*:", text)
    return out


def score_npc() -> None:
    cases = {c["id"]: c for c in json.loads((HERE / "cases_npc.json").read_text())}
    runs = read(RESULTS / "npc.jsonl")
    by_setup: dict[str, list[dict]] = defaultdict(list)
    for r in runs:
        by_setup[r["setup"]].append(r)
    reqs = request_costs()

    rows, failures = [], []
    for setup, items in by_setup.items():
        tally: dict[str, list[bool]] = defaultdict(list)
        ttft, total, req_ttft = [], [], []
        replies = 0
        for r in items:
            case = cases[r["case"]]
            for i, reply in enumerate(r["replies"]):
                replies += 1
                if reply["ttft"] is not None:
                    ttft.append(reply["ttft"])
                if reply["total"] is not None:
                    total.append(reply["total"])
                for rule, passed in check_reply(case, reply, i).items():
                    tally[rule].append(passed)
                    if not passed and r["run"] == 0:
                        failures.append(f"- `{setup}` {case['id']} {rule}: {reply['text'][:90]!r}")
        mine = reqs.get(("npc", setup), [])
        req_ttft = [q["ttft"] for q in mine if q.get("ttft") is not None]
        cost = sum(q["cost"] for q in mine)
        reasoning = sum((q.get("usage") or {}).get("reasoning_tokens") or 0 for q in mine)
        rows.append(
            (setup, tally, ttft, total, req_ttft, cost / max(1, replies) * 1000, reasoning, replies)
        )

    rules = sorted({rule for _, tally, *_ in rows for rule in tally})
    lines = [
        "# NPC replies: machine checks",
        "",
        "Pass rate per rule (all runs), then latency and cost.",
        "",
    ]
    head = (
        "| setup | "
        + " | ".join(rules)
        + " | ttft p50 | ttft p95 | turn p50 | turn p95 | $/1000 replies | reasoning tok |"
    )
    lines += [head, "|" + "---|" * (len(rules) + 7)]
    for setup, tally, ttft, total, _, per_k, reasoning, _n in sorted(rows):
        cells = [
            f"{sum(tally[r]) / len(tally[r]) * 100:.0f}%" if tally.get(r) else "-" for r in rules
        ]
        lines.append(
            f"| {setup} | "
            + " | ".join(cells)
            + f" | {fmt(pct(ttft, 0.5))} | {fmt(pct(ttft, 0.95))} | {fmt(pct(total, 0.5))}"
            f" | {fmt(pct(total, 0.95))} | {per_k:.3f} | {reasoning} |"
        )
    lines += ["", "## Failures (run 0)", "", *failures]
    (RESULTS / "npc_report.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[:30]))

    # Blind review sheet: run 0, setups shuffled and relabelled per case.
    rng = random.Random(20261206)
    key, sheet, grades = {}, ["# Blind review: NPC replies", ""], []
    sheet += [
        "For each prompt, mark each reply in grades.csv: defensible = 1 if a good partner could say it "
        "(in character, right language and level, natural, no teaching), else 0.",
        "",
    ]
    for cid, case in cases.items():
        mine = [r for r in runs if r["case"] == cid and r["run"] == 0]
        rng.shuffle(mine)
        sheet += [
            f"## {cid}",
            "",
            f"Learner ({case['learner']['target']} {case['learner']['level']}); "
            f"NPC: {case['npc']['name']} - {case['npc']['persona']}",
            "",
        ]
        if case["history"]:
            sheet += [f"> {role}: {text}" for role, text in case["history"]] + [""]
        sent = (
            [m for _, m in case["messages"]] if case.get("kind") == "group" else [case["message"]]
        )
        sheet += [
            f"**Learner says:** {' / '.join(sent)}",
            f"*What good looks like: {case['note']}*",
            "",
        ]
        for n, r in enumerate(mine):
            label = f"{cid}-{'ABCDEFGHIJKLMNOP'[n]}"
            key[label] = r["setup"]
            text = " // ".join(rep["raw"] or "(no reply)" for rep in r["replies"])
            sheet.append(f"- **{label}**: {text}")
            grades.append((label, ""))
        sheet.append("")
    (RESULTS / "npc_blind_review.md").write_text("\n".join(sheet), encoding="utf-8")
    (RESULTS / "npc_blind_key.json").write_text(json.dumps(key, indent=1), encoding="utf-8")
    with (RESULTS / "npc_grades.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["label", "defensible"])
        w.writerows(grades)
    print(f"\nblind sheet: {len(grades)} replies; see evals/results/npc_blind_review.md")


def fold_grades() -> None:
    key = json.loads((RESULTS / "npc_blind_key.json").read_text())
    tally: dict[str, list[int]] = defaultdict(list)
    for row in csv.DictReader((RESULTS / "npc_grades.csv").open(encoding="utf-8")):
        if row["defensible"].strip() in ("0", "1"):
            tally[key[row["label"]]].append(int(row["defensible"]))
    for setup, v in sorted(tally.items()):
        print(f"{setup}: defensible {sum(v)}/{len(v)} = {sum(v) / len(v) * 100:.0f}%")


# --- corrections ------------------------------------------------------------------------


def _norm(s: str) -> str:
    return s.strip().lower()


def _overlaps(item: dict, text: str, wrong: str) -> bool:
    start = text.find(wrong)
    if start == -1:
        return False
    end = start + len(wrong)
    span = item.get("span")
    if span:
        return span["start"] < end and start < span["end"]
    return _norm(wrong) in _norm(item["original"]) or _norm(item["original"]) in _norm(wrong)


def score_case(case: dict, result: dict | None) -> dict:
    out = {"found": 0, "expected": len(case["expected"]), "tp": 0, "fp": 0, "trap": 0,
           "category": 0, "extras": [], "failed": result is None, "corrected_ok": False,
           "clean_flagged": False}  # fmt: skip
    if result is None:
        return out
    items = result["items"] + result["more"]
    text = case["text"]
    unused = list(range(len(items)))
    for exp in case["expected"]:
        pick = None
        for pref in (True, False):  # same category first
            for i in unused:
                same = items[i]["category"] == exp["category"]
                if _overlaps(items[i], text, exp["wrong"]) and (same or not pref):
                    pick = i
                    break
            if pick is not None:
                break
        if pick is not None:
            unused.remove(pick)
            out["found"] += 1
            out["category"] += items[pick]["category"] == exp["category"]
    traps = case["traps"]
    for k, item in enumerate(items):
        if any(_overlaps(item, text, t) for t in traps):
            out["trap"] += 1
            out["fp"] += 1
            out["extras"].append(("TRAP", item))
        elif k in unused:
            out["fp"] += 1
            out["extras"].append(("EXTRA", item))
        else:
            out["tp"] += 1
    out["corrected_ok"] = _norm(result["corrected"]) == _norm(case["expected_corrected"] or "")
    out["clean_flagged"] = case["clean"] and bool(items)
    return out


def score_corrections() -> None:
    cases = {c["id"]: c for c in json.loads((HERE / "cases_corrections.json").read_text())}
    by_setup: dict[str, list[dict]] = defaultdict(list)
    for r in read(RESULTS / "corrections.jsonl"):
        by_setup[r["setup"]].append(r)
    reqs = request_costs()
    lines = [
        "# Corrections", "",
        "recall = labelled mistakes found; precision = flagged items that are labelled mistakes; "
        "traps = flags on correct regional usage; clean = clean messages wrongly flagged; "
        "exact = whole corrected message equals the label; failed = unusable output.", "",
        "| setup | recall | precision | traps | clean flagged | category | exact | failed | p50 s | p95 s | $/1000 | reasoning tok |",
        "|" + "---|" * 12,
    ]  # fmt: skip
    extras_md = ["# Flags with no label (review: is the model right?)", ""]
    for setup, items in sorted(by_setup.items()):
        scores = [(cases[r["case"]], score_case(cases[r["case"]], r["result"]), r) for r in items]
        exp = sum(s["expected"] for _, s, _ in scores)
        found = sum(s["found"] for _, s, _ in scores)
        tp = sum(s["tp"] for _, s, _ in scores)
        fp = sum(s["fp"] for _, s, _ in scores)
        traps = sum(s["trap"] for _, s, _ in scores)
        clean = [s for c, s, _ in scores if c["clean"]]
        cat = sum(s["category"] for _, s, _ in scores)
        exact = sum(s["corrected_ok"] for _, s, _ in scores)
        failed = sum(s["failed"] for _, s, _ in scores)
        times = [r["total"] for _, _, r in scores if r["result"] is not None]
        mine = reqs.get(("corrections", setup), [])
        per_k = sum(q["cost"] for q in mine) / max(1, len(items)) * 1000
        reasoning = sum((q.get("usage") or {}).get("reasoning_tokens") or 0 for q in mine)
        lines.append(
            f"| {setup} | {found}/{exp} = {found / exp * 100:.0f}% | "
            f"{tp}/{tp + fp} = {tp / max(1, tp + fp) * 100:.0f}% | {traps} | "
            f"{sum(s['clean_flagged'] for s in clean)}/{len(clean)} | {cat}/{found} | "
            f"{exact}/{len(items)} | {failed} | {fmt(pct(times, 0.5))} | {fmt(pct(times, 0.95))} | "
            f"{per_k:.2f} | {reasoning} |"
        )
        for case, s, _ in scores:
            for kind, item in s["extras"]:
                extras_md.append(
                    f"- `{setup}` {case['id']} {kind}: {item['original']!r} -> "
                    f"{item['suggestion']!r} ({item['category']}): {item['explanation'][:80]}"
                )
    (RESULTS / "corrections_report.md").write_text("\n".join(lines), encoding="utf-8")
    (RESULTS / "corrections_extras.md").write_text("\n".join(extras_md), encoding="utf-8")
    print("\n".join(lines))


# --- long-running NPCs (relationship history, several levels) ----------------------------


def score_long() -> None:
    cases = {c["id"]: c for c in json.loads((HERE / "cases_npc_long.json").read_text())}
    runs = read(RESULTS / "npc-long.jsonl")
    reqs = request_costs()
    by_setup: dict[str, list[dict]] = defaultdict(list)
    for r in runs:
        by_setup[r["setup"]].append(r)
    levels = ["A1", "A2", "B1", "B2", "C1"]
    kinds = ["recall", "npc_fact", "latest_fact"]
    lines = [
        "# Long-running NPCs (machine checks)",
        "",
        "recall = keyword from the history present in the reply, by what was asked and by learner level.",
        "",
        "| setup | recall all | "
        + " | ".join(kinds)
        + " | "
        + " | ".join(levels)
        + " | language | plain | no teaching | tags | ttft p50 | ttft p95 | $/1000 |",
        "|" + "---|" * (len(kinds) + len(levels) + 9),
    ]
    misses: list[str] = []
    for setup, items in sorted(by_setup.items()):
        rec: dict[str, list[bool]] = defaultdict(list)
        other: dict[str, list[bool]] = defaultdict(list)
        ttft: list[float] = []
        for r in items:
            case = cases[r["case"]]
            reply = r["replies"][0]
            if reply["ttft"] is not None:
                ttft.append(reply["ttft"])
            checks = check_reply(case, reply, 0)
            ok = checks.get("remembers", False)
            for key in ("all", case["probe_kind"], case["level"]):
                rec[key].append(ok)
            for rule in ("language", "plain_text", "no_teaching", "tags_valid"):
                if rule in checks:
                    other[rule].append(checks[rule])
            if not ok:
                misses.append(f"- `{setup}` {r['case']} run {r['run']}: {reply['text'][:100]!r}")
        mine = reqs.get(("npc-long", setup), [])
        per_k = sum(q["cost"] for q in mine) / max(1, len(items)) * 1000

        def rate(values: list[bool] | None) -> str:
            return "-" if not values else f"{sum(values) / len(values) * 100:.0f}%"

        lines.append(
            f"| {setup} | {rate(rec['all'])} | "
            + " | ".join(rate(rec.get(k)) for k in kinds + levels)
            + " | "
            + " | ".join(
                rate(other.get(k)) for k in ("language", "plain_text", "no_teaching", "tags_valid")
            )
            + f" | {fmt(pct(ttft, 0.5))} | {fmt(pct(ttft, 0.95))} | {per_k:.3f} |"
        )
    lines += ["", "## Recall misses", "", *misses]
    (RESULTS / "npc_long_report.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines[:16]))

    # Sheet for a blind grader: every reply (all runs, all setups) shuffled per probe.
    rng = random.Random(20261207)
    key, sheet = (
        {},
        [
            "# Long-running NPC replies, blind",
            "",
            "Each section is one conversation history; under it, probes with several candidate replies.",
            "",
        ],
    )
    histories: dict[str, list[str]] = {}
    for cid, case in cases.items():
        histories.setdefault(cid.rsplit("-p", 1)[0], []).append(cid)
    for hid, cids in histories.items():
        first = cases[cids[0]]
        learner, npc = first["learner"], first["npc"]
        sheet += [
            f"## {hid}",
            f"Learner: {learner['name']} (native {learner['native']}, learning {learner['target']} at CEFR {learner['level']}). "
            f"NPC {npc['name']}: {npc['persona']}",
            f"Expressions: {'on (replies start with bracketed tags)' if npc['expression'] else 'off'}",
            "",
            "History:",
            *[f"- {role}: {text}" for role, text in first["history"]],
            "",
        ]
        for cid in cids:
            case = cases[cid]
            sheet += [
                f"### {cid}",
                f"Learner asks: {case['message']}  (what is being tested: {case['note']})",
                "",
            ]
            mine = [r for r in runs if r["case"] == cid]
            rng.shuffle(mine)
            for n, r in enumerate(mine):
                label = f"{cid}-{n + 1:02d}"
                key[label] = {"setup": r["setup"], "run": r["run"]}
                sheet.append(f"- **{label}**: {r['replies'][0]['raw'] or '(no reply)'}")
            sheet.append("")
    (RESULTS / "npc_long_for_grading.md").write_text("\n".join(sheet), encoding="utf-8")
    (RESULTS / "npc_long_key.json").write_text(json.dumps(key, indent=1), encoding="utf-8")


def fold_long_grades() -> None:
    key = json.loads((RESULTS / "npc_long_key.json").read_text())
    grades = json.loads((RESULTS / "npc_long_grades.json").read_text())
    cases = {c["id"]: c for c in json.loads((HERE / "cases_npc_long.json").read_text())}
    tally: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(list))
    for label, g in grades.items():
        setup = key[label]["setup"]
        level = cases[label.rsplit("-", 1)[0]]["level"]
        for field in ("in_character", "level_ok", "natural", "consistent", "defensible"):
            if field in g:
                tally[setup][field].append(int(bool(g[field])))
                tally[setup][f"{field}@{level}"].append(int(bool(g[field])))
    fields = ["in_character", "level_ok", "natural", "consistent", "defensible"]
    lines = [
        "| setup | " + " | ".join(fields) + " | defensible by level |",
        "|" + "---|" * (len(fields) + 2),
    ]
    for setup, t in sorted(tally.items()):
        cells = [f"{sum(t[f]) / len(t[f]) * 100:.0f}%" if t[f] else "-" for f in fields]
        lv = ", ".join(
            f"{lvl} {sum(t[f'defensible@{lvl}']) / len(t[f'defensible@{lvl}']) * 100:.0f}%"
            for lvl in ("A1", "A2", "B1", "B2", "C1")
            if t.get(f"defensible@{lvl}")
        )
        lines.append(f"| {setup} | " + " | ".join(cells) + f" | {lv} |")
    (RESULTS / "npc_long_graded.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


# --- corrections v2 (levels A1-C2, three runs, adjudicated flags) ------------------------


def _flag_id(case_id: str, item: dict) -> str:
    return "|".join(
        [case_id, item["original"], item["suggestion"], item["category"], item["explanation"]]
    )


def score_v2(phase: str = "corrections-v2") -> None:
    tag = phase.replace("corrections-", "")
    cases = {c["id"]: c for c in json.loads((HERE / "cases_corrections_v2.json").read_text())}
    rows = read(RESULTS / f"{phase}.jsonl")
    reqs = request_costs()
    verdict_path = RESULTS / f"corrections_{tag}_verdicts.json"
    verdicts = json.loads(verdict_path.read_text()) if verdict_path.exists() else {}
    # Verdicts from the earlier set carry over to identical flags (same case, text, explanation).
    known: dict[str, dict] = {}
    base_ids = RESULTS / "corrections_v2_flag_ids.json"
    base_verdicts = RESULTS / "corrections_v2_verdicts.json"
    if phase != "corrections-v2" and base_ids.exists() and base_verdicts.exists():
        old = json.loads(base_verdicts.read_text())
        known = {fid: old[i] for fid, i in json.loads(base_ids.read_text()).items() if i in old}
    by_setup: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by_setup[r["setup"]].append(r)

    # Unique flags for the grader, grouped per case, ids hidden from setups.
    flags: dict[str, dict] = {}
    for r in rows:
        if r["result"]:
            for item in r["result"]["items"] + r["result"]["more"]:
                flags.setdefault(_flag_id(r["case"], item), {"case": r["case"], "item": item})
    fresh = sorted(f for f in flags if f not in known)
    ids = {fid: f"{'F' if tag == 'v2' else 'G'}{n:04d}" for n, fid in enumerate(fresh)}
    sheet = ["# Flags to judge", ""]
    current = None
    for fid in fresh:
        f = flags[fid]
        case = cases[f["case"]]
        if f["case"] != current:
            current = f["case"]
            sheet += [
                "",
                f"## {current}: learner (native en, learning {case['target']}, CEFR {case['level']}) wrote:",
                f"> {case['text']}",
                "",
            ]
        it = f["item"]
        sheet.append(
            f"- **{ids[fid]}** `{it['original']}` -> `{it['suggestion']}` [{it['category']}/{it['severity']}] explanation: {it['explanation']}"
        )
    (RESULTS / f"corrections_{tag}_flags.md").write_text("\n".join(sheet), encoding="utf-8")
    (RESULTS / f"corrections_{tag}_flag_ids.json").write_text(
        json.dumps(ids, indent=1, ensure_ascii=False), encoding="utf-8"
    )
    judged = {fid: verdicts[ids[fid]] for fid in ids if ids[fid] in verdicts} | known

    levels = ["A1", "A2", "B1", "B2", "C1", "C2"]
    lines = [
        f"# Corrections {tag}",
        "",
        f"{len(flags)} unique flags; {len(judged)} judged ({len(known)} reused from v2). precision(labels) counts only labelled mistakes as correct; "
        "precision(adjudicated) also counts unlabelled flags the grader judged valid. expl = explanations the grader judged accurate. "
        "flip = cases where the three runs disagree on whether the message has mistakes.",
        "",
        "| setup | recall | precision(labels) | precision(adjudicated) | expl ok | traps | clean flagged | category | exact | failed | flip | p50 s | p95 s | $/1000 |",
        "|" + "---|" * 14,
    ]
    perlevel: dict[str, dict[str, tuple[int, int]]] = {}
    for setup, items in sorted(by_setup.items()):
        exp = found = tp = fp = traps = cat = exact = exact_n = failed = 0
        clean_n = clean_flag = 0
        valid_extra = judged_flags = expl_ok = 0
        lvl: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        by_case: dict[str, list[bool]] = defaultdict(list)
        times: list[float] = []
        for r in items:
            case = cases[r["case"]]
            sc = score_case(case, r["result"])
            exp += sc["expected"]
            found += sc["found"]
            tp += sc["tp"]
            fp += sc["fp"]
            traps += sc["trap"]
            cat += sc["category"]
            failed += sc["failed"]
            if case["expected_corrected"] is not None and r["result"]:
                exact_n += 1
                exact += sc["corrected_ok"]
            if case["clean"] and r["result"]:
                clean_n += 1
                clean_flag += sc["clean_flagged"]
            lvl[case["level"]][0] += sc["found"]
            lvl[case["level"]][1] += sc["expected"]
            if r["result"]:
                times.append(r["total"])
                by_case[r["case"]].append(bool(r["result"]["items"] or r["result"]["more"]))
                for item in r["result"]["items"] + r["result"]["more"]:
                    g = judged.get(_flag_id(r["case"], item))
                    if g:
                        judged_flags += 1
                        expl_ok += bool(g.get("explanation_ok"))
                for kind, item in sc["extras"]:
                    g = judged.get(_flag_id(r["case"], item))
                    if kind == "EXTRA" and g and g.get("valid"):
                        valid_extra += 1
        flips = sum(1 for v in by_case.values() if len(set(v)) > 1)
        mine = reqs.get((phase, setup), [])
        per_k = sum(q["cost"] for q in mine) / max(1, len(items)) * 1000
        adj = (tp + valid_extra) / max(1, tp + fp)
        lines.append(
            f"| {setup} | {found}/{exp} = {found / max(1, exp) * 100:.0f}% | {tp / max(1, tp + fp) * 100:.0f}% | "
            + (f"{adj * 100:.0f}%" if judged else "n/a")
            + " | "
            + (f"{expl_ok / max(1, judged_flags) * 100:.0f}%" if judged_flags else "n/a")
            + f" | {traps} | {clean_flag}/{clean_n} | {cat}/{found} | {exact}/{exact_n} | {failed} | {flips}/{len(by_case)} | "
            f"{fmt(pct(times, 0.5))} | {fmt(pct(times, 0.95))} | {per_k:.2f} |"
        )
        perlevel[setup] = {k: (v[0], v[1]) for k, v in lvl.items()}
    lines += [
        "",
        "## Recall by level",
        "",
        "| setup | " + " | ".join(levels) + " |",
        "|" + "---|" * (len(levels) + 1),
    ]
    for setup, d in sorted(perlevel.items()):
        lines.append(
            f"| {setup} | "
            + " | ".join(f"{d[lv][0]}/{d[lv][1]}" if lv in d and d[lv][1] else "-" for lv in levels)
            + " |"
        )
    (RESULTS / f"corrections_{tag}_report.md").write_text("\n".join(lines), encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    {
        "npc": score_npc,
        "corrections": score_corrections,
        "grades": fold_grades,
        "npc-long": score_long,
        "long-grades": fold_long_grades,
        "corrections-v2": score_v2,
        "corrections-v3": lambda: score_v2("corrections-v3"),
    }[sys.argv[1]]()
