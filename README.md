# December 2026 Orchestrate solution: "Are the campaigns working?"

An evidence-first budget agent. **Deterministic code owns every allocation and every number; a Gemini reviewer only reads the creatives and writes explanations.**

## Setup
Python 3.11+, standard library only. For the AI layer put `GEMINI_API_KEY=...` in an ignored `.env.local` at the repo root (or in the environment). Optional: `GEMINI_MODEL` (default `gemini-2.5-flash`). Never commit the key or put it in an archive. Without a key the agent still runs and records that the AI layer was off.

## Reproduce
From the repository root:
```bash
python3 code/main.py                 # writes output.csv, code/traces/scored_run.jsonl, code/evaluation/usage_report.md
python3 code/evaluation/main.py      # writes code/evaluation/evaluation.md (one verdict per case)
python3 code/main.py --sample        # dev run on the 37 sample requests -> sample_output_generated.csv
python3 code/main.py --no-ai         # fully deterministic run
```

## Layout
- `agent/tools.py`: retrieval tools (brief, scopes, deliveries, outcomes, secondary, limits, ads, A/B tests, video segments, peer ads). Every tool filters to `as_of` and records the source ids it returned.
- `agent/evidence.py`: joins delivery -> outcome/secondary reports per (ad, scope). Latest published report wins (restatements supersede snapshots); an empty-count report with `settles_on` is *pending*, never zero.
- `agent/rules.py`: parses rules stated in request/limit text (min outcomes, shared caps, per-ad unit values, indivisible blocks, test prices, fees).
- `agent/planner.py`: allocator. Eligible scope -> settled outcomes -> secondary limit (operator-aware) -> optional extra gates -> rank by objective (cost per outcome, net value per dollar, outcomes per dollar) -> cap by scope cap, *currently effective* ad limit, shared cap and budget. Signed indivisible blocks are booked whole or not at all. Unsupported budget stays unallocated.
- `agent/gate.py`: multimodal check of the served creative against the signed placement requirement. It can exclude a placement only with a concrete reference; "unknown" never blocks funding.
- `agent/narrative.py`: builds every JSON column from retrieved data: metrics with pending/unavailable statuses, analyzed A/B findings with both arms, proposed single-change tests with decision rules, test cost/balance/fit and result-date math.
- `ai.py` (Gemini REST adapter, content-hash cache) and `evidence.py` (independent read-only evidence store used by the evaluator's cross-checks).

## How comparisons are used
Completed A/B tests are reported with both arms (spend, outcomes, cost per outcome, secondary rate vs limit) and credit goes to a single element only when the recorded `changed_element` isolates it. Multi-change comparisons are described as full-ad comparisons. Proposed tests change one element, hold audience/placement/offer/CTA/spend fixed, state a decision rule on both metrics, and add cost, budget fit and result date when the request or signed slot gives prices and timing. Test cost never reduces `unallocated_budget_usd`.

## How the evaluator reviews decisions
`evaluation/main.py` (schema, cutoff, eligibility, caps, metric plausibility, A/B references, trace consistency) plus `evaluation/decision_audit.py`, which recomputes spend, outcomes and secondary rates straight from SQL and fails any plan whose funded placement does not clear the client limit at the cutoff, whose test balance or fit flag is inconsistent, or that leaves money unallocated while a passing placement still has room. Mutation checks (over-budget, silent under-spend, wrong scope, flipped `meets_limit`) are all caught.

## Reproducibility and cost
Allocations and metrics are exact and identical on every run. Creative wording and the narrative answers come from the model (temperature 0.1, cached by content hash in `code/.cache/gemini`), so wording can differ on a fresh uncached run. Model calls, tokens and list-price cost for the run that produced `output.csv` are in `evaluation/usage_report.md`. Do not edit `output.csv` by hand; fix the code and rerun.
