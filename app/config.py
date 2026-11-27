from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _split_csv_env(raw: str) -> list[str]:
    if not raw:
        return []
    normalized = raw.replace("，", ",").replace(";", ",").replace("；", ",")
    return [item.strip() for item in normalized.split(",") if item.strip()]


def _resolve_path(root: Path, raw_path: str, default_rel: str) -> Path:
    val = (raw_path or default_rel).strip()
    p = Path(val)
    return p if p.is_absolute() else (root / p)


@dataclass
class Settings:
    project_root: Path = PROJECT_ROOT
    db_path: Path = field(default_factory=lambda: PROJECT_ROOT / "data" / "refund.db")
    output_dir: Path = field(default_factory=lambda: PROJECT_ROOT / "output")
    return_cities: list[str] = field(default_factory=lambda: ["杭州市"])
    return_districts: list[str] = field(default_factory=list)
    no_trace_hours: float = 48.0
    logistics_provider: str = "mock"
    logistics_daily_cap: int = 2000
    logistics_cache_ttl_hours: float = 24.0
    kuaidi100_key: str = ""
    kuaidi100_customer: str = ""
    wecom_webhook_url: str = ""
    app_user: str = "admin"
    app_password: str = ""


def load_settings(env_file: Path | None = None, override: bool = False) -> Settings:
    target_env = env_file or (PROJECT_ROOT / ".env")
    if target_env.exists():
        load_dotenv(dotenv_path=target_env, override=override)

    cities = _split_csv_env(os.getenv("RETURN_CITIES", "杭州市"))
    districts = _split_csv_env(os.getenv("RETURN_DISTRICTS", ""))

    return Settings(
        project_root=PROJECT_ROOT,
        db_path=_resolve_path(PROJECT_ROOT, os.getenv("DB_PATH", ""), "data/refund.db"),
        output_dir=_resolve_path(PROJECT_ROOT, os.getenv("OUTPUT_DIR", ""), "output"),
        return_cities=cities or ["杭州市"],
        return_districts=districts,
        no_trace_hours=float(os.getenv("NO_TRACE_HOURS", "48")),
        logistics_provider=os.getenv("LOGISTICS_PROVIDER", "mock").strip().lower() or "mock",
        logistics_daily_cap=int(os.getenv("LOGISTICS_DAILY_CAP", "2000")),
        logistics_cache_ttl_hours=float(os.getenv("LOGISTICS_CACHE_TTL_HOURS", "24")),
        kuaidi100_key=os.getenv("KUAIDI100_KEY", "").strip(),
        kuaidi100_customer=os.getenv("KUAIDI100_CUSTOMER", "").strip(),
        wecom_webhook_url=os.getenv("WECOM_WEBHOOK_URL", "").strip(),
        app_user=os.getenv("APP_USER", "admin").strip() or "admin",
        app_password=os.getenv("APP_PASSWORD", "").strip(),
    )
