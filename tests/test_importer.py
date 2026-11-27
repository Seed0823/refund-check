from __future__ import annotations

import csv
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook, load_workbook

from app.config import Settings
from app.db import fetch_all_refunds, get_connection, init_db
from app.exporter import export_screening_excel
from app.importer import import_orders_file
from app.service import run_screening

FIXED_NOW = datetime(2026, 1, 20, 12, 0, 0)


def test_19_digit_order_ids_preserved_as_exact_text_csv_and_xlsx(tmp_path: Path) -> None:
    """验证 19 位超长退款编号与订单编号在 CSV/XLSX 导入、落库及导出 Excel 全程不丢末位精度、无科学计数法。"""
    # 注意：IEEE-754 float 仅 53 bit 精度（约15-17位十进制），19位尾数 0009 与 0008 若转过 float 必相等或失真！
    rid_1 = "1987654321098765439"
    tid_1 = "3898765432109876547"
    rid_2 = "1987654321098765438"
    tid_2 = "3898765432109876546"

    xlsx_in = tmp_path / "orders_19digit.xlsx"
    wb = Workbook()
    ws = wb.active
    ws.append(
        [
            "退款编号",
            "订单编号",
            "买家昵称",
            "商品标题",
            "退款金额",
            "退款状态",
            "是否退货",
            "退货物流公司",
            "退货物流单号",
            "填单时间",
            "退款申请时间",
        ]
    )
    # 第1行以文本写入，第2行带千牛前导单引号/公式包裹格式写入
    ws.append([rid_1, tid_1, "测试买家A", "羊毛大衣", "399.00", "退款成功", "是", "圆通速递", "MOCK_EMPTY_991", "2026-01-15 10:00:00", "2026-01-14 10:00:00"])
    ws.append([f"'{rid_2}", f'="{tid_2}"', "测试买家B", "针织半裙", "159.00", "退款成功", "是", "韵达快递", "MOCK_CITY_992", "2026-01-15 11:00:00", "2026-01-14 11:00:00"])
    wb.save(str(xlsx_in))
    wb.close()

    db_path = tmp_path / "refund.db"
    init_db(db_path)
    settings = Settings(db_path=db_path, output_dir=tmp_path / "out", return_cities=["杭州市"])

    with get_connection(db_path) as conn:
        report = import_orders_file(xlsx_in, conn, now=FIXED_NOW)
        assert report.inserted_count == 2
        rows = fetch_all_refunds(conn)
        by_rid = {r["refund_id"]: r for r in rows}
        assert rid_1 in by_rid and by_rid[rid_1]["tid"] == tid_1
        assert rid_2 in by_rid and by_rid[rid_2]["tid"] == tid_2

        summary = run_screening(conn, settings, now=FIXED_NOW)
        assert summary.flagged_total == 2

    xlsx_out = tmp_path / "out" / "exported.xlsx"
    export_screening_excel(xlsx_out, summary.flagged_orders)

    wb_check = load_workbook(str(xlsx_out), data_only=True)
    ws_check = wb_check["疑似异常及待核对清单"]
    exported_rids = [ws_check.cell(row=r, column=1).value for r in (2, 3)]
    exported_tids = [ws_check.cell(row=r, column=2).value for r in (2, 3)]
    for col in (1, 2, 9):
        assert ws_check.cell(row=2, column=col).number_format == "@"
    wb_check.close()

    assert set(exported_rids) == {rid_1, rid_2}
    assert set(exported_tids) == {tid_1, tid_2}
    for val in exported_rids + exported_tids:
        assert isinstance(val, str)
        assert "E+" not in val.upper()


def test_dirty_table_import_report_counts_and_idempotency(tmp_path: Path) -> None:
    """验证含空行、缺单号行、全角字符/内部空格单号、表内重复行及跨次重复导入的分类计数与状态保留。"""
    dirty_csv = tmp_path / "dirty_orders.csv"
    headers = [
        "退款编号",
        "订单编号",
        "买家昵称",
        "商品标题",
        "退款金额",
        "退款状态",
        "是否退货",
        "退货物流公司",
        "退货物流单号",
        "填单时间",
        "退款申请时间",
    ]
    rows = [
        # 1. 正常行
        ["1900000000000000101", "3800000000000000101", "买家1", "连衣裙", "199", "退款成功", "是", "中通快递", "MOCK_OK_101", "2026-01-15 10:00:00", "2026-01-14 09:00:00"],
        # 2. 纯空行
        ["", "", "", "", "", "", "", "", "", "", ""],
        # 3. 全角空格空行
        ["\u3000", "   ", "", "", "", "", "", "", "", "", ""],
        # 4. 缺少退款编号
        ["", "3800000000000000102", "买家2", "牛仔裤", "129", "退款成功", "是", "圆通速递", "MOCK_OK_102", "2026-01-15 10:00:00", "2026-01-14 09:00:00"],
        # 5. 缺少订单编号
        ["1900000000000000103", "", "买家3", "T恤", "79", "退款成功", "是", "申通快递", "MOCK_OK_103", "2026-01-15 10:00:00", "2026-01-14 09:00:00"],
        # 6. 全角数字单号 + 全角字母运单号 + 中间夹空格
        [
            "１９００００００００００００００１０４",
            " ３８００００００００００００００１０４ ",
            "买家4",
            "风衣外套",
            "299.5",
            "退款成功",
            "是",
            "韵达快递",
            " ＭＯＣＫ＿ＣＩＴＹ＿　１０４ ",
            "2026-01-15 12:00:00",
            "2026-01-14 10:00:00",
        ],
        # 7. 表内重复行（与第1行同一 refund_id）
        ["1900000000000000101", "3800000000000000101", "买家1", "连衣裙(重复导出)", "199.00", "退款成功", "是", "中通快递", "MOCK_OK_101", "2026-01-15 10:00:00", "2026-01-14 09:00:00"],
    ]

    with dirty_csv.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(headers)
        writer.writerows(rows)

    db_path = tmp_path / "dirty_test.db"
    init_db(db_path)

    with get_connection(db_path) as conn:
        rep1 = import_orders_file(dirty_csv, conn, now=FIXED_NOW)
        assert rep1.total_rows == 7
        assert rep1.skipped_empty_rows == 2
        assert rep1.skipped_missing_id_rows == 2
        assert rep1.skipped_total == 4
        assert rep1.valid_rows == 3
        assert rep1.in_file_duplicate_count == 1
        assert rep1.normalized_id_rows == 1
        assert rep1.inserted_count == 2
        assert rep1.updated_count == 0

        saved = {r["refund_id"]: r for r in fetch_all_refunds(conn)}
        assert set(saved.keys()) == {"1900000000000000101", "1900000000000000104"}
        assert saved["1900000000000000104"]["tid"] == "3800000000000000104"
        assert saved["1900000000000000104"]["sid"] == "MOCK_CITY_104"

        # 模拟人工复核与企微已推送标记，再重导同一份表验证幂等保留
        conn.execute(
            """
            UPDATE refunds
            SET review_status = '误判',
                review_note = '线下换货单',
                notified_at = '2026-01-20 10:00:00'
            WHERE refund_id = '1900000000000000104'
            """
        )
        conn.commit()

        rep2 = import_orders_file(dirty_csv, conn, now=FIXED_NOW)
        assert rep2.inserted_count == 0
        assert rep2.updated_count == 2
        assert rep2.in_file_duplicate_count == 1
        assert rep2.duplicate_total == 3

        after = {r["refund_id"]: r for r in fetch_all_refunds(conn)}
        row_104 = after["1900000000000000104"]
        assert row_104["review_status"] == "误判"
        assert row_104["review_note"] == "线下换货单"
        assert row_104["notified_at"] == "2026-01-20 10:00:00"
