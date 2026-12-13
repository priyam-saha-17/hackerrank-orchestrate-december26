"""Run the campaign-planning agent over every request and write output.csv at the repository root.
    python3 code/main.py [--sample] [--no-ai] [--limit N]
Deterministic code owns every allocation and metric. The Gemini reviewer (ai.py) only (a) checks served creatives against signed
placement requirements, (b) writes creative recommendations / proposed-test wording and answers the request's specific asks from
precomputed facts. Missing key or API errors degrade to the deterministic plan and are recorded in the trace."""
import os, sys, csv, json, argparse, time
HERE = os.path.dirname(os.path.abspath(__file__)); ROOT = os.path.abspath(os.path.join(HERE, ".."))
sys.path.insert(0, HERE)
from agent import tools as T, evidence as E, planner as P, narrative as N, gate
from ai import GeminiCreativeReviewer

COLS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json", "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
dumps = lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":"))
num = lambda x: int(x) if isinstance(x, float) and x.is_integer() else x
PRICE_IN, PRICE_OUT = 0.30, 2.50   # gemini-2.5-flash list price, USD per million tokens (assumption; edit to match billing)

def derived(case, ev, alloc, metrics):
    """Arithmetic the model must not do itself."""
    lim = float(case["secondary_limit_pct"]); out = []
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in alloc}
    for (ad, sc), c in ev["cands"].items():
        if ev["scopes"][sc]["eligible"] != 1: continue
        if (ad, sc) not in funded and len(out) >= 8: continue
        d = {"ad": ad, "scope": sc, "region": ev["scopes"][sc]["region"], "funded": (ad, sc) in funded, "spend_usd": round(c["spend"], 2),
             "outcomes": c["outcomes"] if c["outcome_known"] else None, "secondary_num": c["sec_num"] if c["sec_known"] else None, "secondary_den": c["sec_den"] if c["sec_known"] else None,
             "secondary_pending_until": c["settles_on"] if c["sec_pending"] else None}
        if c["outcome_known"] and c["outcomes"]:
            d["cost_per_outcome"] = round(c["spend"] / c["outcomes"], 2); d["outcomes_per_100_usd"] = round(100 * c["outcomes"] / c["spend"], 2)
            if c["spend"] and ev["cands"]: d["net_per_usd"] = None
        r = E.sec_rate(c)
        if r is not None:
            d["secondary_rate_pct"] = round(r, 2); d["cushion_pp"] = round(lim - r if case["secondary_operator"] == "<=" else r - lim, 2)
            n, den = c["sec_num"], c["sec_den"]
            if case["secondary_operator"] == "<=":
                d["one_more_bad_event_rate_pct"] = round(100 * (n + 1) / den, 2); d["one_more_bad_event_meets_limit"] = 100 * (n + 1) / den <= lim + 1e-9
                d["max_bad_events_allowed_in_cohort"] = int(lim / 100 * den + 1e-9)
            else:
                d["one_fewer_good_event_rate_pct"] = round(100 * (n - 1) / den, 2) if n else None; d["one_fewer_good_event_meets_limit"] = (100 * (n - 1) / den >= lim - 1e-9) if n else None
        if case["objective"] == "net_value":
            v = P.unit_value(case, ev, ad); d["unit_value_usd"] = v
            if v is not None and c["outcome_known"]: d["net_contribution_usd"] = round(v * c["outcomes"] - c["spend"], 2); d["net_per_usd_spend"] = round((v * c["outcomes"] - c["spend"]) / c["spend"], 3) if c["spend"] else None
        if c.get("gate"): d["creative_gate"] = c["gate"]
        out.append(d)
    return out

def default_rationale(case, ev, alloc, unalloc, metrics):
    if not alloc:
        return f"No placement is supported at the {case['as_of']} cutoff: every eligible candidate fails the {N.hum(case['secondary_metric'])} limit, has unsettled results, fails a signed placement requirement, or has no cap. The full ${case['budget_usd']} stays unallocated."
    parts = []
    for a in alloc:
        m = next(x for x in metrics if x["ad_variant_id"] == a["ad_variant_id"] and x["scope"] == a["scope"])
        parts.append(f"{a['ad_variant_id']} in {ev['scopes'][a['scope']['scope_id']]['region']} (${a['allocation_usd']:g}; primary {m['primary']['value']}, {N.hum(case['secondary_metric'])} {m['secondary']['value']}% vs limit {case['secondary_operator']}{case['secondary_limit_pct']}%)")
    pend = [f"{k[0]}@{k[1]}" for k, c in ev["cands"].items() if ev["scopes"][k[1]]["eligible"] == 1 and (c["sec_pending"] or c["outcome_pending"])]
    s = "Fund " + "; ".join(parts) + f". Unallocated: ${unalloc:g}, where no further passing, uncapped placement is supported."
    return s + (" Pending at the cutoff and not funded: " + ", ".join(pend) + "." if pend else "")

def valid_rec(rec, ad_ids, sources):
    if not isinstance(rec, dict) or not rec.get("proposed_change") or not rec.get("element"): return False
    if rec.get("ad_variant_id") not in ad_ids | {None}: return False
    sid = rec.get("source_id")
    return bool(sid) and (sid in sources or sid in ad_ids)

def solve(case, rv, use_ai):
    T.TRACE.clear(); T.SOURCES.clear()
    brief = T.get_brief(case["campaign_id"]); ev = E.build(case)
    dids = [d["delivery_id"] for d in ev["deliveries"]]
    vsegs = T.get_video_segments(dids, case["as_of"]); ai_status = "off"
    gates = []
    if use_ai and rv.available:
        min_out = P.R.parse_min_outcomes(case["question"])
        for c in ev["cands"].values():
            if P.fundable(case, ev, c, min_out)[0]:
                g = gate.check(rv, case, ev, c, vsegs)
                if g: c["gate"] = g; gates.append(dict(ad=c["ad_id"], scope=c["scope_id"], **g))
    alloc, unalloc = P.plan(case, ev)
    metrics = N.decision_metrics(case, ev, alloc); comps = N.analyzed_comparisons(case, ev)
    pc = N.proposed_comparison(case, ev, alloc, [s for s in vsegs]) if N.wants_test(case) else None
    recs = N.creative_recs(case, ev, alloc, vsegs) if N.wants_test(case) else []
    rationale = default_rationale(case, ev, alloc, unalloc, metrics)
    if use_ai and rv.available:
        facts = {"allocations": alloc, "unallocated_budget_usd": unalloc, "candidates": derived(case, ev, alloc, metrics), "analyzed_comparisons": comps,
                 "brief": brief[:1500], "effective_limits": [dict(id=l["limit_id"], ad=l["ad_id"], scope=l["scope_id"], max_usd=l["max_spend_usd"], effective_on=l["effective_on"], reason=l["reason"][:280]) for ls in ev["limits"].values() for l in [P.effective_limit(ls)]][:10],
                 "video_segments": [dict(id=s["segment_report_id"], delivery=s["delivery_id"], start_ms=s["segment_start_ms"], end_ms=s["segment_end_ms"], playbacks_start=s["playbacks_at_start"], playbacks_end=s["playbacks_at_end"], cta_clicks=s["cta_clicks"]) for s in vsegs][:12],
                 "peer_ads": [dict(ad_id=p["ad"]["ad_id"], brand=p["ad"]["brand"], copy=p["ad"]["ad_copy"], cta=p["ad"]["cta"], spend=p["spend"], outcomes=p["outcomes"][:3]) for p in T.get_peer_ads(case["campaign_id"], case["as_of"])][:3],
                 "not_funded": [dict(ad=k[0], scope=k[1], why=P.fundable(case, ev, c, P.R.parse_min_outcomes(case["question"]))[1]) for k, c in ev["cands"].items() if (k[0], k[1]) not in {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in alloc}][:12],
                 "test_economics": pc if pc and "estimated_cost_usd" in pc else None, "creative_gates": gates}
        obs = []
        for a in alloc[:2]:
            ad = T.get_ad(a["ad_variant_id"])
            r = rv.inspect_ad(ad)
            if r.get("status") == "ok": obs.append({"ad_id": ad["ad_id"], **r["data"]})
        res = rv.analyze_case({k: case[k] for k in ("case_id", "question", "as_of", "budget_usd", "objective", "success_event", "secondary_metric", "secondary_operator", "secondary_limit_pct")}, facts, obs)
        ai_status = res.get("status", "error")
        if ai_status == "ok":
            d = res["data"]; ad_ids = {a["ad_id"] for a in T.get_ads(sorted({k[0] for k in ev["cands"]}))}
            good = [x for x in d.get("creative_recommendations", []) if valid_rec(x, ad_ids, T.SOURCES)]
            if good: recs = good
            for p in d.get("proposed_comparisons", []):
                if pc and isinstance(p, dict) and isinstance(p.get("varied"), list) and len(p["varied"]) == 1 and isinstance(p.get("arms"), list) and len(p["arms"]) == 2 and p.get("held_fixed") and p.get("decision_rule"):
                    pc.update({k: p[k] for k in ("arms", "varied", "held_fixed", "decision_rule")}); break
            add = (d.get("rationale_addendum") or "").strip()
            if add: rationale += " " + add
            if d.get("uncertainty"): rationale += " Uncertainty: " + str(d["uncertainty"]).strip()
    if pc: comps.append(pc)
    refs = N.evidence_refs(case, ev, alloc, comps)
    row = {"case_id": case["case_id"], "allocations_json": dumps([{**a, "allocation_usd": num(a["allocation_usd"])} for a in alloc]), "unallocated_budget_usd": num(unalloc),
           "decision_metrics_json": dumps(metrics), "creative_recommendations_json": dumps(recs), "comparisons_json": dumps(comps), "evidence_refs_json": dumps(refs), "rationale": rationale}
    cand_metrics = [{"ad_variant_id": k[0], "scope_id": k[1], "eligible": ev["scopes"][k[1]]["eligible"] == 1, "spend_usd": round(c["spend"], 2), "qualifying_outcomes": c["outcomes"] if c["outcome_known"] else None,
                     "secondary_rate_pct": N.r2(E.sec_rate(c)), "decision": P.fundable(case, ev, c, P.R.parse_min_outcomes(case["question"]))[1]} for k, c in ev["cands"].items()]
    trace = {"case_id": case["case_id"], "as_of": case["as_of"], "tool_calls": list(T.TRACE), "retrieved_source_ids": sorted(T.SOURCES | {case["case_id"]}), "candidate_metrics": cand_metrics,
             "creative_gates": gates, "allocations": alloc, "unallocated_budget_usd": unalloc, "ai_status": ai_status}
    return row, trace

def usage_markdown(rv, n, use_ai):
    s = rv.usage_summary(); i, o = s["input_tokens"], s["output_tokens"]; cost = i / 1e6 * PRICE_IN + o / 1e6 * PRICE_OUT
    by = {}
    for u in rv.usage:
        k = u["purpose"].split(":")[0]; b = by.setdefault(k, dict(calls=0, cached=0, err=0)); b["calls"] += u["status"] == "ok" and not u["cached"]; b["cached"] += bool(u["cached"]); b["err"] += u["status"] not in ("ok", "cached")
    L = ["# Token usage and cost report", "", f"Run: `python3 code/main.py` over {n} requests. AI layer: {'on' if use_ai and rv.available else 'OFF (no key or --no-ai); deterministic only'}.", "",
         "| Provider | Model | Model calls | Cache replays | Errors | Input tokens | Output tokens | Total tokens |", "|---|---|---|---|---|---|---|---|",
         f"| Google Gemini | {s['model']} | {s['model_calls']} | {s['cache_hits']} | {s['errors']} | {i:,} | {o:,} | {i + o:,} |", "",
         f"- Total tokens: {i + o:,}", f"- Average tokens per request: {(i + o) / max(n, 1):,.0f}",
         f"- Estimated total cost: ${cost:.4f} (list price ${PRICE_IN}/M input, ${PRICE_OUT}/M output; the free tier may bill $0)", f"- Estimated cost per request: ${cost / max(n, 1):.5f}", "",
         "Calls by purpose (live / cached / errors):", ""] + [f"- {k}: {v['calls']} / {v['cached']} / {v['err']}" for k, v in sorted(by.items())]
    L += ["", "Counts come from `usageMetadata` returned by the API on live calls. If this report was written after a cached rerun, the live-call counts reflect only the calls made in that run; delete `code/.cache/` and rerun for a full-price run."]
    return "\n".join(L) + "\n"

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--sample", action="store_true"); ap.add_argument("--no-ai", action="store_true"); ap.add_argument("--limit", type=int)
    ap.add_argument("--out"); ap.add_argument("--workers", type=int, default=8); a = ap.parse_args()
    src = os.path.join(T.DATA, "sample_marketing_requests.csv" if a.sample else "marketing_requests.csv")
    out = a.out or os.path.join(ROOT, "sample_output_generated.csv" if a.sample else "output.csv")
    rv = GeminiCreativeReviewer(ROOT); use_ai = not a.no_ai
    print(f"AI layer: {'ON (' + rv.model + ')' if use_ai and rv.available else 'OFF'}")
    reqs = T.load_requests(src)[: a.limit]; t0 = time.time()
    from concurrent.futures import ThreadPoolExecutor
    done = [0]
    def work(r):
        res = solve(r, rv, use_ai); done[0] += 1
        if done[0] % 25 == 0: print(f"  {done[0]}/{len(reqs)} ({time.time() - t0:.0f}s)", flush=True)
        return res
    with ThreadPoolExecutor(max_workers=max(1, a.workers if (use_ai and rv.available) else 1)) as ex:
        results = list(ex.map(work, reqs))   # map preserves request order
    rows = [r for r, _ in results]; traces = [t for _, t in results]
    with open(out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLS, lineterminator="\n"); w.writeheader(); w.writerows(rows)
    if not a.sample:
        os.makedirs(os.path.join(HERE, "traces"), exist_ok=True)
        with open(os.path.join(HERE, "traces", "scored_run.jsonl"), "w", encoding="utf-8") as f:
            for t in traces: f.write(json.dumps(t, ensure_ascii=False) + "\n")
        open(os.path.join(HERE, "evaluation", "usage_report.md"), "w", encoding="utf-8").write(usage_markdown(rv, len(reqs), use_ai))
    print(f"wrote {len(rows)} plans to {out} in {time.time() - t0:.1f}s")

if __name__ == "__main__":
    main()
