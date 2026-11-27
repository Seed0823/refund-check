#!/usr/bin/env python3
"""
商家本地独立脱敏工具（零业务模块依赖，仅依赖 Python 标准库与 openpyxl）。

用法：
    python tools/desensitize.py 导出表.xlsx 脱敏后表.xlsx

功能：
1. 严格按白名单列过滤，仅保留退货筛查所需字段（订单/退款单号、买家昵称、商品、金额、
   退款/退货状态、退货物流公司、退货单号、填单与申请时间、订单极速退款属性）。
2. 自动剔除手机号、固话、收货人真实姓名、详细地址、支付宝账号、备注等一切非白名单敏感列。
3. 18-19位大订单号/退款单号全程按文本输出（Excel 单元格格式设为 @）；
   已被存为浮点数或科学计数法的大单号自动还原为整数文本，防止精度变形或科学计数法显示。
"""

from __future__ import annotations

import argparse
import csv
import re
import sys
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from openpyxl import Workbook, load_workbook

# 白名单列定义：(标准输出列名, 兼容的源表头别名列表, 是否单号类需强制文本防科学计数法)
WHITELIST_SPECS: tuple[tuple[str, tuple[str, ...], bool], ...] = (
    ("退款编号", ("退款编号", "退款id", "售后编号", "退款单号", "refund_id"), True),
    ("订单编号", ("订单编号", "主订单编号", "淘宝订单号", "订单号", "tid"), True),
    ("子订单编号", ("子订单编号", "子订单号", "oid"), True),
    ("买家昵称", ("买家昵称", "买家会员名", "买家旺旺", "买家名称", "buyer_nick"), False),
    ("商品标题", ("商品标题", "宝贝标题", "商品名称", "宝贝名称", "商品", "title"), False),
    ("退款金额", ("退款金额", "买家退款金额", "申请退款金额", "实退金额", "金额", "refund_fee"), False),
    ("退款状态", ("退款状态", "售后状态", "status"), False),
    ("是否退货", ("是否退货", "是否需要退货", "货物状态", "退货状态", "has_good_return"), False),
    ("退货物流公司", ("退货物流公司", "物流公司", "快递公司", "退货快递公司", "company_name"), False),
    ("退货物流单号", ("退货物流单号", "退货单号", "运单号", "快递单号", "退货运单号", "sid"), True),
    ("填单时间", ("填单时间", "买家填单时间", "退货单号填写时间", "物流填写时间", "sid_filled_at"), False),
    ("退款申请时间", ("退款申请时间", "申请时间", "退款创建时间", "创建时间", "时间", "created"), False),
    ("订单属性", ("订单属性", "扩展属性", "退款属性", "极速退款标记", "attribute"), False),
)


@dataclass
class DesensitizeResult:
    input_path: str
    output_path: str
    kept_columns: list[str]
    dropped_columns: list[str]
    row_count: int


def _to_halfwidth(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch)
        if code == 0x3000:
            out.append(" ")
        elif 0xFF01 <= code <= 0xFF5E:
            out.append(chr(code - 0xFEE0))
        else:
            out.append(ch)
    return "".join(out)


def format_id_as_text(val: Any) -> str:
    """单号/大订单号安全转文本：保留纯文本原貌，并将浮点数/科学计数法还原为整数字符串。"""
    if val is None or isinstance(val, bool):
        return ""
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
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

    s = _to_halfwidth(str(val)).strip()
    if s.startswith('="') and s.endswith('"'):
        s = s[2:-1]
    elif s.startswith("'"):
        s = s[1:]
    s = re.sub(r"\s+", "", s)
    if s.lower() in {"nan", "none", "null"}:
        return ""
    if re.fullmatch(r"\d+\.0+", s):
        return s.split(".", 1)[0]
    if re.fullmatch(r"\d+(?:\.\d+)?[eE]\+\d+", s):
        try:
            d = Decimal(s)
            if d == d.to_integral_value():
                return format(d.quantize(Decimal(1)), "f")
        except InvalidOperation:
            pass
    return s


def format_general_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, datetime):
        return val.strftime("%Y-%m-%d %H:%M:%S")
    if isinstance(val, date):
        return val.strftime("%Y-%m-%d")
    if isinstance(val, float):
        try:
            d = Decimal(str(val))
            if d == d.to_integral_value():
                return f"{d:.2f}" if d < 1000000 else format(d.quantize(Decimal(1)), "f")
            return format(d.normalize(), "f")
        except InvalidOperation:
            return str(val)
    s = str(val).replace("\u3000", " ").strip()
    if s.startswith('="') and s.endswith('"'):
        s = s[2:-1].strip()
    if s.lower() in {"nan", "none", "null"}:
        return ""
    return s


def _read_input_rows(input_path: Path) -> list[list[Any]]:
    suffix = input_path.suffix.lower()
    if suffix == ".xlsx":
        # data_only=False 保留 ="3800000000000000001" 形式的防科学计数法公式文本，避免未缓存时读成 None
        wb = load_workbook(filename=str(input_path), read_only=True, data_only=False)
        try:
            ws = wb.active
            if ws is None:
                return []
            return [list(r) for r in ws.iter_rows(values_only=True)]
        finally:
            wb.close()
    if suffix == ".csv":
        for enc in ("utf-8-sig", "utf-8", "gb18030"):
            try:
                with input_path.open("r", encoding=enc, newline="") as f:
                    return list(csv.reader(f))
            except UnicodeDecodeError:
                continue
        raise ValueError(f"无法解码 CSV 文件: {input_path}")
    raise ValueError(f"不支持的输入文件格式: {suffix}（仅支持 .xlsx 和 .csv）")


def _write_output_rows(
    output_path: Path,
    headers: list[str],
    rows: list[list[str]],
    id_col_indices: set[int],
) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    suffix = output_path.suffix.lower()
    if suffix == ".xlsx":
        wb = Workbook()
        ws = wb.active
        ws.title = "脱敏退款表"
        ws.append(headers)
        for row_idx, row in enumerate(rows, start=2):
            ws.append(row)
            for col_0 in id_col_indices:
                cell = ws.cell(row=row_idx, column=col_0 + 1)
                cell.value = str(row[col_0])
                cell.number_format = "@"
        for idx in range(1, len(headers) + 1):
            col_letter = ws.cell(row=1, column=idx).column_letter
            ws.column_dimensions[col_letter].width = 24 if (idx - 1) in id_col_indices else 18
        wb.save(str(output_path))
        wb.close()
        return

    if suffix == ".csv":
        with output_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            writer.writerows(rows)
        return

    raise ValueError(f"不支持的输出文件格式: {suffix}（仅支持 .xlsx 和 .csv）")


def desensitize_file(input_path: Path, output_path: Path) -> DesensitizeResult:
    raw_rows = _read_input_rows(input_path)
    if not raw_rows:
        raise ValueError(f"输入表格为空: {input_path}")

    raw_headers = [format_general_cell(h) for h in raw_rows[0]]
    norm_to_src_idx: dict[str, int] = {}
    for idx, h in enumerate(raw_headers):
        norm = _to_halfwidth(h).strip().lower()
        if norm and norm not in norm_to_src_idx:
            norm_to_src_idx[norm] = idx

    # 按白名单顺序匹配源表列
    selected: list[tuple[str, int, bool]] = []  # (输出列名, 源列下标, 是否ID列)
    matched_src_indices: set[int] = set()

    for canonical_name, aliases, is_id in WHITELIST_SPECS:
        for alias in aliases:
            key = _to_halfwidth(alias).strip().lower()
            if key in norm_to_src_idx:
                src_idx = norm_to_src_idx[key]
                if src_idx not in matched_src_indices:
                    selected.append((canonical_name, src_idx, is_id))
                    matched_src_indices.add(src_idx)
                break

    if not selected:
        raise ValueError("未在输入表中识别到任何白名单列，请检查表头是否为千牛退款导出表")

    dropped_columns = [
        h for idx, h in enumerate(raw_headers) if h and idx not in matched_src_indices
    ]
    kept_columns = [col_name for col_name, _, _ in selected]
    id_col_indices = {out_idx for out_idx, (_, _, is_id) in enumerate(selected) if is_id}

    output_rows: list[list[str]] = []
    for raw_row in raw_rows[1:]:
        if not raw_row or all(format_general_cell(c) == "" for c in raw_row):
            continue
        out_row: list[str] = []
        for _, src_idx, is_id in selected:
            val = raw_row[src_idx] if src_idx < len(raw_row) else None
            out_row.append(format_id_as_text(val) if is_id else format_general_cell(val))
        output_rows.append(out_row)

    _write_output_rows(output_path, kept_columns, output_rows, id_col_indices)
    return DesensitizeResult(
        input_path=str(input_path),
        output_path=str(output_path),
        kept_columns=kept_columns,
        dropped_columns=dropped_columns,
        row_count=len(output_rows),
    )


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass

    parser = argparse.ArgumentParser(
        description="千牛退款导出表本地脱敏工具：仅保留筛查白名单列，剔除电话/地址等敏感信息"
    )
    parser.add_argument("input_file", help="原始导出表路径 (.xlsx / .csv)")
    parser.add_argument("output_file", help="脱敏后输出路径 (.xlsx / .csv)")
    args = parser.parse_args(argv)

    in_path = Path(args.input_file)
    out_path = Path(args.output_file)
    if not in_path.exists():
        print(f"错误：输入文件不存在 {in_path}", file=sys.stderr)
        return 1

    if in_path.resolve() == out_path.resolve():
        print("错误：输出路径不能覆盖原始输入文件，请指定新的脱敏文件名", file=sys.stderr)
        return 1

    res = desensitize_file(in_path, out_path)
    print(f"[脱敏完成] 共输出 {res.row_count} 行 -> {res.output_path}")
    print(f"  保留白名单列 ({len(res.kept_columns)}): {', '.join(res.kept_columns)}")
    print(f"  已剔除敏感/无关列 ({len(res.dropped_columns)}): {', '.join(res.dropped_columns) or '无'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
