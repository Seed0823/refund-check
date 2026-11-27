from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.config import Settings
from app.importer import is_fast_refund_attribute
from app.logistics.base import TraceResult

REDIRECT_KEYWORDS: tuple[str, ...] = (
    "改址",
    "转寄",
    "地址变更",
    "更改地址",
    "改派",
)

RETURN_TO_BUYER_KEYWORDS: tuple[str, ...] = (
    "退回妥投",
    "拒收退回",
    "退回签收",
    "原路退回",
    "退件签收",
)

RISK_TAG_META: dict[str, dict[str, Any]] = {
    "RETURNED_TO_BUYER": {
        "label": "疑似异常：退回寄件方签收",
        "level": "HIGH",
        "is_anomaly": True,
    },
    "NO_TRACE": {
        "label": "疑似异常：超时无揽收轨迹",
        "level": "HIGH",
        "is_anomaly": True,
    },
    "SIGNED_MISMATCH": {
        "label": "疑似异常：签收城市不符",
        "level": "HIGH",
        "is_anomaly": True,
    },
    "REDIRECTED": {
        "label": "疑似异常：中途改址/转寄",
        "level": "HIGH",
        "is_anomaly": True,
    },
    "SIGNED_DISTRICT_REVIEW": {
        "label": "待人工核对：同城不同区签收",
        "level": "REVIEW",
        "is_anomaly": False,
    },
    "DUPLICATE_SID": {
        "label": "低优提醒：一号多单(常见合包)",
        "level": "LOW",
        "is_anomaly": False,
    },
}

ANOMALY_TAGS: frozenset[str] = frozenset(
    tag for tag, meta in RISK_TAG_META.items() if meta["is_anomaly"]
)
REMINDER_TAGS: frozenset[str] = frozenset(
    tag for tag, meta in RISK_TAG_META.items() if not meta["is_anomaly"]
)

UNVERIFIABLE_STATUSES: frozenset[str] = frozenset(
    {
        "UNKNOWN",
        "UNKNOWN_NEED_PHONE",
        "UNVERIFIABLE_TIME",
        "UNVERIFIABLE_LOCATION",
        "QUERY_FAILED",
        "CAP_REACHED",
    }
)

DATETIME_FORMATS: tuple[str, ...] = (
    "%Y-%m-%d %H:%M:%S",
    "%Y/%m/%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
    "%Y/%m/%d %H:%M",
    "%Y-%m-%dT%H:%M:%S",
    "%Y-%m-%d",
    "%Y/%m/%d",
)

CITY_DIST_RE = re.compile(
    r"(?:[一-龥]{2,8}(?:省|自治区|特别行政区))?([一-龥]{2,6}市)([一-龥]{2,7}(?:区|县|市))?"
)


@dataclass
class RuleEvaluation:
    trace_status: str
    signed_city: str = ""
    signed_district: str = ""
    risk_tags: list[str] = field(default_factory=list)
    is_fast_refund: bool = False
    verify_note: str = ""


def parse_order_datetime(raw: str) -> datetime | None:
    s = (raw or "").strip()
    if not s:
        return None
    # 去掉可能存在的毫秒后缀
    if "." in s:
        s = s.split(".", 1)[0]
    for fmt in DATETIME_FORMATS:
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def normalize_city(name: str) -> str:
    s = (name or "").strip()
    if len(s) > 2 and s.endswith("市"):
        return s[:-1]
    return s


def normalize_district(name: str) -> str:
    s = (name or "").strip()
    if len(s) > 2 and s.endswith(("区", "县", "市")):
        return s[:-1]
    return s


def extract_city_district_from_text(text: str) -> tuple[str, str]:
    if not text:
        return "", ""
    m = CITY_DIST_RE.search(text)
    if not m:
        return "", ""
    return m.group(1) or "", m.group(2) or ""


def format_tag_labels(tags: list[str]) -> str:
    return "；".join(RISK_TAG_META.get(t, {}).get("label", t) for t in tags)


def classify_severity_label(tags: list[str]) -> str:
    """区分疑似异常与低优提醒，严禁将 DUPLICATE_SID 单独定性为异常。"""
    if not tags:
        return "正常"
    if "RETURNED_TO_BUYER" in tags:
        return "高风险疑似异常"
    if set(tags) & ANOMALY_TAGS:
        return "疑似异常"
    if "SIGNED_DISTRICT_REVIEW" in tags:
        return "待人工核对(同城跨区)"
    if "DUPLICATE_SID" in tags:
        return "低优提醒(合包核对)"
    return "待人工核对"


def evaluate_refund(
    order: dict[str, Any],
    trace: TraceResult | None,
    sid_order_count: int,
    settings: Settings,
    now: datetime,
) -> RuleEvaluation:
    """核心规则判定纯函数：输入订单、物流轨迹、同单号订单数、阈值配置和基准时间。"""
    attr = str(order.get("attribute") or "")
    is_fast = bool(order.get("is_fast_refund")) or is_fast_refund_attribute(attr)

    # 1. 仅退款 / 未发货退款：跳过
    if str(order.get("has_good_return") or "").strip() == "否":
        return RuleEvaluation(
            trace_status="SKIPPED",
            is_fast_refund=is_fast,
            verify_note="仅退款/未发货退款，跳过物流核验",
        )

    # 2. 未填写退货物流单号：跳过
    sid = str(order.get("sid") or "").strip()
    if not sid:
        return RuleEvaluation(
            trace_status="SKIPPED",
            is_fast_refund=is_fast,
            verify_note="未填退货物流单号，跳过物流核验",
        )

    if trace is None:
        return RuleEvaluation(
            trace_status="PENDING",
            is_fast_refund=is_fast,
            verify_note="尚未执行物流查询",
        )

    # 解析签收省市区（优先取结构化字段，缺失时从最新轨迹文本兜底提取）
    signed_city = trace.signed_city.strip()
    signed_district = trace.signed_district.strip()
    if trace.is_signed and not signed_city and trace.traces:
        for node in trace.traces:
            c, d = extract_city_district_from_text(node.area_name or node.context)
            if c:
                signed_city, signed_district = c, d
                break

    # 3. 极速退款单：单独分组输出，不与普通单混在一起判定
    if is_fast:
        return RuleEvaluation(
            trace_status=trace.status,
            signed_city=signed_city,
            signed_district=signed_district,
            risk_tags=[],
            is_fast_refund=True,
            verify_note="极速退款单：单独分组输出核对，不与普通单混判",
        )

    # 4. 物流前置无法核验 / 查询失败保护（严禁把失败或未知快递误判为无轨迹）
    if trace.status == "UNKNOWN":
        return RuleEvaluation(
            trace_status="UNKNOWN",
            verify_note=trace.error_msg or "无法核验：物流公司未识别映射编码",
        )
    if trace.status == "UNKNOWN_NEED_PHONE":
        return RuleEvaluation(
            trace_status="UNKNOWN_NEED_PHONE",
            verify_note="无法核验转人工：顺丰等快递缺少手机号后四位",
        )
    if trace.status == "QUERY_FAILED":
        return RuleEvaluation(
            trace_status="QUERY_FAILED",
            verify_note=f"查询失败待重试：{trace.error_msg or '物流接口请求异常'}",
        )
    if trace.status == "CAP_REACHED":
        return RuleEvaluation(
            trace_status="CAP_REACHED",
            verify_note="已触发当日物流查询上限，待次日重试",
        )

    tags: list[str] = []
    notes: list[str] = []

    # 5. 无轨迹判定（NO_TRACE）
    if trace.status == "NO_TRACE" or len(trace.traces) == 0:
        filled_dt = parse_order_datetime(str(order.get("sid_filled_at") or ""))
        if filled_dt is None:
            # 缺失填单时间或解析失败：标“无法核验”，绝不因时间缺失判异常
            trace_status = "UNVERIFIABLE_TIME"
            notes.append("无法核验：缺少买家填单时间或时间格式无法解析")
        else:
            elapsed_hours = (now - filled_dt).total_seconds() / 3600.0
            if elapsed_hours > settings.no_trace_hours:
                trace_status = "NO_TRACE"
                tags.append("NO_TRACE")
                notes.append(f"填单已超 {elapsed_hours:.1f} 小时（阈值 {settings.no_trace_hours:g}h）仍无揽收轨迹")
            else:
                trace_status = "WAIT_TRACE"
                notes.append(f"填单仅 {elapsed_hours:.1f} 小时（未满 {settings.no_trace_hours:g}h），暂不判疑似异常")
    else:
        # 6. 有轨迹文本规则判定
        trace_status = "OK"
        full_text = "\n".join(node.context for node in trace.traces)

        # 6a. 退回妥投/原路退回（独立高风险标签）
        matched_ret = [kw for kw in RETURN_TO_BUYER_KEYWORDS if kw in full_text]
        if matched_ret:
            tags.append("RETURNED_TO_BUYER")
            notes.append(f"轨迹命中退回关键词：{','.join(matched_ret)}")

        # 6b. 中途改址/转寄
        matched_redir = [kw for kw in REDIRECT_KEYWORDS if kw in full_text]
        if matched_redir:
            tags.append("REDIRECTED")
            notes.append(f"轨迹命中改址关键词：{','.join(matched_redir)}")

        # 6c. 签收城市/区县比对
        if trace.is_signed:
            if not signed_city:
                trace_status = "UNVERIFIABLE_LOCATION"
                notes.append("已签收但轨迹未能解析出签收城市，请人工核对")
            elif settings.return_cities:
                norm_signed_city = normalize_city(signed_city)
                allowed_cities = {normalize_city(c) for c in settings.return_cities if c}
                if norm_signed_city not in allowed_cities:
                    tags.append("SIGNED_MISMATCH")
                    notes.append(
                        f"签收城市({signed_city})与退货配置城市({'/'.join(settings.return_cities)})不符"
                    )
                elif signed_district and settings.return_districts:
                    norm_signed_dist = normalize_district(signed_district)
                    allowed_dists = {normalize_district(d) for d in settings.return_districts if d}
                    if norm_signed_dist not in allowed_dists:
                        tags.append("SIGNED_DISTRICT_REVIEW")
                        notes.append(
                            f"同城({signed_city})但签收区县({signed_district})与配置区县({'/'.join(settings.return_districts)})不一致，转人工核对"
                        )

    # 7. 同一退货单号关联多笔退款单（低优先级提醒，禁止作为定性异常的唯一依据）
    if sid_order_count >= 2:
        tags.append("DUPLICATE_SID")
        notes.append(f"同一退货单号关联 {sid_order_count} 笔退款单（多件合包寄回常见，请核对包裹实收件数）")

    return RuleEvaluation(
        trace_status=trace_status,
        signed_city=signed_city,
        signed_district=signed_district,
        risk_tags=tags,
        is_fast_refund=False,
        verify_note="；".join(notes),
    )
