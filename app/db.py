from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS refunds (
    refund_id TEXT PRIMARY KEY,
    tid TEXT NOT NULL,
    oid TEXT NOT NULL DEFAULT '',
    buyer_nick TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT '',
    refund_fee TEXT NOT NULL DEFAULT '0.00',
    status TEXT NOT NULL DEFAULT '',
    has_good_return TEXT NOT NULL DEFAULT '',
    company_name TEXT NOT NULL DEFAULT '',
    sid TEXT NOT NULL DEFAULT '',
    receiver_phone_tail TEXT NOT NULL DEFAULT '',
    attribute TEXT NOT NULL DEFAULT '',
    is_fast_refund INTEGER NOT NULL DEFAULT 0,
    sid_filled_at TEXT NOT NULL DEFAULT '',
    created TEXT NOT NULL DEFAULT '',
    trace_status TEXT NOT NULL DEFAULT 'PENDING',
    signed_city TEXT NOT NULL DEFAULT '',
    signed_district TEXT NOT NULL DEFAULT '',
    trace_json TEXT NOT NULL DEFAULT '',
    risk_tags TEXT NOT NULL DEFAULT '[]',
    verify_note TEXT NOT NULL DEFAULT '',
    review_status TEXT NOT NULL DEFAULT '待核对',
    review_note TEXT NOT NULL DEFAULT '',
    notified_at TEXT DEFAULT NULL,
    updated_at TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_refunds_sid ON refunds(sid);
CREATE INDEX IF NOT EXISTS idx_refunds_trace_status ON refunds(trace_status);
CREATE INDEX IF NOT EXISTS idx_refunds_review_status ON refunds(review_status);

CREATE TABLE IF NOT EXISTS logistics_cache (
    sid TEXT PRIMARY KEY,
    company_name TEXT NOT NULL DEFAULT '',
    carrier_code TEXT NOT NULL DEFAULT '',
    trace_status TEXT NOT NULL,
    is_signed INTEGER NOT NULL DEFAULT 0,
    signed_city TEXT NOT NULL DEFAULT '',
    signed_district TEXT NOT NULL DEFAULT '',
    traces_json TEXT NOT NULL DEFAULT '[]',
    raw_json TEXT NOT NULL DEFAULT '{}',
    queried_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS logistics_daily_usage (
    stat_date TEXT PRIMARY KEY,
    call_count INTEGER NOT NULL DEFAULT 0
);
"""


def get_connection(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path) -> None:
    with get_connection(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()


def upsert_refunds(
    conn: sqlite3.Connection,
    records: list[dict[str, Any]],
    now: datetime | None = None,
) -> tuple[int, int]:
    """幂等写入退款单：按 refund_id Upsert，保留已有 review_status / review_note / notified_at。"""
    ts = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    inserted = 0
    updated = 0

    for rec in records:
        refund_id = rec["refund_id"]
        existing = conn.execute(
            "SELECT refund_id, sid, company_name, has_good_return FROM refunds WHERE refund_id = ?",
            (refund_id,),
        ).fetchone()

        if existing is None:
            conn.execute(
                """
                INSERT INTO refunds (
                    refund_id, tid, oid, buyer_nick, title, refund_fee,
                    status, has_good_return, company_name, sid,
                    receiver_phone_tail, attribute, is_fast_refund,
                    sid_filled_at, created, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rec["refund_id"],
                    rec["tid"],
                    rec.get("oid", ""),
                    rec.get("buyer_nick", ""),
                    rec.get("title", ""),
                    rec.get("refund_fee", "0.00"),
                    rec.get("status", ""),
                    rec.get("has_good_return", ""),
                    rec.get("company_name", ""),
                    rec.get("sid", ""),
                    rec.get("receiver_phone_tail", ""),
                    rec.get("attribute", ""),
                    int(bool(rec.get("is_fast_refund", False))),
                    rec.get("sid_filled_at", ""),
                    rec.get("created", ""),
                    ts,
                ),
            )
            inserted += 1
        else:
            logistics_changed = (
                existing["sid"] != rec.get("sid", "")
                or existing["company_name"] != rec.get("company_name", "")
                or existing["has_good_return"] != rec.get("has_good_return", "")
            )
            conn.execute(
                """
                UPDATE refunds
                SET tid = ?,
                    oid = ?,
                    buyer_nick = ?,
                    title = ?,
                    refund_fee = ?,
                    status = ?,
                    has_good_return = ?,
                    company_name = ?,
                    sid = ?,
                    receiver_phone_tail = ?,
                    attribute = ?,
                    is_fast_refund = ?,
                    sid_filled_at = ?,
                    created = ?,
                    trace_status = CASE WHEN ? THEN 'PENDING' ELSE trace_status END,
                    updated_at = ?
                WHERE refund_id = ?
                """,
                (
                    rec["tid"],
                    rec.get("oid", ""),
                    rec.get("buyer_nick", ""),
                    rec.get("title", ""),
                    rec.get("refund_fee", "0.00"),
                    rec.get("status", ""),
                    rec.get("has_good_return", ""),
                    rec.get("company_name", ""),
                    rec.get("sid", ""),
                    rec.get("receiver_phone_tail", ""),
                    rec.get("attribute", ""),
                    int(bool(rec.get("is_fast_refund", False))),
                    rec.get("sid_filled_at", ""),
                    rec.get("created", ""),
                    1 if logistics_changed else 0,
                    ts,
                    refund_id,
                ),
            )
            updated += 1

    conn.commit()
    return inserted, updated


def fetch_all_refunds(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM refunds ORDER BY refund_id ASC").fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        try:
            d["risk_tags_list"] = json.loads(d.get("risk_tags") or "[]")
        except json.JSONDecodeError:
            d["risk_tags_list"] = []
        result.append(d)
    return result


def count_orders_by_sid(conn: sqlite3.Connection) -> dict[str, int]:
    """统计库内有效退货单中每个运单号关联的订单数。"""
    rows = conn.execute(
        """
        SELECT sid, COUNT(*) AS cnt
        FROM refunds
        WHERE sid != ''
          AND has_good_return != '否'
        GROUP BY sid
        """
    ).fetchall()
    return {row["sid"]: int(row["cnt"]) for row in rows}


def update_refund_evaluation(
    conn: sqlite3.Connection,
    refund_id: str,
    trace_status: str,
    signed_city: str,
    signed_district: str,
    trace_json: str,
    risk_tags: list[str],
    is_fast_refund: bool,
    verify_note: str,
    now: datetime | None = None,
) -> None:
    ts = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        UPDATE refunds
        SET trace_status = ?,
            signed_city = ?,
            signed_district = ?,
            trace_json = ?,
            risk_tags = ?,
            is_fast_refund = ?,
            verify_note = ?,
            updated_at = ?
        WHERE refund_id = ?
        """,
        (
            trace_status,
            signed_city,
            signed_district,
            trace_json,
            json.dumps(risk_tags, ensure_ascii=False),
            1 if is_fast_refund else 0,
            verify_note,
            ts,
            refund_id,
        ),
    )


def get_cached_logistics(
    conn: sqlite3.Connection,
    sid: str,
    ttl_hours: float = 24.0,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM logistics_cache WHERE sid = ?",
        (sid,),
    ).fetchone()
    if row is None:
        return None
    current = now or datetime.now()
    try:
        queried_dt = datetime.strptime(row["queried_at"], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    elapsed_hours = (current - queried_dt).total_seconds() / 3600.0
    if elapsed_hours < 0 or elapsed_hours > ttl_hours:
        return None
    return dict(row)


def save_cached_logistics(
    conn: sqlite3.Connection,
    sid: str,
    company_name: str,
    carrier_code: str,
    trace_status: str,
    is_signed: bool,
    signed_city: str,
    signed_district: str,
    traces_json: str,
    raw_json: str,
    now: datetime | None = None,
) -> None:
    ts = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    conn.execute(
        """
        INSERT INTO logistics_cache (
            sid, company_name, carrier_code, trace_status, is_signed,
            signed_city, signed_district, traces_json, raw_json, queried_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(sid) DO UPDATE SET
            company_name = excluded.company_name,
            carrier_code = excluded.carrier_code,
            trace_status = excluded.trace_status,
            is_signed = excluded.is_signed,
            signed_city = excluded.signed_city,
            signed_district = excluded.signed_district,
            traces_json = excluded.traces_json,
            raw_json = excluded.raw_json,
            queried_at = excluded.queried_at
        """,
        (
            sid,
            company_name,
            carrier_code,
            trace_status,
            1 if is_signed else 0,
            signed_city,
            signed_district,
            traces_json,
            raw_json,
            ts,
        ),
    )


VALID_REVIEW_STATUSES: frozenset[str] = frozenset({"待核对", "确认异常", "误判"})


def update_review_status(
    conn: sqlite3.Connection,
    refund_id: str,
    review_status: str,
    review_note: str = "",
    now: datetime | None = None,
) -> bool:
    """更新人工复核状态与备注；标为“误判”时强制要求填写原因。"""
    status_clean = (review_status or "").strip()
    note_clean = (review_note or "").strip()
    if status_clean not in VALID_REVIEW_STATUSES:
        raise ValueError(f"非法的复核状态: {status_clean}")
    if status_clean == "误判" and not note_clean:
        raise ValueError("标记为“误判”时必须填写误判原因")

    ts = (now or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.execute(
        """
        UPDATE refunds
        SET review_status = ?,
            review_note = ?,
            updated_at = ?
        WHERE refund_id = ?
        """,
        (status_clean, note_clean, ts, refund_id),
    )
    conn.commit()
    return cur.rowcount > 0


def get_daily_usage(conn: sqlite3.Connection, stat_date: str) -> int:
    row = conn.execute(
        "SELECT call_count FROM logistics_daily_usage WHERE stat_date = ?",
        (stat_date,),
    ).fetchone()
    return int(row["call_count"]) if row else 0


def increment_daily_usage(conn: sqlite3.Connection, stat_date: str, delta: int = 1) -> int:
    conn.execute(
        """
        INSERT INTO logistics_daily_usage (stat_date, call_count)
        VALUES (?, ?)
        ON CONFLICT(stat_date) DO UPDATE SET
            call_count = logistics_daily_usage.call_count + excluded.call_count
        """,
        (stat_date, delta),
    )
    return get_daily_usage(conn, stat_date)
