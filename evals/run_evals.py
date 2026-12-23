"""Compare decision models with the app's current LLM calls. Makes real, paid API calls.

    python evals/run_evals.py [--repeats 5] [--task recategorise|parse] [--output evals/results.json]

Each repeat of each task runs in its own process (the work is all waiting on the
network), so a full run takes about a minute. Calls within a repeat are sequential.

The baseline calls main.py's own functions, so it always tests the live prompts.
"""

import argparse
import contextlib
import io
import json
import re
import statistics
import sys
import time
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE)]

(HERE.parent / "dist").mkdir(exist_ok=True)  # main.py mounts it on import; it is git-ignored

import main  # noqa: E402
import decisions  # noqa: E402

GEMINI = "google/gemini-decision-2"
JEV = "typesafe/jev-1.16"
OLD_LLM = "google/gemini-2.5-flash-lite"


def with_llm(model, function):
    """Run one of main.py's functions with a different chat model."""
    def run(*args):
        original, main.MODEL_NAME = main.MODEL_NAME, model
        try:
            return function(*args)
        finally:
            main.MODEL_NAME = original
    return run


def recategorise_llm(names, supermarket):
    items = [{"id": i + 1, "name": n, "quantity": None} for i, n in enumerate(names)]
    result, usage = main.recategorise_items_with_llm(items, supermarket)
    return result, usage


def systems(task):
    current = f"current: {main.MODEL_NAME}"
    if task == "recategorise":
        return {
            current: recategorise_llm,
            f"LLM: {OLD_LLM}": with_llm(OLD_LLM, recategorise_llm),
            f"decision: {GEMINI}": lambda n, s: decisions.categorise(n, s, GEMINI),
            f"decision: {JEV}": lambda n, s: decisions.categorise(n, s, JEV),
        }
    return {
        current: main.process_items_with_llm,
        f"code parse + {GEMINI}": lambda t, s: decisions.process_rules_then_decide(t, s, GEMINI),
        f"LLM parse + {GEMINI}": lambda t, s: decisions.process_llm_then_decide(t, s, GEMINI),
    }


def normalise_quantity(value):
    if value in (None, ""):
        return None
    return re.sub(r"^x(?=\d)|(?<=\d)x$", "", re.sub(r"\s+|\bof\b", "", str(value).lower()))


def score_recategorise(case, output):
    rows = []
    for (name, gold), got in zip(case["items"].items(), output or [{}] * len(case["items"])):
        rows.append({"item": name, "gold": gold, "got": got.get("area"),
                     "probability": got.get("probability"), "area": got.get("area") in gold.split("|")})
    return rows


def score_parse(case, output):
    """Pair each expected item with one output item. Unpaired output items are extras."""
    remaining, rows = list(output or []), []
    for gold in case["items"]:
        got = next((o for o in remaining if re.search(gold["match"], str(o.get("name")), re.I)), None)
        if got:
            remaining.remove(got)
        got = got or {}
        clean = gold.get("clean", r".*")
        rows.append({
            "item": gold["match"], "gold": gold["area"], "got": got.get("area"),
            "name": got.get("name"), "quantity_got": got.get("quantity"),
            "probability": got.get("probability"),
            "found": bool(got),
            "area": got.get("area") in gold["area"].split("|"),
            "clean": bool(got) and bool(re.fullmatch(clean, got["name"].strip(), re.I)),
            "quantity": bool(got) and normalise_quantity(got.get("quantity")) in gold.get("quantity", [None]),
        })
    return rows, [o.get("name") for o in remaining]


def run_repeat(task, cases, repeat):
    runs, contenders = [], list(systems(task).items())
    for index, case in enumerate(cases):
        # Rotate who goes first so no system always gets the warm connection.
        shift = (repeat + index) % len(contenders)
        for name, function in contenders[shift:] + contenders[:shift]:
            payload = list(case["items"]) if task == "recategorise" else case["text"]
            output, usage, error = None, {"cost": None, "input_tokens": None, "output_tokens": None}, None
            start = time.perf_counter()
            try:
                with contextlib.redirect_stdout(io.StringIO()):
                    output, usage = function(payload, case["supermarket"])
            except Exception as exc:  # A failed call is a result: every item scores wrong.
                error = f"{type(exc).__name__}: {exc}"
            seconds = time.perf_counter() - start
            rows, extras = ((score_recategorise(case, output), []) if task == "recategorise"
                            else score_parse(case, output))
            runs.append({"task": task, "system": name, "case": case["id"], "repeat": repeat,
                         "seconds": seconds, "error": error, "rows": rows, "extras": extras,
                         **{k: usage[k] for k in ("cost", "input_tokens", "output_tokens")}})
            print(f"{task} #{repeat + 1} {case['id']:<20} {name:<45} {seconds:5.2f}s {error or ''}",
                  file=sys.stderr)
    return runs


def report(runs):
    for task in dict.fromkeys(r["task"] for r in runs):
        metrics = ["area"] if task == "recategorise" else ["found", "area", "quantity", "clean"]
        task_runs = [r for r in runs if r["task"] == task]
        print(f"\n## {task}\n")
        print("| System | " + " | ".join(m.title() for m in metrics)
              + " | Extras | Errors | Median s | Max s | $ per 1,000 lists |")
        print("|" + " --- |" * (len(metrics) + 6))
        for system in dict.fromkeys(r["system"] for r in task_runs):
            mine = [r for r in task_runs if r["system"] == system]
            rows = [row for r in mine for row in r["rows"]]
            seconds = [r["seconds"] for r in mine]
            costs = [r["cost"] for r in mine if r["cost"] is not None]
            print(f"| {system} | "
                  + " | ".join(f"{sum(r[m] for r in rows) / len(rows):.1%}" for m in metrics)
                  + f" | {sum(len(r['extras']) for r in mine)} | {sum(bool(r['error']) for r in mine)}"
                  + f" | {statistics.median(seconds):.2f} | {max(seconds):.2f}"
                  + f" | {statistics.mean(costs) * 1000 if costs else float('nan'):.3f} |")

        print("\nWrong areas (times wrong across repeats):\n")
        for system in dict.fromkeys(r["system"] for r in task_runs):
            wrong = defaultdict(int)
            for r in task_runs:
                if r["system"] == system and not r["error"]:
                    for row in r["rows"]:
                        if not row["area"]:
                            wrong[f"{r['case']}/{row['item']}: {row['got']} (want {row['gold']})"] += 1
            print(f"- **{system}**: " + ("; ".join(f"{k} x{v}" for k, v in wrong.items()) or "none"))

        judged = [row for r in task_runs for row in r["rows"] if row.get("probability") is not None]
        for low, high in ((0, 0.7), (0.7, 0.95), (0.95, 1.01)):
            band = [row for row in judged if low <= row["probability"] < high]
            if band:
                print(f"\nDecision-model answers with probability {low}-{min(high, 1)}: "
                      f"{sum(row['area'] for row in band)}/{len(band)} right")

        print("\nBy list size (median s, mean $ per 1,000):\n")
        for case in dict.fromkeys(r["case"] for r in task_runs):
            mine = [r for r in task_runs if r["case"] == case]
            cells = []
            for system in dict.fromkeys(r["system"] for r in task_runs):
                own = [r for r in mine if r["system"] == system]
                costs = [r["cost"] for r in own if r["cost"] is not None]
                cells.append(f"{system} {statistics.median(r['seconds'] for r in own):.2f}s "
                             f"${statistics.mean(costs) * 1000 if costs else float('nan'):.2f}")
            print(f"- {case} ({len(mine[0]['rows'])}): " + ", ".join(cells))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--task", choices=["recategorise", "parse"])
    parser.add_argument("--output", default=str(HERE / "results.json"))
    options = parser.parse_args()
    dataset = json.loads((HERE / "dataset.json").read_text())
    tasks = [options.task] if options.task else ["recategorise", "parse"]
    jobs = [(task, dataset[task], repeat) for task in tasks for repeat in range(options.repeats)]
    with ProcessPoolExecutor(max_workers=min(len(jobs), 10)) as pool:
        all_runs = [run for runs in pool.map(run_repeat, *zip(*jobs)) for run in runs]
    Path(options.output).write_text(json.dumps(all_runs, indent=1, ensure_ascii=False))
    report(all_runs)
