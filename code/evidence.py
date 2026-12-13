"""Read the supplied campaign evidence without changing the source dataset.

The public interface is ``EvidenceStore(dataset_dir).load_case(request)``.
``request`` is a row from marketing_requests.csv, as returned by csv.DictReader.
All report and limit snapshots are filtered to the request's ``as_of`` date.
"""

from __future__ import annotations

import re
import sqlite3
from pathlib import Path
from typing import Any


DATABASES = {
    "ads": "ads.sqlite",
    "scopes": "case_scopes.sqlite",
    "delivery": "delivery_report.sqlite",
    "outcomes": "outcome_reports.sqlite",
    "secondary": "secondary_reports.sqlite",
    "limits": "ad_limits.sqlite",
    "ab": "ab_tests.sqlite",
    "segments": "video_segment_metrics.sqlite",
}


def _dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _float(value: Any) -> float | None:
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class EvidenceStore:
    """A read-only interface over the challenge's SQLite files and briefs."""

    def __init__(self, dataset_dir: str | Path):
        self.dataset_dir = Path(dataset_dir)
        self.db: dict[str, sqlite3.Connection] = {}
        for name, filename in DATABASES.items():
            conn = sqlite3.connect(str(self.dataset_dir / filename))
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            self.db[name] = conn
        self.briefs: dict[str, dict[str, str]] = {}
        for path in (self.dataset_dir / "campaign_briefs").glob("*.md"):
            body = path.read_text(encoding="utf-8")
            match = re.search(r"campaign_\d+", body)
            if match:
                self.briefs[match.group()] = {"source_id": str(path.relative_to(self.dataset_dir)), "text": body}
        self._ad_cache: dict[str, dict[str, Any] | None] = {}

    def close(self) -> None:
        for conn in self.db.values():
            conn.close()

    def __enter__(self) -> "EvidenceStore":
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()

    def _rows(self, db: str, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        return [dict(r) for r in self.db[db].execute(sql, args)]

    def _ad(self, ad_id: str) -> dict[str, Any] | None:
        if ad_id not in self._ad_cache:
            self._ad_cache[ad_id] = _dict(
                self.db["ads"].execute("SELECT * FROM ads WHERE ad_id=?", (ad_id,)).fetchone()
            )
        return self._ad_cache[ad_id]

    def _snapshots(self, db: str, table: str, key: str, delivery_id: str, as_of: str) -> dict[str, dict[str, Any]]:
        """Select the latest *published* row for each event/metric."""
        rows = self._rows(
            db,
            f"SELECT * FROM {table} WHERE delivery_id=? AND reported_on<=? "
            "ORDER BY reported_on DESC, report_id DESC",
            (delivery_id, as_of),
        )
        latest: dict[str, dict[str, Any]] = {}
        for row in rows:
            latest.setdefault(row[key], row)
        return latest

    def _active_limit(self, scope_id: str, ad_id: str, as_of: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        versions = self._rows(
            "limits",
            "SELECT * FROM ad_limits WHERE scope_id=? AND ad_id=? AND reported_on<=? "
            "AND effective_on<=? ORDER BY effective_on DESC, reported_on DESC, limit_id DESC",
            (scope_id, ad_id, as_of, as_of),
        )
        return (versions[0] if versions else None), versions

    @staticmethod
    def _primary(outcome: dict[str, Any] | None, request: dict[str, Any], spend: float) -> dict[str, Any]:
        objective = request["objective"]
        count = None if outcome is None else outcome["count"]
        if count is None:
            return {
                "name": objective,
                "value": None,
                "unit": "USD" if objective != "max_confirmed_outcomes" else "count",
                "status": "pending" if outcome and outcome.get("settles_on") else "unavailable",
            }
        if objective == "cost_per_outcome":
            value = round(spend / count, 4) if count else None
            status = "confirmed" if count else "unavailable"
            unit = "USD"
        elif objective == "max_confirmed_outcomes":
            value, status, unit = count, "confirmed", "count"
        elif objective == "net_value":
            unit_value = _float(request.get("outcome_value_usd"))
            incentive = _float(request.get("incentive_cost_usd")) or 0.0
            value = round(count * (unit_value - incentive) - spend, 4) if unit_value is not None else None
            status, unit = ("confirmed" if value is not None else "unavailable"), "USD"
        else:
            value, status, unit = None, "unavailable", "unknown"
        return {"name": objective, "value": value, "unit": unit, "status": status}

    @staticmethod
    def _secondary(report: dict[str, Any] | None, request: dict[str, Any]) -> dict[str, Any]:
        operator = request["secondary_operator"]
        limit = _float(request["secondary_limit_pct"])
        if report is None:
            value, status = None, "unavailable"
        elif report["numerator"] is None:
            value, status = None, "pending" if report.get("settles_on") else "unavailable"
        elif not report["denominator"]:
            value, status = None, "unavailable"
        else:
            value = 100.0 * report["numerator"] / report["denominator"]
            status = "confirmed"
        meets = None
        if value is not None and limit is not None:
            if operator == "<=":
                meets = value <= limit + 1e-10
            elif operator == ">=":
                meets = value + 1e-10 >= limit
        return {
            "name": request["secondary_metric"],
            "value": round(value, 4) if value is not None else None,
            "unit": "percent",
            "status": status,
            "operator": operator,
            "limit": limit,
            "meets_limit": meets,
        }

    def _delivery_record(self, row: dict[str, Any], request: dict[str, Any], scope: dict[str, Any]) -> dict[str, Any]:
        as_of = request["as_of"]
        delivery_id = row["delivery_id"]
        outcomes = self._snapshots("outcomes", "outcome_reports", "event", delivery_id, as_of)
        secondaries = self._snapshots("secondary", "secondary_reports", "metric", delivery_id, as_of)
        active_limit, limit_history = self._active_limit(scope["scope_id"], row["ad_id"], as_of)
        segments = self._rows(
            "segments",
            "SELECT * FROM video_segment_metrics WHERE delivery_id=? AND reported_on<=? "
            "ORDER BY segment_start_ms,segment_end_ms",
            (delivery_id, as_of),
        )
        # An event label can also appear at a funnel stage. The credited result
        # must come from the explicit outcome stage, never a funnel count.
        credited = self._rows(
            "outcomes",
            "SELECT * FROM outcome_reports WHERE delivery_id=? AND event=? "
            "AND stage='outcome' AND reported_on<=? ORDER BY reported_on DESC, report_id DESC LIMIT 1",
            (delivery_id, request["success_event"], as_of),
        )
        outcome = credited[0] if credited else None
        secondary = secondaries.get(request["secondary_metric"])
        spend = float(row["spend_usd"])
        scope_cap = _float(scope.get("max_spend_usd"))
        ad_cap = _float(active_limit["max_spend_usd"]) if active_limit else None
        caps = [x for x in (scope_cap, ad_cap) if x is not None]
        effective_cap = min(caps) if caps else None
        source_ids = [scope["scope_id"], row["ad_id"], delivery_id]
        source_ids.extend(x["report_id"] for x in outcomes.values())
        if outcome:
            source_ids.append(outcome["report_id"])
        source_ids.extend(x["report_id"] for x in secondaries.values())
        source_ids.extend(x["limit_id"] for x in limit_history)
        source_ids.extend(x["segment_report_id"] for x in segments)
        return {
            "delivery": row,
            "ad": self._ad(row["ad_id"]),
            "scope_id": scope["scope_id"],
            "outcome_reports": outcomes,
            "secondary_reports": secondaries,
            "qualifying_outcome_report": outcome,
            "required_secondary_report": secondary,
            "qualifying_outcomes": outcome["count"] if outcome else None,
            "primary": self._primary(outcome, request, spend),
            "secondary": self._secondary(secondary, request),
            "active_ad_limit": active_limit,
            "ad_limit_history": limit_history,
            "effective_spend_cap_usd": effective_cap,
            "video_segments": segments,
            "source_ids": list(dict.fromkeys(source_ids)),
        }

    def _comparisons(self, delivery_ids: list[str], as_of: str) -> list[dict[str, Any]]:
        if not delivery_ids:
            return []
        placeholders = ",".join("?" for _ in delivery_ids)
        linked = self._rows(
            "ab",
            f"SELECT DISTINCT comparison_id FROM ab_tests WHERE delivery_id IN ({placeholders}) AND reported_on<=?",
            (*delivery_ids, as_of),
        )
        comparisons = []
        for item in linked:
            records = self._rows(
                "ab",
                "SELECT * FROM ab_tests WHERE comparison_id=? AND reported_on<=? "
                "ORDER BY arm_id,delivery_id",
                (item["comparison_id"], as_of),
            )
            arms: dict[str, list[dict[str, Any]]] = {}
            for rec in records:
                arms.setdefault(rec["arm_id"], []).append(rec)
            comparisons.append({"comparison_id": item["comparison_id"], "arms": arms, "records": records})
        return comparisons

    def _peers(self, request: dict[str, Any]) -> list[dict[str, Any]]:
        """Peer ads are idea/benchmark evidence, never eligible allocations."""
        peer_ads = self._rows(
            "ads", "SELECT * FROM ads WHERE campaign_id=? AND ad_source='peer' ORDER BY ad_id",
            (request["campaign_id"],),
        )
        peers = []
        for ad in peer_ads:
            deliveries = self._rows(
                "delivery",
                "SELECT * FROM delivery_report WHERE ad_id=? AND delivery_date<=? ORDER BY delivery_date,delivery_id",
                (ad["ad_id"], request["as_of"]),
            )
            for delivery in deliveries:
                peers.append({
                    "ad": ad,
                    "delivery": delivery,
                    "scope": _dict(self.db["scopes"].execute(
                        "SELECT * FROM case_scopes WHERE scope_id=?", (delivery["scope_id"],)
                    ).fetchone()),
                    "outcome_reports": self._snapshots(
                        "outcomes", "outcome_reports", "event", delivery["delivery_id"], request["as_of"]
                    ),
                    "secondary_reports": self._snapshots(
                        "secondary", "secondary_reports", "metric", delivery["delivery_id"], request["as_of"]
                    ),
                })
        return peers

    def load_case(self, request: dict[str, Any]) -> dict[str, Any]:
        """Return one structured, cutoff-correct case dossier.

        The returned dictionaries preserve source IDs and all visible funnel
        snapshots. ``candidates`` is flat (one record per historical delivery),
        while ``scopes`` groups those records by current buyable placement.
        """
        scopes = self._rows(
            "scopes", "SELECT * FROM case_scopes WHERE case_id=? ORDER BY scope_id", (request["case_id"],)
        )
        grouped = []
        candidates = []
        delivery_ids = []
        for scope in scopes:
            rows = self._rows(
                "delivery",
                "SELECT * FROM delivery_report WHERE scope_id=? AND delivery_date<=? "
                "ORDER BY delivery_date,delivery_id",
                (scope["scope_id"], request["as_of"]),
            )
            deliveries = [self._delivery_record(r, request, scope) for r in rows]
            candidates.extend(deliveries)
            delivery_ids.extend(r["delivery_id"] for r in rows)
            grouped.append({"scope": scope, "deliveries": deliveries})
        return {
            "request": request,
            "brief": self.briefs.get(request["campaign_id"]),
            "scopes": grouped,
            "candidates": candidates,
            "comparisons": self._comparisons(delivery_ids, request["as_of"]),
            "peers": self._peers(request),
        }


def load_case(request: dict[str, Any], dataset_dir: str | Path) -> dict[str, Any]:
    """Convenience wrapper for a single case; reuse EvidenceStore for a run."""
    with EvidenceStore(dataset_dir) as store:
        return store.load_case(request)
