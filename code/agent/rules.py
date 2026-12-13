"""Parse request-text and limit-text rules into structured constraints."""
import re

def parse_min_outcomes(q):
    m = re.search(r"at least (\d+) confirmed outcomes? before funding", q, re.I)
    return int(m.group(1)) if m else None

def parse_shared_caps(q, as_of):
    m = re.search(r"shared cap covers (ad_\d+) and (ad_\d+) together", q)
    if not m: return None
    best = None
    for d, amt in re.findall(r"effective on (\d{4}-\d{2}-\d{2}) (?:was|is) \$(\d+(?:\.\d+)?)", q):
        if d <= as_of and (best is None or d >= best[0]): best = (d, float(amt))
    return ([m.group(1), m.group(2)], best[1]) if best else None

def parse_unit_values(q, as_of):
    m = re.search(r"effective on (\d{4}-\d{2}-\d{2}) are (.+?)(?:\. These|\.\s|$)", q)
    if not m or m.group(1) > as_of: return {}
    return {ad: float(a) for a, ad in re.findall(r"\$(\d+(?:\.\d+)?)(?: per qualifying \w+)? for (ad_\d+)", m.group(2))}

def parse_contribution(reason):
    m = re.search(r"Contribution is \$(\d+(?:\.\d+)?) per qualifying", reason)
    return float(m.group(1)) if m else None

def is_block_limit(reason):
    return bool(re.search(r"indivisible|No partial|full \$\d+(?:\.\d+)? booking", reason, re.I))

# Signed placement text that constrains what the *creative* must show / how it may play.
CREATIVE_GATE = re.compile(r"\b(must|requires?|required|only|cleared|clearance|visible|legible|readable|show|shows|shown|artwork|render|excluded|outside|cannot|not approved|no attached)\b", re.I)
def is_creative_gate(reason):
    if is_block_limit(reason) or parse_contribution(reason) is not None: return False
    if re.match(r"(Placement approval|Current signed spend|Current approved ceiling|Approved local backup|Earlier provisional|Next allocation window|Provisional (clearance|allocation)|Revised placement|Signed placement clearance|Updated operations|Next release|Signed Northeast rollout|Earlier provisional booking|Next-cycle|Boston operations|The dealer)", reason): return False
    return bool(CREATIVE_GATE.search(reason)) and len(reason) > 60

def parse_test_cost(q, limits_text=""):
    t = q + " " + limits_text
    per_arm = None
    for p in (r"at least \$(\d+(?:\.\d+)?) of media per arm", r"\$(\d+(?:\.\d+)?) of media for each arm", r"\$(\d+(?:\.\d+)?) for each arm", r"\$(\d+(?:\.\d+)?) per arm",
              r"agreed media floor is \$(\d+(?:\.\d+)?) for each arm", r"Media is \$(\d+(?:\.\d+)?) per arm", r"\$(\d+(?:\.\d+)?) of media"):
        m = re.search(p, t)
        if m: per_arm = float(m.group(1)); break
    fee = 0.0
    for p in (r"one-time \$(\d+(?:\.\d+)?) setup", r"readout setup is \$(\d+(?:\.\d+)?) once", r"\$(\d+(?:\.\d+)?) setup fee"):
        m = re.search(p, t)
        if m: fee += float(m.group(1)); break
    return per_arm, fee
