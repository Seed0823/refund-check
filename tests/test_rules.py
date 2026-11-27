from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from app.config import Settings
from app.db import get_connection, init_db
from app.importer import import_orders_file
from app.logistics.base import TraceNode, TraceResult
from app.rules import (
    ANOMALY_TAGS,
    REDIRECT_KEYWORDS,
    RETURN_TO_BUYER_KEYWORDS,
    classify_severity_label,
    evaluate_refund,
)
from app.service import run_screening

FIXED_NOW = datetime(2026, 1, 20, 12, 0, 0)


def _make_settings(**overrides) -> Settings:
    base = Settings(
        return_cities=["杭州市"],
        return_districts=["余杭区"],
        no_trace_hours=48.0,
        logistics_provider="mock",
    )
    for k, v in overrides.items():
        setattr(base, k, v)
    return base


def _make_order(**overrides) -> dict:
    order = {
        "refund_id": "1900000000000000001",
        "tid": "3800000000000000001",
        "has_good_return": "是",
        "company_name": "中通快递",
        "sid": "ZT10001",
        "sid_filled_at": "2026-01-17 10:00:00",
        "attribute": "",
        "is_fast_refund": 0,
    }
    order.update(overrides)
    return order


# =====================================================================
# 1. 仅退款 / 未发货跳过（正反用例）
# =====================================================================
def test_only_refund_positive_skipped() -> None:
    order = _make_order(has_good_return="否", sid="ZT10001")
    res = evaluate_refund(order, trace=None, sid_order_count=1, settings=_make_settings(), now=FIXED_NOW)
    assert res.trace_status == "SKIPPED"
    assert res.risk_tags == []


def test_only_refund_negative_return_goods_evaluated() -> None:
    order = _make_order(has_good_return="是", sid="ZT10001", sid_filled_at="2026-01-17 10:00:00")
    trace = TraceResult(sid="ZT10001", company_name="中通快递", status="NO_TRACE", traces=[])
    res = evaluate_refund(order, trace=trace, sid_order_count=1, settings=_make_settings(), now=FIXED_NOW)
    assert res.trace_status != "SKIPPED"
    assert "NO_TRACE" in res.risk_tags


def test_empty_sid_positive_skipped_vs_filled_sid_evaluated() -> None:
    res_skip = evaluate_refund(_make_order(sid=""), trace=None, sid_order_count=0, settings=_make_settings(), now=FIXED_NOW)
    assert res_skip.trace_status == "SKIPPED"
    assert res_skip.risk_tags == []


# =====================================================================
# 2. 无轨迹 NO_TRACE（超48h正例 / 未超48h反例 / 缺填单时间反例 / 有轨迹反例）
# =====================================================================
def test_no_trace_positive_over_48h() -> None:
    # 距 FIXED_NOW 48小时30分钟 > 48h -> 命中 NO_TRACE
    order = _make_order(sid_filled_at="2026-01-18 11:30:00")
    trace = TraceResult(sid="ZT10001", company_name="中通快递", status="NO_TRACE", traces=[])
    res = evaluate_refund(order, trace=trace, sid_order_count=1, settings=_make_settings(), now=FIXED_NOW)
    assert res.trace_status == "NO_TRACE"
    assert res.risk_tags == ["NO_TRACE"]
    assert classify_severity_label(res.risk_tags) == "疑似异常"


@pytest.mark.parametrize(
    "filled_at",
    [
        "2026-01-18 12:00:00",  # 恰好 48.0h 边界，不超阈值
        "2026-01-19 18:00:00",  # 仅 18h，未超 48h
    ],
)
def test_no_trace_negative_within_48h(filled_at: str) -> None:
    order = _make_order(sid_filled_at=filled_at)
    trace = TraceResult(sid="ZT10001", company_name="中通快递", status="NO_TRACE", traces=[])
    res = evaluate_refund(order, trace=trace, sid_order_count=1, settings=_make_settings(), now=FIXED_NOW)
    assert res.trace_status == "WAIT_TRACE"
    assert res.risk_tags == []


@pytest.mark.parametrize("bad_time", ["", "   ", "无法解析的时间文本"])
def test_no_trace_negative_missing_or_invalid_filled_time(bad_time: str) -> None:
    # 缺失填单时间或格式错误，必须标无法核验，绝不能判异常
    order = _make_order(sid_filled_at=bad_time)
    trace = TraceResult(sid="ZT10001", company_name="中通快递", status="NO_TRACE", traces=[])
    res = evaluate_refund(order, trace=trace, sid_order_count=1, settings=_make_settings(), now=FIXED_NOW)
    assert res.trace_status == "UNVERIFIABLE_TIME"
    assert "NO_TRACE" not in res.risk_tags


def test_no_trace_negative_when_in_transit_has_trace() -> None:
    # 即使已超 72h，只要已有揽收在途轨迹，不命中 NO_TRACE
    order = _make_order(sid_filled_at="2026-01-17 08:00:00")
    trace = TraceResult(
        sid="ZT10001",
        company_name="中通快递",
        status="OK",
        is_signed=False,
        traces=[TraceNode("2026-01-18 09:00:00", "【广州市白云区】快件已揽收")],
    )
    res = evaluate_refund(order, trace=trace, sid_order_count=1, settings=_make_settings(), now=FIXED_NOW)
    assert res.trace_status == "OK"
    assert res.risk_tags == []


# =====================================================================
# 3. 签收一致 & 签收城市不符 SIGNED_MISMATCH（正反用例）
# =====================================================================
def test_signed_mismatch_positive_wrong_city() -> None:
    settings = _make_settings(return_cities=["杭州市", "广州市"], return_districts=[])
    trace = TraceResult(
        sid="YD001",
        company_name="韵达快递",
        status="OK",
        is_signed=True,
        signed_city="上海市",
        signed_district="浦东新区",
        traces=[TraceNode("2026-01-19 10:00:00", "【上海市浦东新区】已签收")],
    )
    res = evaluate_refund(_make_order(), trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert res.risk_tags == ["SIGNED_MISMATCH"]
    assert classify_severity_label(res.risk_tags) == "疑似异常"


@pytest.mark.parametrize("signed_city", ["杭州市", "杭州", "广州市", "广州"])
def test_signed_consistent_negative_matching_return_cities(signed_city: str) -> None:
    settings = _make_settings(return_cities=["杭州", "广州市"], return_districts=[])
    trace = TraceResult(
        sid="YD002",
        company_name="韵达快递",
        status="OK",
        is_signed=True,
        signed_city=signed_city,
        signed_district="余杭区",
        traces=[TraceNode("2026-01-19 10:00:00", f"【{signed_city}】已签收")],
    )
    res = evaluate_refund(_make_order(), trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert res.risk_tags == []


def test_signed_mismatch_negative_when_not_signed_yet() -> None:
    # 在途经过异地分拨中心但未签收，不应误判签收城市不符
    settings = _make_settings(return_cities=["杭州市"], return_districts=[])
    trace = TraceResult(
        sid="YD003",
        company_name="韵达快递",
        status="OK",
        is_signed=False,
        signed_city="上海市",
        traces=[TraceNode("2026-01-19 10:00:00", "快件到达【上海市转运中心】")],
    )
    res = evaluate_refund(_make_order(), trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert "SIGNED_MISMATCH" not in res.risk_tags


# =====================================================================
# 4. 同城不同区只提醒 SIGNED_DISTRICT_REVIEW（正反用例）
# =====================================================================
def test_same_city_different_district_positive_review_only() -> None:
    settings = _make_settings(return_cities=["杭州市"], return_districts=["余杭区"])
    trace = TraceResult(
        sid="ZT003",
        company_name="中通快递",
        status="OK",
        is_signed=True,
        signed_city="杭州市",
        signed_district="萧山区",
        traces=[TraceNode("2026-01-19 10:00:00", "【杭州市萧山区】快件已签收")],
    )
    res = evaluate_refund(_make_order(), trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert res.risk_tags == ["SIGNED_DISTRICT_REVIEW"]
    # 仅转人工核对，绝不归入定性疑似异常集合
    assert not (set(res.risk_tags) & ANOMALY_TAGS)
    assert classify_severity_label(res.risk_tags) == "待人工核对(同城跨区)"


def test_same_city_same_district_negative_clean() -> None:
    settings = _make_settings(return_cities=["杭州市"], return_districts=["余杭区"])
    trace = TraceResult(
        sid="ZT004",
        company_name="中通快递",
        status="OK",
        is_signed=True,
        signed_city="杭州市",
        signed_district="余杭",
        traces=[TraceNode("2026-01-19 10:00:00", "【杭州市余杭区】快件已签收")],
    )
    res = evaluate_refund(_make_order(), trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert res.risk_tags == []


# =====================================================================
# 5. 改址关键词 REDIRECTED（全关键词正例 + 正常轨迹反例）
# =====================================================================
@pytest.mark.parametrize("kw", REDIRECT_KEYWORDS)
def test_redirect_keywords_positive(kw: str) -> None:
    settings = _make_settings(return_cities=["杭州市"], return_districts=[])
    trace = TraceResult(
        sid="ST001",
        company_name="申通快递",
        status="OK",
        is_signed=True,
        signed_city="杭州市",
        traces=[TraceNode("2026-01-19 08:00:00", f"快件处理中：客户发起{kw}申请并通过")],
    )
    res = evaluate_refund(_make_order(), trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert res.risk_tags == ["REDIRECTED"]
    assert classify_severity_label(res.risk_tags) == "疑似异常"


def test_redirect_keywords_negative_normal_delivery() -> None:
    settings = _make_settings(return_cities=["杭州市"], return_districts=[])
    trace = TraceResult(
        sid="ST002",
        company_name="申通快递",
        status="OK",
        is_signed=True,
        signed_city="杭州市",
        traces=[
            TraceNode("2026-01-19 14:00:00", "【杭州市余杭区】已签收，派送至收货地址门卫"),
            TraceNode("2026-01-19 09:00:00", "派件员正在派送途中，请保持电话畅通"),
        ],
    )
    res = evaluate_refund(_make_order(), trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert "REDIRECTED" not in res.risk_tags


# =====================================================================
# 6. 退回妥投 RETURNED_TO_BUYER（全关键词正例 + 正常退货仓签收反例）
# =====================================================================
@pytest.mark.parametrize("kw", RETURN_TO_BUYER_KEYWORDS)
def test_returned_to_buyer_keywords_positive(kw: str) -> None:
    settings = _make_settings(return_cities=["杭州市"], return_districts=[])
    # 即使买家与商家同在杭州市，命中退回关键词也必须独立打出高风险标签
    trace = TraceResult(
        sid="YT001",
        company_name="圆通速递",
        status="OK",
        is_signed=True,
        signed_city="杭州市",
        traces=[TraceNode("2026-01-19 15:00:00", f"异常件处理结果：快件已{kw}")],
    )
    res = evaluate_refund(_make_order(), trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert res.risk_tags == ["RETURNED_TO_BUYER"]
    assert classify_severity_label(res.risk_tags) == "高风险疑似异常"


def test_returned_to_buyer_negative_warehouse_return_sign() -> None:
    settings = _make_settings(return_cities=["杭州市"], return_districts=[])
    trace = TraceResult(
        sid="YT002",
        company_name="圆通速递",
        status="OK",
        is_signed=True,
        signed_city="杭州市",
        traces=[TraceNode("2026-01-19 15:00:00", "【杭州市余杭区】电商退货仓已签收")],
    )
    res = evaluate_refund(_make_order(), trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert "RETURNED_TO_BUYER" not in res.risk_tags
    assert res.risk_tags == []


# =====================================================================
# 7. 一号多单 DUPLICATE_SID（多单共用正例 + 单笔独立单号反例）
# =====================================================================
def test_duplicate_sid_positive_shared_tracking_number() -> None:
    settings = _make_settings(return_cities=["杭州市"], return_districts=[])
    trace = TraceResult(
        sid="JT660005",
        company_name="极兔速递",
        status="OK",
        is_signed=True,
        signed_city="杭州市",
        traces=[TraceNode("2026-01-19 10:00:00", "【杭州市余杭区】已签收")],
    )
    res = evaluate_refund(_make_order(sid="JT660005"), trace=trace, sid_order_count=3, settings=settings, now=FIXED_NOW)
    assert res.risk_tags == ["DUPLICATE_SID"]
    # 禁止单独作为定性异常依据
    assert not (set(res.risk_tags) & ANOMALY_TAGS)
    assert classify_severity_label(res.risk_tags) == "低优提醒(合包核对)"


def test_duplicate_sid_negative_unique_tracking_number() -> None:
    settings = _make_settings(return_cities=["杭州市"], return_districts=[])
    trace = TraceResult(
        sid="JT660009",
        company_name="极兔速递",
        status="OK",
        is_signed=True,
        signed_city="杭州市",
        traces=[TraceNode("2026-01-19 10:00:00", "【杭州市余杭区】已签收")],
    )
    res = evaluate_refund(_make_order(sid="JT660009"), trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert "DUPLICATE_SID" not in res.risk_tags
    assert res.risk_tags == []


# =====================================================================
# 8. 极速退款分组 is_fast_refund（正反用例 + 流水线隔离验证）
# =====================================================================
def test_fast_refund_positive_grouped_separately() -> None:
    settings = _make_settings(return_cities=["杭州市"], return_districts=[])
    # 即使轨迹在异地签收，极速退款单也不混入普通单 risk_tags，而是标记 is_fast_refund=True 单独分组
    order = _make_order(attribute="bizType:100;newAutoRefund:1;")
    trace = TraceResult(
        sid="SF001",
        company_name="顺丰速运",
        status="OK",
        is_signed=True,
        signed_city="北京市",
        traces=[TraceNode("2026-01-19 10:00:00", "【北京市朝阳区】已签收")],
    )
    res = evaluate_refund(order, trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert res.is_fast_refund is True
    assert res.risk_tags == []


def test_fast_refund_negative_normal_order_judged_normally() -> None:
    settings = _make_settings(return_cities=["杭州市"], return_districts=[])
    order = _make_order(attribute="bizType:100;")
    trace = TraceResult(
        sid="SF002",
        company_name="顺丰速运",
        status="OK",
        is_signed=True,
        signed_city="北京市",
        traces=[TraceNode("2026-01-19 10:00:00", "【北京市朝阳区】已签收")],
    )
    res = evaluate_refund(order, trace=trace, sid_order_count=1, settings=settings, now=FIXED_NOW)
    assert res.is_fast_refund is False
    assert res.risk_tags == ["SIGNED_MISMATCH"]


# =====================================================================
# 9. 接口失败/未知快递保护 & Demo 端到端回归
# =====================================================================
def test_query_failed_and_unknown_never_flagged_as_no_trace() -> None:
    for st in ("QUERY_FAILED", "UNKNOWN", "UNKNOWN_NEED_PHONE", "CAP_REACHED"):
        tr = TraceResult(sid="ZT999", company_name="未知速递", status=st)
        res = evaluate_refund(_make_order(), trace=tr, sid_order_count=1, settings=_make_settings(), now=FIXED_NOW)
        assert res.trace_status == st
        assert res.risk_tags == []


def test_demo_sample_pipeline_end_to_end(tmp_path: Path) -> None:
    db_path = tmp_path / "test_refund.db"
    init_db(db_path)
    settings = Settings(
        db_path=db_path,
        output_dir=tmp_path / "output",
        return_cities=["杭州市"],
        return_districts=[],
        no_trace_hours=48.0,
        logistics_provider="mock",
    )
    sample_csv = settings.project_root / "data" / "sample_orders.csv"

    with get_connection(db_path) as conn:
        report1 = import_orders_file(sample_csv, conn, now=FIXED_NOW)
        assert report1.total_rows == 7
        assert report1.inserted_count == 7

        summary1 = run_screening(conn, settings, now=FIXED_NOW)
        assert summary1.flagged_total == 5
        assert summary1.tag_counts == {
            "NO_TRACE": 1,
            "REDIRECTED": 1,
            "SIGNED_MISMATCH": 1,
            "DUPLICATE_SID": 2,
        }
        assert summary1.api_query_count == 5
        assert summary1.cache_hit_count == 1
