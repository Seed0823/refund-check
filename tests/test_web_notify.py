from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.config import Settings
from app.db import fetch_all_refunds, get_connection
from app.logistics.mock import MockLogisticsProvider
from app.web.auth import SESSION_COOKIE_NAME
from app.web.main import create_app


def _build_test_client(tmp_path: Path, password: str = "s3cr3t_pass") -> tuple[TestClient, Settings]:
    settings = Settings(
        db_path=tmp_path / "web_test.db",
        output_dir=tmp_path / "web_output",
        return_cities=["杭州市"],
        return_districts=[],
        no_trace_hours=48.0,
        logistics_provider="mock",
        app_user="merchant_admin",
        app_password=password,
    )
    app = create_app(settings=settings, logistics_provider=MockLogisticsProvider())
    return TestClient(app), settings


def _login_client(client: TestClient, username: str = "merchant_admin", password: str = "pass_888") -> None:
    resp = client.post(
        "/login",
        data={"username": username, "password": password},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"
    assert SESSION_COOKIE_NAME in client.cookies


def test_unauthenticated_redirects_to_login_and_signed_cookie_auth_flow(tmp_path: Path) -> None:
    client, _ = _build_test_client(tmp_path, password="strong_password_123")

    # 1. 未登录访问任何受保护页面均自动跳 /login
    for path in ("/", "/export"):
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/login"

    r_post = client.post(
        "/review/1900000000000000001",
        data={"review_status": "确认异常"},
        follow_redirects=False,
    )
    assert r_post.status_code == 303
    assert r_post.headers["location"] == "/login"

    # 2. /login 页面正常打开，包含适配手机/微信内置浏览器的 viewport 与原生 POST 表单
    login_page = client.get("/login")
    assert login_page.status_code == 200
    assert 'name="viewport"' in login_page.text
    assert 'action="/login"' in login_page.text
    assert 'autocapitalize="none"' in login_page.text

    # 3. 错误密码登录失败，提示错误且不种 cookie
    bad_login = client.post(
        "/login",
        data={"username": "merchant_admin", "password": "wrong_password"},
        follow_redirects=False,
    )
    assert bad_login.status_code == 401
    assert "账号或密码错误" in bad_login.text
    assert SESSION_COOKIE_NAME not in client.cookies

    # 4. 正确密码登录成功，种带签名的 session cookie 并跳回首页
    ok_login = client.post(
        "/login",
        data={"username": "merchant_admin", "password": "strong_password_123"},
        follow_redirects=False,
    )
    assert ok_login.status_code == 303
    assert ok_login.headers["location"] == "/"
    raw_cookie = client.cookies.get(SESSION_COOKIE_NAME)
    assert raw_cookie and "." in raw_cookie

    # 登录后正常访问首页
    resp_home = client.get("/", follow_redirects=False)
    assert resp_home.status_code == 200
    assert "退货退款订单事后筛查台" in resp_home.text

    # 5. 篡改 cookie 签名后自动失效并跳回 /login
    client.cookies.clear()
    client.cookies.set(SESSION_COOKIE_NAME, raw_cookie[:-4] + "0000")
    resp_tampered = client.get("/", follow_redirects=False)
    assert resp_tampered.status_code == 303
    assert resp_tampered.headers["location"] == "/login"

    # 6. 重新登录并测试退出登录
    client.cookies.clear()
    _login_client(client, "merchant_admin", "strong_password_123")
    resp_logout = client.post("/logout", follow_redirects=False)
    assert resp_logout.status_code == 303
    assert resp_logout.headers["location"] == "/login"
    assert client.get("/", follow_redirects=False).status_code == 303


def test_startup_prints_prominent_warning_when_password_empty(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _build_test_client(tmp_path, password="")
    captured = capsys.readouterr()
    assert "安全警告" in captured.err
    assert "APP_PASSWORD" in captured.err


def test_upload_sample_filters_review_persistence_and_excel_download(tmp_path: Path) -> None:
    client, settings = _build_test_client(tmp_path, password="pass_888")
    _login_client(client, username="merchant_admin", password="pass_888")

    # 1. 上传第 1 轮样本 CSV，自动完成导入 + 筛查并跳回列表页展示导入报告
    sample_csv = settings.project_root / "data" / "sample_orders.csv"
    with sample_csv.open("rb") as f:
        resp_up = client.post(
            "/upload",
            files={"file": ("sample_orders.csv", f, "text/csv")},
            follow_redirects=True,
        )
    assert resp_up.status_code == 200
    assert "本次导入报告（sample_orders.csv）" in resp_up.text
    assert "当前筛查命中需关注 5 单" in resp_up.text
    assert "疑似异常：超时无揽收轨迹" in resp_up.text
    assert "疑似异常：中途改址/转寄" in resp_up.text
    assert "疑似异常：签收城市不符" in resp_up.text
    assert "低优提醒：一号多单(常见合包)" in resp_up.text
    assert "row-anomaly" in resp_up.text
    assert "白嫖" not in resp_up.text

    # 2. 按标签筛选（NO_TRACE 仅返回 1900000000000000002）
    resp_tag = client.get("/?tag=NO_TRACE")
    assert resp_tag.status_code == 200
    assert "1900000000000000002" in resp_tag.text
    assert "1900000000000000003" not in resp_tag.text

    # 3. 提交人工复核：【确认异常】入库并持久化
    resp_confirm = client.post(
        "/review/1900000000000000002",
        data={"review_status": "确认异常", "review_note": "核实48h无揽收，准备申诉"},
        follow_redirects=True,
    )
    assert resp_confirm.status_code == 200
    assert "已更新复核状态为【确认异常】" in resp_confirm.text

    # 4. 提交人工复核：【误判】未填原因时必须拦截且不得入库
    resp_false_empty = client.post(
        "/review/1900000000000000005",
        data={"review_status": "误判", "review_note": "   "},
        follow_redirects=True,
    )
    assert resp_false_empty.status_code == 200
    assert "必须填写误判原因" in resp_false_empty.text

    with get_connection(settings.db_path) as conn:
        rows_mid = {r["refund_id"]: r for r in fetch_all_refunds(conn)}
        assert rows_mid["1900000000000000002"]["review_status"] == "确认异常"
        assert rows_mid["1900000000000000005"]["review_status"] == "待核对"

    # 5. 提交人工复核：【误判】填写原因后成功入库，刷新页面状态保留
    resp_false_ok = client.post(
        "/review/1900000000000000005",
        data={"review_status": "误判", "review_note": "仓库拆包核实两件衣服合寄"},
        follow_redirects=True,
    )
    assert resp_false_ok.status_code == 200
    assert "仓库拆包核实两件衣服合寄" in resp_false_ok.text

    with get_connection(settings.db_path) as conn:
        rows_after = {r["refund_id"]: r for r in fetch_all_refunds(conn)}
        assert rows_after["1900000000000000005"]["review_status"] == "误判"
        assert rows_after["1900000000000000005"]["review_note"] == "仓库拆包核实两件衣服合寄"

    # 6. “只看待核对”筛选：已复核的 002 与 005 不再出现，未复核的 003/004/006 仍在
    resp_pending = client.get("/?only_pending=1")
    assert resp_pending.status_code == 200
    assert "1900000000000000002" not in resp_pending.text
    assert "1900000000000000005" not in resp_pending.text
    assert "1900000000000000003" in resp_pending.text
    assert "1900000000000000004" in resp_pending.text
    assert "1900000000000000006" in resp_pending.text

    # 7. 下载筛查清单 Excel 校验
    resp_dl = client.get("/export")
    assert resp_dl.status_code == 200
    wb = load_workbook(BytesIO(resp_dl.content), data_only=True)
    ws = wb["疑似异常及待核对清单"]
    excel_rows = list(ws.iter_rows(values_only=True))
    assert len(excel_rows) == 6
    by_rid = {r[0]: r for r in excel_rows[1:]}
    assert by_rid["1900000000000000002"][15] == "确认异常"
    assert by_rid["1900000000000000005"][15] == "误判"
    assert by_rid["1900000000000000005"][16] == "仓库拆包核实两件衣服合寄"
    wb.close()
