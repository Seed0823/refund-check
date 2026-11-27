from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import sys
import time
from typing import Callable

from fastapi import Request

from app.config import Settings

SESSION_COOKIE_NAME = "refund_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600  # 7天有效


class LoginRequiredError(Exception):
    """未登录或会话签名失效时抛出，由全局异常处理器统一跳转 /login。"""


def print_startup_auth_warning_if_needed(settings: Settings) -> None:
    """未配置 APP_PASSWORD 时在启动终端打印醒目安全警告。"""
    if not settings.app_password:
        border = "!" * 76
        msg = (
            f"\n{border}\n"
            "!!! [安全警告 / SECURITY WARNING] 当前 .env 未配置 APP_PASSWORD ！\n"
            "!!! 网页端登录密码保护未启用，严禁在无密码状态下暴露到公网 IP！\n"
            "!!! 请在 .env 中设置 APP_USER 与强密码 APP_PASSWORD 后重启服务。\n"
            f"{border}\n"
        )
        print(msg, file=sys.stderr, flush=True)


def _derive_signing_key(settings: Settings) -> bytes:
    raw = f"refund-check-session-v1|{settings.app_user}|{settings.app_password}"
    return hashlib.sha256(raw.encode("utf-8")).digest()


def create_session_token(
    settings: Settings,
    ttl_seconds: int = SESSION_TTL_SECONDS,
    now_ts: int | None = None,
) -> str:
    """生成带 HMAC-SHA256 签名的防篡改 session token（格式：base64url(payload).hex_sig）。"""
    issued_at = int(now_ts if now_ts is not None else time.time())
    payload = {
        "u": settings.app_user,
        "iat": issued_at,
        "exp": issued_at + ttl_seconds,
    }
    payload_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    sig = hmac.new(
        _derive_signing_key(settings),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    return f"{payload_b64}.{sig}"


def verify_session_token(
    token: str | None,
    settings: Settings,
    now_ts: int | None = None,
) -> str | None:
    """校验签名 session cookie；合法且未过期返回用户名，否则返回 None。"""
    if not token or "." not in token:
        return None
    payload_b64, given_sig = token.rsplit(".", 1)
    if not payload_b64 or not given_sig:
        return None

    expected_sig = hmac.new(
        _derive_signing_key(settings),
        payload_b64.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    if not secrets.compare_digest(given_sig, expected_sig):
        return None

    try:
        padding = "=" * (-len(payload_b64) % 4)
        raw_bytes = base64.urlsafe_b64decode((payload_b64 + padding).encode("ascii"))
        data = json.loads(raw_bytes.decode("utf-8"))
    except Exception:
        return None

    username = str(data.get("u") or "")
    exp = int(data.get("exp") or 0)
    current_ts = int(now_ts if now_ts is not None else time.time())
    if current_ts >= exp:
        return None

    if not secrets.compare_digest(username.encode("utf-8"), settings.app_user.encode("utf-8")):
        return None
    return username


def verify_credentials(username: str, password: str, settings: Settings) -> bool:
    """安全比对表单提交的账号密码。"""
    user_ok = secrets.compare_digest(
        (username or "").strip().encode("utf-8"),
        settings.app_user.encode("utf-8"),
    )
    pass_ok = secrets.compare_digest(
        (password or "").encode("utf-8"),
        settings.app_password.encode("utf-8"),
    )
    return user_ok and pass_ok


def build_auth_dependency(settings_getter: Callable[[Request], Settings]) -> Callable[..., str]:
    """构建路由鉴权依赖：未配置密码时放行；配置密码后校验签名 cookie，失败抛 LoginRequiredError 跳 /login。"""

    def verify_auth(request: Request) -> str:
        settings = settings_getter(request)
        if not settings.app_password:
            return settings.app_user

        token = request.cookies.get(SESSION_COOKIE_NAME)
        user = verify_session_token(token, settings)
        if not user:
            raise LoginRequiredError()
        return user

    return verify_auth
