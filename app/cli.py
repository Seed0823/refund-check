from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from app.config import Settings, load_settings
from app.db import get_connection, init_db
from app.exporter import export_screening_excel
from app.importer import ImportReport, import_orders_file
from app.logistics import LogisticsService
from app.logistics.kuaidi100 import Kuaidi100Provider
from app.rules import RISK_TAG_META, classify_severity_label, format_tag_labels
from app.service import ScanSummary, run_screening


def _ensure_utf8_stdout() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass


def _print_import_report(report: ImportReport) -> None:
    print("=" * 72)
    print(f"[1/3] 导入完成：{report.file_path}")
    print(
        f"  总数据行: {report.total_rows} | 有效行: {report.valid_rows} "
        f"(新增入库: {report.inserted_count}, 幂等更新: {report.updated_count}, "
        f"表内重复单号: {report.in_file_duplicate_count}, 单号全角/空格清洗: {report.normalized_id_rows}) | "
        f"跳过总计: {report.skipped_total} (空行: {report.skipped_empty_rows}, 缺单号: {report.skipped_missing_id_rows})"
    )
    for detail in report.skip_details[:10]:
        print(f"    - {detail}")


def _print_scan_summary(summary: ScanSummary) -> None:
    print("-" * 72)
    print("[2/3] 物流核验与规则筛查完成")
    print(
        f"  库内总单数: {summary.total_orders} | 跳过(仅退款/无单号): {summary.skipped_count} | "
        f"极速退款单独分组: {summary.fast_refund_count} | 无法核验/待重试: {summary.unverifiable_count}"
    )
    print(
        f"  物流接口调用: {summary.api_query_count} 次 | SQLite缓存命中: {summary.cache_hit_count} 次"
    )
    print(
        f"  筛查需关注总计: {summary.flagged_total} 单 "
        f"（疑似异常: {summary.suspicious_anomaly_count} 单，低优提醒/转人工核对: {summary.reminder_only_count} 单）"
    )
    if summary.tag_counts:
        parts = [
            f"{RISK_TAG_META.get(k, {}).get('label', k)}({k}): {v}单"
            for k, v in summary.tag_counts.items()
        ]
        print("  标签分布: " + " | ".join(parts))

    if summary.flagged_orders:
        print("\n  【疑似异常及待核对明细】")
        for idx, row in enumerate(summary.flagged_orders, start=1):
            tags = row.get("risk_tags_list", [])
            severity = classify_severity_label(tags)
            labels = format_tag_labels(tags)
            print(
                f"  {idx}. [{severity}] 退款编号={row['refund_id']} | 订单编号={row['tid']} | "
                f"买家={row['buyer_nick']} | 金额=¥{row['refund_fee']} | "
                f"物流={row['company_name']}:{row['sid']} | 标签={labels}"
            )
            if row.get("verify_note"):
                print(f"     核验说明: {row['verify_note']}")


def cmd_demo(settings: Settings) -> int:
    # demo 强制使用 mock 物流与标准样本表验证全链路
    demo_settings = replace(settings, logistics_provider="mock")
    sample_csv = demo_settings.project_root / "data" / "sample_orders.csv"
    if not sample_csv.exists():
        print(f"错误：未找到样本文件 {sample_csv}", file=sys.stderr)
        return 1

    init_db(demo_settings.db_path)
    with get_connection(demo_settings.db_path) as conn:
        report = import_orders_file(sample_csv, conn)
        _print_import_report(report)

        summary = run_screening(conn, demo_settings)
        _print_scan_summary(summary)

    out_path = demo_settings.output_dir / "疑似异常筛查清单_demo.xlsx"
    export_screening_excel(
        output_path=out_path,
        flagged_orders=summary.flagged_orders,
        fast_refund_orders=summary.fast_refund_orders,
        unverifiable_orders=summary.unverifiable_orders,
    )
    print("-" * 72)
    print(f"[3/3] 疑似异常筛查清单已导出：{out_path}")
    print("=" * 72)
    return 0


def cmd_import(settings: Settings, file_arg: str) -> int:
    target = Path(file_arg)
    if not target.exists():
        print(f"错误：文件不存在 {target}", file=sys.stderr)
        return 1
    init_db(settings.db_path)
    with get_connection(settings.db_path) as conn:
        report = import_orders_file(target, conn)
        _print_import_report(report)
    return 0


def cmd_scan(settings: Settings) -> int:
    init_db(settings.db_path)
    with get_connection(settings.db_path) as conn:
        summary = run_screening(conn, settings)
        _print_scan_summary(summary)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = settings.output_dir / f"疑似异常筛查清单_{ts}.xlsx"
    export_screening_excel(
        output_path=out_path,
        flagged_orders=summary.flagged_orders,
        fast_refund_orders=summary.fast_refund_orders,
        unverifiable_orders=summary.unverifiable_orders,
    )
    print(f"[导出完成] {out_path}")
    return 0


def cmd_query_one(
    settings: Settings,
    company_name: str,
    sid: str,
    phone_tail: str = "",
    bypass_cache: bool = False,
) -> int:
    """使用快递100真实接口单查一个运单号，打印结构化解析结果与原始返回 JSON 供官网逐条核对。"""
    init_db(settings.db_path)
    provider = Kuaidi100Provider(
        key=settings.kuaidi100_key,
        customer=settings.kuaidi100_customer,
    )
    svc = LogisticsService(settings=settings, provider=provider)

    with get_connection(settings.db_path) as conn:
        if bypass_cache:
            res = provider.query(sid=sid, company_name=company_name, receiver_phone_tail=phone_tail)
        else:
            res = svc.query_with_cache(
                conn=conn,
                sid=sid,
                company_name=company_name,
                receiver_phone_tail=phone_tail,
            )
            conn.commit()

    print("=" * 72)
    print(f"[单号实测] 物流公司={company_name} -> com={res.carrier_code or 'None'} | 单号={sid}")
    print(
        f"  解析状态={res.status} | 已签收={res.is_signed} | "
        f"签收城市={res.signed_city or '-'} | 签收区县={res.signed_district or '-'} | "
        f"命中缓存={res.from_cache}"
    )
    if res.error_msg:
        print(f"  错误信息={res.error_msg}")
    if res.traces:
        print(f"\n  【解析轨迹共 {len(res.traces)} 条（倒序）】")
        for idx, n in enumerate(res.traces, start=1):
            area_str = f" [{n.area_name}]" if n.area_name else ""
            print(f"  {idx}. {n.time}{area_str} {n.context}")
    print("\n  【快递100 原始返回 JSON】")
    print(res.raw_json)
    print("=" * 72)
    return 0 if res.status in ("OK", "NO_TRACE") else 2


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="淘宝退货退款事后筛查工具 CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="使用样本 CSV + Mock 物流跑通导入、筛查与 Excel 导出")

    p_imp = sub.add_parser("import", help="导入千牛导出的退款表 (.xlsx / .csv)")
    p_imp.add_argument("file", help="待导入的表格路径")

    sub.add_parser("scan", help="对数据库中的退款单执行物流核验并导出筛查清单")

    p_one = sub.add_parser("query-one", help="使用快递100真实接口单查一个真实单号并打印原始JSON")
    p_one.add_argument("company", help="快递公司中文名（如 中通快递 / 圆通速递 / 顺丰速运）")
    p_one.add_argument("sid", help="快递单号")
    p_one.add_argument("--phone-tail", default="", help="收/寄件人手机号后四位（顺丰必填）")
    p_one.add_argument("--no-cache", action="store_true", help="跳过本地缓存直接单查一次")
    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = load_settings()

    if args.command == "demo":
        return cmd_demo(settings)
    if args.command == "import":
        return cmd_import(settings, args.file)
    if args.command == "scan":
        return cmd_scan(settings)
    if args.command == "query-one":
        return cmd_query_one(
            settings,
            company_name=args.company,
            sid=args.sid,
            phone_tail=args.phone_tail,
            bypass_cache=args.no_cache,
        )
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
