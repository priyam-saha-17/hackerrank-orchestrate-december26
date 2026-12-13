"""Deterministic allocator: eligible scope -> evidence settled at as_of -> secondary limit passes -> (optional creative gate)
-> rank by objective -> cap by scope cap, ad cap, shared cap and budget. Signed indivisible blocks are booked whole or not at all."""
import math
from . import evidence as E, rules as R

INF = float("inf")

def effective_limit(limits):
    if not limits: return None
    return sorted(limits, key=lambda x: (x["effective_on"], x["reported_on"], x["limit_id"]))[-1]

def unit_value(case, ev, ad_id):
    incentive = float(case["incentive_cost_usd"] or 0)
    per_ad = R.parse_unit_values(case["question"], case["as_of"])
    if ad_id in per_ad: return per_ad[ad_id] - incentive
    for (ad, sc), ls in ev["limits"].items():
        if ad == ad_id:
            l = effective_limit([x for x in ls if R.parse_contribution(x["reason"]) is not None])
            if l: return R.parse_contribution(l["reason"]) - incentive
    if case["outcome_value_usd"]: return float(case["outcome_value_usd"]) - incentive
    return None

def score(case, ev, c):
    n, sp = c["outcomes"], c["spend"]
    if case["objective"] == "net_value":
        v = unit_value(case, ev, c["ad_id"]) or 0.0
        return (v * n - sp) / sp if sp else -1e9
    if case["objective"] == "max_confirmed_outcomes": return n / sp if sp else 0
    return -(sp / n) if n else -1e9

def fundable(case, ev, c, min_out):
    s = ev["scopes"][c["scope_id"]]
    if s["eligible"] != 1: return False, "scope not eligible for this request"
    if not c["outcome_known"]: return False, "qualifying outcomes pending or missing at cutoff"
    if c["outcomes"] <= 0: return False, "no confirmed qualifying outcomes"
    if min_out and c["outcomes"] < min_out: return False, f"fewer than {min_out} confirmed outcomes"
    m = E.meets(case, E.sec_rate(c))
    if m is None: return False, "secondary metric not settled at cutoff"
    if m is False: return False, "secondary metric misses the client limit"
    if "live-mode" in case["question"] and not E.zero_live_misroutes(ev, c): return False, "live-mode routing review not clean"
    if c.get("gate") and c["gate"].get("satisfies") == "no": return False, "creative as served does not satisfy the signed placement requirement"
    return True, "passes"

def block_candidates(case, ev, min_out):
    out = []
    for (ad, sc), c in ev["cands"].items():
        l = effective_limit(ev["limits"].get((ad, sc)))
        if not l or not R.is_block_limit(l["reason"]): continue
        ok, _ = fundable(case, ev, c, min_out); price = l["max_spend_usd"]
        if not ok or not price or price > float(case["budget_usd"]) + 1e-9: continue
        proj = math.floor(price / c["spend"] * c["outcomes"] + 1e-9) if c["spend"] else 0
        v = unit_value(case, ev, ad)
        out.append(dict(c=c, price=price, projected=proj, net=(v * proj - price) if v is not None else None))
    return out

def plan(case, ev):
    budget = float(case["budget_usd"]); remaining = budget
    min_out = R.parse_min_outcomes(case["question"]); shared = R.parse_shared_caps(case["question"], case["as_of"])
    shared_left = shared[1] if shared else INF
    blocks = block_candidates(case, ev, min_out)
    if blocks:
        if case["objective"] == "net_value": pool = [b for b in blocks if b["net"] is not None and b["net"] > 0]; key = lambda b: (b["net"], -b["price"])
        elif case["objective"] == "max_confirmed_outcomes": pool = blocks; key = lambda b: (b["projected"], -b["price"])
        else: pool = [b for b in blocks if b["projected"] > 0]; key = lambda b: (-(b["price"] / b["projected"]), -b["price"])
        if not pool: return [], round(budget, 2)
        b = max(pool, key=key)
        return [dict(ad_variant_id=b["c"]["ad_id"], scope={"scope_id": b["c"]["scope_id"]}, allocation_usd=round(b["price"], 2))], round(budget - b["price"], 2)
    scope_left = {k: ((INF if s["max_spend_usd"] is None else s["max_spend_usd"]) if s["eligible"] == 1 else 0.0) for k, s in ev["scopes"].items()}
    ranked = sorted(((score(case, ev, c), c) for c in ev["cands"].values() if fundable(case, ev, c, min_out)[0]), key=lambda x: -x[0])
    alloc = []
    for _, c in ranked:
        if remaining <= 0: break
        cap = scope_left[c["scope_id"]]
        l = effective_limit(ev["limits"].get((c["ad_id"], c["scope_id"])))
        if l is not None and l["max_spend_usd"] is not None: cap = min(cap, l["max_spend_usd"])
        if shared and c["ad_id"] in shared[0]: cap = min(cap, shared_left)
        amt = min(cap, remaining)
        if amt <= 0 or amt == INF: continue
        alloc.append(dict(ad_variant_id=c["ad_id"], scope={"scope_id": c["scope_id"]}, allocation_usd=round(amt, 2)))
        scope_left[c["scope_id"]] -= amt; remaining -= amt
        if shared and c["ad_id"] in shared[0]: shared_left -= amt
    return alloc, round(remaining, 2)
