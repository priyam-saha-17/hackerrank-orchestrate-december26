"""Deterministic builders for every JSON column. Every figure is computed from retrieved records."""
import re, math, datetime as dt
from . import tools as T, evidence as E, planner as P, rules as R

def hum(m): return m.replace("_", " ")
def r2(x): return None if x is None else round(x + 0.0, 2)

def primary_block(case, ev, c):
    n, sp, obj = c["outcomes"], c["spend"], case["objective"]
    if not c["outcome_known"]:
        return {"name": obj, "value": None, "unit": "count" if obj == "max_confirmed_outcomes" else "USD", "status": "pending" if c["outcome_pending"] else "unavailable"}
    if obj == "net_value":
        v = P.unit_value(case, ev, c["ad_id"])
        return {"name": obj, "value": r2(v * n - sp) if v is not None else None, "unit": "USD", "status": "confirmed"}
    if obj == "max_confirmed_outcomes": return {"name": obj, "value": n, "unit": "count", "status": "confirmed"}
    return {"name": "cost_per_outcome", "value": r2(sp / n) if n else None, "unit": "USD", "status": "confirmed" if n else "unavailable"}

def secondary_block(case, c):
    rate = E.sec_rate(c)
    st = "pending" if c["sec_pending"] else ("unavailable" if (not c["sec_reports"] or c["sec_den"] == 0) else "confirmed")
    return {"name": case["secondary_metric"], "unit": "percent", "value": r2(rate), "numerator": c["sec_num"] if c["sec_known"] else None,
            "denominator": c["sec_den"] if c["sec_known"] else None, "status": st, "limit": float(case["secondary_limit_pct"]),
            "operator": case["secondary_operator"], "meets_limit": E.meets(case, rate)}

def decision_metrics(case, ev, alloc):
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in alloc}
    rows = []
    for (ad, sc), c in ev["cands"].items():
        if ev["scopes"][sc]["eligible"] != 1: continue
        rows.append(((0 if (ad, sc) in funded else 1, -P.score(case, ev, c) if c["outcome_known"] else 1e9), {
            "ad_variant_id": ad, "scope": {"scope_id": sc}, "spend_usd": r2(c["spend"]), "qualifying_outcomes": c["outcomes"] if c["outcome_known"] else None,
            "primary": primary_block(case, ev, c), "secondary": secondary_block(case, c)}))
    return [r for _, r in sorted(rows, key=lambda x: x[0])]

def sec_text(case, c):
    if c["sec_pending"]: return f"{hum(case['secondary_metric']).capitalize()} is pending. Expected {c['settles_on']}."
    if not c["sec_reports"]: return f"No {hum(case['secondary_metric'])} report was available by the cutoff."
    w = sorted(c["windows"])[0] if c["windows"] else "?"
    return f"{hum(case['secondary_metric']).capitalize()} was {c['sec_num']} of {c['sec_den']} over {w} days."

def evidence_refs(case, ev, alloc, comparisons=None):
    refs = [{"source_id": case["case_id"], "detail": f"${case['budget_usd']} budget, {case['objective']} objective, {hum(case['secondary_metric'])} {case['secondary_operator']} {case['secondary_limit_pct']}% limit; evidence cutoff {case['as_of']}."}]
    funded = {(a["ad_variant_id"], a["scope"]["scope_id"]) for a in alloc}
    seen_scopes = set()
    for (ad, sc), c in sorted(ev["cands"].items(), key=lambda kv: (0 if kv[0] in funded else 1, kv[0][1], kv[0][0])):
        s = ev["scopes"][sc]
        if s["eligible"] != 1: continue
        if sc not in seen_scopes:
            seen_scopes.add(sc); cap = "no scope cap" if s["max_spend_usd"] is None else f"spend cap ${s['max_spend_usd']:g}"
            refs.append({"source_id": sc, "detail": f"Eligible placement in {s['region'] or s['country']}. {cap[0].upper() + cap[1:]}."})
        for rid in c["out_reports"]: refs.append({"source_id": rid, "detail": f"{s['region'] or s['country']} qualifying outcome report for {ad}"})
        for rid in c["sec_reports"]: refs.append({"source_id": rid, "detail": sec_text(case, c)})
        if (ad, sc) in funded:
            d = next(x for x in ev["deliveries"] if x["delivery_id"] == c["deliveries"][0])
            refs.append({"source_id": d["delivery_id"], "detail": f"{ad} ran in {s['region'] or s['country']} on {d['delivery_date']}. ${d['spend_usd']:g} spent, {d['impressions']:,} impressions, {d['clicks']:,} clicks."})
        l = P.effective_limit(ev["limits"].get((ad, sc)))
        if l: refs.append({"source_id": l["limit_id"], "detail": f"{ad} limit in {sc}: ${l['max_spend_usd']:g} effective {l['effective_on']}. {l['reason'][:140]}"})
        if c.get("gate") and c["gate"].get("satisfies") in ("yes", "no"):
            refs.append({"source_id": ad, "detail": f"Creative check against the signed placement requirement: {c['gate']['satisfies']}. {str(c['gate'].get('evidence', ''))[:200]}"})
    for sc, s in ev["scopes"].items():
        if s["eligible"] != 1 and any(k[1] == sc for k in ev["cands"]):
            refs.append({"source_id": sc, "detail": f"Excluded: {s['region'] or s['country']} scope ({s['audience'][:60]}, {s['age_band']}) is not eligible for this request."})
    for cmp in (comparisons or []):
        if cmp.get("comparison_id"): refs.append({"source_id": cmp["comparison_id"], "detail": "Completed A/B comparison used in the plan."})
    seen, out = set(), []
    for r in refs:
        k = (r["source_id"], r["detail"])
        if k not in seen: seen.add(k); out.append(r)
    return out

def _sents(t): return [x.strip() for x in re.split(r"(?<=[.!?])\s+", t or "") if x.strip()]

def analyzed_comparisons(case, ev):
    dids = [d["delivery_id"] for d in ev["deliveries"]]
    by = {}
    for r in T.get_ab_tests(dids, case["as_of"]): by.setdefault(r["comparison_id"], []).append(r)
    out = []
    for cid, rs in by.items():
        arms = {}
        for r in rs: arms.setdefault(r["arm_id"], []).append(r)
        dl_all = sorted({r["delivery_id"] for r in rs})
        deliveries = {d["delivery_id"]: d for d in T._rows("delivery_report.sqlite", f"select * from delivery_report where delivery_id in ({T._in(dl_all)})", tuple(dl_all))}
        outs, secs = T.get_outcomes(dl_all, case["as_of"]), T.get_secondary(dl_all, case["as_of"])
        res = {}
        for a, rr in sorted(arms.items()):
            sp = oc = sn = sd = 0; pend = False; known = True; oknown = True
            for r in rr:
                d = deliveries.get(r["delivery_id"]); sp += d["spend_usd"] if d else 0
                o = E.latest([x for x in outs if x["delivery_id"] == r["delivery_id"] and x["event"] == case["success_event"] and x["stage"] == "outcome"])
                if o is None or o["count"] is None: oknown = False
                else: oc += o["count"]
                s = E.latest([x for x in secs if x["delivery_id"] == r["delivery_id"] and x["metric"] == case["secondary_metric"]])
                if s is None: known = False
                elif s["numerator"] is None: pend = True; known = False
                else: sn += s["numerator"]; sd += s["denominator"]
            rate = 100.0 * sn / sd if known and sd else None
            res[a] = dict(spend=sp, outcomes=oc if oknown else None, cpo=(sp / oc if oknown and oc else None), rate=rate, pending=pend, meets=E.meets(case, rate), num=sn, den=sd, deliveries=[r["delivery_id"] for r in rr])
        first, last = rs[0], rs[-1]
        varied = [s.rstrip(".") for s in _sents(last["changed_element"]) if re.search(r"changed|differ|replace|added|removed|swapped|instead|versus", s, re.I) and not s.startswith("This is the")][:2] or [last["changed_element"][:160]]
        hf = re.search(r"(?:shared|held fixed|fixed)[:\s]+(.+?)\.(?:\s|$)", first["held_fixed"])
        held = [x.strip() for x in re.split(r",\s*(?:and\s+)?|\s+and\s+", re.sub(r"^(Both arms shared|Same|Held fixed:?)\s*", "", hf.group(1) if hf else first["held_fixed"])) if x.strip()][:8]
        parts = []
        for a, v in res.items():
            seg = f"{a}: spend ${v['spend']:g}" + (f", {v['outcomes']} qualifying outcomes at ${v['cpo']:.2f} each" if v["cpo"] else ", outcomes unavailable")
            seg += (f", {hum(case['secondary_metric'])} {v['rate']:.2f}% ({v['num']}/{v['den']}), {'meets' if v['meets'] else 'misses'} the {case['secondary_operator']}{case['secondary_limit_pct']}% limit" if v["rate"] is not None else (", secondary result pending" if v["pending"] else ", secondary unavailable"))
            parts.append(seg)
        out.append({"status": "analyzed", "comparison_id": cid, "arms": list(res), "varied": varied, "held_fixed": held, "finding": "; ".join(parts),
                    "arm_results": {a: {k: (r2(x) if isinstance(x, float) else x) for k, x in v.items()} for a, v in res.items()}})
    return out

def _limit_text(ev): return " ".join(l["reason"] for ls in ev["limits"].values() for l in ls)

WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7}

def result_date(case, ev):
    """Result date = start + full delivery days + full review days (start is day 0), from the signed slot text."""
    t = _limit_text(ev) + " " + case["question"]
    need = re.search(r"(?:needs|must book|takes|requires|Each arm must book)\s+(?:at least\s+)?(\d+)\s+(?:distinct|unique|assigned)?[\w\s]*?(?:per arm|recipients)", t)
    per_day = re.search(r"(?:delivers?|room to assign|can deliver|assign(?:ed)?)\s+(\d+)\s+per arm(?: each| per)? day", t) or re.search(r"(\d+) assigned per arm per day", t)
    review = re.search(r"[Aa]llow\s+(\w+)\s+(?:more |additional )?days? after delivery", t)
    start = re.search(r"(?:Start|test slot is|slot begins|begins|starts?) (?:on )?((?:January|February|March|April|May|June|July|August|September|October|November|December) \d+|\d{4}-\d{2}-\d{2})", t)
    if not (need and per_day and review): return {}
    days = math.ceil(int(need.group(1)) / int(per_day.group(1)))
    rv = int(review.group(1)) if review.group(1).isdigit() else WORDS.get(review.group(1).lower())
    if rv is None: return {}
    out = {"delivery_days": days, "review_days": rv, "total_days_from_start": days + rv}
    year = case["as_of"][:4]
    def to_date(x): return dt.date.fromisoformat(x) if re.match(r"\d{4}-", x) else dt.datetime.strptime(f"{x} {year}", "%B %d %Y").date()
    if start:
        sd = to_date(start.group(1)); rd = sd + dt.timedelta(days=days + rv)
        out["start_date"] = sd.isoformat(); out["result_date"] = rd.isoformat()
        dl = re.search(r"(?:by|before|deadline of|result deadline is|deadline is) ((?:January|February|March|April|May|June|July|August|September|October|November|December) \d+)", case["question"])
        if not dl: dl = re.search(r"((?:January|February|March|April|May|June|July|August|September|October|November|December) \d+) (?:result )?deadline", case["question"])
        if dl: out["fits_deadline"] = rd <= to_date(dl.group(1))
    return out

def test_economics(case, ev, alloc):
    per_arm, fee = R.parse_test_cost(case["question"], _limit_text(ev))
    if per_arm is None: return {}
    cost = round(2 * per_arm + fee, 2); avail = round(float(case["budget_usd"]) - sum(a["allocation_usd"] for a in alloc), 2)
    d = {"estimated_cost_usd": cost, "available_for_test_usd": avail, "fits_budget": cost <= avail + 1e-9,
         "cost_breakdown": {"media_per_arm_usd": per_arm, "arms": 2, "one_time_fees_usd": fee}}
    d.update(result_date(case, ev)); return d

TEST_WORDS = re.compile(r"\b(A/B|test|comparison|experiment|compare)\b", re.I)
def wants_test(case): return bool(TEST_WORDS.search(case["question"]))

def best_segment(vsegs):
    best = None
    for s in vsegs:
        if s["playbacks_at_start"] and s["cta_clicks"] is not None and s["segment_start_ms"] > 0:
            rate = 100.0 * s["cta_clicks"] / s["playbacks_at_start"]
            if best is None or rate > best[0]: best = (rate, s)
    return best[1] if best else None

def mmss(ms): return f"{ms // 60000:02d}:{(ms // 1000) % 60:02d}"
def fmt_range(s): return f"{mmss(s['segment_start_ms'])}–{mmss(s['segment_end_ms'])}"

def proposed_comparison(case, ev, alloc, vsegs):
    if not alloc: return None
    top = alloc[0]; ad = T.get_ad(top["ad_variant_id"])
    sec, op, lim = hum(case["secondary_metric"]), case["secondary_operator"], case["secondary_limit_pct"]
    primary = {"cost_per_outcome": "cost per qualifying outcome falls", "net_value": "net contribution rises", "max_confirmed_outcomes": "confirmed qualifying outcomes rise"}[case["objective"]]
    change = "opening scene" if vsegs else "opening line of the copy"
    out = {"status": "proposed", "comparison_id": None, "arms": [f"A: {top['ad_variant_id']} as served", f"B: same ad with the {change} edited"], "varied": [change],
           "held_fixed": ["audience", "placement", "offer", "CTA", "delivery dates", "spend per arm"],
           "decision_rule": f"Randomly split the eligible audience. Switch to B only if {primary} and {sec} stays {op} {lim}% after both arms settle; otherwise keep A."}
    out.update(test_economics(case, ev, alloc)); return out

def creative_recs(case, ev, alloc, vsegs):
    recs = []; by_d = {}
    for s in vsegs: by_d.setdefault(s["delivery_id"], []).append(s)
    for a in alloc:
        c = ev["cands"][(a["ad_variant_id"], a["scope"]["scope_id"])]
        segs = [s for d in c["deliveries"] for s in by_d.get(d, [])]; best = best_segment(segs)
        if best:
            first = min(segs, key=lambda s: s["segment_start_ms"])
            r_first = 100.0 * (first["cta_clicks"] or 0) / first["playbacks_at_start"] if first["playbacks_at_start"] else 0
            r_best = 100.0 * best["cta_clicks"] / best["playbacks_at_start"]
            recs.append({"ad_variant_id": a["ad_variant_id"], "element": "video opening", "reference": fmt_range(best),
                         "proposed_change": f"Test an opening that starts with the {fmt_range(best)} moment. It drew {r_best:.1f} CTA clicks per 100 playbacks versus {r_first:.1f} in the current first segment ({fmt_range(first)}).",
                         "reason": "Segment engagement shows where viewers act; measure fulfilled outcomes and the secondary limit before switching.", "source_id": best["segment_report_id"]})
    return recs
