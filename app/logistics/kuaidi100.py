from __future__ import annotations

import hashlib
import json
import re
import time
from typing import Any, Callable

import requests

from app.carriers import name_to_code, requires_phone_tail
from app.logistics.base import LogisticsProvider, TraceNode, TraceResult

KUAIDI100_QUERY_URL = "https://poll.kuaidi100.com/poll/query.do"

# 快递100 表示“单号暂无物流轨迹”的正常业务提示词
NO_TRACE_HINTS: tuple[str, ...] = (
    "查询无结果",
    "查无结果",
    "单号不存在",
    "已经过期",
    "暂无轨迹",
    "暂无物流",
)

# 签名/权限/余额/参数类不可重试错误关键词（命中后立即停止，绝不重试烧次数）
NON_RETRYABLE_HINTS: tuple[str, ...] = (
    "签名",
    "验证失败",
    "key",
    "customer",
    "权限",
    "余额不足",
    "过期",
    "不支持",
    "参数错误",
)
NON_RETRYABLE_CODES: frozenset[str] = frozenset({"400", "502", "503", "600", "601", "700"})


def compute_kuaidi100_sign(param_json: str, key: str, customer: str) -> str:
    """快递100 实时查询签名公式：MD5(param_json + key + customer).upper()"""
    raw = f"{param_json}{key}{customer}"
    return hashlib.md5(raw.encode("utf-8")).hexdigest().upper()


def parse_area_name(area_name: str) -> tuple[str, str]:
    """解析快递100 resultv2 返回的 areaName（如 '浙江,杭州市,余杭区' 或 '上海,上海市,浦东新区'）。"""
    if not area_name:
        return "", ""
    parts = [p.strip() for p in area_name.replace("，", ",").split(",") if p.strip()]
    if len(parts) >= 3:
        return parts[1], parts[2]
    if len(parts) == 2:
        if parts[0].endswith("市"):
            return parts[0], parts[1]
        return parts[1], ""
    if len(parts) == 1 and parts[0].endswith("市"):
        return parts[0], ""
    return "", ""


class Kuaidi100Provider(LogisticsProvider):
    """快递100 实时查询接口实现（带顺丰尾号前置校验、签名校验保护、最多2次退避重试）。"""

    def __init__(
        self,
        key: str,
        customer: str,
        timeout_sec: float = 8.0,
        max_retries: int = 2,
        backoff_seconds: tuple[float, ...] = (0.5, 1.0),
        post_fn: Callable[..., requests.Response] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.key = (key or "").strip()
        self.customer = (customer or "").strip()
        self.timeout_sec = timeout_sec
        self.max_retries = max_retries
        self.backoff_seconds = backoff_seconds
        self._post = post_fn or requests.post
        self._sleep = sleep_fn

    def query(
        self,
        sid: str,
        company_name: str,
        receiver_phone_tail: str = "",
    ) -> TraceResult:
        clean_sid = (sid or "").strip()
        carrier_code = name_to_code(company_name)

        # 1. 映射不到编码：标 UNKNOWN（无法核验），绝不瞎猜编码
        if not carrier_code:
            payload = {"error": "UNMAPPED_CARRIER", "company_name": company_name}
            return TraceResult(
                sid=clean_sid,
                company_name=company_name,
                carrier_code="",
                status="UNKNOWN",
                raw_json=json.dumps(payload, ensure_ascii=False),
                error_msg=f"无法核验：物流公司({company_name or '空'})未在映射表内",
            )

        # 2. 顺丰等需手机号后四位的快递：缺少后四位标 UNKNOWN（无法核验转人工），不中断报错
        phone_digits = re.sub(r"\D", "", receiver_phone_tail or "")
        if requires_phone_tail(carrier_code) and len(phone_digits) < 4:
            payload = {"error": "MISSING_PHONE_TAIL", "carrier_code": carrier_code}
            return TraceResult(
                sid=clean_sid,
                company_name=company_name,
                carrier_code=carrier_code,
                status="UNKNOWN",
                raw_json=json.dumps(payload, ensure_ascii=False),
                error_msg="无法核验转人工：顺丰查询缺少手机号后四位",
            )

        # 3. 校验密钥配置是否齐全
        if not self.key or not self.customer:
            payload = {"error": "MISSING_CREDENTIALS"}
            return TraceResult(
                sid=clean_sid,
                company_name=company_name,
                carrier_code=carrier_code,
                status="QUERY_FAILED",
                raw_json=json.dumps(payload, ensure_ascii=False),
                error_msg="未配置 KUAIDI100_KEY 或 KUAIDI100_CUSTOMER",
            )

        param_dict: dict[str, Any] = {
            "com": carrier_code,
            "num": clean_sid,
            "resultv2": "1",
        }
        if phone_digits:
            param_dict["phone"] = phone_digits[-4:]

        # 注意：参与 MD5 签名的 param_json 必须与实际表单发送的 param 字符串逐字节一致
        param_json = json.dumps(param_dict, ensure_ascii=False, separators=(",", ":"))
        sign = compute_kuaidi100_sign(param_json, self.key, self.customer)
        form_data = {
            "customer": self.customer,
            "sign": sign,
            "param": param_json,
        }

        last_err = ""
        last_raw = "{}"

        for attempt in range(self.max_retries + 1):
            if attempt > 0:
                delay = (
                    self.backoff_seconds[attempt - 1]
                    if attempt - 1 < len(self.backoff_seconds)
                    else self.backoff_seconds[-1]
                )
                self._sleep(delay)

            try:
                resp = self._post(
                    KUAIDI100_QUERY_URL,
                    data=form_data,
                    timeout=self.timeout_sec,
                )
                last_raw = resp.text or "{}"
                if resp.status_code >= 500:
                    last_err = f"HTTP {resp.status_code}"
                    continue
                if resp.status_code != 200:
                    return TraceResult(
                        sid=clean_sid,
                        company_name=company_name,
                        carrier_code=carrier_code,
                        status="QUERY_FAILED",
                        raw_json=last_raw,
                        error_msg=f"HTTP状态异常: {resp.status_code}",
                    )
                body: dict[str, Any] = resp.json()
            except requests.RequestException as exc:
                last_err = f"网络请求异常: {type(exc).__name__}"
                continue
            except ValueError:
                last_err = "接口返回非合法JSON"
                continue

            if self._should_retry_body(body) and attempt < self.max_retries:
                last_err = f"服务端繁忙(code={body.get('returnCode')}): {body.get('message', '')}"
                continue

            return self._parse_response_body(
                clean_sid=clean_sid,
                company_name=company_name,
                carrier_code=carrier_code,
                body=body,
                raw_text=last_raw,
            )

        return TraceResult(
            sid=clean_sid,
            company_name=company_name,
            carrier_code=carrier_code,
            status="QUERY_FAILED",
            raw_json=last_raw,
            error_msg=last_err or "物流接口重试耗尽",
        )

    @staticmethod
    def _should_retry_body(body: dict[str, Any]) -> bool:
        """仅当快递100明确返回 501 服务器繁忙等临时错误时重试；签名/权限/无结果均不重试。"""
        ret_code = str(body.get("returnCode") or "").strip()
        if ret_code == "501":
            return True
        return False

    def _parse_response_body(
        self,
        clean_sid: str,
        company_name: str,
        carrier_code: str,
        body: dict[str, Any],
        raw_text: str,
    ) -> TraceResult:
        status_str = str(body.get("status") or "").strip()
        ret_code = str(body.get("returnCode") or "").strip()
        message = str(body.get("message") or "").strip()

        # 1. 成功返回轨迹
        if status_str == "200" or message.lower() == "ok":
            raw_nodes = body.get("data") or []
            if not isinstance(raw_nodes, list) or len(raw_nodes) == 0:
                return TraceResult(
                    sid=clean_sid,
                    company_name=company_name,
                    carrier_code=carrier_code,
                    status="NO_TRACE",
                    is_signed=False,
                    traces=[],
                    raw_json=raw_text,
                )

            nodes: list[TraceNode] = []
            for item in raw_nodes:
                if not isinstance(item, dict):
                    continue
                t_str = str(item.get("ftime") or item.get("time") or "").strip()
                ctx = str(item.get("context") or "").strip()
                area = str(item.get("areaName") or "").strip()
                nodes.append(TraceNode(time=t_str, context=ctx, area_name=area))

            state_str = str(body.get("state") or "").strip()
            ischeck_str = str(body.get("ischeck") or "").strip()
            is_signed = (
                ischeck_str == "1"
                or state_str == "3"
                or state_str.startswith("30")
            )

            signed_city = ""
            signed_district = ""
            if is_signed and nodes:
                # 快递100 data 按时间倒序排列，首条即为最新签收节点
                for n in nodes:
                    c, d = parse_area_name(n.area_name)
                    if c:
                        signed_city, signed_district = c, d
                        break

            return TraceResult(
                sid=clean_sid,
                company_name=company_name,
                carrier_code=carrier_code,
                status="OK",
                is_signed=is_signed,
                signed_city=signed_city,
                signed_district=signed_district,
                traces=nodes,
                raw_json=raw_text,
            )

        # 2. 签名错误 / 权限或余额不足等确定性错误：严禁当作无轨迹！
        msg_lower = message.lower()
        if ret_code in NON_RETRYABLE_CODES or (
            any(h in msg_lower for h in NON_RETRYABLE_HINTS)
            and "单号不存在或者已经过期" not in message
        ):
            return TraceResult(
                sid=clean_sid,
                company_name=company_name,
                carrier_code=carrier_code,
                status="QUERY_FAILED",
                raw_json=raw_text,
                error_msg=f"接口返回错误(code={ret_code or status_str}): {message}",
            )

        # 3. 明确为查无物流结果（如 status=201 / returnCode=500 查询无结果）
        if status_str == "201" or any(hint in message for hint in NO_TRACE_HINTS):
            return TraceResult(
                sid=clean_sid,
                company_name=company_name,
                carrier_code=carrier_code,
                status="NO_TRACE",
                is_signed=False,
                traces=[],
                raw_json=raw_text,
            )

        # 4. 其他未知非200响应：保守标为查询失败待重试，绝不误判无轨迹
        return TraceResult(
            sid=clean_sid,
            company_name=company_name,
            carrier_code=carrier_code,
            status="QUERY_FAILED",
            raw_json=raw_text,
            error_msg=f"未识别响应(code={ret_code or status_str}): {message}",
        )
