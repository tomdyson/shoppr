# Shoppr Evals

## Decision models vs the current LLM calls (22 December 2026)

Run with `just eval` (real API calls, about $0.17 and 40 seconds). Code is in `evals/`; the baseline calls `main.py`'s own functions. Labels in `evals/dataset.json` were written by Claude from the `prompts/` rules before scoring and have not been reviewed by a person. Five repeats.

**Changing supermarket** (`recategorise_items_with_llm`): 11 lists, 187 items

| System | Right area | Median | Slowest | $ per 1,000 lists |
| --- | --- | --- | --- | --- |
| Current: `gemini-3.5-flash-lite` | 100% | 1.09s | 1.90s | 0.97 |
| `gemini-2.5-flash-lite` | 99.5% | 0.97s | 1.96s | 0.17 |
| `google/gemini-decision-2` | 99.5% | 0.41s | 0.80s | 0.38 |
| `typesafe/jev-1.16` | 98.9% | 0.37s | 0.65s | 0.13 |

The gaps are one or two items out of 187, so treat accuracy as equal.

**Creating a list from text** (`process_items_with_llm`): 8 lists, 86 items

| System | Items found | Right area | Right quantity | Tidy name | Invented items | Median | $ per 1,000 lists |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Current: `gemini-3.5-flash-lite` | 100% | 99.3% | 99.8% | 100% | 0 | 0.97s | 0.93 |
| Code parsing + `gemini-decision-2` | 96.5% | 94.2% | 94.2% | 88.4% | 9 per run | 0.41s | 0.28 |
| LLM parsing + `gemini-decision-2` | 100% | 100% | 100% | 99.8% | 0 | 1.39s | 0.88 |

Decision models can't write text, so something else has to tidy names and extract quantities. Plain code fails on messages, recipes and typos; keeping the LLM for that step makes the whole thing slower.

## Typed instructions alongside photos (23 December 2026)

`TYPED_INSTRUCTIONS_RULE` in `main.py` is only added to the prompt when there is both typed text and a photo. Adding an instruction rule to every list caused small slips on plain lists (across 15 repeats, one run dropped an item, one shifted several areas by a line, and "bunch"/"bag" quantities were missed more often), so plain lists keep the original prompt.

---

# Original harness plan

This document outlines the design and implementation plan for Shoppr's automated Evaluation (Evals) Harness. The framework leverages historical production inputs (`raw_input` and `input_type` stored in SQLite) to measure, benchmark, and optimize list generation, categorization accuracy, and OCR performance.

---

## 1. Objectives

- **Accuracy & Precision:** Measure how reliably items are parsed, normalized, and categorized into correct store areas.
- **Prompt Engineering & A/B Testing:** Evaluate prompt iterations ([prompts/](file:///Users/tom/Documents/code/python/shoppr/prompts)) against standard benchmarks before deploying.
- **Model Cost & Speed Optimization:** Test smaller, faster, and cheaper models (e.g., `google/gemini-2.5-flash-lite`) against golden benchmarks to maximize performance while minimizing OpenRouter API costs.
- **Zero-Regression CI/CD:** Prevent functional regressions when updating system prompts or store layout definitions.

---

## 2. Benchmark Dataset Generation (Teacher-Student Pattern)

Instead of manually annotating hundreds of shopping lists, we use a frontier "Teacher" model to bootstrap the golden benchmark dataset.

```
+-----------------------------+
| SQLite (shopping.db)        |
| - raw_input                 |
| - input_type (text/image)   |
| - supermarket               |
+--------------+--------------+
               |
               v
+-----------------------------+
| evals/generate_dataset.py   |
| Frontier Model:             |
| gemini-2.5-pro / gpt-4o     |
| (Temperature = 0.0)         |
+--------------+--------------+
               |
               v
+-----------------------------+
| Human Spot-Check (10-20%)   |
| Verify edge cases & OCR     |
+--------------+--------------+
               |
               v
+-----------------------------+
| evals/dataset.json          |
| (Locked Ground-Truth Target)|
+-----------------------------+
```

### Dataset Entry Format (`evals/dataset.json`)

```json
[
  {
    "id": "a3x9k",
    "input_type": "text",
    "supermarket": "tesco",
    "raw_input": "2L semi skimmed milk\n1 loaf hovis white bread\n6 eggs\nfrozen peas 500g",
    "golden_output": [
      {
        "name": "Semi-skimmed milk",
        "quantity": "2L",
        "area": "dairy",
        "area_order": 3
      },
      {
        "name": "White bread",
        "quantity": "1 loaf",
        "area": "bakery",
        "area_order": 2
      },
      {
        "name": "Eggs",
        "quantity": "6",
        "area": "dairy",
        "area_order": 3
      },
      {
        "name": "Peas",
        "quantity": "500g",
        "area": "frozen",
        "area_order": 14
      }
    ]
  }
]
```

---

## 3. Core Evaluation Metrics

| Metric | Target | Description |
| :--- | :--- | :--- |
| **Categorization Accuracy** | > 95% | Percentage of items assigned to the correct store `area` based on store layout. |
| **Item Recall** | 100% | Percentage of valid items in `raw_input` successfully extracted (zero missing items). |
| **Quantity Extraction Accuracy** | > 90% | Precision of quantity and unit parsing (e.g., `"2L"`, `"500g"`). |
| **Aisle Sequence Order Score** | 100% | Strict adherence of `area_order` to the store's layout prompt map. |
| **Schema Strictness** | 100% | Percentage of LLM responses passing valid JSON schema validation without syntax errors. |
| **Cost & Latency Benchmark** | Metric | Average execution time (ms) and OpenRouter token cost ($) per processed list. |

---

## 4. Proposed Evals Architecture & File Structure

```
shoppr/
├── EVALS.md                     # This architectural document
├── evals/
│   ├── dataset.json             # Locked golden benchmark dataset
│   ├── generate_dataset.py      # Script to generate ground-truth using frontier model
│   ├── scorers.py               # Deterministic and semantic scoring functions
│   └── run_evals.py             # Main CLI runner for testing candidate models/prompts
```

### Module Responsibilities

1. **`evals/generate_dataset.py`**:
   - Queries `shopping.db` for distinct `raw_input` records.
   - Invokes `gemini-2.5-pro` (or equivalent frontier model) with zero temperature and detailed annotator instructions.
   - Outputs initial `evals/dataset.json`.

2. **`evals/scorers.py`**:
   - `score_schema()`: Validates JSON format and required keys.
   - `score_categorization()`: Compares output `area` and `area_order` against golden dataset.
   - `score_recall()`: Verifies all input items are accounted for.
   - `score_quantity()`: Evaluates precision of quantity/unit strings.

3. **`evals/run_evals.py`**:
   - Runs test suites against candidate models (e.g., `gemini-2.5-flash-lite`, custom prompts).
   - Generates comparative markdown summary tables.

---

## 5. Development Command Integration

Add an `eval` command to the project's `justfile` for quick CLI execution:

```just
# Run LLM evals harness against dataset
eval:
    .venv/bin/python evals/run_evals.py --model gemini/gemini-2.5-flash-lite
```

---

## 6. Execution Roadmap

1. **Phase 1: Dataset Collection & Generation**
   - Collect 50-100 diverse `raw_input` entries from production (covering text lists, OCR text, various supermarkets).
   - Generate ground-truth targets using `gemini-2.5-pro`.
   - Perform human spot-check on flagged edge cases.

2. **Phase 2: Scorer & Runner Implementation**
   - Implement `evals/scorers.py` and `evals/run_evals.py`.
   - Benchmark the current production setup (`gemini-2.5-flash-lite`).

3. **Phase 3: Prompt Optimization Iterations**
   - Test prompt enhancements (JSON mode, deduplication, temperature-state rules) and quantify accuracy improvements against baseline scores.
