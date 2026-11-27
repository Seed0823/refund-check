from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import Depends, FastAPI, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app.config import Settings, load_settings
from app.db import (
    fetch_all_refunds,
    get_connection,
    get_daily_usage,
    init_db,
    update_review_status,
)
from app.exporter import export_screening_excel
from app.importer import import_orders_file
from app.logistics.base import LogisticsProvider
from app.rules import (
    ANOMALY_TAGS,
    RISK_TAG_META,
    UNVERIFIABLE_STATUSES,
    classify_severity_label,
)
from app.service import run_screening
from app.web.auth import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    LoginRequiredError,
    build_auth_dependency,
    create_session_token,
    print_startup_auth_warning_if_needed,
    verify_credentials,
    verify_session_token,
)

TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"


def _enrich_order_for_view(row: dict[str, Any]) -> dict[str, Any]:
    tags: list[str] = row.get("risk_tags_list", [])
    is_fast = bool(row.get("is_fast_refund"))
    trace_status = str(row.get("trace_status") or "")

    tag_badges = [
        {
            "code": t,
            "label": RISK_TAG_META.get(t, {}).get("label", t),
            "is_anomaly": bool(RISK_TAG_META.get(t, {}).get("is_anomaly", False)),
        }
        for t in tags
    ]

    is_suspicious = bool(set(tags) & ANOMALY_TAGS)
    is_reminder = bool(tags) and not is_suspicious
    is_unverifiable = trace_status in UNVERIFIABLE_STATUSES

    if is_suspicious:
        row_class = "row-anomaly"
    elif is_reminder:
        row_class = "row-reminder"
    elif is_fast:
        row_class = "row-fast"
    elif is_unverifiable:
        row_class = "row-unverifiable"
    else:
        row_class = "row-normal"

    # 解析留证轨迹供页面折叠查看
    trace_preview: list[str] = []
    raw_trace = str(row.get("trace_json") or "").strip()
    if raw_trace:
        try:
            parsed = json.loads(raw_trace)
            for item in (parsed.get("data") or [])[:8]:
                if isinstance(item, dict):
                    t_val = item.get("ftime") or item.get("time") or ""
                    area_val = f"[{item.get('areaName')}] " if item.get("areaName") else ""
                    ctx_val = item.get("context") or ""
                    trace_preview.append(f"{t_val} {area_val}{ctx_val}".strip())
        except Exception:
            pass

    enriched = dict(row)
    enriched["tag_badges"] = tag_badges
    enriched["severity_label"] = classify_severity_label(tags)
    enriched["is_suspicious"] = is_suspicious
    enriched["is_reminder"] = is_reminder
    enriched["is_unverifiable"] = is_unverifiable
    enriched["needs_review"] = bool(tags) or is_unverifiable
    enriched["row_class"] = row_class
    enriched["trace_preview"] = trace_preview
    return enriched


def _sort_key(item: dict[str, Any]) -> tuple[int, str]:
    # 疑似异常置顶 -> 低优提醒/待核对次之 -> 无法核验 -> 极速退款 -> 普通正常/跳过
    if item["is_suspicious"]:
        prio = 0
    elif item["is_reminder"]:
        prio = 1
    elif item["is_unverifiable"]:
        prio = 2
    elif item.get("is_fast_refund"):
        prio = 3
    else:
        prio = 4
    return (prio, str(item.get("refund_id", "")))


def create_app(
    settings: Settings | None = None,
    logistics_provider: LogisticsProvider | None = None,
) -> FastAPI:
    cfg = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app_instance: FastAPI):
        init_db(app_instance.state.settings.db_path)
        print_startup_auth_warning_if_needed(app_instance.state.settings)
        yield

    app_instance = FastAPI(
        title="退货退款事后筛查台",
        docs_url=None,
        redoc_url=None,
        lifespan=lifespan,
    )
    app_instance.state.settings = cfg
    app_instance.state.logistics_provider = logistics_provider
    templates = Jinja2Templates(directory=str(TEMPLATES_DIR))

    # 启动即检查一次，确保直接实例化（含部分不跑 lifespan 的测试场景）也能看到未配密码警告与建表
    init_db(cfg.db_path)
    print_startup_auth_warning_if_needed(cfg)

    auth_dep = build_auth_dependency(lambda req: req.app.state.settings)

    @app_instance.exception_handler(LoginRequiredError)
    def handle_login_required(_request: Request, _exc: LoginRequiredError) -> RedirectResponse:
        return RedirectResponse(url="/login", status_code=303)

    @app_instance.get("/login", response_class=HTMLResponse)
    def login_page(request: Request) -> Any:
        cur_settings: Settings = request.app.state.settings
        if not cur_settings.app_password:
            return RedirectResponse(url="/", status_code=303)
        existing_user = verify_session_token(
            request.cookies.get(SESSION_COOKIE_NAME),
            cur_settings,
        )
        if existing_user:
            return RedirectResponse(url="/", status_code=303)
        return templates.TemplateResponse(
            request=request,
            name="login.html",
            context={"error": "", "username": ""},
        )

    @app_instance.post("/login", response_class=HTMLResponse)
    def login_submit(
        request: Request,
        username: str = Form(default=""),
        password: str = Form(default=""),
    ) -> Any:
        cur_settings: Settings = request.app.state.settings
        if not cur_settings.app_password:
            return RedirectResponse(url="/", status_code=303)

        if not verify_credentials(username, password, cur_settings):
            return templates.TemplateResponse(
                request=request,
                name="login.html",
                context={"error": "账号或密码错误，请重新输入", "username": username.strip()},
                status_code=401,
            )

        token = create_session_token(cur_settings)
        resp = RedirectResponse(url="/", status_code=303)
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=token,
            max_age=SESSION_TTL_SECONDS,
            httponly=True,
            samesite="lax",
            path="/",
        )
        return resp

    @app_instance.post("/logout")
    @app_instance.get("/logout")
    def logout() -> RedirectResponse:
        resp = RedirectResponse(url="/login", status_code=303)
        resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
        return resp

    @app_instance.get("/", response_class=HTMLResponse)
    def index_page(
        request: Request,
        tag: str = Query(default="", description="按风险标签筛选"),
        only_pending: str = Query(default="", description="只看待核对(1=开启)"),
        msg: str = Query(default=""),
        err: str = Query(default=""),
        _user: str = Depends(auth_dep),
    ) -> HTMLResponse:
        cur_settings: Settings = request.app.state.settings
        today_str = datetime.now().strftime("%Y-%m-%d")

        with get_connection(cur_settings.db_path) as conn:
            raw_orders = fetch_all_refunds(conn)
            daily_used = get_daily_usage(conn, today_str)

        all_enriched = sorted((_enrich_order_for_view(r) for r in raw_orders), key=_sort_key)

        # 全局统计卡片数据
        stats = {
            "total": len(all_enriched),
            "suspicious": sum(1 for r in all_enriched if r["is_suspicious"]),
            "reminder": sum(1 for r in all_enriched if r["is_reminder"]),
            "pending_review": sum(
                1
                for r in all_enriched
                if r["needs_review"] and r.get("review_status") == "待核对"
            ),
            "fast_refund": sum(1 for r in all_enriched if r.get("is_fast_refund")),
            "unverifiable": sum(1 for r in all_enriched if r["is_unverifiable"]),
            "daily_used": daily_used,
            "daily_cap": cur_settings.logistics_daily_cap,
            "cap_reached": daily_used >= cur_settings.logistics_daily_cap,
        }

        # 应用筛选条件
        only_pending_bool = only_pending in ("1", "true", "on", "yes")
        tag_clean = tag.strip()

        filtered = all_enriched
        if tag_clean == "__FAST_REFUND__":
            filtered = [r for r in filtered if r.get("is_fast_refund")]
        elif tag_clean == "__UNVERIFIABLE__":
            filtered = [r for r in filtered if r["is_unverifiable"]]
        elif tag_clean:
            filtered = [r for r in filtered if tag_clean in r.get("risk_tags_list", [])]

        if only_pending_bool:
            filtered = [
                r
                for r in filtered
                if r["needs_review"] and r.get("review_status") == "待核对"
            ]

        tag_options = [
            {"code": code, "label": meta["label"]}
            for code, meta in RISK_TAG_META.items()
        ]

        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "orders": filtered,
                "stats": stats,
                "tag_options": tag_options,
                "current_tag": tag_clean,
                "only_pending": only_pending_bool,
                "msg": msg,
                "err": err,
                "auth_unconfigured": not bool(cur_settings.app_password),
                "return_cities_str": " / ".join(cur_settings.return_cities),
            },
        )

    @app_instance.post("/upload")
    async def upload_and_screen(
        request: Request,
        file: UploadFile = File(...),
        _user: str = Depends(auth_dep),
    ) -> RedirectResponse:
        cur_settings: Settings = request.app.state.settings
        filename = Path(file.filename or "").name
        suffix = Path(filename).suffix.lower()
        if suffix not in (".xlsx", ".csv"):
            q = urlencode({"err": f"仅支持上传 .xlsx 或 .csv 表格（收到: {filename or '空文件'}）"})
            return RedirectResponse(url=f"/?{q}", status_code=303)

        tmp_dir = cur_settings.output_dir / "_tmp_uploads"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tmp_file = tmp_dir / f"upload_{uuid.uuid4().hex}{suffix}"

        try:
            content = await file.read()
            tmp_file.write_bytes(content)

            with get_connection(cur_settings.db_path) as conn:
                imp_report = import_orders_file(tmp_file, conn)
                scan_summary = run_screening(
                    conn=conn,
                    settings=cur_settings,
                    provider=request.app.state.logistics_provider,
                )
        except Exception as exc:
            q = urlencode({"err": f"导入或筛查失败：{exc}"})
            return RedirectResponse(url=f"/?{q}", status_code=303)
        finally:
            if tmp_file.exists():
                tmp_file.unlink()

        summary_msg = (
            f"本次导入报告（{filename}）：总计 {imp_report.total_rows} 行 | "
            f"新增 {imp_report.inserted_count} 单 | 幂等更新 {imp_report.updated_count} 单 | "
            f"跳过 {imp_report.skipped_total} 行（空行 {imp_report.skipped_empty_rows} / 缺单号 {imp_report.skipped_missing_id_rows}） | "
            f"当前筛查命中需关注 {scan_summary.flagged_total} 单"
            f"（疑似异常 {scan_summary.suspicious_anomaly_count} 单，低优提醒/转核对 {scan_summary.reminder_only_count} 单）"
        )
        q = urlencode({"msg": summary_msg})
        return RedirectResponse(url=f"/?{q}", status_code=303)

    @app_instance.post("/review/{refund_id}")
    def submit_review(
        refund_id: str,
        request: Request,
        review_status: str = Form(...),
        review_note: str = Form(default=""),
        return_tag: str = Form(default=""),
        return_only_pending: str = Form(default=""),
        _user: str = Depends(auth_dep),
    ) -> RedirectResponse:
        cur_settings: Settings = request.app.state.settings
        base_params: dict[str, str] = {}
        if return_tag:
            base_params["tag"] = return_tag
        if return_only_pending:
            base_params["only_pending"] = return_only_pending

        try:
            with get_connection(cur_settings.db_path) as conn:
                updated = update_review_status(
                    conn=conn,
                    refund_id=refund_id,
                    review_status=review_status,
                    review_note=review_note,
                )
            if not updated:
                base_params["err"] = f"未找到退款单：{refund_id}"
            else:
                base_params["msg"] = f"退款单 {refund_id} 已更新复核状态为【{review_status}】"
        except ValueError as exc:
            base_params["err"] = str(exc)

        q = urlencode(base_params)
        return RedirectResponse(url=f"/?{q}" if q else "/", status_code=303)

    @app_instance.get("/export")
    def export_excel(
        request: Request,
        _user: str = Depends(auth_dep),
    ) -> FileResponse:
        cur_settings: Settings = request.app.state.settings
        with get_connection(cur_settings.db_path) as conn:
            all_rows = fetch_all_refunds(conn)

        flagged: list[dict[str, Any]] = []
        fast_group: list[dict[str, Any]] = []
        unverifiable: list[dict[str, Any]] = []

        for r in all_rows:
            if r.get("trace_status") == "SKIPPED":
                continue
            if r.get("is_fast_refund"):
                fast_group.append(r)
                continue
            if r.get("trace_status") in UNVERIFIABLE_STATUSES:
                unverifiable.append(r)
            if r.get("risk_tags_list"):
                flagged.append(r)

        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"疑似异常筛查清单_{ts}.xlsx"
        out_path = cur_settings.output_dir / filename
        export_screening_excel(
            output_path=out_path,
            flagged_orders=flagged,
            fast_refund_orders=fast_group,
            unverifiable_orders=unverifiable,
        )
        return FileResponse(
            path=str(out_path),
            filename=filename,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )

    return app_instance


app = create_app()
