from __future__ import annotations

from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill

from app.rules import classify_severity_label, format_tag_labels

TEXT_ID_COLUMNS = {1, 2, 9}  # 退款编号、订单编号、退货物流单号（1-based 列号）

HEADERS = [
    "退款编号",
    "订单编号",
    "买家昵称",
    "商品标题",
    "退款金额",
    "退款状态",
    "是否退货",
    "退货物流公司",
    "退货物流单号",
    "买家填单时间",
    "核验状态",
    "签收省市区",
    "筛查分级",
    "命中标签",
    "核验说明",
    "人工复核状态",
    "复核备注",
]


def _write_sheet_rows(ws: Any, rows: list[dict[str, Any]], highlight_anomaly: bool = False) -> None:
    header_fill = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
    header_font = Font(color="FFFFFF", bold=True)
    anomaly_fill = PatternFill(start_color="FCE4D6", end_color="FCE4D6", fill_type="solid")
    reminder_fill = PatternFill(start_color="FFF2CC", end_color="FFF2CC", fill_type="solid")

    ws.append(HEADERS)
    for col_idx in range(1, len(HEADERS) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    for row_idx, item in enumerate(rows, start=2):
        tags: list[str] = item.get("risk_tags_list", [])
        severity = classify_severity_label(tags)
        location = f"{item.get('signed_city', '')}{item.get('signed_district', '')}"
        values = [
            str(item.get("refund_id", "")),
            str(item.get("tid", "")),
            str(item.get("buyer_nick", "")),
            str(item.get("title", "")),
            str(item.get("refund_fee", "")),
            str(item.get("status", "")),
            str(item.get("has_good_return", "")),
            str(item.get("company_name", "")),
            str(item.get("sid", "")),
            str(item.get("sid_filled_at", "")),
            str(item.get("trace_status", "")),
            location,
            severity,
            format_tag_labels(tags),
            str(item.get("verify_note", "")),
            str(item.get("review_status", "待核对")),
            str(item.get("review_note", "")),
        ]
        ws.append(values)

        row_fill = None
        if highlight_anomaly:
            if "疑似异常" in severity:
                row_fill = anomaly_fill
            elif tags:
                row_fill = reminder_fill

        for col_idx in range(1, len(HEADERS) + 1):
            cell = ws.cell(row=row_idx, column=col_idx)
            if col_idx in TEXT_ID_COLUMNS:
                cell.number_format = "@"
            if row_fill is not None:
                cell.fill = row_fill

    # 设置合适列宽，避免大订单号被折叠显示为 ###
    col_widths = [24, 24, 16, 30, 12, 12, 10, 14, 22, 20, 18, 18, 20, 32, 42, 14, 24]
    for idx, width in enumerate(col_widths, start=1):
        col_letter = ws.cell(row=1, column=idx).column_letter
        ws.column_dimensions[col_letter].width = width


def export_screening_excel(
    output_path: Path,
    flagged_orders: list[dict[str, Any]],
    fast_refund_orders: list[dict[str, Any]] | None = None,
    unverifiable_orders: list[dict[str, Any]] | None = None,
) -> Path:
    """导出疑似异常及待核对清单 Excel（全文本单号防科学计数法，极速退款独立分组）。"""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()

    ws_main = wb.active
    ws_main.title = "疑似异常及待核对清单"
    _write_sheet_rows(ws_main, flagged_orders, highlight_anomaly=True)

    ws_fast = wb.create_sheet(title="极速退款单独分组")
    _write_sheet_rows(ws_fast, fast_refund_orders or [], highlight_anomaly=False)

    ws_unv = wb.create_sheet(title="无法核验与待重试")
    _write_sheet_rows(ws_unv, unverifiable_orders or [], highlight_anomaly=False)

    wb.save(str(output_path))
    wb.close()
    return output_path
