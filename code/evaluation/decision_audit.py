"""Extra independent decision checks, run inside evaluation/main.py. Uses its own SQL against the raw databases
(as_of-filtered, latest restatement wins) and shares no code with the planner."""
import os, re, json, sqlite3, math, collections
DATA = os.environ.get("CAMPAIGN_DATA", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "dataset"))

def _q(db, sql, a=()):
    c = sqlite3.connect(os.path.join(DATA, db)); c.row_factory = sqlite3.Row
    try: return [dict(r) for r in c.execute(sql, a)]
    finally: c.close()

def _metrics(case, scope_id, ad_id):
    ds = _q("delivery_report.sqlite", "select * from delivery_report where scope_id=? and ad_id=? and delivery_date<=?", (scope_id, ad_id, case["as_of"]))
    spend = sum(d["spend_usd"] for d in ds); out = 0; ok = True; num = den = 0; sec_ok = bool(ds)
    for d in ds:
        r = _q("outcome_reports.sqlite", "select * from outcome_reports where delivery_id=? and event=? and stage='outcome' and reported_on<=? order by reported_on desc, report_id desc limit 1", (d["delivery_id"], case["success_event"], case["as_of"]))
        if not r or r[0]["count"] is None: ok = False
        else: out += r[0]["count"]
        r = _q("secondary_reports.sqlite", "select * from secondary_reports where delivery_id=? and metric=? and reported_on<=? order by reported_on desc, report_id desc limit 1", (d["delivery_id"], case["secondary_metric"], case["as_of"]))
        if not r or r[0]["numerator"] is None: sec_ok = False
        else: num += r[0]["numerator"]; den += r[0]["denominator"]
    return dict(spend=spend, outcomes=out if ok else None, rate=(100.0 * num / den if sec_ok and den else None))

def _passes(case, rate):
    if rate is None: return None
    L = float(case["secondary_limit_pct"]); return rate <= L + 1e-9 if case["secondary_operator"] == "<=" else rate >= L - 1e-9

def audit(case, row):
    errors, warnings = [], []
    try: alloc = json.loads(row["allocations_json"]); comps = json.loads(row["comparisons_json"])
    except Exception: return errors, warnings
    budget = float(case["budget_usd"]); total = sum(a["allocation_usd"] for a in alloc); un = float(row["unallocated_budget_usd"])
    scopes = {s["scope_id"]: s for s in _q("case_scopes.sqlite", "select * from case_scopes where case_id=?", (case["case_id"],))}
    for a in alloc:
        sid, ad = a["scope"]["scope_id"], a["ad_variant_id"]
        m = _metrics(case, sid, ad)
        if _passes(case, m["rate"]) is not True: errors.append(f"funded {ad}@{sid} does not clear the secondary limit at the cutoff (rate={m['rate']})")
        if m["outcomes"] is None or m["outcomes"] <= 0: errors.append(f"funded {ad}@{sid} lacks settled qualifying outcomes")
    block = False
    if scopes:
        lim = _q("ad_limits.sqlite", f"select * from ad_limits where scope_id in ({','.join('?' * len(scopes))}) and effective_on<=? and reported_on<=?", (*scopes, case["as_of"], case["as_of"]))
        block = any(re.search(r"indivisible|No partial|full \$\d+(?:\.\d+)? booking", l["reason"], re.I) for l in lim)
        shared = "shared cap covers" in case["question"]
        if un > 0.011 and not block and not shared:
            latest = {}
            for l in lim:
                k = (l["ad_id"], l["scope_id"])
                if k not in latest or (l["effective_on"], l["limit_id"]) > (latest[k]["effective_on"], latest[k]["limit_id"]): latest[k] = l
            funded = collections.Counter()
            for a in alloc: funded[(a["ad_variant_id"], a["scope"]["scope_id"])] += a["allocation_usd"]
            mo = re.search(r"at least (\d+) confirmed outcomes? before funding", case["question"])
            for d in _q("delivery_report.sqlite", f"select distinct ad_id, scope_id from delivery_report where scope_id in ({','.join('?' * len(scopes))})", tuple(scopes)):
                ad, sid = d["ad_id"], d["scope_id"]
                if scopes[sid]["eligible"] != 1: continue
                m = _metrics(case, sid, ad)
                if not m["outcomes"] or _passes(case, m["rate"]) is not True or (mo and m["outcomes"] < int(mo.group(1))): continue
                cap = scopes[sid]["max_spend_usd"] if scopes[sid]["max_spend_usd"] is not None else 1e18
                if (ad, sid) in latest and latest[(ad, sid)]["max_spend_usd"] is not None: cap = min(cap, latest[(ad, sid)]["max_spend_usd"])
                room = cap - sum(v for (a2, s2), v in funded.items() if s2 == sid)
                if room - funded.get((ad, sid), 0) * 0 > 0.011 and funded.get((ad, sid), 0) < (latest[(ad, sid)]["max_spend_usd"] if (ad, sid) in latest and latest[(ad, sid)]["max_spend_usd"] is not None else 1e18) - 0.011:
                    warnings.append(f"${un:g} unallocated while {ad}@{sid} passes with ${min(room, un):g} of room (check creative gate / ranking)"); break
    for c in comps:
        if c.get("status") == "proposed" and "estimated_cost_usd" in c:
            av = round(budget - total, 2)
            if abs(c["available_for_test_usd"] - av) > 0.011: errors.append("test balance != budget minus rollout allocations")
            if c["fits_budget"] != (c["estimated_cost_usd"] <= av + 1e-9): errors.append("fits_budget inconsistent with cost and balance")
    if re.search(r"(per arm|each arm)", case["question"]) and re.search(r"\$\d", case["question"]) and not any("estimated_cost_usd" in c for c in comps): warnings.append("request prices a test but no cost estimate was produced")
    return errors, warnings
