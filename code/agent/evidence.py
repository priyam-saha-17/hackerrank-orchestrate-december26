"""Turn raw as_of-filtered records into candidate (ad, scope) evidence with correct status handling."""
from collections import defaultdict
from . import tools as T

def latest(rows):
    """Latest published report wins: restatements and final reconciliations supersede earlier snapshots."""
    return sorted(rows, key=lambda r: (r["reported_on"], r["report_id"]))[-1] if rows else None

def build(case):
    cid, as_of = case["case_id"], case["as_of"]
    scopes = {s["scope_id"]: s for s in T.get_scopes(cid)}
    deliveries = T.get_deliveries(list(scopes), as_of)
    dids = [d["delivery_id"] for d in deliveries]
    outs, secs = T.get_outcomes(dids, as_of), T.get_secondary(dids, as_of)
    by_out, by_sec = defaultdict(list), defaultdict(list)
    for o in outs:
        if o["event"] == case["success_event"] and o["stage"] == "outcome": by_out[o["delivery_id"]].append(o)
    for s in secs:
        if s["metric"] == case["secondary_metric"]: by_sec[s["delivery_id"]].append(s)
    cands = {}
    for d in deliveries:
        c = cands.setdefault((d["ad_id"], d["scope_id"]), dict(ad_id=d["ad_id"], scope_id=d["scope_id"], deliveries=[], spend=0.0, impressions=0, clicks=0,
            outcomes=0, outcome_known=True, outcome_pending=False, sec_num=0, sec_den=0, sec_known=True, sec_pending=False,
            out_reports=[], sec_reports=[], settles_on=None, windows=set(), gate=None))
        c["deliveries"].append(d["delivery_id"]); c["spend"] += d["spend_usd"]; c["impressions"] += d["impressions"]; c["clicks"] += d["clicks"]
        o = latest(by_out.get(d["delivery_id"], []))
        if o is None: c["outcome_known"] = False
        elif o["count"] is None: c["outcome_pending"] = True; c["outcome_known"] = False
        else: c["outcomes"] += o["count"]; c["out_reports"].append(o["report_id"])
        s = latest(by_sec.get(d["delivery_id"], []))
        if s is None: c["sec_known"] = False
        else:
            c["windows"].add(s["window_days"]); c["sec_reports"].append(s["report_id"])
            if s["numerator"] is None: c["sec_pending"] = True; c["sec_known"] = False; c["settles_on"] = s["settles_on"]
            else: c["sec_num"] += s["numerator"]; c["sec_den"] += s["denominator"]
    lim = defaultdict(list)
    for l in T.get_limits(list(scopes), as_of): lim[(l["ad_id"], l["scope_id"])].append(l)
    return dict(scopes=scopes, deliveries=deliveries, cands=cands, limits=lim, outs=outs, secs=secs)

def sec_rate(c):
    if not c["sec_known"] or c["sec_den"] == 0: return None
    return 100.0 * c["sec_num"] / c["sec_den"]

def meets(case, rate):
    if rate is None: return None
    lim = float(case["secondary_limit_pct"])
    return rate <= lim + 1e-9 if case["secondary_operator"] == "<=" else rate >= lim - 1e-9

def zero_live_misroutes(ev, c):
    """Second safety gate (Stripe cases): the separate live-mode review must show zero misroutes, settled by the cutoff."""
    seen = False
    for r in ev["secs"]:
        if r["delivery_id"] in c["deliveries"] and r["metric"] == "live_mode_misrouting_rate":
            seen = True
            if r["numerator"] is None or r["numerator"] > 0: return False
    return seen
