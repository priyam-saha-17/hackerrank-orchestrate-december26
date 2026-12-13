# Token usage and cost report

Run: `python3 code/main.py` over 500 requests. AI layer: on.

| Provider | Model | Model calls | Cache replays | Errors | Input tokens | Output tokens | Total tokens |
|---|---|---|---|---|---|---|---|
| Google Gemini | gemini-2.5-flash | 0 | 1048 | 119 | 0 | 0 | 0 |

- Total tokens: 0
- Average tokens per request: 0
- Estimated total cost: $0.0000 (list price $0.3/M input, $2.5/M output; the free tier may bill $0)
- Estimated cost per request: $0.00000

Calls by purpose (live / cached / errors):

- case: 0 / 408 / 92
- gate: 0 / 69 / 16
- inspect_ad: 0 / 571 / 11

Counts come from `usageMetadata` returned by the API on live calls. If this report was written after a cached rerun, the live-call counts reflect only the calls made in that run; delete `code/.cache/` and rerun for a full-price run.

## Note on the live run

This report was written by a cached rerun, so live counts above are 0. The earlier full run that populated the cache made 598 live Gemini calls (case 411, gate 70, inspect_ad 117) using 994,621 input and 153,610 output tokens (1,148,231 total, about $0.68 at list price). Roughly 119 calls (mostly per-case analysis) returned no usable answer; those cases use the deterministic plan and metrics without model-written extras.
