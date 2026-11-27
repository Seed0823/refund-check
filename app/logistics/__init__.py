from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from app.config import Settings
from app.db import (
    get_cached_logistics,
    get_daily_usage,
    increment_daily_usage,
    save_cached_logistics,
)
from app.logistics.base import LogisticsProvider, TraceResult
from app.logistics.kuaidi100 import Kuaidi100Provider
from app.logistics.mock import MockLogisticsProvider

logger = logging.getLogger(__name__)


def build_provider(settings: Settings) -> LogisticsProvider:
    if settings.logistics_provider == "mock":
        return MockLogisticsProvider()
    if settings.logistics_provider == "kuaidi100":
        return Kuaidi100Provider(
            key=settings.kuaidi100_key,
            customer=settings.kuaidi100_customer,
        )
    raise ValueError(
        f"不支持的物流提供方配置: LOGISTICS_PROVIDER={settings.logistics_provider!r}（可选 mock / kuaidi100）"
    )


class LogisticsService:
    """统一物流查询调度：先查 SQLite 24h 缓存 -> 检查每日调用上限 -> 调用 Provider -> 写缓存留证。"""

    def __init__(self, settings: Settings, provider: LogisticsProvider | None = None) -> None:
        self.settings = settings
        self.provider = provider or build_provider(settings)
        self._mock_fallback = MockLogisticsProvider()

    def query_with_cache(
        self,
        conn: sqlite3.Connection,
        sid: str,
        company_name: str,
        receiver_phone_tail: str = "",
        now: datetime | None = None,
    ) -> TraceResult:
        current = now or datetime.now()

        # 1. 优先命中缓存（同一退货单号多单共用或重复筛查不重复请求）
        cached = get_cached_logistics(
            conn,
            sid=sid,
            ttl_hours=self.settings.logistics_cache_ttl_hours,
            now=current,
        )
        if cached is not None:
            return TraceResult(
                sid=sid,
                company_name=cached["company_name"] or company_name,
                carrier_code=cached["carrier_code"],
                status=cached["trace_status"],
                is_signed=bool(cached["is_signed"]),
                signed_city=cached["signed_city"],
                signed_district=cached["signed_district"],
                traces=TraceResult.traces_from_json(cached["traces_json"]),
                raw_json=cached["raw_json"],
                from_cache=True,
            )

        # 2. 若为内置虚构样本单号（MOCK_ 前缀），即使在 kuaidi100 模式下也走本地 Mock，防误烧真实额度
        if sid.upper().startswith("MOCK_"):
            res = self._mock_fallback.query(
                sid=sid,
                company_name=company_name,
                receiver_phone_tail=receiver_phone_tail,
            )
            if res.status in ("OK", "NO_TRACE"):
                save_cached_logistics(
                    conn,
                    sid=sid,
                    company_name=company_name,
                    carrier_code=res.carrier_code,
                    trace_status=res.status,
                    is_signed=res.is_signed,
                    signed_city=res.signed_city,
                    signed_district=res.signed_district,
                    traces_json=res.traces_to_json(),
                    raw_json=res.raw_json,
                    now=current,
                )
            return res

        # 3. 检查每日查询额度上限
        stat_date = current.strftime("%Y-%m-%d")
        used_today = get_daily_usage(conn, stat_date)
        if used_today >= self.settings.logistics_daily_cap:
            msg = f"已达当日物流查询上限 ({used_today}/{self.settings.logistics_daily_cap})，暂停外呼查询"
            logger.warning(msg)
            return TraceResult(
                sid=sid,
                company_name=company_name,
                status="CAP_REACHED",
                raw_json='{"error":"DAILY_CAP_REACHED"}',
                error_msg=msg,
            )

        # 3. 调用底层物流提供方
        res = self.provider.query(
            sid=sid,
            company_name=company_name,
            receiver_phone_tail=receiver_phone_tail,
        )

        # 仅当实际发起接口查询时计入当日额度（未知快递或缺少尾号前置拦截不扣额度）
        if res.status not in ("UNKNOWN", "UNKNOWN_NEED_PHONE"):
            increment_daily_usage(conn, stat_date, 1)

        # 4. 有效查询结果写入缓存留证（查询失败不缓存，以便后续重试）
        if res.status in ("OK", "NO_TRACE"):
            save_cached_logistics(
                conn,
                sid=sid,
                company_name=company_name,
                carrier_code=res.carrier_code,
                trace_status=res.status,
                is_signed=res.is_signed,
                signed_city=res.signed_city,
                signed_district=res.signed_district,
                traces_json=res.traces_to_json(),
                raw_json=res.raw_json,
                now=current,
            )

        return res
