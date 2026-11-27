from __future__ import annotations

import json

from app.logistics.base import LogisticsProvider, TraceNode, TraceResult


class MockLogisticsProvider(LogisticsProvider):
    """按运单号前缀返回确定性模拟轨迹，用于本地开发、Demo 演示与单元测试。"""

    def query(
        self,
        sid: str,
        company_name: str,
        receiver_phone_tail: str = "",
    ) -> TraceResult:
        upper_sid = sid.upper()

        # 1. 无任何揽收轨迹
        if upper_sid.startswith(("MOCK_EMPTY_", "NO_TRACE_")):
            payload = {
                "provider": "mock",
                "status": "201",
                "message": "快递公司参数异常：单号不存在或者已经过期",
                "nu": sid,
                "state": "0",
                "ischeck": "0",
                "data": [],
            }
            return TraceResult(
                sid=sid,
                company_name=company_name,
                carrier_code="mock",
                status="NO_TRACE",
                is_signed=False,
                traces=[],
                raw_json=json.dumps(payload, ensure_ascii=False),
            )

        # 2. 运输途中改址/转寄（签收地故意设为杭州市，单独验证改址规则）
        if upper_sid.startswith("MOCK_REDIR_"):
            nodes = [
                TraceNode("2026-01-16 16:30:00", "【杭州市余杭区】快件已签收，签收人：前台", "浙江省杭州市余杭区"),
                TraceNode("2026-01-16 09:15:00", "快件在运输途中，已按客户要求改址转寄至新地址", "浙江省杭州市"),
                TraceNode("2026-01-15 16:00:00", "【广州市白云区】快件已揽收", "广东省广州市白云区"),
            ]
            payload = {
                "provider": "mock",
                "status": "200",
                "nu": sid,
                "state": "3",
                "ischeck": "1",
                "data": [n.__dict__ for n in nodes],
            }
            return TraceResult(
                sid=sid,
                company_name=company_name,
                carrier_code="mock",
                status="OK",
                is_signed=True,
                signed_city="杭州市",
                signed_district="余杭区",
                traces=nodes,
                raw_json=json.dumps(payload, ensure_ascii=False),
            )

        # 3. 异地签收（签收城市不符：上海市 vs 商家退货地杭州市）
        if upper_sid.startswith("MOCK_CITY_"):
            nodes = [
                TraceNode("2026-01-17 14:20:00", "【上海市浦东新区】已签收，签收人：门卫室", "上海市浦东新区"),
                TraceNode("2026-01-16 22:10:00", "快件到达【上海浦东转运中心】", "上海市浦东新区"),
                TraceNode("2026-01-16 11:00:00", "【苏州市昆山市】快件已揽收", "江苏省苏州市昆山市"),
            ]
            payload = {
                "provider": "mock",
                "status": "200",
                "nu": sid,
                "state": "3",
                "ischeck": "1",
                "data": [n.__dict__ for n in nodes],
            }
            return TraceResult(
                sid=sid,
                company_name=company_name,
                carrier_code="mock",
                status="OK",
                is_signed=True,
                signed_city="上海市",
                signed_district="浦东新区",
                traces=nodes,
                raw_json=json.dumps(payload, ensure_ascii=False),
            )

        # 4. 同城不同区签收（杭州市萧山区 vs 商家设定的余杭区）
        if upper_sid.startswith("MOCK_DIST_"):
            nodes = [
                TraceNode("2026-01-17 11:05:00", "【杭州市萧山区】快件已签收，签收人：驿站代收", "浙江省杭州市萧山区"),
                TraceNode("2026-01-16 13:00:00", "【宁波市鄞州区】快件已揽收", "浙江省宁波市鄞州区"),
            ]
            payload = {
                "provider": "mock",
                "status": "200",
                "nu": sid,
                "state": "3",
                "ischeck": "1",
                "data": [n.__dict__ for n in nodes],
            }
            return TraceResult(
                sid=sid,
                company_name=company_name,
                carrier_code="mock",
                status="OK",
                is_signed=True,
                signed_city="杭州市",
                signed_district="萧山区",
                traces=nodes,
                raw_json=json.dumps(payload, ensure_ascii=False),
            )

        # 5. 拒收/退回寄件方妥投
        if upper_sid.startswith("MOCK_RET_"):
            nodes = [
                TraceNode("2026-01-18 10:00:00", "【广州市天河区】快件已退回签收，签收人：寄件客户本人", "广东省广州市天河区"),
                TraceNode("2026-01-17 09:00:00", "客户申请拦截，快件原路退回寄件地", "浙江省杭州市"),
                TraceNode("2026-01-16 12:00:00", "【广州市天河区】快件已揽收", "广东省广州市天河区"),
            ]
            payload = {
                "provider": "mock",
                "status": "200",
                "nu": sid,
                "state": "3",
                "ischeck": "1",
                "data": [n.__dict__ for n in nodes],
            }
            return TraceResult(
                sid=sid,
                company_name=company_name,
                carrier_code="mock",
                status="OK",
                is_signed=True,
                signed_city="广州市",
                signed_district="天河区",
                traces=nodes,
                raw_json=json.dumps(payload, ensure_ascii=False),
            )

        # 6. 模拟查询失败待重试
        if upper_sid.startswith("MOCK_FAIL_"):
            payload = {"provider": "mock", "error": "timeout"}
            return TraceResult(
                sid=sid,
                company_name=company_name,
                carrier_code="mock",
                status="QUERY_FAILED",
                is_signed=False,
                traces=[],
                raw_json=json.dumps(payload, ensure_ascii=False),
                error_msg="模拟物流接口超时",
            )

        # 7. 默认正常退货签收（杭州市余杭区）
        nodes = [
            TraceNode("2026-01-17 15:40:00", "【杭州市余杭区】快件已签收，签收人：仓库收货组", "浙江省杭州市余杭区"),
            TraceNode("2026-01-16 20:30:00", "快件已到达【杭州转运中心】", "浙江省杭州市"),
            TraceNode("2026-01-15 17:10:00", "【武汉市江汉区】快件已揽收", "湖北省武汉市江汉区"),
        ]
        payload = {
            "provider": "mock",
            "status": "200",
            "nu": sid,
            "state": "3",
            "ischeck": "1",
            "data": [n.__dict__ for n in nodes],
        }
        return TraceResult(
            sid=sid,
            company_name=company_name,
            carrier_code="mock",
            status="OK",
            is_signed=True,
            signed_city="杭州市",
            signed_district="余杭区",
            traces=nodes,
            raw_json=json.dumps(payload, ensure_ascii=False),
        )
