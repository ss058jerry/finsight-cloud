#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FinSight AI 財經分析平台 - 本機 Web 伺服器與唯讀 SQLite API 後端 (app.py)

功能與架構說明：
1. 完全採用 Python 標準函式庫（http.server、sqlite3、json、pathlib、urllib.parse、datetime、math、re），
   無需額外安裝 Flask、Streamlit 或 FastAPI，開箱即用。
2. 嚴格以 SQLite URI 唯讀模式（?mode=ro）開啟 database/finsight.db，絕不自動建立空白資料庫，
   也絕不執行任何 INSERT、UPDATE、DELETE、DROP 或 ALTER 指令。
3. 所有路徑皆以 app.py 所在專案根目錄為基準，不依賴使用者目前的工作目錄。
4. 提供靜態檔案服務（首頁 index.html 與本機 static/ 離線圖表函式庫）及四支核心 API：
   - GET /api/report-status
   - GET /api/company?stock_id=2330
   - GET /api/stock-range?stock_id=2330
   - GET /api/stock-price?stock_id=2330&start=2025-01-01&end=2025-06-30
5. 後端完整負責移動平均線（MA5、MA20、MA60、MA120，自動向前多抓取最多 119 筆交易紀錄計算後裁切）、
   財務比率（毛利率、營業利益率、稅後淨利率、負債比率、流動比率）及區間統計資訊計算，
   並將所有 NaN、Infinity 安全轉換為 JSON null。
"""

import json
import math
import re
import sqlite3
import sys
from datetime import datetime, date, timezone, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import parse_qs, urlparse

# ==============================================================================
# 常數與資料庫規格定義（對齊 database_schema.md 與 build_db.py）
# ==============================================================================
PROJECT_NAME = "FinSight AI 財經分析平台"
HOST = "127.0.0.1"
PORT = 8000
TW_TZ = timezone(timedelta(hours=8))
SQLITE_BUSY_TIMEOUT_MS = 5000

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "database" / "finsight.db"
INDEX_HTML_PATH = BASE_DIR / "index.html"
STATIC_DIR = BASE_DIR / "static"

REQUIRED_TABLES = {
    "income_statement",
    "balance_sheet",
    "monthly_revenue",
    "daily_stock_price",
    "report_metadata",
    "import_log",
    "import_conflicts",
}

MAIN_REPORT_TABLES = [
    "income_statement",
    "balance_sheet",
    "monthly_revenue",
    "daily_stock_price",
]

# 季度說明對照（證交所一般業綜合損益表為年度累計口徑）
QUARTER_CUMULATIVE_LABELS = {
    1: "第1季累計（1~3月）",
    2: "第2季累計（1~6月）",
    3: "第3季累計（1~9月）",
    4: "第4季累計（全年1~12月）",
}


# ==============================================================================
# 基礎數值與安全工具函數
# ==============================================================================
def get_taiwan_now_iso() -> str:
    """取得含時區資訊的臺灣時間 ISO 字串。"""
    return datetime.now(TW_TZ).isoformat(timespec="seconds")


def safe_float(val: Any) -> Optional[float]:
    """
    安全轉換為有限浮點數；若為 None、空字串、無法解析字串、NaN 或 Infinity，一律回傳 None（JSON null）。
    """
    if val is None:
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        fval = float(val)
        return fval if math.isfinite(fval) else None
    text = str(val).strip().replace(",", "")
    if not text:
        return None
    try:
        fval = float(text)
        return fval if math.isfinite(fval) else None
    except ValueError:
        return None


def safe_int(val: Any) -> Optional[int]:
    """安全轉換為整數；若無效則回傳 None。"""
    fval = safe_float(val)
    if fval is None:
        return None
    if fval.is_integer():
        return int(fval)
    return None


def sanitize_for_json(obj: Any) -> Any:
    """遞迴清理資料結構中的所有 NaN / Infinity，確保序列化為合法 JSON。"""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [sanitize_for_json(item) for item in obj]
    return obj


def quote_ident(identifier: str) -> str:
    """安全引用 SQLite 識別字。"""
    return '"' + str(identifier).replace('"', '""') + '"'


def validate_stock_id(raw_stock_id: str) -> str:
    """
    驗證並標準化股票代號：
    - 保留前導零（例如 '0050'），僅去除前後空白並轉大寫。
    - 限制為 4 至 6 碼英數字。
    """
    if not raw_stock_id:
        raise ValueError("請輸入股票代號（例如：2330 或 0050）。")
    cleaned = str(raw_stock_id).strip().upper()
    if not re.fullmatch(r"[0-9A-Z]{4,6}", cleaned):
        raise ValueError(
            f"股票代號格式無效：'{raw_stock_id}'（請輸入 4 至 6 碼數字或英數字，例如 2330、0050）。"
        )
    return cleaned


def validate_iso_date(date_str: str, field_label: str) -> date:
    """驗證 YYYY-MM-DD 格式日期並回傳 date 物件。"""
    if not date_str or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date_str.strip()):
        raise ValueError(f"{field_label}格式錯誤（請使用 YYYY-MM-DD 格式，例如 2025-01-01）。")
    try:
        return datetime.strptime(date_str.strip(), "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError(f"{field_label}非有效日曆日期：'{date_str}'。") from exc


# ==============================================================================
# 唯讀 SQLite 資料庫連線與結構驗證
# ==============================================================================
def open_readonly_db() -> sqlite3.Connection:
    """
    以唯讀模式（URI ?mode=ro）開啟既有的 database/finsight.db。
    若資料庫不存在，立即拋出 FileNotFoundError，絕不自動建立空白資料庫。
    """
    if not DB_PATH.exists() or not DB_PATH.is_file():
        raise FileNotFoundError(
            f"找不到 SQLite 資料庫：{DB_PATH}。請先執行 python build_db.py 完成資料庫建置。"
        )
    uri = f"{DB_PATH.resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=SQLITE_BUSY_TIMEOUT_MS / 1000.0)
    conn.row_factory = sqlite3.Row
    conn.execute(f"PRAGMA busy_timeout = {SQLITE_BUSY_TIMEOUT_MS};")
    conn.execute("PRAGMA query_only = ON;")
    return conn


def verify_database_structure() -> None:
    """啟動時檢查資料庫是否存在且七張必要資料表完整。"""
    conn = open_readonly_db()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table';")
        actual_tables = {row[0] for row in cursor.fetchall()}
        missing = REQUIRED_TABLES - actual_tables
        if missing:
            raise RuntimeError(
                f"資料庫結構不完整，缺少必要資料表：{sorted(missing)}。請檢查或重新建置資料庫。"
            )
    finally:
        conn.close()


def get_table_columns(conn: sqlite3.Connection, table_name: str) -> Set[str]:
    """透過 PRAGMA table_info 取得資料表實際存在的欄位名稱集合（防禦欄位差異）。"""
    if table_name not in REQUIRED_TABLES:
        raise ValueError(f"不允許查詢未定義的資料表：{table_name}")
    cursor = conn.cursor()
    cursor.execute(f"PRAGMA table_info({quote_ident(table_name)});")
    return {row[1] for row in cursor.fetchall()}


def lookup_company_name(conn: sqlite3.Connection, stock_id: str) -> Optional[str]:
    """依序從月營收表、綜合損益表或資產負債表中查詢公司中文名稱。"""
    for tbl in ("monthly_revenue", "income_statement", "balance_sheet"):
        cols = get_table_columns(conn, tbl)
        if "公司名稱" in cols:
            cursor = conn.cursor()
            cursor.execute(
                f'SELECT "公司名稱" FROM {quote_ident(tbl)} '
                f'WHERE "stock_id" = ? AND "公司名稱" IS NOT NULL AND TRIM("公司名稱") != "" '
                f'LIMIT 1;',
                (stock_id,),
            )
            row = cursor.fetchone()
            if row and row[0]:
                return str(row[0]).strip()
    return None


# ==============================================================================
# 核心 API 查詢與金融指標計算邏輯
# ==============================================================================
def query_report_status() -> Dict[str, Any]:
    """
    API A: GET /api/report-status
    取得四張主要財經資料表的最新匯入狀態，並附帶未解決衝突筆數警示。
    """
    conn = open_readonly_db()
    try:
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT "table_name", "report_name", "periods_json",
                   "earliest_period", "latest_period",
                   "row_count", "stock_count", "imported_at"
            FROM "report_metadata";
            """
        )
        meta_map = {row["table_name"]: dict(row) for row in cursor.fetchall()}

        # 查詢各表尚未處理的衝突數量（唯讀統計，不修改衝突表）
        cursor.execute(
            """
            SELECT "table_name", COUNT(*) AS cnt
            FROM "import_conflicts"
            WHERE "status" = 'unresolved'
            GROUP BY "table_name";
            """
        )
        conflict_counts = {row["table_name"]: row["cnt"] for row in cursor.fetchall()}

        reports: List[Dict[str, Any]] = []
        for tbl in MAIN_REPORT_TABLES:
            info = meta_map.get(tbl, {})
            unresolved_cnt = conflict_counts.get(tbl, 0)
            reports.append({
                "table_name": tbl,
                "report_name": info.get("report_name", tbl),
                "earliest_period": info.get("earliest_period"),
                "latest_period": info.get("latest_period"),
                "row_count": info.get("row_count", 0),
                "stock_count": info.get("stock_count", 0),
                "imported_at": info.get("imported_at"),
                "unresolved_conflicts": unresolved_cnt,
                "warning": (
                    f"尚有 {unresolved_cnt} 筆未解決資料衝突" if unresolved_cnt > 0 else None
                ),
            })

        return {
            "status": "ok",
            "database_path": str(DB_PATH),
            "queried_at": get_taiwan_now_iso(),
            "reports": reports,
        }
    finally:
        conn.close()


def calc_ratio(numerator: Optional[float], denominator: Optional[float], as_percent: bool = True) -> Optional[float]:
    """
    安全計算財務比率：
    - 若分子或分母缺失，或分母為 0，一律回傳 None（避免除以零或顯示無意義 0%）。
    """
    if numerator is None or denominator is None or denominator == 0:
        return None
    ratio = numerator / denominator
    if as_percent:
        ratio *= 100.0
    return round(ratio, 2) if math.isfinite(ratio) else None


def query_company_financials(stock_id: str) -> Dict[str, Any]:
    """
    API B: GET /api/company?stock_id=2330
    查詢指定公司的綜合損益表、資產負債表與月營收表。
    各報表獨立查詢與處理無資料狀態，互不影響。
    """
    conn = open_readonly_db()
    try:
        company_name = lookup_company_name(conn, stock_id)
        cursor = conn.cursor()

        # 1. 綜合損益表（按 year, quarter 由早至晚排序）
        inc_cols = get_table_columns(conn, "income_statement")
        cursor.execute(
            'SELECT * FROM "income_statement" WHERE "stock_id" = ? ORDER BY "year" ASC, "quarter" ASC;',
            (stock_id,),
        )
        income_items: List[Dict[str, Any]] = []
        for row in cursor.fetchall():
            r = dict(row)
            yr = r["year"]
            qt = r["quarter"]
            rev = safe_float(r.get("revenue"))
            cost = safe_float(r.get("operating_cost"))
            gp = safe_float(r.get("gross_profit"))
            op_inc = safe_float(r.get("operating_income"))
            net_inc = safe_float(r.get("net_income"))
            eps_val = safe_float(r.get("eps"))

            income_items.append({
                "period": f"{yr}Q{qt}",
                "year": yr,
                "quarter": qt,
                "roc_year": r.get("年度") if "年度" in inc_cols else None,
                "raw_quarter": r.get("季別") if "季別" in inc_cols else None,
                "basis_label": QUARTER_CUMULATIVE_LABELS.get(qt, "累計損益口徑（尚未確認）"),
                "unit": "新台幣仟元（EPS 為元）",
                "revenue": rev,
                "operating_cost": cost,
                "gross_profit": gp,
                "operating_income": op_inc,
                "net_income": net_inc,
                "eps": eps_val,
                "gross_margin_pct": calc_ratio(gp, rev, as_percent=True),
                "operating_margin_pct": calc_ratio(op_inc, rev, as_percent=True),
                "net_margin_pct": calc_ratio(net_inc, rev, as_percent=True),
                "raw_fields": {
                    k: r[k]
                    for k in r
                    if k not in {"stock_id", "year", "quarter", "revenue", "operating_cost", "gross_profit", "operating_income", "net_income", "eps"}
                },
            })

        # 2. 資產負債表（按 year, quarter 由早至晚排序）
        bal_cols = get_table_columns(conn, "balance_sheet")
        cursor.execute(
            'SELECT * FROM "balance_sheet" WHERE "stock_id" = ? ORDER BY "year" ASC, "quarter" ASC;',
            (stock_id,),
        )
        balance_items: List[Dict[str, Any]] = []
        for row in cursor.fetchall():
            r = dict(row)
            yr = r["year"]
            qt = r["quarter"]
            cur_assets = safe_float(r.get("current_assets"))
            tot_assets = safe_float(r.get("total_assets"))
            cur_liab = safe_float(r.get("current_liabilities"))
            tot_liab = safe_float(r.get("total_liabilities"))
            tot_eq = safe_float(r.get("total_equity"))

            balance_items.append({
                "period": f"{yr}Q{qt}",
                "year": yr,
                "quarter": qt,
                "roc_year": r.get("年度") if "年度" in bal_cols else None,
                "raw_quarter": r.get("季別") if "季別" in bal_cols else None,
                "unit": "新台幣仟元",
                "current_assets": cur_assets,
                "total_assets": tot_assets,
                "current_liabilities": cur_liab,
                "total_liabilities": tot_liab,
                "total_equity": tot_eq,
                "debt_ratio_pct": calc_ratio(tot_liab, tot_assets, as_percent=True),
                "current_ratio": calc_ratio(cur_assets, cur_liab, as_percent=False),
                "raw_fields": {
                    k: r[k]
                    for k in r
                    if k not in {"stock_id", "year", "quarter", "current_assets", "total_assets", "current_liabilities", "total_liabilities", "total_equity"}
                },
            })

        # 3. 月營業收入彙總表（按 year_month 由早至晚排序）
        rev_cols = get_table_columns(conn, "monthly_revenue")
        cursor.execute(
            'SELECT * FROM "monthly_revenue" WHERE "stock_id" = ? ORDER BY "year_month" ASC;',
            (stock_id,),
        )
        revenue_items: List[Dict[str, Any]] = []
        for row in cursor.fetchall():
            r = dict(row)
            m_rev = safe_float(r.get("monthly_revenue"))
            pm_rev = safe_float(r.get("previous_month_revenue"))
            pym_rev = safe_float(r.get("previous_year_month_revenue"))
            mom_pct = safe_float(r.get("mom_growth_pct"))
            yoy_pct = safe_float(r.get("yoy_growth_pct"))
            cum_rev = safe_float(r.get("cumulative_revenue"))
            py_cum_rev = safe_float(r.get("previous_year_cumulative_revenue"))
            cum_yoy_pct = safe_float(r.get("cumulative_yoy_growth_pct"))

            # 若分析欄位為空但前後期數值有效，補充安全比率計算
            if mom_pct is None and m_rev is not None and pm_rev is not None and pm_rev != 0:
                mom_pct = round(((m_rev / pm_rev) - 1.0) * 100.0, 2)
            if yoy_pct is None and m_rev is not None and pym_rev is not None and pym_rev != 0:
                yoy_pct = round(((m_rev / pym_rev) - 1.0) * 100.0, 2)

            revenue_items.append({
                "year_month": r["year_month"],
                "raw_ym": r.get("資料年月") if "資料年月" in rev_cols else None,
                "industry": r.get("產業別") if "產業別" in rev_cols else None,
                "note": r.get("備註") if "備註" in rev_cols else None,
                "unit": "新台幣仟元",
                "monthly_revenue": m_rev,
                "previous_month_revenue": pm_rev,
                "previous_year_month_revenue": pym_rev,
                "mom_growth_pct": mom_pct,
                "yoy_growth_pct": yoy_pct,
                "cumulative_revenue": cum_rev,
                "previous_year_cumulative_revenue": py_cum_rev,
                "cumulative_yoy_growth_pct": cum_yoy_pct,
            })

        return {
            "status": "ok",
            "stock_id": stock_id,
            "company_name": company_name,
            "income_statement": {
                "has_data": len(income_items) > 0,
                "count": len(income_items),
                "periods": [x["period"] for x in income_items],
                "records": income_items,
            },
            "balance_sheet": {
                "has_data": len(balance_items) > 0,
                "count": len(balance_items),
                "periods": [x["period"] for x in balance_items],
                "records": balance_items,
            },
            "monthly_revenue": {
                "has_data": len(revenue_items) > 0,
                "count": len(revenue_items),
                "periods": [x["year_month"] for x in revenue_items],
                "records": revenue_items,
            },
        }
    finally:
        conn.close()


def query_stock_price_range(stock_id: str) -> Dict[str, Any]:
    """
    API C: GET /api/stock-range?stock_id=2330
    取得指定公司在 daily_stock_price 資料表中的涵蓋日期範圍與有效價格筆數。
    """
    conn = open_readonly_db()
    try:
        company_name = lookup_company_name(conn, stock_id)
        cursor = conn.cursor()
        cursor.execute(
            """
            SELECT
                COUNT(*) AS total_rows,
                MIN("trade_date") AS min_date,
                MAX("trade_date") AS max_date,
                SUM(CASE WHEN "close_price" IS NOT NULL THEN 1 ELSE 0 END) AS valid_close_rows
            FROM "daily_stock_price"
            WHERE "stock_id" = ?;
            """,
            (stock_id,),
        )
        row = cursor.fetchone()
        total_rows = row["total_rows"] or 0
        has_data = total_rows > 0

        return {
            "status": "ok",
            "stock_id": stock_id,
            "company_name": company_name,
            "has_data": has_data,
            "earliest_date": row["min_date"] if has_data else None,
            "latest_date": row["max_date"] if has_data else None,
            "total_rows": total_rows,
            "valid_price_rows": (row["valid_close_rows"] or 0) if has_data else 0,
            "message": (
                None
                if has_data
                else "目前資料庫尚未包含這家公司的每日股價資料，請先執行 download_stock_price.py 下載所需期間，再執行 import_data.py 匯入資料庫。"
            ),
        }
    finally:
        conn.close()


def compute_moving_averages(
    closes: List[Optional[float]], windows: Tuple[int, ...] = (5, 20, 60, 120)
) -> Dict[int, List[Optional[float]]]:
    """
    計算移動平均線（MA5、MA20、MA60、MA120）：
    - 使用最近 N 個交易日（含當日）的收盤價算術平均數。
    - 若前推筆數不足 N 筆，或視窗內任一交易日收盤價缺失（None），回傳 None（絕不補 0 或跨越計算）。
    - 嚴格只使用當日及過去已發生交易日資料，不使用未來資料。
    """
    n_total = len(closes)
    ma_results: Dict[int, List[Optional[float]]] = {w: [None] * n_total for w in windows}

    for idx in range(n_total):
        for w in windows:
            if idx + 1 < w:
                ma_results[w][idx] = None
                continue
            window_slice = closes[idx - w + 1 : idx + 1]
            if any(v is None for v in window_slice):
                ma_results[w][idx] = None
            else:
                avg_val = sum(v for v in window_slice if v is not None) / w
                ma_results[w][idx] = round(avg_val, 4) if math.isfinite(avg_val) else None

    return ma_results


def compute_period_statistics(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    計算選定查詢區間內的股價統計資訊（僅使用選定區間內資料，不含前置均線緩衝資料）：
    - 第一個有效交易日期、最後一個有效交易日期
    - 期初收盤價、期末收盤價
    - 區間最高價（high_price 最大值）、區間最低價（low_price 最小值）
    - 平均收盤價、平均每日成交量
    - 區間價格報酬率 = (期末收盤價 ÷ 期初收盤價 - 1) × 100%（未含股利、未除權息還原）
    - 有效股價紀錄數量
    """
    valid_close_records = [r for r in records if r["close_price"] is not None]
    valid_highs = [r["high_price"] for r in records if r["high_price"] is not None]
    valid_lows = [r["low_price"] for r in records if r["low_price"] is not None]
    valid_vols = [r["trading_volume"] for r in records if r["trading_volume"] is not None]

    valid_count = len(valid_close_records)
    first_valid_date = valid_close_records[0]["trade_date"] if valid_count > 0 else None
    last_valid_date = valid_close_records[-1]["trade_date"] if valid_count > 0 else None
    start_close = valid_close_records[0]["close_price"] if valid_count > 0 else None
    end_close = valid_close_records[-1]["close_price"] if valid_count > 0 else None

    max_high = max(valid_highs) if valid_highs else None
    min_low = min(valid_lows) if valid_lows else None
    avg_close = (
        round(sum(r["close_price"] for r in valid_close_records) / valid_count, 2)
        if valid_count > 0
        else None
    )
    avg_volume = (
        round(sum(valid_vols) / len(valid_vols), 0)
        if valid_vols
        else None
    )

    price_return_pct: Optional[float] = None
    if (
        valid_count >= 2
        and start_close is not None
        and end_close is not None
        and start_close != 0
    ):
        ret = ((end_close / start_close) - 1.0) * 100.0
        if math.isfinite(ret):
            price_return_pct = round(ret, 2)

    return {
        "first_valid_date": first_valid_date,
        "last_valid_date": last_valid_date,
        "start_close": start_close,
        "end_close": end_close,
        "period_high": max_high,
        "period_low": min_low,
        "avg_close": avg_close,
        "avg_daily_volume": avg_volume,
        "price_return_pct": price_return_pct,
        "return_basis_note": "未含股利、未進行除權息還原之價格報酬率",
        "valid_price_count": valid_count,
        "total_trading_days": len(records),
    }


def query_stock_price_analysis(
    stock_id: str, start_str: Optional[str], end_str: Optional[str]
) -> Dict[str, Any]:
    """
    API D: GET /api/stock-price?stock_id=2330&start=2025-01-01&end=2025-06-30
    查詢指定股票與日期區間的每日股價、成交量與均線（自動向前抓最多 119 筆計算 MA5/20/60/120 後裁切）。
    """
    conn = open_readonly_db()
    try:
        company_name = lookup_company_name(conn, stock_id)
        avail_cols = get_table_columns(conn, "daily_stock_price")
        cursor = conn.cursor()

        # 先查詢該公司在資料庫中的實際日期範圍
        cursor.execute(
            """
            SELECT MIN("trade_date") AS min_d, MAX("trade_date") AS max_d, COUNT(*) AS cnt
            FROM "daily_stock_price"
            WHERE "stock_id" = ?;
            """,
            (stock_id,),
        )
        range_row = cursor.fetchone()
        if not range_row or (range_row["cnt"] or 0) == 0:
            return {
                "status": "no_data",
                "stock_id": stock_id,
                "company_name": company_name,
                "has_data": False,
                "message": "目前資料庫尚未包含這家公司的每日股價資料，請先執行 download_stock_price.py 下載所需期間，再執行 import_data.py 匯入資料庫。",
                "available_range": None,
                "requested_range": {"start": start_str, "end": end_str},
                "actual_range": None,
                "records": [],
                "statistics": compute_period_statistics([]),
            }

        db_earliest = range_row["min_d"]
        db_latest = range_row["max_d"]

        # 若未指定起訖日，預設回傳全部可用區間
        final_start_str = start_str.strip() if start_str else db_earliest
        final_end_str = end_str.strip() if end_str else db_latest

        start_dt = validate_iso_date(final_start_str, "起始日期")
        end_dt = validate_iso_date(final_end_str, "結束日期")
        if start_dt > end_dt:
            raise ValueError(
                f"起始日期（{final_start_str}）不得晚於結束日期（{final_end_str}）。"
            )

        warnings: List[str] = []
        if final_start_str < db_earliest or final_end_str > db_latest:
            warnings.append(
                f"指定日期區間（{final_start_str} ~ {final_end_str}）部分或全部超出資料庫現有範圍"
                f"（實際可用範圍：{db_earliest} ~ {db_latest}）。"
            )

        # 檢查是否完全無重疊
        if final_end_str < db_earliest or final_start_str > db_latest:
            return {
                "status": "out_of_range",
                "stock_id": stock_id,
                "company_name": company_name,
                "has_data": True,
                "message": (
                    f"所選日期區間（{final_start_str} ~ {final_end_str}）與資料庫現有股價範圍無重疊，"
                    f"實際可取得範圍為 {db_earliest} 至 {db_latest}。"
                ),
                "warnings": warnings,
                "available_range": {"earliest": db_earliest, "latest": db_latest},
                "requested_range": {"start": final_start_str, "end": final_end_str},
                "actual_range": None,
                "records": [],
                "statistics": compute_period_statistics([]),
            }

        # 1. 取得起始日期之前最多 119 筆交易紀錄（供 MA120 計算使用）
        cursor.execute(
            """
            SELECT * FROM (
                SELECT * FROM "daily_stock_price"
                WHERE "stock_id" = ? AND "trade_date" < ?
                ORDER BY "trade_date" DESC
                LIMIT 119
            ) ORDER BY "trade_date" ASC;
            """,
            (stock_id, final_start_str),
        )
        prior_rows = [dict(r) for r in cursor.fetchall()]

        # 2. 取得使用者選定區間 [final_start_str, final_end_str] 內的交易紀錄
        cursor.execute(
            """
            SELECT * FROM "daily_stock_price"
            WHERE "stock_id" = ? AND "trade_date" >= ? AND "trade_date" <= ?
            ORDER BY "trade_date" ASC;
            """,
            (stock_id, final_start_str, final_end_str),
        )
        target_rows = [dict(r) for r in cursor.fetchall()]

        if not target_rows:
            return {
                "status": "empty_range",
                "stock_id": stock_id,
                "company_name": company_name,
                "has_data": True,
                "message": (
                    f"指定日期區間（{final_start_str} ~ {final_end_str}）內查無成交紀錄"
                    f"（資料庫實際可用範圍：{db_earliest} ~ {db_latest}）。"
                ),
                "warnings": warnings,
                "available_range": {"earliest": db_earliest, "latest": db_latest},
                "requested_range": {"start": final_start_str, "end": final_end_str},
                "actual_range": None,
                "records": [],
                "statistics": compute_period_statistics([]),
            }

        # 3. 合併前置資料與目標區間資料，計算 MA5、MA20、MA60、MA120
        combined_rows = prior_rows + target_rows
        combined_closes = [safe_float(r.get("close_price")) for r in combined_rows]
        ma_map = compute_moving_averages(combined_closes, (5, 20, 60, 120))

        # 4. 裁切回使用者選定的顯示區間，並整理每筆 OHLCV 與原始字串欄位
        prior_len = len(prior_rows)
        output_records: List[Dict[str, Any]] = []

        for offset, raw_r in enumerate(target_rows):
            full_idx = prior_len + offset
            o_val = safe_float(raw_r.get("open_price"))
            h_val = safe_float(raw_r.get("high_price"))
            l_val = safe_float(raw_r.get("low_price"))
            c_val = safe_float(raw_r.get("close_price"))
            vol_val = safe_int(raw_r.get("trading_volume"))
            val_amt = safe_int(raw_r.get("trading_value"))
            chg_val = safe_float(raw_r.get("price_change"))
            tx_cnt = safe_int(raw_r.get("transaction_count"))

            # 檢查 OHLC 是否完整且符合基本價格邏輯（最高 >= 最低、最高 >= 開/收、最低 <= 開/收）
            ohlc_valid = (
                o_val is not None
                and h_val is not None
                and l_val is not None
                and c_val is not None
                and h_val >= l_val
                and h_val >= max(o_val, c_val)
                and l_val <= min(o_val, c_val)
            )

            output_records.append({
                "stock_id": raw_r["stock_id"],
                "trade_date": raw_r["trade_date"],
                "roc_date": raw_r.get("日期") if "日期" in avail_cols else None,
                "open_price": o_val,
                "high_price": h_val,
                "low_price": l_val,
                "close_price": c_val,
                "ohlc_valid": ohlc_valid,
                "trading_volume": vol_val,
                "trading_value": val_amt,
                "price_change": chg_val,
                "raw_price_change": raw_r.get("漲跌價差") if "漲跌價差" in avail_cols else None,
                "transaction_count": tx_cnt,
                "ma5": ma_map[5][full_idx],
                "ma20": ma_map[20][full_idx],
                "ma60": ma_map[60][full_idx],
                "ma120": ma_map[120][full_idx],
            })

        stats = compute_period_statistics(output_records)

        return {
            "status": "ok",
            "stock_id": stock_id,
            "company_name": company_name,
            "has_data": True,
            "message": "查詢成功",
            "warnings": warnings,
            "available_range": {"earliest": db_earliest, "latest": db_latest},
            "requested_range": {"start": final_start_str, "end": final_end_str},
            "actual_range": {
                "start": output_records[0]["trade_date"],
                "end": output_records[-1]["trade_date"],
            },
            "pre_history_loaded": prior_len,
            "records": output_records,
            "statistics": stats,
        }
    finally:
        conn.close()


# ==============================================================================
# HTTP Request Handler（提供前端頁面、本機靜態檔與唯讀 JSON API）
# ==============================================================================
class FinSightRequestHandler(BaseHTTPRequestHandler):
    """處理瀏覽器網頁請求與 RESTful JSON API。"""

    server_version = "FinSightHTTP/2.0"

    def log_message(self, format_str: str, *args: Any) -> None:
        now_str = datetime.now(TW_TZ).strftime("%Y-%m-%d %H:%M:%S")
        sys.stdout.write(f"[{now_str}] {self.address_string()} - {format_str % args}\n")

    def send_json_response(self, status_code: int, payload: Dict[str, Any]) -> None:
        clean_payload = sanitize_for_json(payload)
        body = json.dumps(clean_payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.end_headers()
        self.wfile.write(body)

    def send_file_response(self, file_path: Path, content_type: str) -> None:
        if not file_path.exists() or not file_path.is_file():
            self.send_json_response(
                HTTPStatus.NOT_FOUND,
                {"status": "error", "message": f"找不到檔案：{file_path.name}"},
            )
            return
        data = file_path.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        pathname = parsed.path
        qs = parse_qs(parsed.query)

        try:
            # 1. 首頁 HTML
            if pathname in ("/", "/index.html"):
                self.send_file_response(INDEX_HTML_PATH, "text/html; charset=utf-8")
                return

            # 2. 本機靜態圖表函式庫（防止路徑穿越攻擊）
            if pathname.startswith("/static/"):
                rel_path = pathname[len("/static/"):]
                target = (STATIC_DIR / rel_path).resolve()
                if STATIC_DIR.resolve() not in target.parents and target != STATIC_DIR.resolve():
                    self.send_json_response(
                        HTTPStatus.FORBIDDEN,
                        {"status": "error", "message": "禁止存取超出 static 目錄之路徑。"},
                    )
                    return
                ctype = (
                    "application/javascript; charset=utf-8"
                    if target.suffix.lower() == ".js"
                    else "application/octet-stream"
                )
                self.send_file_response(target, ctype)
                return

            # 3. API A: 資料庫四種報表狀態
            if pathname == "/api/report-status":
                data = query_report_status()
                self.send_json_response(HTTPStatus.OK, data)
                return

            # 4. API B: 查詢指定公司三大財務報表（綜合損益、資產負債、月營收）
            if pathname == "/api/company":
                raw_stock = qs.get("stock_id", [""])[0]
                stock_id = validate_stock_id(raw_stock)
                data = query_company_financials(stock_id)
                self.send_json_response(HTTPStatus.OK, data)
                return

            # 5. API C: 查詢指定公司每日股價可用日期範圍
            if pathname == "/api/stock-range":
                raw_stock = qs.get("stock_id", [""])[0]
                stock_id = validate_stock_id(raw_stock)
                data = query_stock_price_range(stock_id)
                self.send_json_response(HTTPStatus.OK, data)
                return

            # 6. API D: 查詢指定公司與日期區間之每日股價、均線與統計
            if pathname == "/api/stock-price":
                raw_stock = qs.get("stock_id", [""])[0]
                stock_id = validate_stock_id(raw_stock)
                start_param = qs.get("start", [None])[0]
                end_param = qs.get("end", [None])[0]
                data = query_stock_price_analysis(stock_id, start_param, end_param)
                self.send_json_response(HTTPStatus.OK, data)
                return

            self.send_json_response(
                HTTPStatus.NOT_FOUND,
                {"status": "error", "message": f"未知的 API 路徑：{pathname}"},
            )

        except ValueError as val_exc:
            self.send_json_response(
                HTTPStatus.BAD_REQUEST,
                {"status": "error", "message": str(val_exc)},
            )
        except FileNotFoundError as fnf_exc:
            self.send_json_response(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"status": "error", "message": str(fnf_exc)},
            )
        except sqlite3.OperationalError as db_op_exc:
            msg = str(db_op_exc)
            if "locked" in msg.lower() or "busy" in msg.lower():
                friendly = "資料庫目前正在執行增量匯入或處於忙碌狀態，請稍候數秒後再重新查詢。"
            else:
                friendly = f"讀取 SQLite 資料庫時發生結構或查詢錯誤：{msg}"
            self.send_json_response(
                HTTPStatus.SERVICE_UNAVAILABLE,
                {"status": "error", "message": friendly},
            )
        except Exception as exc:
            self.send_json_response(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                {"status": "error", "message": f"伺服器內部錯誤：{exc}"},
            )


def main() -> int:
    print("=" * 72)
    print(f"{PROJECT_NAME} - 本機伺服器啟動檢查")
    print(f"專案根目錄　：{BASE_DIR}")
    print(f"SQLite 資料庫：{DB_PATH}")

    try:
        verify_database_structure()
        print("資料庫檢查　：通過（唯讀連線模式已就緒，七張資料表完整）")
    except Exception as exc:
        print(f"[啟動失敗] {exc}", file=sys.stderr)
        print("請先確認已執行 build_db.py 建立 database/finsight.db 後再啟動網站。", file=sys.stderr)
        return 1

    if not INDEX_HTML_PATH.exists():
        print(f"[啟動失敗] 找不到前端頁面檔案：{INDEX_HTML_PATH}", file=sys.stderr)
        return 1

    local_echarts = STATIC_DIR / "echarts.min.js"
    if local_echarts.exists():
        print(f"圖表函式庫　：已偵測到本機離線版 {local_echarts}")
    else:
        print("圖表函式庫　：未偵測到本機 static/echarts.min.js，網頁將自動改由 jsDelivr CDN 載入 Apache ECharts v5.5.1")

    server = ThreadingHTTPServer((HOST, PORT), FinSightRequestHandler)
    print(f"網站服務網址：http://{HOST}:{PORT}")
    print("按 Ctrl+C 可安全停止伺服器。")
    print("=" * 72)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n收到中斷訊號，正在關閉伺服器...")
    finally:
        server.server_close()
        print("伺服器已安全關閉。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
