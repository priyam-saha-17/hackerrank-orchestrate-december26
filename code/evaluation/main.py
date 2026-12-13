"""Independent full-run evaluator for the December campaign planner."""

from __future__ import annotations

import argparse
import csv
import json
import math
import sqlite3
import sys as _sys, os as _os
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HEADER = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
          "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]
JSON_FIELDS = [x for x in HEADER if x.endswith("_json")]
STATUSES = {"confirmed", "pending", "unavailable", "partial_window", "projected"}


def table(dataset, filename, name):
    with sqlite3.connect(f"file:{dataset / filename}?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        return [dict(x) for x in conn.execute(f"SELECT * FROM {name}")]


def csv_rows(path):
    with path.open(newline="", encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        return reader.fieldnames, list(reader)


def num(value):
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        value = float(value)
        return value if math.isfinite(value) else None
    except (TypeError, ValueError):
        return None


class Evidence:
    def __init__(self, dataset):
        self.requests = csv_rows(dataset / "marketing_requests.csv")[1]
        self.scopes = {x["scope_id"]: x for x in table(dataset, "case_scopes.sqlite", "case_scopes")}
        self.ads = {x["ad_id"]: x for x in table(dataset, "ads.sqlite", "ads")}
        self.deliveries = {x["delivery_id"]: x for x in table(dataset, "delivery_report.sqlite", "delivery_report")}
        self.outcomes = table(dataset, "outcome_reports.sqlite", "outcome_reports")
        self.secondaries = table(dataset, "secondary_reports.sqlite", "secondary_reports")
        self.limits = table(dataset, "ad_limits.sqlite", "ad_limits")
        self.tests = table(dataset, "ab_tests.sqlite", "ab_tests")
        self.segments = table(dataset, "video_segment_metrics.sqlite", "video_segment_metrics")
        self.limits_by_pair = defaultdict(list)
        for x in self.limits:
            self.limits_by_pair[x["ad_id"], x["scope_id"]].append(x)
        self.tests_by_id = defaultdict(list)
        for x in self.tests:
            self.tests_by_id[x["comparison_id"]].append(x)
        self.source_dates = {}
        for rows, key in ((self.outcomes, "report_id"), (self.secondaries, "report_id"),
                          (self.limits, "limit_id"), (self.segments, "segment_report_id")):
            self.source_dates.update({x[key]: x["reported_on"] for x in rows})
        self.source_dates.update({k: min(x["reported_on"] for x in v) for k, v in self.tests_by_id.items()})
        self.known_sources = (set(self.source_dates) | set(self.scopes) | set(self.ads) |
                              set(self.deliveries) | {x["case_id"] for x in self.requests})
        self.deliveries_by_pair = defaultdict(list)
        for delivery in self.deliveries.values():
            self.deliveries_by_pair[delivery["ad_id"], delivery["scope_id"]].append(delivery)
        self.outcomes_by_delivery = defaultdict(list)
        for report in self.outcomes:
            self.outcomes_by_delivery[report["delivery_id"]].append(report)
        self.secondaries_by_delivery = defaultdict(list)
        for report in self.secondaries:
            self.secondaries_by_delivery[report["delivery_id"]].append(report)
        self.source_case = {scope: record["case_id"] for scope, record in self.scopes.items()}
        for delivery_id, record in self.deliveries.items():
            self.source_case[delivery_id] = self.scopes[record["scope_id"]]["case_id"]
            self.source_dates[delivery_id] = record["delivery_date"]
        for rows, delivery_key in ((self.outcomes, "report_id"),
                                   (self.secondaries, "report_id"),
                                   (self.segments, "segment_report_id")):
            for report in rows:
                self.source_case[report[delivery_key]] = self.source_case[report["delivery_id"]]
        for record in self.limits:
            self.source_case[record["limit_id"]] = self.source_case[record["scope_id"]]

    def current_limit(self, ad, scope, cutoff):
        rows = [x for x in self.limits_by_pair[ad, scope]
                if x["reported_on"] <= cutoff and x["effective_on"] <= cutoff]
        return max(rows, key=lambda x: (x["effective_on"], x["reported_on"], x["limit_id"])) if rows else None

    @staticmethod
    def latest_report(rows, cutoff, predicate):
        candidates = [x for x in rows if x["reported_on"] <= cutoff and predicate(x)]
        return max(candidates, key=lambda x: (x["reported_on"], x["report_id"])) if candidates else None

    def metric_reference_values(self, request, ad, scope):
        """Independent per-delivery and pooled reference values (advisory)."""
        cutoff = request["as_of"]
        pvalues, svalues, primary_parts, secondary_parts = [], [], [], []
        for delivery in self.deliveries_by_pair[ad, scope]:
            if delivery["delivery_date"] > cutoff:
                continue
            delivery_id = delivery["delivery_id"]
            outcome = self.latest_report(self.outcomes_by_delivery[delivery_id], cutoff,
                                         lambda x: x["event"] == request["success_event"] and x["stage"] == "outcome")
            secondary = self.latest_report(self.secondaries_by_delivery[delivery_id], cutoff,
                                           lambda x: x["metric"] == request["secondary_metric"])
            if (outcome and outcome["count"] is not None and
                    (not outcome["settles_on"] or outcome["settles_on"] <= cutoff)):
                spend, count = float(delivery["spend_usd"]), float(outcome["count"])
                primary_parts.append((spend, count))
                if request["objective"] == "cost_per_outcome" and count:
                    pvalues.append(spend / count)
                elif request["objective"] == "max_confirmed_outcomes":
                    pvalues.append(count)
                elif request["objective"] == "net_value" and request["outcome_value_usd"]:
                    pvalues.append(count * float(request["outcome_value_usd"]) - spend)
            if (secondary and secondary["numerator"] is not None and
                    secondary["denominator"] not in (None, 0) and
                    (not secondary["settles_on"] or secondary["settles_on"] <= cutoff)):
                n, d = float(secondary["numerator"]), float(secondary["denominator"])
                secondary_parts.append((n, d))
                svalues.append(100 * n / d)
        if len(primary_parts) > 1:
            spend = sum(x[0] for x in primary_parts)
            count = sum(x[1] for x in primary_parts)
            if request["objective"] == "cost_per_outcome" and count:
                pvalues.append(spend / count)
            elif request["objective"] == "max_confirmed_outcomes":
                pvalues.append(count)
            elif request["objective"] == "net_value" and request["outcome_value_usd"]:
                pvalues.append(count * float(request["outcome_value_usd"]) - spend)
        if len(secondary_parts) > 1:
            n, d = sum(x[0] for x in secondary_parts), sum(x[1] for x in secondary_parts)
            if d:
                svalues.append(100 * n / d)
        return pvalues, svalues


def parse_cell(row, column, errors):
    try:
        value = json.loads(row.get(column, ""))
    except (TypeError, ValueError):
        errors.append(f"{column}: invalid JSON")
        return []
    if not isinstance(value, list) or any(not isinstance(x, dict) for x in value):
        errors.append(f"{column}: expected an array of objects")
        return []
    return value


def evaluate(data, request, row, trace=None, require_trace=False):
    if row is None:
        return "FAIL", ["No generated row"], []
    errors, warnings = [], []
    fields = {name: parse_cell(row, name, errors) for name in JSON_FIELDS}
    allocations = fields["allocations_json"]
    metrics = fields["decision_metrics_json"]
    comparisons = fields["comparisons_json"]
    references = fields["evidence_refs_json"]
    budget = num(request["budget_usd"])
    unused = num(row.get("unallocated_budget_usd"))
    if unused is None or unused < -0.01:
        errors.append("Unallocated budget is missing, invalid, or negative")
    if not row.get("rationale", "").strip():
        errors.append("Rationale is empty")
    if not references:
        errors.append("No evidence references")
    total = 0.0
    by_scope, by_pair = defaultdict(float), defaultdict(float)
    for i, allocation in enumerate(allocations, 1):
        ad = allocation.get("ad_variant_id")
        scope_obj = allocation.get("scope")
        scope = scope_obj.get("scope_id") if isinstance(scope_obj, dict) else None
        amount = num(allocation.get("allocation_usd"))
        if not isinstance(ad, str) or not isinstance(scope, str) or amount is None or amount <= 0:
            errors.append(f"Allocation {i}: invalid ad, scope, or amount")
            continue
        total += amount
        by_scope[scope] += amount
        by_pair[ad, scope] += amount
        scope_record = data.scopes.get(scope)
        ad_record = data.ads.get(ad)
        if not scope_record or scope_record["case_id"] != request["case_id"]:
            errors.append(f"Allocation {i}: scope {scope} is outside this case")
        elif not scope_record["eligible"]:
            errors.append(f"Allocation {i}: scope {scope} is ineligible")
        if not ad_record or ad_record["campaign_id"] != request["campaign_id"] or ad_record["ad_source"] != "campaign":
            errors.append(f"Allocation {i}: ad {ad} is unknown, peer, or wrong campaign")
    if budget is not None and unused is not None and abs(total + unused - budget) > .011:
        errors.append(f"Budget mismatch: ${total:.2f} allocated + ${unused:.2f} unused != ${budget:.2f}")
    for scope, amount in by_scope.items():
        record = data.scopes.get(scope)
        if record and record["max_spend_usd"] is not None and amount > float(record["max_spend_usd"]) + .011:
            errors.append(f"Scope {scope} exceeds ${record['max_spend_usd']} cap")
    for (ad, scope), amount in by_pair.items():
        record = data.current_limit(ad, scope, request["as_of"])
        if record and amount > float(record["max_spend_usd"]) + .011:
            errors.append(f"{ad} in {scope} exceeds {record['limit_id']} cap of ${record['max_spend_usd']}")

    expected_limit = num(request["secondary_limit_pct"])
    for i, metric in enumerate(metrics, 1):
        primary, secondary = metric.get("primary"), metric.get("secondary")
        if not isinstance(primary, dict) or not isinstance(secondary, dict):
            errors.append(f"Metric {i}: missing primary or secondary object")
            continue
        if primary.get("name") != request["objective"]:
            warnings.append(f"Metric {i}: primary name differs from request")
        if secondary.get("name") != request["secondary_metric"]:
            warnings.append(f"Metric {i}: secondary name differs from request")
        if secondary.get("operator") != request["secondary_operator"]:
            errors.append(f"Metric {i}: wrong secondary operator")
        limit = num(secondary.get("limit"))
        if limit is None or expected_limit is None or abs(limit - expected_limit) > .051:
            errors.append(f"Metric {i}: wrong secondary limit")
        for name, obj in (("primary", primary), ("secondary", secondary)):
            if obj.get("status") not in STATUSES:
                errors.append(f"Metric {i}: invalid {name} status")
            if obj.get("status") == "confirmed" and num(obj.get("value")) is None:
                errors.append(f"Metric {i}: confirmed {name} lacks a number")
        value = num(secondary.get("value"))
        if secondary.get("status") == "confirmed" and value is not None and expected_limit is not None:
            meets = value <= expected_limit + .011 if request["secondary_operator"] == "<=" else value >= expected_limit - .011
            if secondary.get("meets_limit") is not meets:
                errors.append(f"Metric {i}: meets_limit contradicts value/operator")
        elif secondary.get("status") in {"pending", "unavailable"} and secondary.get("meets_limit") is not None:
            warnings.append(f"Metric {i}: unsettled secondary metric has pass/fail claim")
        scope_obj = metric.get("scope")
        metric_scope = scope_obj.get("scope_id") if isinstance(scope_obj, dict) else None
        metric_ad = metric.get("ad_variant_id")
        if isinstance(metric_ad, str) and isinstance(metric_scope, str):
            if data.scopes.get(metric_scope, {}).get("case_id") != request["case_id"]:
                warnings.append(f"Metric {i}: scope {metric_scope} is outside this case")
            pvalues, svalues = data.metric_reference_values(request, metric_ad, metric_scope)
            primary_value = num(primary.get("value"))
            if (primary.get("status") == "confirmed" and primary_value is not None and pvalues
                    and not any(abs(primary_value - x) <= .11 for x in pvalues)):
                warnings.append(f"Metric {i}: primary value needs cohort/formula review")
            if (secondary.get("status") == "confirmed" and value is not None and svalues
                    and not any(abs(value - x) <= .11 for x in svalues)):
                warnings.append(f"Metric {i}: secondary value needs cohort/formula review")
    if not metrics:
        warnings.append("No decision metrics")

    cited = set()
    for i, reference in enumerate(references, 1):
        source = reference.get("source_id")
        if not isinstance(source, str) or not source:
            errors.append(f"Evidence {i}: source_id missing")
            continue
        cited.add(source)
        if not reference.get("detail"):
            warnings.append(f"Evidence {i}: detail missing")
        if data.source_dates.get(source, "") > request["as_of"]:
            errors.append(f"Evidence {source} published after as_of cutoff")
        source_case = data.source_case.get(source)
        if source_case is not None and source_case != request["case_id"]:
            warnings.append(f"Evidence {source} belongs to another case ({source_case})")
        if source not in data.known_sources and not source.startswith(("media/", "campaign_briefs/")):
            warnings.append(f"Evidence {source} not found in indexed sources")
    for i, comparison in enumerate(comparisons, 1):
        status, test_id = comparison.get("status"), comparison.get("comparison_id")
        if status == "analyzed":
            records = data.tests_by_id.get(test_id, [])
            if not records:
                errors.append(f"Comparison {i}: unknown completed test {test_id}")
            elif any(x["reported_on"] > request["as_of"] for x in records):
                errors.append(f"Comparison {i}: completed test after cutoff")
            if test_id not in cited:
                warnings.append(f"Comparison {i}: test missing from evidence refs")
            if not comparison.get("finding"):
                warnings.append(f"Comparison {i}: finding missing")
        elif status == "proposed":
            if test_id is not None:
                warnings.append(f"Comparison {i}: proposed test should have null ID")
            if not comparison.get("decision_rule"):
                warnings.append(f"Comparison {i}: decision rule missing")
        else:
            errors.append(f"Comparison {i}: invalid status")
        for field in ("arms", "varied", "held_fixed"):
            if not isinstance(comparison.get(field), list) or not comparison[field]:
                warnings.append(f"Comparison {i}: {field} missing")

    if require_trace:
        if not isinstance(trace, dict):
            warnings.append("No inspectable agent trace for this case")
        else:
            if trace.get("case_id") != request["case_id"]:
                errors.append("Trace case_id differs from output case")
            if trace.get("as_of") != request["as_of"]:
                warnings.append("Trace evidence cutoff differs from request")
            retrieved = trace.get("retrieved_source_ids")
            if not isinstance(retrieved, list):
                warnings.append("Trace lacks retrieved source IDs")
            else:
                omitted = cited - set(str(x) for x in retrieved)
                if omitted:
                    warnings.append("Trace retrieval omits cited evidence: " + ", ".join(sorted(omitted)[:6]))
            candidates = trace.get("candidate_metrics")
            if not isinstance(candidates, list):
                warnings.append("Trace lacks candidate metrics")
            else:
                candidate_pairs = {(x.get("ad_variant_id"), x.get("scope_id")) for x in candidates if isinstance(x, dict)}
                for ad, scope in by_pair:
                    if (ad, scope) not in candidate_pairs:
                        warnings.append(f"Trace has no evaluated candidate for funded {ad} in {scope}")
            trace_allocations = trace.get("allocations")
            if isinstance(trace_allocations, list):
                def normalized(items):
                    answer = []
                    for item in items:
                        if not isinstance(item, dict):
                            continue
                        scope_obj = item.get("scope")
                        scope = scope_obj.get("scope_id") if isinstance(scope_obj, dict) else item.get("scope_id")
                        answer.append((item.get("ad_variant_id"), scope, num(item.get("allocation_usd"))))
                    return sorted(answer, key=str)
                if normalized(trace_allocations) != normalized(allocations):
                    errors.append("Trace final allocations differ from submitted CSV")
            else:
                warnings.append("Trace lacks final allocations")
            trace_unused = num(trace.get("unallocated_budget_usd"))
            if trace_unused is None or unused is None or abs(trace_unused - unused) > .011:
                warnings.append("Trace unused budget differs from submitted CSV")
            if "ai_status" not in trace:
                warnings.append("Trace lacks AI review status")

    try:
        from decision_audit import audit
        a_err, a_warn = audit(request, row)
        errors.extend("Decision audit: " + x for x in a_err); warnings.extend("Decision audit: " + x for x in a_warn)
    except ImportError:
        warnings.append("decision_audit module unavailable")
    verdict = "FAIL" if errors else "REVIEW" if warnings else "PASS"
    return verdict, errors, warnings


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=ROOT / "dataset")
    parser.add_argument("--output", type=Path, default=ROOT / "output.csv")
    parser.add_argument("--report", type=Path, default=ROOT / "code/evaluation/evaluation.md")
    parser.add_argument("--traces", type=Path, default=ROOT / "code/traces/scored_run.jsonl")
    args = parser.parse_args()
    data = Evidence(args.dataset)
    if not args.output.exists():
        parser.error(f"Generated output not found: {args.output}")
    header, rows = csv_rows(args.output)
    run_errors = []
    if header != HEADER:
        run_errors.append(f"Header differs from contract: {header!r}")
    if len(rows) != len(data.requests):
        run_errors.append(f"Expected {len(data.requests)} rows, found {len(rows)}")
    ids = Counter(row.get("case_id", "") for row in rows)
    repeated = sorted(k for k, v in ids.items() if v > 1)
    extras = sorted(set(ids) - {x["case_id"] for x in data.requests})
    if repeated:
        run_errors.append("Duplicate case IDs: " + ", ".join(repeated[:20]))
    if extras:
        run_errors.append("Unexpected case IDs: " + ", ".join(extras[:20]))
    by_id = {row.get("case_id"): row for row in rows}
    traces = {}
    if args.traces.exists():
        for line_no, line in enumerate(args.traces.read_text(encoding="utf-8").splitlines(), 1):
            try:
                trace = json.loads(line)
                case_id = trace.get("case_id")
                if case_id in traces:
                    run_errors.append(f"Duplicate trace for {case_id}")
                traces[case_id] = trace
            except (ValueError, AttributeError):
                run_errors.append(f"Invalid trace JSON on line {line_no}")
        if len(traces) != len(data.requests):
            run_errors.append(f"Expected {len(data.requests)} traces, found {len(traces)}")
    else:
        run_errors.append(f"Missing scored agent trace: {args.traces}")
    verdicts = {r["case_id"]: evaluate(data, r, by_id.get(r["case_id"]), traces.get(r["case_id"]), True)
                for r in data.requests}
    counts = Counter(x[0] for x in verdicts.values())
    lines = ["# Independent evaluation of the scored run", "",
             f"Input: {len(data.requests)} scored cases. Output: {len(rows)} parsed rows.", "",
             f"Verdicts: **{counts['PASS']} PASS**, **{counts['REVIEW']} REVIEW**, **{counts['FAIL']} FAIL**.", "",
             "PASS means machine-checkable evidence, trace retrieval, schema, cutoff, eligibility, caps, metrics, and budget checks passed. REVIEW flags a claim requiring human inspection. FAIL indicates a definite contract or arithmetic violation. Natural-language creative causality is outside the deterministic checks.", ""]
    if run_errors:
        lines.extend(["## Run-level errors", ""] + [f"- {x}" for x in run_errors] + [""])
    lines.extend(["## Per-case verdicts", ""])
    for r in data.requests:
        case_id = r["case_id"]
        verdict, errors, warnings = verdicts[case_id]
        lines.extend([f"### {case_id} — {verdict}", ""])
        lines.extend([f"- Error: {x}" for x in errors])
        lines.extend([f"- Review: {x}" for x in warnings])
        if not errors and not warnings:
            lines.append("- Parsed output, source cutoff, metric contract, eligibility, spending limits, and budget reconciliation passed.")
        lines.append("")
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text("\n".join(lines), encoding="utf-8", newline="\n")
    print(f"Wrote {args.report}: {counts['PASS']} PASS, {counts['REVIEW']} REVIEW, {counts['FAIL']} FAIL")
    if run_errors:
        print("Run-level errors: " + "; ".join(run_errors))
    return 1 if run_errors or counts["FAIL"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
