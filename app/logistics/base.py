from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass
class TraceNode:
    time: str
    context: str
    area_name: str = ""


@dataclass
class TraceResult:
    sid: str
    company_name: str
    carrier_code: str = ""
    status: str = "NO_TRACE"  # OK | NO_TRACE | UNKNOWN | UNKNOWN_NEED_PHONE | QUERY_FAILED | CAP_REACHED
    is_signed: bool = False
    signed_city: str = ""
    signed_district: str = ""
    traces: list[TraceNode] = field(default_factory=list)
    raw_json: str = "{}"
    from_cache: bool = False
    error_msg: str = ""

    def traces_to_json(self) -> str:
        return json.dumps([asdict(t) for t in self.traces], ensure_ascii=False)

    @staticmethod
    def traces_from_json(raw: str) -> list[TraceNode]:
        try:
            items: list[dict[str, Any]] = json.loads(raw or "[]")
        except json.JSONDecodeError:
            return []
        return [
            TraceNode(
                time=str(it.get("time", "")),
                context=str(it.get("context", "")),
                area_name=str(it.get("area_name", "")),
            )
            for it in items
        ]


class LogisticsProvider(ABC):
    @abstractmethod
    def query(
        self,
        sid: str,
        company_name: str,
        receiver_phone_tail: str = "",
    ) -> TraceResult:
        """根据退货单号与物流公司查询轨迹。"""
