from __future__ import annotations

import re

# 覆盖需求指定的 10 家主流快递公司（中文名/常见千牛导出简称 -> 快递100 标准小写 com 编码）
# 映射不到的公司一律返回 None，严禁猜测编码。
CARRIER_ALIASES: dict[str, tuple[str, ...]] = {
    "zhongtong": ("中通", "中通快递", "中通速递", "zto"),
    "yuantong": ("圆通", "圆通速递", "圆通快递", "yto"),
    "shentong": ("申通", "申通快递", "申通速递", "sto"),
    "yunda": ("韵达", "韵达快递", "韵达速递", "韵达快运"),
    "shunfeng": ("顺丰", "顺丰速运", "顺丰快递", "sf", "sfexpress"),
    "jtexpress": ("极兔", "极兔速递", "极兔快递", "j&t", "jt"),
    "ems": ("ems", "邮政ems", "ems快递", "ems经济快递", "邮政标准快递", "中国邮政ems"),
    "youzhengguonei": (
        "邮政",
        "中国邮政",
        "邮政快递包裹",
        "邮政包裹",
        "邮政国内",
        "邮政国内小包",
        "邮政平邮",
        "邮政/ems",
    ),
    "jd": ("京东", "京东物流", "京东快递", "京东速递", "jd"),
    "debangkuaidi": ("德邦", "德邦快递", "德邦物流", "德邦速运"),
    "huitongkuaidi": ("百世", "百世快递", "百世汇通", "汇通", "汇通快运"),
}

CARRIERS_REQUIRING_PHONE_TAIL: frozenset[str] = frozenset({"shunfeng"})


def _normalize_company_key(raw: str) -> str:
    s = (raw or "").strip().lower()
    s = s.replace("\u3000", "").replace(" ", "")
    # 去掉千牛可能附带的括号备注，如 "顺丰速运(SF)" -> 先尝试原串，原串未命中可匹配主体
    return s


_ALIAS_TO_CODE: dict[str, str] = {
    _normalize_company_key(alias): code
    for code, aliases in CARRIER_ALIASES.items()
    for alias in aliases
}


def name_to_code(company_name: str | None) -> str | None:
    """将物流公司中文名映射为快递100 com 编码；未在 10 家白名单内一律返回 None。"""
    key = _normalize_company_key(company_name or "")
    if not key:
        return None
    if key in _ALIAS_TO_CODE:
        return _ALIAS_TO_CODE[key]

    # 仅去除括号附注后再精确匹配一次（如 "中通快递（退货）" -> "中通快递"），仍不做模糊猜测
    stripped = re.sub(r"[\(（].*?[\)）]", "", key).strip()
    if stripped and stripped in _ALIAS_TO_CODE:
        return _ALIAS_TO_CODE[stripped]
    return None


def requires_phone_tail(carrier_code: str | None) -> bool:
    return bool(carrier_code and carrier_code in CARRIERS_REQUIRING_PHONE_TAIL)
