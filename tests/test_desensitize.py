from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from openpyxl import Workbook, load_workbook

from app.db import fetch_all_refunds, get_connection, init_db
from app.importer import import_orders_file
from tools.desensitize import desensitize_file


def test_desensitize_strips_sensitive_columns_and_preserves_large_ids(tmp_path: Path) -> None:
    """验收含电话/地址/真实姓名/支付宝列的原始 Excel 经脱敏后：只留白名单列，且文本/浮点大订单号均不变形。"""
    raw_xlsx = tmp_path / "raw_qianniu_export.xlsx"
    clean_xlsx = tmp_path / "desensitized_orders.xlsx"

    wb = Workbook()
    ws = wb.active
    ws.append(
        [
            "退款编号",
            "订单编号",
            "买家昵称",
            "收货人姓名",
            "联系电话",
            "收货人手机",
            "收货地址",
            "买家支付宝账号",
            "商品标题",
            "退款金额",
            "退款状态",
            "是否退货",
            "退货物流公司",
            "退货物流单号",
            "填单时间",
            "退款申请时间",
            "订单属性",
            "客服内部备注",
        ]
    )
    # 第1行：19位文本大订单号
    ws.append(
        [
            "1988888888888888889",
            "3899999999999999997",
            "虚构买家_A",
            "张三丰",
            "0571-88889999",
            "13800138000",
            "浙江省杭州市西湖区某某路99号3单元502",
            "zhangsan@example.com",
            "春款碎花长裙 M码",
            189.0,
            "退款成功",
            "是",
            "中通快递",
            "75812345678901",
            "2026-01-15 10:20:00",
            "2026-01-14 21:00:00",
            "",
            "VIP老客",
        ]
    )
    # 第2行：模拟已被 Excel 存成浮点数的大订单号（如 1900000000000005.0 与 3.8e+18 科学计数法浮点）
    ws.append(
        [
            float(1900000000000005),
            3.8e18,
            "虚构买家_B",
            "李四",
            "021-66667777",
            "13900139000",
            "上海市静安区某某弄12号",
            "lisi@example.com",
            "高腰阔腿休闲裤 S码",
            128.5,
            "退款成功",
            "是",
            "圆通速递",
            float(88001234567890),
            "2026-01-16 09:00:00",
            "2026-01-15 18:30:00",
            "newAutoRefund:1",
            "加急",
        ]
    )
    wb.save(str(raw_xlsx))
    wb.close()

    # 通过命令行子进程方式直接模拟商家执行 `python tools/desensitize.py 导出表.xlsx 脱敏后表.xlsx`
    script_path = Path(__file__).resolve().parent.parent / "tools" / "desensitize.py"
    proc = subprocess.run(
        [sys.executable, str(script_path), str(raw_xlsx), str(clean_xlsx)],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert "[脱敏完成]" in proc.stdout
    assert clean_xlsx.exists()

    wb_out = load_workbook(str(clean_xlsx), data_only=True)
    ws_out = wb_out.active
    out_rows = list(ws_out.iter_rows(values_only=True))
    out_headers = list(out_rows[0])

    # 断言白名单列完整、所有敏感列已彻底剔除
    expected_headers = [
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
        "订单属性",
    ]
    assert out_headers == expected_headers
    for sensitive_col in ("收货人姓名", "联系电话", "收货人手机", "收货地址", "买家支付宝账号", "客服内部备注"):
        assert sensitive_col not in out_headers

    # 断言单号列全部为纯字符串且格式为 '@'，无 '.0' 或 'E+' 科学计数法
    r1, r2 = out_rows[1], out_rows[2]
    assert r1[0] == "1988888888888888889"
    assert r1[1] == "3899999999999999997"
    assert r1[8] == "75812345678901"

    assert r2[0] == "1900000000000005"
    assert r2[1] == "3800000000000000000"
    assert r2[8] == "88001234567890"

    for row_idx in (2, 3):
        for col_idx in (1, 2, 9):
            cell = ws_out.cell(row=row_idx, column=col_idx)
            assert isinstance(cell.value, str)
            assert cell.number_format == "@"
            assert "E+" not in cell.value.upper()
            assert not cell.value.endswith(".0")
    wb_out.close()

    # 断言脱敏后的表可直接无缝导入主程序数据库
    db_path = tmp_path / "verify_import.db"
    init_db(db_path)
    with get_connection(db_path) as conn:
        rep = import_orders_file(clean_xlsx, conn)
        assert rep.inserted_count == 2
        saved = {r["refund_id"]: r for r in fetch_all_refunds(conn)}
        assert "1988888888888888889" in saved
        assert saved["1900000000000005"]["is_fast_refund"] == 1


def test_desensitize_rejects_same_input_and_output_path(tmp_path: Path) -> None:
    raw_csv = tmp_path / "same.csv"
    raw_csv.write_text("退款编号,订单编号\n1001,2001\n", encoding="utf-8")
    script_path = Path(__file__).resolve().parent.parent / "tools" / "desensitize.py"
    proc = subprocess.run(
        [sys.executable, str(script_path), str(raw_csv), str(raw_csv)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode != 0
    assert "不能覆盖原始输入文件" in proc.stderr


def test_desensitize_csv_scientific_notation_rescue(tmp_path: Path) -> None:
    in_csv = tmp_path / "sci.csv"
    out_csv = tmp_path / "sci_clean.csv"
    in_csv.write_text(
        "退款编号,订单编号,联系电话,收货地址,退货物流公司,退货物流单号\n"
        "1.90000000000000E+18,3800000000000000009,13800001111,杭州市某街道,顺丰速运,SF123456789\n",
        encoding="utf-8",
    )
    res = desensitize_file(in_csv, out_csv)
    assert res.kept_columns == ["退款编号", "订单编号", "退货物流公司", "退货物流单号"]
    assert res.dropped_columns == ["联系电话", "收货地址"]
    content = out_csv.read_text(encoding="utf-8-sig")
    assert "1900000000000000000,3800000000000000009,顺丰速运,SF123456789" in content
    assert "13800001111" not in content
    assert "杭州市某街道" not in content
