from __future__ import annotations

import csv
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import load_workbook

from app.db import upsert_refunds

# 集中维护表头列名映射，适配千牛导出的不同版本表头只需修改此处
COLUMN_MAP: dict[str, list[str]] = {
    "refund_id": ["退款编号", "退款ID", "售后编号", "退款单号", "refund_id"],
    "tid": ["订单编号", "主订单编号", "淘宝订单号", "订单号", "tid"],
    "oid": ["子订单编号", "子订单号", "oid"],
    "buyer_nick": ["买家昵称", "买家会员名", "买家旺旺", "买家名称", "buyer_nick"],
    "title": ["商品标题", "宝贝标题", "商品名称", "宝贝名称", "title"],
    "refund_fee": ["退款金额", "买家退款金额", "申请退款金额", "实退金额", "refund_fee"],
    "status": ["退款状态", "售后状态", "status"],
    "has_good_return": ["是否退货", "是否需要退货", "货物状态", "退货状态", "has_good_return"],
    "company_name": ["退货物流公司", "物流公司", "快递公司", "退货快递公司", "company_name"],
    "sid": ["退货物流单号", "退货单号", "运单号", "快递单号", "退货运单号", "sid"],
    "sid_filled_at": ["填单时间", "买家填单时间", "退货单号填写时间", "物流填写时间", "sid_filled_at"],
    "created": ["退款申请时间", "申请时间", "退款创建时间", "创建时间", "created"],
    "attribute": ["订单属性", "扩展属性", "退款属性", "极速退款标记", "attribute"],
    "receiver_phone_tail": ["收件手机尾号", "收货人手机后四位", "手机后四位", "手机尾号", "receiver_phone_tail"],
}

FAST_REFUND_MARKERS = ("newautorefund", "极速退款", "垫付退款")


@dataclass
class ImportReport:
    file_path: str
    total_rows: int = 0
    valid_rows: int = 0
    inserted_count: int = 0
    updated_count: int = 0
    in_file_duplicate_count: int = 0
    normalized_id_rows: int = 0
    skipped_empty_rows: int = 0
    skipped_missing_id_rows: int = 0
    skip_details: list[str] = field(default_factory=list)

    @property
    def skipped_total(self) -> int:
        return self.skipped_empty_rows + self.skipped_missing_id_rows

    @property
    def duplicate_total(self) -> int:
        return self.in_file_duplicate_count + self.updated_count


def _contains_fullwidth_or_space(raw: Any) -> bool:
    if not isinstance(raw, str) or not raw:
        return False
    for ch in raw:
        code = ord(ch)
        if code == 0x3000 or (0xFF01 <= code <= 0xFF5E) or ch.isspace():
            return True
    return False


def to_halfwidth(text: str) -> str:
    """将全角字符（含全角空格、全角数字/字母/标点）转换为半角。"""
    chars: list[str] = []
    for ch in text:
        code = ord(ch)
        if code == 0x3000:
            chars.append(" ")
        elif 0xFF01 <= code <= 0xFF5E:
            chars.append(chr(code - 0xFEE0))
        else:
            chars.append(ch)
    return "".join(chars)


def clean_id_str(val: Any) -> str:
    """清洗订单号/退款编号/运单号：全程文本处理，严禁转 float 产生科学计数法，去空格并全角转半角。"""
    if val is None:
        return ""
    if isinstance(val, bool):
        return ""
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        # 仅当源 Excel 单元格已被存为数值型时，使用 Decimal 还原整数文本，避免科学计数法
        try:
            d = Decimal(str(val))
            if d == d.to_integral_value():
                return format(d.quantize(Decimal(1)), "f")
            return format(d.normalize(), "f")
        except InvalidOperation:
            return ""
    if isinstance(val, Decimal):
        if val == val.to_integral_value():
            return format(val.quantize(Decimal(1)), "f")
        return format(val.normalize(), "f")

    s = to_halfwidth(str(val)).strip()
    # 兼容千牛 CSV 常见的 ="3800000000000000001" 或前导单引号 '3800000000000000001
    if s.startswith('="') and s.endswith('"'):
        s = s[2:-1]
    elif s.startswith("'"):
        s = s[1:]
    s = re.sub(r"\s+", "", s)
    if s.lower() in {"nan", "none", "null", "-", "--", "无"}:
        return ""
    # 若字符串本身为纯数字带 .0（例如历史脏表导出），安全去尾 .0
    if re.fullmatch(r"\d+\.0+", s):
        s = s.split(".", 1)[0]
    elif re.fullmatch(r"\d+(?:\.\d+)?[eE]\+\d+", s):
        try:
            d = Decimal(s)
            if d == d.to_integral_value():
                s = format(d.quantize(Decimal(1)), "f")
        except InvalidOperation:
            pass
    return s


def clean_text(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    s = str(val).replace("\u3000", " ").strip()
    if s.startswith('="') and s.endswith('"'):
        s = s[2:-1].strip()
    if s.lower() in {"nan", "none", "null"}:
        return ""
    return s


def clean_fee(val: Any) -> str:
    s = to_halfwidth(clean_text(val)).replace("¥", "").replace("￥", "").replace(",", "").strip()
    if not s:
        return "0.00"
    try:
        d = Decimal(s)
        return f"{d:.2f}"
    except InvalidOperation:
        return s


def normalize_has_good_return(val: Any) -> str:
    s = to_halfwidth(clean_text(val)).strip().lower()
    if not s:
        return ""
    if s in {"否", "不退货", "仅退款", "未发货", "买家未收到货", "false", "0", "no", "n"}:
        return "否"
    if s in {"是", "退货", "需要退货", "退货退款", "买家已退货", "已收到货", "true", "1", "yes", "y"}:
        return "是"
    if "不退货" in s or "仅退款" in s:
        return "否"
    if "退货" in s:
        return "是"
    return clean_text(val)


def is_fast_refund_attribute(attribute: str) -> bool:
    low = attribute.lower()
    return any(marker in low for marker in FAST_REFUND_MARKERS)


def build_header_index(headers: list[Any]) -> dict[str, int]:
    """根据表头匹配标准字段名 -> 列下标。"""
    cleaned_headers = [to_halfwidth(clean_text(h)).strip() for h in headers]
    header_lookup = {h.lower(): idx for idx, h in enumerate(cleaned_headers) if h}

    mapping: dict[str, int] = {}
    for field_name, aliases in COLUMN_MAP.items():
        for alias in aliases:
            key = to_halfwidth(alias).strip().lower()
            if key in header_lookup:
                mapping[field_name] = header_lookup[key]
                break
    return mapping


def _read_raw_rows_from_csv(file_path: Path) -> list[list[Any]]:
    encodings = ("utf-8-sig", "utf-8", "gb18030")
    last_err: Exception | None = None
    for enc in encodings:
        try:
            with file_path.open("r", encoding=enc, newline="") as f:
                reader = csv.reader(f)
                return list(reader)
        except UnicodeDecodeError as exc:
            last_err = exc
    raise ValueError(f"无法识别 CSV 文件编码: {file_path} ({last_err})")


def _read_raw_rows_from_xlsx(file_path: Path) -> list[list[Any]]:
    # 使用 data_only=False 读取，防止千牛导出的 ="3800000000000000001" 文本公式因无缓存值被读成 None
    wb = load_workbook(filename=str(file_path), read_only=True, data_only=False)
    try:
        ws = wb.active
        if ws is None:
            return []
        rows: list[list[Any]] = []
        for row in ws.iter_rows(values_only=True):
            rows.append(list(row))
        return rows
    finally:
        wb.close()


def read_table_rows(file_path: Path) -> list[list[Any]]:
    suffix = file_path.suffix.lower()
    if suffix == ".csv":
        return _read_raw_rows_from_csv(file_path)
    if suffix == ".xlsx":
        return _read_raw_rows_from_xlsx(file_path)
    raise ValueError(f"不支持的文件格式: {suffix}（仅支持 .xlsx 和 .csv）")


def import_orders_file(
    file_path: Path,
    conn: sqlite3.Connection,
    now: datetime | None = None,
) -> ImportReport:
    report = ImportReport(file_path=str(file_path))
    raw_rows = read_table_rows(file_path)
    if not raw_rows:
        return report

    headers = raw_rows[0]
    col_idx = build_header_index(headers)
    if "refund_id" not in col_idx or "tid" not in col_idx:
        missing = [k for k in ("refund_id", "tid") if k not in col_idx]
        raise ValueError(f"导入表缺少必需表头列: {missing}（请核对 COLUMN_MAP）")

    def get_col(row: list[Any], field_name: str) -> Any:
        idx = col_idx.get(field_name)
        if idx is None or idx >= len(row):
            return None
        return row[idx]

    dedup_records: dict[str, dict[str, Any]] = {}

    for line_no, row in enumerate(raw_rows[1:], start=2):
        report.total_rows += 1

        # 判断整行是否为空
        if not row or all(clean_text(cell) == "" for cell in row):
            report.skipped_empty_rows += 1
            report.skip_details.append(f"第 {line_no} 行: 空行跳过")
            continue

        raw_refund_id = get_col(row, "refund_id")
        raw_tid = get_col(row, "tid")
        raw_oid = get_col(row, "oid")
        raw_sid = get_col(row, "sid")

        refund_id = clean_id_str(raw_refund_id)
        tid = clean_id_str(raw_tid)
        if not refund_id or not tid:
            report.skipped_missing_id_rows += 1
            reason = "缺少退款编号" if not refund_id else "缺少订单编号"
            report.skip_details.append(f"第 {line_no} 行: {reason}跳过")
            continue

        if any(_contains_fullwidth_or_space(v) for v in (raw_refund_id, raw_tid, raw_oid, raw_sid)):
            report.normalized_id_rows += 1

        attribute = clean_text(get_col(row, "attribute"))
        rec: dict[str, Any] = {
            "refund_id": refund_id,
            "tid": tid,
            "oid": clean_id_str(raw_oid),
            "buyer_nick": clean_text(get_col(row, "buyer_nick")),
            "title": clean_text(get_col(row, "title")),
            "refund_fee": clean_fee(get_col(row, "refund_fee")),
            "status": clean_text(get_col(row, "status")),
            "has_good_return": normalize_has_good_return(get_col(row, "has_good_return")),
            "company_name": clean_text(get_col(row, "company_name")),
            "sid": clean_id_str(raw_sid),
            "receiver_phone_tail": clean_id_str(get_col(row, "receiver_phone_tail"))[-4:],
            "attribute": attribute,
            "is_fast_refund": is_fast_refund_attribute(attribute),
            "sid_filled_at": to_halfwidth(clean_text(get_col(row, "sid_filled_at"))),
            "created": to_halfwidth(clean_text(get_col(row, "created"))),
        }

        report.valid_rows += 1
        if refund_id in dedup_records:
            report.in_file_duplicate_count += 1
        dedup_records[refund_id] = rec

    inserted, updated = upsert_refunds(conn, list(dedup_records.values()), now=now)
    report.inserted_count = inserted
    report.updated_count = updated
    return report
