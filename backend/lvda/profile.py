"""Hồ sơ dữ liệu của từng database: khoảng thời gian thật của dữ liệu.

Dùng cho mốc "hôm nay" khi hiểu câu hỏi (tháng trước, quý này…) và cho luật phạm vi: hỏi năm ngoài khoảng dữ liệu
thì vẫn trả lời nhưng ghi chú. Olist mẫu đọc từ mart; database khác lấy min/max của các cột ngày giờ đã đồng bộ.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from datetime import date, timedelta
from typing import Any

import psycopg

from lvda import config

log = logging.getLogger("lvda.profile")

TTL = 600.0
# cột ngày không mô tả thời điểm phát sinh dữ liệu (ngày sinh, hạn hiệu lực…) làm lệch khoảng nên bỏ qua
SKIP_COL = re.compile(r"(birth|dob|ngay_sinh|expir|valid_to|valid_until|effective_to|end_date|deleted)", re.I)
_cache: dict[int, tuple[float, dict[str, Any] | None]] = {}
_lock = threading.Lock()


def invalidate(database_id: int) -> None:
    with _lock:
        _cache.pop(database_id, None)


_refreshing: set[int] = set()


def _refresh(database_id: int) -> None:
    try:
        out = _compute(database_id)
        with _lock:
            _cache[database_id] = (time.monotonic(), out)
    except Exception:  # noqa: BLE001
        log.exception("data_range %s", database_id)
    finally:
        _refreshing.discard(database_id)


def data_range(database_id: int) -> dict[str, Any] | None:
    """{"start": date, "end": date} hoặc None khi không có cột thời gian nào.

    Hết hạn thì vẫn trả bản cũ và tính lại ở nền: database nhiều bảng quét mất vài giây, không bắt câu hỏi chờ."""
    now = time.monotonic()
    with _lock:
        hit = _cache.get(database_id)
        if hit and now - hit[0] < TTL:
            return hit[1]
        if hit and database_id not in _refreshing:
            _refreshing.add(database_id)
            threading.Thread(target=_refresh, args=(database_id,), daemon=True).start()
        if hit:
            return hit[1]
    try:
        out = _compute(database_id)
    except Exception:  # noqa: BLE001 - hồ sơ chỉ để ghi chú, không được làm hỏng câu trả lời
        log.exception("data_range %s", database_id)
        out = None
    with _lock:
        _cache[database_id] = (now, out)
    return out


def _compute(database_id: int) -> dict[str, Any] | None:
    from lvda.catalog import catalog_for, is_catalog_only

    if not is_catalog_only(database_id):
        return _query([("mart.fct_orders", ["purchased_at"])])
    cat = catalog_for(database_id)
    tables: list[tuple[str, list[str]]] = []
    for t, cols in cat.columns.items():
        tcols = [c for c in cols if cat.is_time(f"{t}.{c}") and not SKIP_COL.search(c)]
        if tcols:
            tables.append((t, tcols[:6]))
    return _query(tables[:400]) if tables else None


def _qi(name: str) -> str:
    return ".".join('"' + p.replace('"', '""') + '"' for p in name.split("."))


def _query(tables: list[tuple[str, list[str]]]) -> dict[str, Any] | None:
    lo: date | None = None
    hi: date | None = None
    today = date.today()
    floor = date(1970, 1, 1)
    with psycopg.connect(config.READER_DSN, autocommit=True) as conn:
        conn.execute("SET statement_timeout = 5000")
        for t, cols in tables:
            parts = ", ".join(f"min({_qi(c)})::date, max({_qi(c)})::date" for c in cols)
            try:
                row = conn.execute(f"SELECT {parts} FROM {_qi(t)}").fetchone()  # tên lấy từ catalog, đã quote
            except psycopg.Error:
                continue
            for i in range(0, len(row or ()), 2):
                a, b = row[i], row[i + 1]
                if a and floor <= a <= today + timedelta(days=1):
                    lo = a if lo is None or a < lo else lo
                if b and floor <= b:
                    b = min(b, today)  # cột hạn kiểu 9999-12-31 không kéo mốc ra tương lai
                    hi = b if hi is None or b > hi else hi
    if lo is None or hi is None:
        return None
    return {"start": lo, "end": hi}


def year_outside(database_id: int, year: int) -> dict[str, Any] | None:
    """Khoảng dữ liệu nếu năm được hỏi nằm ngoài khoảng đó, ngược lại None."""
    r = data_range(database_id)
    if r and not (r["start"].year <= year <= r["end"].year):
        return r
    return None


def range_label(r: dict[str, Any]) -> str:
    return f"{r['start'].month:02d}/{r['start'].year} đến {r['end'].month:02d}/{r['end'].year}"
