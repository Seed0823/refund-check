from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import requests

from app.carriers import name_to_code, requires_phone_tail
from app.config import Settings
from app.db import get_connection, get_daily_usage, init_db
from app.logistics import LogisticsService
from app.logistics.kuaidi100 import Kuaidi100Provider, compute_kuaidi100_sign
from app.rules import evaluate_refund


class _DummyResponse:
    def __init__(self, status_code: int, payload: dict[str, Any] | str) -> None:
        self.status_code = status_code
        if isinstance(payload, dict):
            self._json = payload
            self.text = json.dumps(payload, ensure_ascii=False)
        else:
            self._json = None
            self.text = payload

    def json(self) -> dict[str, Any]:
        if self._json is None:
            raise ValueError("Invalid JSON")
        return self._json


@pytest.mark.parametrize(
    ("company_name", "expected_code"),
    [
        ("中通", "zhongtong"),
        ("中通快递", "zhongtong"),
        ("圆通速递", "yuantong"),
        ("申通快递", "shentong"),
        ("韵达快递", "yunda"),
        ("顺丰速运", "shunfeng"),
        ("极兔速递", "jtexpress"),
        ("邮政快递包裹", "youzhengguonei"),
        ("EMS", "ems"),
        ("邮政EMS", "ems"),
        ("京东物流", "jd"),
        ("德邦快递", "debangkuaidi"),
        ("百世快递", "huitongkuaidi"),
    ],
)
def test_carriers_10_whitelist_mapping(company_name: str, expected_code: str) -> None:
    assert name_to_code(company_name) == expected_code


@pytest.mark.parametrize("unknown_company", ["", "   ", "安能物流", "跨越速运", "自提无物流", "随便填的快递"])
def test_carriers_unmapped_returns_none(unknown_company: str) -> None:
    assert name_to_code(unknown_company) is None


def test_sf_requires_phone_tail() -> None:
    assert requires_phone_tail("shunfeng") is True
    assert requires_phone_tail("zhongtong") is False


def test_kuaidi100_signature_formula_exact_match() -> None:
    # 验证 sign = MD5(param_json + key + customer).upper()，且表单提交的 param 与签名入参逐字符一致
    captured: dict[str, Any] = {}

    def fake_post(url: str, data: dict[str, str], timeout: float) -> _DummyResponse:
        captured["url"] = url
        captured["data"] = data
        captured["timeout"] = timeout
        return _DummyResponse(
            200,
            {
                "message": "ok",
                "nu": "7580001",
                "ischeck": "1",
                "com": "zhongtong",
                "status": "200",
                "state": "3",
                "data": [
                    {
                        "time": "2026-01-18 14:00:00",
                        "ftime": "2026-01-18 14:00:00",
                        "context": "【杭州市余杭区】快件已签收",
                        "areaName": "浙江,杭州市,余杭区",
                    }
                ],
            },
        )

    dummy_key = "TEST_KEY_FOR_UNIT_TEST"
    dummy_customer = "TEST_CUSTOMER_FOR_UNIT_TEST"
    provider = Kuaidi100Provider(key=dummy_key, customer=dummy_customer, post_fn=fake_post)
    res = provider.query(sid="7580001", company_name="中通快递")

    assert res.status == "OK"
    assert res.is_signed is True
    assert res.signed_city == "杭州市"
    assert res.signed_district == "余杭区"

    sent_param = captured["data"]["param"]
    expected_sign = hashlib.md5(f"{sent_param}{dummy_key}{dummy_customer}".encode("utf-8")).hexdigest().upper()
    assert captured["data"]["sign"] == expected_sign
    assert compute_kuaidi100_sign(sent_param, dummy_key, dummy_customer) == expected_sign


def test_unmapped_or_sf_missing_phone_returns_unknown_without_http_call(tmp_path: Path) -> None:
    calls = 0

    def fake_post(*args: Any, **kwargs: Any) -> _DummyResponse:
        nonlocal calls
        calls += 1
        return _DummyResponse(200, {"status": "200", "message": "ok", "state": "3", "ischeck": "1", "data": []})

    db_path = tmp_path / "test_unknown.db"
    init_db(db_path)
    settings = Settings(db_path=db_path, logistics_provider="kuaidi100", logistics_daily_cap=2000)
    provider = Kuaidi100Provider(key="DUMMY_K", customer="DUMMY_C", post_fn=fake_post)
    svc = LogisticsService(settings=settings, provider=provider)
    now = datetime(2026, 1, 20, 12, 0, 0)

    with get_connection(db_path) as conn:
        # 1. 映射不到的物流公司 -> UNKNOWN，不调 HTTP、不扣当日额度
        r_unmapped = svc.query_with_cache(conn, sid="AN12345", company_name="安能物流", now=now)
        assert r_unmapped.status == "UNKNOWN"
        assert calls == 0

        # 2. 顺丰缺手机号后四位 -> UNKNOWN（转人工），不调 HTTP、不扣当日额度
        r_sf_no_phone = svc.query_with_cache(conn, sid="SF1234567", company_name="顺丰速运", receiver_phone_tail="", now=now)
        assert r_sf_no_phone.status == "UNKNOWN"
        assert "后四位" in r_sf_no_phone.error_msg
        assert calls == 0
        assert get_daily_usage(conn, "2026-01-20") == 0

        # 规则层对该返回结果标 UNKNOWN 无法核验，绝不判异常
        ev = evaluate_refund(
            {"has_good_return": "是", "sid": "SF1234567", "sid_filled_at": "2026-01-15 10:00:00"},
            trace=r_sf_no_phone,
            sid_order_count=1,
            settings=settings,
            now=now,
        )
        assert ev.trace_status == "UNKNOWN"
        assert ev.risk_tags == []
        assert "后四位" in ev.verify_note


def test_sf_with_phone_tail_sends_phone_param() -> None:
    captured_param: dict[str, Any] = {}

    def fake_post(url: str, data: dict[str, str], timeout: float) -> _DummyResponse:
        nonlocal captured_param
        captured_param = json.loads(data["param"])
        return _DummyResponse(200, {"status": "201", "message": "查询无结果，请隔段时间再查"})

    provider = Kuaidi100Provider(key="DUMMY_K", customer="DUMMY_C", post_fn=fake_post)
    res = provider.query(sid="SF99887766", company_name="顺丰速运", receiver_phone_tail="13800138899")
    assert captured_param["com"] == "shunfeng"
    assert captured_param["phone"] == "8899"
    assert res.status == "NO_TRACE"


def test_24h_sqlite_cache_and_daily_cap_breaker(tmp_path: Path) -> None:
    calls = 0

    def fake_post(url: str, data: dict[str, str], timeout: float) -> _DummyResponse:
        nonlocal calls
        calls += 1
        return _DummyResponse(
            200,
            {
                "status": "200",
                "message": "ok",
                "ischeck": "1",
                "state": "3",
                "data": [{"ftime": "2026-01-19 10:00:00", "context": "已签收", "areaName": "浙江,杭州市,余杭区"}],
            },
        )

    db_path = tmp_path / "cache_cap.db"
    init_db(db_path)
    settings = Settings(
        db_path=db_path,
        logistics_provider="kuaidi100",
        logistics_daily_cap=2,
        logistics_cache_ttl_hours=24.0,
    )
    provider = Kuaidi100Provider(key="DUMMY_K", customer="DUMMY_C", post_fn=fake_post)
    svc = LogisticsService(settings=settings, provider=provider)
    t0 = datetime(2026, 1, 20, 10, 0, 0)

    with get_connection(db_path) as conn:
        # 第1单：首次调接口
        r1 = svc.query_with_cache(conn, sid="ZT001", company_name="中通快递", now=t0)
        assert r1.status == "OK" and r1.from_cache is False
        assert calls == 1

        # 同一单号 23小时后复查：命中缓存，不调接口
        r1_cached = svc.query_with_cache(conn, sid="ZT001", company_name="中通快递", now=t0 + timedelta(hours=23))
        assert r1_cached.status == "OK" and r1_cached.from_cache is True
        assert calls == 1

        # 第2个不同单号：正常调接口（当日用量达 2/2）
        r2 = svc.query_with_cache(conn, sid="ZT002", company_name="中通快递", now=t0 + timedelta(minutes=5))
        assert r2.status == "OK" and calls == 2

        # 第3个不同单号：触发当日 LOGISTICS_DAILY_CAP=2 熔断，停止外呼
        r3 = svc.query_with_cache(conn, sid="ZT003", company_name="中通快递", now=t0 + timedelta(minutes=10))
        assert r3.status == "CAP_REACHED"
        assert calls == 2

        # 超过 24h 后（次日 25h），缓存过期且次日额度重置，允许重新调接口
        r1_expired = svc.query_with_cache(conn, sid="ZT001", company_name="中通快递", now=t0 + timedelta(hours=25))
        assert r1_expired.status == "OK" and r1_expired.from_cache is False
        assert calls == 3


def test_timeout_retries_twice_with_backoff_and_marks_query_failed(tmp_path: Path) -> None:
    attempts = 0
    sleeps: list[float] = []

    def always_timeout(*args: Any, **kwargs: Any) -> _DummyResponse:
        nonlocal attempts
        attempts += 1
        raise requests.Timeout("read timed out")

    provider = Kuaidi100Provider(
        key="DUMMY_K",
        customer="DUMMY_C",
        max_retries=2,
        backoff_seconds=(0.5, 1.0),
        post_fn=always_timeout,
        sleep_fn=lambda s: sleeps.append(s),
    )

    db_path = tmp_path / "retry.db"
    init_db(db_path)
    settings = Settings(db_path=db_path, logistics_provider="kuaidi100")
    svc = LogisticsService(settings=settings, provider=provider)
    now = datetime(2026, 1, 20, 12, 0, 0)

    with get_connection(db_path) as conn:
        res = svc.query_with_cache(conn, sid="YT888", company_name="圆通速递", now=now)
        # 初始 1 次 + 重试 2 次 = 共 3 次尝试，退避等待 2 次
        assert attempts == 3
        assert sleeps == [0.5, 1.0]
        assert res.status == "QUERY_FAILED"

        # 再次调用时不应命中失败缓存（允许后续重试）
        res2 = svc.query_with_cache(conn, sid="YT888", company_name="圆通速递", now=now)
        assert res2.from_cache is False
        assert attempts == 6


def test_signature_error_stops_immediately_without_retrying() -> None:
    attempts = 0

    def sig_fail(*args: Any, **kwargs: Any) -> _DummyResponse:
        nonlocal attempts
        attempts += 1
        return _DummyResponse(200, {"result": False, "returnCode": "503", "message": "验证签名失败"})

    provider = Kuaidi100Provider(
        key="BAD_KEY",
        customer="BAD_CUST",
        max_retries=2,
        post_fn=sig_fail,
        sleep_fn=lambda _: None,
    )
    res = provider.query(sid="ZT10086", company_name="中通快递")
    # 签名失败绝不重试烧次数！
    assert attempts == 1
    assert res.status == "QUERY_FAILED"
    assert "验证签名失败" in res.error_msg
