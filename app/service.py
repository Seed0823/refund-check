from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.config import Settings
from app.db import count_orders_by_sid, fetch_all_refunds, update_refund_evaluation
from app.logistics import LogisticsService
from app.logistics.base import LogisticsProvider
from app.rules import (
    ANOMALY_TAGS,
    UNVERIFIABLE_STATUSES,
    evaluate_refund,
)


@dataclass
class ScanSummary:
    total_orders: int = 0
    skipped_count: int = 0
    fast_refund_count: int = 0
    api_query_count: int = 0
    cache_hit_count: int = 0
    unverifiable_count: int = 0
    suspicious_anomaly_count: int = 0
    reminder_only_count: int = 0
    unnotified_flagged_count: int = 0
    tag_counts: dict[str, int] = field(default_factory=dict)
    flagged_orders: list[dict[str, Any]] = field(default_factory=list)
    fast_refund_orders: list[dict[str, Any]] = field(default_factory=list)
    unverifiable_orders: list[dict[str, Any]] = field(default_factory=list)

    @property
    def flagged_total(self) -> int:
        return len(self.flagged_orders)


def run_screening(
    conn: sqlite3.Connection,
    settings: Settings,
    provider: LogisticsProvider | None = None,
    now: datetime | None = None,
) -> ScanSummary:
    """对库内订单执行物流查询、缓存复用、规则判定与结果落库。"""
    current = now or datetime.now()
    logistics_svc = LogisticsService(settings=settings, provider=provider)

    orders = fetch_all_refunds(conn)
    sid_counts = count_orders_by_sid(conn)

    api_queries = 0
    cache_hits = 0

    for order in orders:
        has_return = str(order.get("has_good_return") or "").strip()
        sid = str(order.get("sid") or "").strip()

        trace = None
        if has_return != "否" and sid:
            trace = logistics_svc.query_with_cache(
                conn=conn,
                sid=sid,
                company_name=str(order.get("company_name") or ""),
                receiver_phone_tail=str(order.get("receiver_phone_tail") or ""),
                now=current,
            )
            if trace.from_cache:
                cache_hits += 1
            elif trace.status not in ("UNKNOWN", "UNKNOWN_NEED_PHONE", "CAP_REACHED"):
                api_queries += 1

        eval_res = evaluate_refund(
            order=order,
            trace=trace,
            sid_order_count=sid_counts.get(sid, 0) if sid else 0,
            settings=settings,
            now=current,
        )

        update_refund_evaluation(
            conn=conn,
            refund_id=order["refund_id"],
            trace_status=eval_res.trace_status,
            signed_city=eval_res.signed_city,
            signed_district=eval_res.signed_district,
            trace_json=trace.raw_json if trace is not None else "",
            risk_tags=eval_res.risk_tags,
            is_fast_refund=eval_res.is_fast_refund,
            verify_note=eval_res.verify_note,
            now=current,
        )

    conn.commit()

    # 重新读取最新状态并组装统计摘要
    refreshed = fetch_all_refunds(conn)
    summary = ScanSummary(
        total_orders=len(refreshed),
        api_query_count=api_queries,
        cache_hit_count=cache_hits,
    )

    for item in refreshed:
        if item.get("trace_status") == "SKIPPED":
            summary.skipped_count += 1
            continue

        if item.get("is_fast_refund"):
            summary.fast_refund_count += 1
            summary.fast_refund_orders.append(item)
            continue

        if item.get("trace_status") in UNVERIFIABLE_STATUSES:
            summary.unverifiable_count += 1
            summary.unverifiable_orders.append(item)

        tags: list[str] = item.get("risk_tags_list", [])
        if tags:
            summary.flagged_orders.append(item)
            if not item.get("notified_at"):
                summary.unnotified_flagged_count += 1
            if set(tags) & ANOMALY_TAGS:
                summary.suspicious_anomaly_count += 1
            else:
                summary.reminder_only_count += 1
            for t in tags:
                summary.tag_counts[t] = summary.tag_counts.get(t, 0) + 1

    return summary
