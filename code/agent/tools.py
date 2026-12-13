"""Retrieval tools. Every tool is as_of-aware: nothing reported after the cutoff is visible. Calls are traced per case."""
import os, sqlite3, csv, glob
from functools import wraps

DATA = os.environ.get("CAMPAIGN_DATA", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "dataset"))
import threading
_tl = threading.local()
class _TLList:
    """Per-thread list so cases can be solved concurrently without mixing traces."""
    def _l(self):
        if not hasattr(_tl, "trace"): _tl.trace = []
        return _tl.trace
    def append(self, x): self._l().append(x)
    def clear(self): self._l().clear()
    def __iter__(self): return iter(self._l())
    def __len__(self): return len(self._l())
class _TLSet:
    def _s(self):
        if not hasattr(_tl, "sources"): _tl.sources = set()
        return _tl.sources
    def add(self, x): self._s().add(x)
    def clear(self): self._s().clear()
    def __iter__(self): return iter(self._s())
    def __contains__(self, x): return x in self._s()
    def __or__(self, o): return self._s() | set(o)
    def __ror__(self, o): return set(o) | self._s()
    def __len__(self): return len(self._s())
TRACE = _TLList()   # per-case tool-call log; solve() clears it for each request
SOURCES = _TLSet()  # source ids actually retrieved for the current case

def traced(fn):
    @wraps(fn)
    def w(*a, **k):
        r = fn(*a, **k)
        TRACE.append({"tool": fn.__name__, "args": [str(x)[:100] for x in a], "rows": len(r) if hasattr(r, "__len__") else 1})
        return r
    return w

def _rows(name, sql, args=()):
    c = sqlite3.connect(os.path.join(DATA, name)); c.row_factory = sqlite3.Row
    try: return [dict(r) for r in c.execute(sql, args)]
    finally: c.close()

def _in(ids): return ",".join("?" * len(ids))

def _note(rows, *keys):
    for r in rows:
        for k in keys:
            if r.get(k): SOURCES.add(r[k])
    return rows

def load_requests(path=None):
    path = path or os.path.join(DATA, "marketing_requests.csv")
    with open(path, newline="", encoding="utf-8") as f: return list(csv.DictReader(f))

@traced
def get_brief(campaign_id):
    for p in glob.glob(os.path.join(DATA, "campaign_briefs", "*.md")):
        t = open(p, encoding="utf-8").read()
        if f"`{campaign_id}`" in t: SOURCES.add("campaign_briefs/" + os.path.basename(p)); return t
    return ""

@traced
def get_scopes(case_id):
    return _note(_rows("case_scopes.sqlite", "select * from case_scopes where case_id=? order by scope_id", (case_id,)), "scope_id")

@traced
def get_deliveries(scope_ids, as_of):
    if not scope_ids: return []
    return _note(_rows("delivery_report.sqlite", f"select * from delivery_report where scope_id in ({_in(scope_ids)}) and delivery_date<=? order by delivery_date,delivery_id", (*scope_ids, as_of)), "delivery_id")

@traced
def get_outcomes(delivery_ids, as_of):
    if not delivery_ids: return []
    return _note(_rows("outcome_reports.sqlite", f"select * from outcome_reports where delivery_id in ({_in(delivery_ids)}) and reported_on<=? order by delivery_id,event,reported_on,report_id", (*delivery_ids, as_of)), "report_id")

@traced
def get_secondary(delivery_ids, as_of):
    if not delivery_ids: return []
    return _note(_rows("secondary_reports.sqlite", f"select * from secondary_reports where delivery_id in ({_in(delivery_ids)}) and reported_on<=? order by delivery_id,metric,reported_on,report_id", (*delivery_ids, as_of)), "report_id")

@traced
def get_limits(scope_ids, as_of):
    """Limit versions that are both reported and effective by as_of."""
    if not scope_ids: return []
    return _note(_rows("ad_limits.sqlite", f"select * from ad_limits where scope_id in ({_in(scope_ids)}) and effective_on<=? and reported_on<=? order by scope_id,ad_id,effective_on,limit_id", (*scope_ids, as_of, as_of)), "limit_id")

def get_all_limits(scope_ids):
    if not scope_ids: return []
    return _rows("ad_limits.sqlite", f"select * from ad_limits where scope_id in ({_in(scope_ids)}) order by scope_id,ad_id,effective_on", tuple(scope_ids))

@traced
def get_ads(ad_ids):
    if not ad_ids: return []
    return _note(_rows("ads.sqlite", f"select * from ads where ad_id in ({_in(ad_ids)})", tuple(ad_ids)), "ad_id")

def get_ad(ad_id):
    r = _rows("ads.sqlite", "select * from ads where ad_id=?", (ad_id,)); return r[0] if r else None

@traced
def get_ab_tests(delivery_ids, as_of):
    if not delivery_ids: return []
    ids = _rows("ab_tests.sqlite", f"select distinct comparison_id from ab_tests where delivery_id in ({_in(delivery_ids)})", tuple(delivery_ids))
    out = []
    for r in ids:
        out += _rows("ab_tests.sqlite", "select * from ab_tests where comparison_id=? and reported_on<=? order by arm_id,delivery_id", (r["comparison_id"], as_of))
    return _note(out, "comparison_id")

@traced
def get_video_segments(delivery_ids, as_of):
    if not delivery_ids: return []
    return _note(_rows("video_segment_metrics.sqlite", f"select * from video_segment_metrics where delivery_id in ({_in(delivery_ids)}) and reported_on<=? order by delivery_id,segment_start_ms", (*delivery_ids, as_of)), "segment_report_id")

@traced
def get_peer_ads(campaign_id, as_of):
    ads = _rows("ads.sqlite", "select * from ads where campaign_id=? and ad_source='peer'", (campaign_id,))
    out = []
    for a in ads:
        ds = _rows("delivery_report.sqlite", "select * from delivery_report where ad_id=? and delivery_date<=?", (a["ad_id"], as_of))
        ids = [d["delivery_id"] for d in ds]
        oc = _rows("outcome_reports.sqlite", f"select * from outcome_reports where delivery_id in ({_in(ids)}) and reported_on<=?", (*ids, as_of)) if ids else []
        out.append(dict(ad=a, spend=sum(d["spend_usd"] for d in ds), outcomes=[dict(event=o["event"], count=o["count"], definition=o["measurement_definition"], report_id=o["report_id"]) for o in oc]))
    return out

def media_file(ad):
    p = ad.get("media_path") or ""
    return os.path.join(DATA, p) if p else None
