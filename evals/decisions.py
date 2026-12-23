"""Experimental decision-model categorisation, for evals only (not used by the app).

A decision model picks from fixed options and returns probabilities. It can't
write text, so it can choose an item's area but can't tidy names or pull out
quantities. `parse_with_rules` is a plain-code stand-in for that half.
"""

import json
import re
from typing import Any, Dict, List, Optional, Tuple

import main

AREA_LINE = re.compile(r"\*\*(\w+)\*\*\s*\(area_order:\s*\d+\)\s*-\s*(.*)")


def categorise(names: List[str], supermarket: Optional[str], model: str) -> Tuple[List[dict], Dict[str, Any]]:
    """Ask one `choice` question per item. Returns ([{area, probability}], usage)."""
    layout = main.load_prompt(supermarket)
    areas = dict(AREA_LINE.findall(layout))
    rules = (main.BASE_DIR / "prompts" / main.SHARED_GUIDELINES_FILE).read_text()
    # Descriptions live in the shared state, which is billed once. Criteria are
    # billed again for every question, so they stay minimal.
    options = {area: area.replace("_", " ") for area in areas}
    response = main.openrouter_client.httpx_client.post(
        f"{main.OPENROUTER_BASE_URL.rstrip('/')}/decisions",
        headers={"Authorization": f"Bearer {main.OPENROUTER_API_KEY}"},
        json={
            "model": model,
            "state": {"store_areas": areas, "sorting_rules": rules, "shopping_list": names},
            "questions": {
                f"item_{i}": {
                    "type": "choice",
                    "instructions": f"Which of `store_areas` does {json.dumps(name, ensure_ascii=False)} "
                                    "belong in, following `sorting_rules`?",
                    "criteria": options,
                }
                for i, name in enumerate(names)
            },
        },
    )
    response.raise_for_status()
    body = response.json()
    results = []
    for i in range(len(names)):
        answer = body["answers"][f"item_{i}"]
        if answer["type"] != "choice" or answer["choice"] not in areas:
            raise ValueError(f"Unexpected answer for item_{i}: {answer}")
        results.append({"area": answer["choice"],
                        "probability": (answer.get("probabilities") or {}).get(answer["choice"])})
    usage = body["usage"]
    return results, {"input_tokens": usage["input_tokens"], "output_tokens": usage.get("output_tokens", 0),
                     "cost": float(usage["cost"])}


UNITS = (r"(?:kg|g|ml|cl|l|litres?|pints?|tbsp|tsp|tins?|cans?|packs?|packets?|bags?|bottles?|"
         r"loaf|loaves|tubs?|jars?|box(?:es)?|bunch(?:es)?|cloves?)\b")
LEADING = re.compile(rf"^((?:\d[\d.]*|a|small)?\s*{UNITS}|\d[\d.]*\b)\s*(?:x\s+)?(?:of\s+)?(?=\S)", re.I)
LEADING_TIMES = re.compile(r"^(\d+)\s*x\s+|^x\s*(\d+)\s+", re.I)
TRAILING = re.compile(rf"\s+(x\s*\d+|\d[\d.]*\s*{UNITS})$", re.I)


def parse_with_rules(text: str) -> List[dict]:
    """Split a list into names and quantities without an LLM."""
    parts = [p for line in text.splitlines() for p in line.split(",")]
    if len(parts) == 1:
        parts = re.split(r"\s+and\s+", text)
    items = []
    for part in parts:
        name = re.sub(r"^[\s\-*•]+", "", part).strip()
        quantity = None
        for pattern in (LEADING_TIMES, LEADING, TRAILING):
            found = pattern.search(name)
            if found and pattern.sub("", name).strip():
                quantity = next(g for g in found.groups() if g).strip()
                name = pattern.sub("", name).strip()
                break
        if name:
            items.append({"name": name[0].upper() + name[1:], "quantity": quantity})
    return items


PARSE_ONLY_PROMPT = """You are a shopping list organizer. Parse the input into a structured list.

Respond with a JSON array. Each item must have:
- "name": Item name (cleaned up, standardized - e.g., "Semi-skimmed milk" not "milk semi skimmed")
- "quantity": Quantity if specified (e.g., "2", "500g", "x3"), null if not specified

IMPORTANT: Respond ONLY with the JSON array, no additional text."""


def process_rules_then_decide(text: str, supermarket: Optional[str], model: str):
    """Plain-code parsing, then the decision model picks areas."""
    items = parse_with_rules(text)
    areas, usage = categorise([i["name"] for i in items], supermarket, model)
    return [{**item, **area} for item, area in zip(items, areas)], usage


def process_llm_then_decide(text: str, supermarket: Optional[str], model: str):
    """The current LLM writes names and quantities, then the decision model picks areas."""
    raw, llm_usage = main.openrouter_client.chat_completion(
        model=main.MODEL_NAME,
        messages=[{"role": "system", "content": PARSE_ONLY_PROMPT}, {"role": "user", "content": text}])
    items = json.loads(main.strip_markdown_code_blocks(raw))
    areas, usage = categorise([i["name"] for i in items], supermarket, model)
    return ([{**item, **area} for item, area in zip(items, areas)],
            {k: usage[k] + llm_usage[k] for k in ("input_tokens", "output_tokens", "cost")})
