#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
FinSight AI 財經分析平台 - Streamlit 網頁應用程式 (streamlit_app.py)

本程式將原有的本地端 Python HTTP Server + HTML/JavaScript 財經分析平台，
完整轉換為原生 Streamlit 網頁應用，並支援未來部署至 Streamlit Community Cloud。

核心設計重點：
1. 唯讀資料庫存取：直接匯入並呼叫同目錄下 app.py 既有的唯讀查詢與金融計算函數
   （verify_database_structure、validate_stock_id、query_report_status、
   query_company_financials、query_stock_price_range、query_stock_price_analysis），
   不呼叫 app.py 的 main()，不啟動 HTTP Server，亦不對資料庫進行任何寫入操作。
2. 路徑相容性：以 Path(__file__).resolve().parent 定位專案根目錄，
   確保在本機與雲端環境皆能正確找到 app.py 與 database/finsight.db。
3. 狀態管理與即時更新：透過 st.session_state 保存使用者查詢的股票代號與股價日期區間，
   避免切換選項時遺失查詢狀態；同時不長駐快取資料庫查詢結果，確保資料庫更新後
   重新載入或點擊「重新整理資料庫狀態」即可取得最新數據。
"""

import calendar
import math
import sqlite3
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import plotly.graph_objects as go
from plotly.subplots import make_subplots
import streamlit as st

# ==============================================================================
# 1. 頁面基本設定（必須是第一個呼叫的 Streamlit 指令）
# ==============================================================================
st.set_page_config(
    page_title="FinSight AI 財經分析平台",
    page_icon="📈",
    layout="wide",
    initial_sidebar_state="collapsed",
)

# ==============================================================================
# 2. 專案路徑設定與匯入既有 app.py 核心唯讀查詢函數
# ==============================================================================
BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

try:
    from app import (
        DB_PATH,
        PROJECT_NAME,
        query_company_financials,
        query_report_status,
        query_stock_price_analysis,
        query_stock_price_range,
        validate_stock_id,
        verify_database_structure,
    )
except ImportError as import_err:
    st.error(
        f"無法匯入同目錄下的 `app.py` 模組：{import_err}\n\n"
        f"請確認 `streamlit_app.py` 與 `app.py` 位於同一個資料夾（目前路徑：`{BASE_DIR}`）。"
    )
    st.stop()

# 資料庫四種主要報表顯示順序與名稱對照
REPORT_ORDER = [
    ("income_statement", "綜合損益表"),
    ("balance_sheet", "資產負債表"),
    ("monthly_revenue", "月營收"),
    ("daily_stock_price", "每日股價"),
]


# ==============================================================================
# 3. 數值與日期格式化輔助函數（不虛構數據、缺漏值維持顯示「—」或「無法計算」）
# ==============================================================================
def is_valid_number(val: Any) -> bool:
    """檢查數值是否為有效有限數字（排除 None、布林值、NaN 與 Infinity）。"""
    if val is None or isinstance(val, bool):
        return False
    try:
        num = float(val)
        return math.isfinite(num)
    except (TypeError, ValueError):
        return False


def fmt_int(val: Any) -> str:
    """格式化為千分位整數；若為缺漏值則回傳 '—'，絕不補 0。"""
    if not is_valid_number(val):
        return "—"
    return f"{round(float(val)):,}"


def fmt_float(val: Any, decimals: int = 2) -> str:
    """格式化為千分位小數；若為缺漏值則回傳 '—'。"""
    if not is_valid_number(val):
        return "—"
    return f"{float(val):,.{decimals}f}"


def fmt_pct(val: Any, show_plus: bool = False) -> str:
    """格式化為百分比字串；若無法計算或缺失則回傳 '無法計算'。"""
    if not is_valid_number(val):
        return "無法計算"
    num = float(val)
    sign = "+" if (show_plus and num > 0) else ""
    return f"{sign}{num:.2f}%"


def fmt_multiple(val: Any) -> str:
    """格式化為倍數字串（例如流動比率）；若無法計算則回傳 '無法計算'。"""
    if not is_valid_number(val):
        return "無法計算"
    return f"{float(val):.2f} 倍"


def format_iso_timestamp(ts_str: Optional[str]) -> str:
    """將 ISO 時間字串整理為易讀格式（YYYY-MM-DD HH:MM:SS）。"""
    if not ts_str or not str(ts_str).strip():
        return "—"
    return str(ts_str).replace("T", " ")[:19]


def parse_iso_to_date(iso_str: str) -> date:
    """將 YYYY-MM-DD 字串轉換為 Python date 物件。"""
    return datetime.strptime(iso_str.strip(), "%Y-%m-%d").date()


def subtract_calendar_months(base_date: date, months: int) -> date:
    """
    實際日曆月數回推計算（完全對齊原 index.html 的 subtractCalendarMonths 邏輯）：
    例如 2025-03-31 往前推 1 個月，會自動夾擠為 2025-02-28，避免跨月天數溢位錯誤。
    """
    year = base_date.year + (base_date.month - 1 - months) // 12
    month = (base_date.month - 1 - months) % 12 + 1
    last_day = calendar.monthrange(year, month)[1]
    day = min(base_date.day, last_day)
    return date(year, month, day)


def compute_quick_range_dates(
    range_key: str, earliest_str: str, latest_str: str
) -> Tuple[date, date]:
    """
    依據快速期間代碼（1M、3M、6M、1Y、YTD、ALL）計算起訖日期，
    並確保起始日不會早於資料庫實際最早可取得的股價日期。
    """
    earliest_dt = parse_iso_to_date(earliest_str)
    latest_dt = parse_iso_to_date(latest_str)

    if range_key == "1M":
        calc_start = subtract_calendar_months(latest_dt, 1)
    elif range_key == "3M":
        calc_start = subtract_calendar_months(latest_dt, 3)
    elif range_key == "6M":
        calc_start = subtract_calendar_months(latest_dt, 6)
    elif range_key == "1Y":
        calc_start = subtract_calendar_months(latest_dt, 12)
    elif range_key == "YTD":
        calc_start = date(latest_dt.year, 1, 1)
    else:
        calc_start = earliest_dt

    if calc_start < earliest_dt:
        calc_start = earliest_dt
    if calc_start > latest_dt:
        calc_start = latest_dt

    return calc_start, latest_dt


# ==============================================================================
# 4. Session State 初始化與狀態管理
# ==============================================================================
def init_session_state() -> None:
    """初始化頁面所需的 session_state，確保操作元件或切換選項時保留已查詢的公司。"""
    if "active_stock_id" not in st.session_state:
        st.session_state.active_stock_id = "2330"
    if "stock_input_text" not in st.session_state:
        st.session_state.stock_input_text = "2330"
    if "stock_range_stock_id" not in st.session_state:
        st.session_state.stock_range_stock_id = None
    if "stock_quick_label" not in st.session_state:
        st.session_state.stock_quick_label = "3M"
    if "stock_start_date" not in st.session_state:
        st.session_state.stock_start_date = None
    if "stock_end_date" not in st.session_state:
        st.session_state.stock_end_date = None


# ==============================================================================
# 5. 資料庫啟動檢查與四種報表狀態區塊
# ==============================================================================
def check_database_or_stop() -> None:
    """
    每次載入網頁時驗證資料庫檔案與七張資料表結構是否完整。
    若找不到資料庫或結構錯誤，顯示清楚的繁體中文錯誤訊息並停止後續查詢。
    """
    try:
        verify_database_structure()
    except FileNotFoundError as fnf_err:
        st.error(
            f"❌ **找不到 SQLite 資料庫檔案**\n\n"
            f"{fnf_err}\n\n"
            f"預期資料庫路徑：`{DB_PATH}`\n"
            f"請確認 `database/finsight.db` 已隨專案上傳或已在本機建置完成。"
        )
        st.stop()
    except RuntimeError as rt_err:
        st.error(
            f"❌ **SQLite 資料庫結構不完整**\n\n"
            f"{rt_err}\n\n"
            f"請檢查資料庫資料表是否齊全後再重新整理網頁。"
        )
        st.stop()
    except sqlite3.OperationalError as op_err:
        st.error(
            f"❌ **讀取 SQLite 資料庫時發生錯誤**\n\n"
            f"系統訊息：{op_err}\n\n"
            f"若資料庫正在進行背景匯入作業，請稍候數秒後重新整理網頁。"
        )
        st.stop()
    except Exception as exc:
        st.error(f"❌ **資料庫連線檢查失敗**：{exc}")
        st.stop()


def render_database_status_section() -> None:
    """顯示資料庫四種報表（綜合損益表、資產負債表、月營收、每日股價）的最新狀態與衝突警告。"""
    header_col, btn_col = st.columns([6, 1])
    with header_col:
        st.subheader("🗄️ 資料庫四種報表資料狀態（唯讀模式）")
    with btn_col:
        if st.button("🔄 重新載入", use_container_width=True, help="重新讀取資料庫最新匯入狀態"):
            st.rerun()

    try:
        status_data = query_report_status()
    except Exception as exc:
        st.error(f"無法取得資料庫報表狀態：{exc}")
        return

    report_map = {item["table_name"]: item for item in status_data.get("reports", [])}
    cols = st.columns(4)

    for idx, (table_name, fallback_label) in enumerate(REPORT_ORDER):
        info = report_map.get(table_name, {})
        report_title = info.get("report_name") or fallback_label
        earliest = info.get("earliest_period")
        latest = info.get("latest_period")
        period_str = f"{earliest} ~ {latest}" if (earliest and latest) else "尚無資料"
        row_count = info.get("row_count", 0)
        stock_count = info.get("stock_count", 0)
        imported_at = format_iso_timestamp(info.get("imported_at"))
        warning_msg = info.get("warning")

        with cols[idx]:
            with st.container(border=True):
                st.markdown(f"**{report_title}**")
                st.caption(f"可用期間：`{period_str}`")
                st.write(f"資料筆數：**{fmt_int(row_count)}** 筆")
                st.write(f"公司數量：**{fmt_int(stock_count)}** 家")
                st.caption(f"匯入時間：{imported_at}")
                if warning_msg:
                    st.warning(f"⚠️ {warning_msg}")


# ==============================================================================
# 6. 頁籤一：綜合損益分析
# ==============================================================================
def render_income_statement_tab(stock_id: str, company_data: Dict[str, Any]) -> None:
    """渲染綜合損益表分析頁籤，嚴格保留年度累計口徑標示與原始報表欄位明細。"""
    section = company_data.get("income_statement", {})
    if not section.get("has_data"):
        st.info(
            f"目前資料庫尚未包含 **{stock_id}** 的綜合損益表資料。"
            "（若需檢視，請先下載綜合損益表並匯入 `database/finsight.db`。）"
        )
        return

    records: List[Dict[str, Any]] = section.get("records", [])
    # 期間選項由最新到最舊排列
    reversed_indices = list(range(len(records) - 1, -1, -1))

    def format_period_option(i: int) -> str:
        r = records[i]
        roc_y = r.get("roc_year") if r.get("roc_year") is not None else "?"
        return f"{r['period']}（民國 {roc_y} 年第 {r['quarter']} 季｜{r.get('basis_label', '')}）"

    ctrl_col, note_col = st.columns([2, 3])
    with ctrl_col:
        selected_idx = st.selectbox(
            "選擇報表期間",
            options=reversed_indices,
            format_func=format_period_option,
            key=f"income_period_{stock_id}",
        )
    rec = records[selected_idx]

    with note_col:
        st.info(
            f"📌 **財報口徑與單位說明**：目前檢視期間為 **{rec['period']}**，屬 **「{rec.get('basis_label', '累計損益口徑')}」**。"
            "證券交易所一般業季報為年初至該季底之累計金額，本平台保留原始累計口徑，不將累計季報誤認為單季數值。"
            "金額單位：**新台幣仟元**（基本每股盈餘 EPS 單位為 **元**）。"
        )

    # 核心損益與獲利能力指標卡片
    st.markdown("#### 當期關鍵損益與獲利能力指標")
    m1, m2, m3, m4, m5, m6 = st.columns(6)
    m1.metric("營業收入（仟元）", fmt_int(rec.get("revenue")), help=rec.get("basis_label"))
    m2.metric("營業成本（仟元）", fmt_int(rec.get("operating_cost")))
    m3.metric(
        "營業毛利（仟元）",
        fmt_int(rec.get("gross_profit")),
        delta=f"毛利率 {fmt_pct(rec.get('gross_margin_pct'))}",
        delta_color="off",
    )
    m4.metric(
        "營業利益（仟元）",
        fmt_int(rec.get("operating_income")),
        delta=f"營業利益率 {fmt_pct(rec.get('operating_margin_pct'))}",
        delta_color="off",
    )
    m5.metric(
        "稅後淨利（仟元）",
        fmt_int(rec.get("net_income")),
        delta=f"稅後淨利率 {fmt_pct(rec.get('net_margin_pct'))}",
        delta_color="off",
    )
    m6.metric("基本每股盈餘 EPS（元）", fmt_float(rec.get("eps"), 2))

    # 獲利能力三率獨立列示，確保學生一目了然
    r1, r2, r3 = st.columns(3)
    r1.metric("毛利率（營業毛利 ÷ 營業收入）", fmt_pct(rec.get("gross_margin_pct")))
    r2.metric("營業利益率（營業利益 ÷ 營業收入）", fmt_pct(rec.get("operating_margin_pct")))
    r3.metric("稅後淨利率（稅後淨利 ÷ 營業收入）", fmt_pct(rec.get("net_margin_pct")))

    # 若有多期資料，繪製歷期損益與三率趨勢圖
    if len(records) > 1:
        st.markdown("#### 歷期綜合損益與獲利能力趨勢（原始累計口徑）")
        fig = make_subplots(specs=[[{"secondary_y": True}]])
        periods_x = [r["period"] for r in records]

        fig.add_trace(
            go.Bar(name="營業收入 (仟元)", x=periods_x, y=[r.get("revenue") for r in records], marker_color="#3b82f6"),
            secondary_y=False,
        )
        fig.add_trace(
            go.Bar(name="營業利益 (仟元)", x=periods_x, y=[r.get("operating_income") for r in records], marker_color="#10b981"),
            secondary_y=False,
        )
        fig.add_trace(
            go.Bar(name="稅後淨利 (仟元)", x=periods_x, y=[r.get("net_income") for r in records], marker_color="#f59e0b"),
            secondary_y=False,
        )
        fig.add_trace(
            go.Scatter(
                name="毛利率 (%)",
                x=periods_x,
                y=[r.get("gross_margin_pct") for r in records],
                mode="lines+markers",
                line=dict(color="#dc2626", width=2.2),
            ),
            secondary_y=True,
        )
        fig.add_trace(
            go.Scatter(
                name="營業利益率 (%)",
                x=periods_x,
                y=[r.get("operating_margin_pct") for r in records],
                mode="lines+markers",
                line=dict(color="#7c3aed", width=2.2),
            ),
            secondary_y=True,
        )
        fig.add_trace(
            go.Scatter(
                name="稅後淨利率 (%)",
                x=periods_x,
                y=[r.get("net_margin_pct") for r in records],
                mode="lines+markers",
                line=dict(color="#0f172a", width=2.2, dash="dot"),
            ),
            secondary_y=True,
        )
        fig.update_layout(
            barmode="group",
            height=380,
            margin=dict(l=20, r=20, t=30, b=20),
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
            hovermode="x unified",
        )
        fig.update_yaxes(title_text="金額（新台幣仟元）", secondary_y=False)
        fig.update_yaxes(title_text="獲利率（%）", secondary_y=True)
        st.plotly_chart(fig, use_container_width=True)

    # 歷期標準化綜合損益彙總表
    st.markdown("#### 歷期綜合損益與獲利指標彙總表（單位：新台幣仟元；EPS 為元）")
    summary_rows = []
    for r in reversed(records):
        summary_rows.append({
            "報表期間": r["period"],
            "損益口徑": r.get("basis_label", "—"),
            "營業收入": fmt_int(r.get("revenue")),
            "營業成本": fmt_int(r.get("operating_cost")),
            "營業毛利": fmt_int(r.get("gross_profit")),
            "營業利益": fmt_int(r.get("operating_income")),
            "稅後淨利": fmt_int(r.get("net_income")),
            "EPS (元)": fmt_float(r.get("eps"), 2),
            "毛利率": fmt_pct(r.get("gross_margin_pct")),
            "營業利益率": fmt_pct(r.get("operating_margin_pct")),
            "稅後淨利率": fmt_pct(r.get("net_margin_pct")),
        })
    st.dataframe(pd.DataFrame(summary_rows), use_container_width=True, hide_index=True)

    # 保留原始報表欄位明細（展開檢視當期所有資料庫原始欄位）
    raw_fields = rec.get("raw_fields") or {}
    with st.expander(f"📋 檢視 {rec['period']} 綜合損益表原始資料庫欄位明細（共 {len(raw_fields)} 個欄位）", expanded=False):
        if raw_fields:
            raw_df = pd.DataFrame(
                [{"原始欄位名稱": k, "欄位內容": "—" if v is None else str(v)} for k, v in raw_fields.items()]
            )
            st.dataframe(raw_df, use_container_width=True, hide_index=True)
        else:
            st.write("無額外原始欄位資料。")


# ==============================================================================
# 7. 頁籤二：資產負債分析
# ==============================================================================
def render_balance_sheet_tab(stock_id: str, company_data: Dict[str, Any]) -> None:
    """渲染資產負債表分析頁籤，嚴格區分負債比率（%）與流動比率（倍數），並保留原始欄位明細。"""
    section = company_data.get("balance_sheet", {})
    if not section.get("has_data"):
        st.info(
            f"目前資料庫尚未包含 **{stock_id}** 的資產負債表資料。"
            "（若需檢視，請先下載資產負債表並匯入 `database/finsight.db`。）"
        )
        return

    records: List[Dict[str, Any]] = section.get("records", [])
    reversed_indices = list(range(len(records) - 1, -1, -1))

    def format_period_option(i: int) -> str:
        r = records[i]
        roc_y = r.get("roc_year") if r.get("roc_year") is not None else "?"
        return f"{r['period']}（民國 {roc_y} 年第 {r['quarter']} 季期末）"

    ctrl_col, note_col = st.columns([2, 3])
    with ctrl_col:
        selected_idx = st.selectbox(
            "選擇報表期間",
            options=reversed_indices,
            format_func=format_period_option,
            key=f"balance_period_{stock_id}",
        )
    rec = records[selected_idx]

    with note_col:
        st.info(
            "📌 **報表口徑與比率單位說明**：資產負債表為特定季底時點之存量餘額，金額單位為 **新台幣仟元**。"
            "財務比率計算嚴格區分單位：**負債比率**以 **百分比（%）** 表示（負債總額 ÷ 資產總額）；"
            "**流動比率**以 **倍數（倍）** 表示（流動資產 ÷ 流動負債）。"
        )

    # 五大資產負債項目與兩項財務結構/償債指標
    st.markdown("#### 當期資產負債結構與償債能力指標")
    b1, b2, b3, b4, b5 = st.columns(5)
    b1.metric("流動資產（仟元）", fmt_int(rec.get("current_assets")))
    b2.metric("資產總額（仟元）", fmt_int(rec.get("total_assets")))
    b3.metric("流動負債（仟元）", fmt_int(rec.get("current_liabilities")))
    b4.metric("負債總額（仟元）", fmt_int(rec.get("total_liabilities")))
    b5.metric("權益總額（仟元）", fmt_int(rec.get("total_equity")))

    r1, r2 = st.columns(2)
    r1.metric(
        "負債比率（負債總額 ÷ 資產總額，單位：%）",
        fmt_pct(rec.get("debt_ratio_pct")),
        help="衡量企業總資產中由債權人提供資金的比例（百分比）。",
    )
    r2.metric(
        "流動比率（流動資產 ÷ 流動負債，單位：倍）",
        fmt_multiple(rec.get("current_ratio")),
        help="衡量企業短期流動資產支應短期流動負債的能力（倍數）。",
    )

    if len(records) > 1:
        st.markdown("#### 歷期資產負債規模與負債比率趨勢")
        fig = make_subplots(specs=[[{"secondary_y": True}]])
        periods_x = [r["period"] for r in records]

        fig.add_trace(
            go.Bar(name="資產總額 (仟元)", x=periods_x, y=[r.get("total_assets") for r in records], marker_color="#2563eb"),
            secondary_y=False,
        )
        fig.add_trace(
            go.Bar(name="負債總額 (仟元)", x=periods_x, y=[r.get("total_liabilities") for r in records], marker_color="#f97316"),
            secondary_y=False,
        )
        fig.add_trace(
            go.Bar(name="權益總額 (仟元)", x=periods_x, y=[r.get("total_equity") for r in records], marker_color="#16a34a"),
            secondary_y=False,
        )
        fig.add_trace(
            go.Scatter(
                name="負債比率 (%)",
                x=periods_x,
                y=[r.get("debt_ratio_pct") for r in records],
                mode="lines+markers",
                line=dict(color="#dc2626", width=2.4),
            ),
            secondary_y=True,
        )
        fig.update_layout(
            barmode="group",
            height=380,
            margin=dict(l=20, r=20, t=30, b=20),
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
            hovermode="x unified",
        )
        fig.update_yaxes(title_text="金額（新台幣仟元）", secondary_y=False)
        fig.update_yaxes(title_text="負債比率（%）", secondary_y=True)
        st.plotly_chart(fig, use_container_width=True)

    st.markdown("#### 歷期資產負債表彙總（單位：新台幣仟元；負債比率為 %；流動比率為倍）")
    bal_rows = []
    for r in reversed(records):
        bal_rows.append({
            "報表期間": r["period"],
            "流動資產": fmt_int(r.get("current_assets")),
            "資產總額": fmt_int(r.get("total_assets")),
            "流動負債": fmt_int(r.get("current_liabilities")),
            "負債總額": fmt_int(r.get("total_liabilities")),
            "權益總額": fmt_int(r.get("total_equity")),
            "負債比率 (%)": fmt_pct(r.get("debt_ratio_pct")),
            "流動比率 (倍)": fmt_multiple(r.get("current_ratio")),
        })
    st.dataframe(pd.DataFrame(bal_rows), use_container_width=True, hide_index=True)

    raw_fields = rec.get("raw_fields") or {}
    with st.expander(f"📋 檢視 {rec['period']} 資產負債表原始資料庫欄位明細（共 {len(raw_fields)} 個欄位）", expanded=False):
        if raw_fields:
            raw_df = pd.DataFrame(
                [{"原始欄位名稱": k, "欄位內容": "—" if v is None else str(v)} for k, v in raw_fields.items()]
            )
            st.dataframe(raw_df, use_container_width=True, hide_index=True)
        else:
            st.write("無額外原始欄位資料。")


# ==============================================================================
# 8. 頁籤三：月營收分析
# ==============================================================================
def render_monthly_revenue_tab(stock_id: str, company_data: Dict[str, Any]) -> None:
    """渲染月營收分析頁籤，展示單月、上月、去年同月、累計營收、產業別、備註與歷史圖表。"""
    section = company_data.get("monthly_revenue", {})
    if not section.get("has_data"):
        st.info(
            f"目前資料庫尚未包含 **{stock_id}** 的月營業收入資料。"
            "（若需檢視，請先下載月營收報表並匯入 `database/finsight.db`。）"
        )
        return

    records: List[Dict[str, Any]] = section.get("records", [])
    reversed_indices = list(range(len(records) - 1, -1, -1))

    def format_ym_option(i: int) -> str:
        r = records[i]
        raw_ym = r.get("raw_ym")
        if raw_ym and str(raw_ym) != str(r["year_month"]):
            return f"{r['year_month']}（原始資料年月：{raw_ym}）"
        return str(r["year_month"])

    ctrl_col, info_col = st.columns([2, 3])
    with ctrl_col:
        selected_idx = st.selectbox(
            "選擇資料年月",
            options=reversed_indices,
            format_func=format_ym_option,
            key=f"revenue_ym_{stock_id}",
        )
    rec = records[selected_idx]

    industry_text = rec.get("industry") or "—"
    note_text = rec.get("note") if (rec.get("note") is not None and str(rec.get("note")).strip() != "") else "無備註"
    with info_col:
        st.info(
            f"🏭 **產業別**：`{industry_text}` ｜ **金額單位**：新台幣仟元 ｜ "
            f"**備註**：{note_text}"
        )

    # 單月營收與成長率指標
    st.markdown(f"#### {rec['year_month']} 單月與累計營收表現")
    c1, c2, c3, c4, c5 = st.columns(5)
    c1.metric("當月營收（仟元）", fmt_int(rec.get("monthly_revenue")))
    c2.metric("上月營收（仟元）", fmt_int(rec.get("previous_month_revenue")))
    c3.metric("去年同月營收（仟元）", fmt_int(rec.get("previous_year_month_revenue")))
    c4.metric(
        "月增率 MoM",
        fmt_pct(rec.get("mom_growth_pct"), show_plus=True),
        help="較上月營收增減百分比",
    )
    c5.metric(
        "年增率 YoY",
        fmt_pct(rec.get("yoy_growth_pct"), show_plus=True),
        help="較去年同月營收增減百分比",
    )

    # 累計營收相關指標
    k1, k2, k3 = st.columns(3)
    k1.metric("當月累計營收（仟元）", fmt_int(rec.get("cumulative_revenue")))
    k2.metric("去年同期累計營收（仟元）", fmt_int(rec.get("previous_year_cumulative_revenue")))
    k3.metric("前期累計比較增減（累計年增率）", fmt_pct(rec.get("cumulative_yoy_growth_pct"), show_plus=True))

    # 圖表區：左圖呈現選定月份三期營收比較；右圖呈現資料庫實際已有的歷史月營收與年增率趨勢
    chart_col1, chart_col2 = st.columns([1, 2])
    with chart_col1:
        st.markdown(f"##### {rec['year_month']} 三期營收比較（仟元）")
        cmp_fig = go.Figure(
            data=[
                go.Bar(
                    x=["去年同月營收", "上月營收", "當月營收"],
                    y=[
                        rec.get("previous_year_month_revenue"),
                        rec.get("previous_month_revenue"),
                        rec.get("monthly_revenue"),
                    ],
                    marker_color=["#94a3b8", "#60a5fa", "#2563eb"],
                    text=[
                        fmt_int(rec.get("previous_year_month_revenue")),
                        fmt_int(rec.get("previous_month_revenue")),
                        fmt_int(rec.get("monthly_revenue")),
                    ],
                    textposition="auto",
                )
            ]
        )
        cmp_fig.update_layout(
            height=340,
            margin=dict(l=20, r=20, t=20, b=20),
            yaxis_title="營收（新台幣仟元）",
        )
        st.plotly_chart(cmp_fig, use_container_width=True)

    with chart_col2:
        st.markdown(f"##### 資料庫既有歷史月營收與年增率趨勢（共 {len(records)} 個月）")
        trend_fig = make_subplots(specs=[[{"secondary_y": True}]])
        ym_labels = [r["year_month"] for r in records]
        trend_fig.add_trace(
            go.Bar(
                name="當月營收 (仟元)",
                x=ym_labels,
                y=[r.get("monthly_revenue") for r in records],
                marker_color="#3b82f6",
            ),
            secondary_y=False,
        )
        trend_fig.add_trace(
            go.Scatter(
                name="年增率 YoY (%)",
                x=ym_labels,
                y=[r.get("yoy_growth_pct") for r in records],
                mode="lines+markers",
                line=dict(color="#dc2626", width=2.2),
            ),
            secondary_y=True,
        )
        trend_fig.update_layout(
            height=340,
            margin=dict(l=20, r=20, t=20, b=20),
            legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
            hovermode="x unified",
        )
        trend_fig.update_yaxes(title_text="營收（新台幣仟元）", secondary_y=False)
        trend_fig.update_yaxes(title_text="年增率（%）", secondary_y=True)
        st.plotly_chart(trend_fig, use_container_width=True)

    # 歷史月營收明細表
    st.markdown("#### 資料庫歷史月營收明細表（單位：新台幣仟元）")
    rev_rows = []
    for r in reversed(records):
        rev_rows.append({
            "資料年月": r["year_month"],
            "產業別": r.get("industry") or "—",
            "當月營收": fmt_int(r.get("monthly_revenue")),
            "上月營收": fmt_int(r.get("previous_month_revenue")),
            "去年同月營收": fmt_int(r.get("previous_year_month_revenue")),
            "月增率 (MoM)": fmt_pct(r.get("mom_growth_pct"), show_plus=True),
            "年增率 (YoY)": fmt_pct(r.get("yoy_growth_pct"), show_plus=True),
            "當月累計營收": fmt_int(r.get("cumulative_revenue")),
            "去年同期累計營收": fmt_int(r.get("previous_year_cumulative_revenue")),
            "累計年增率": fmt_pct(r.get("cumulative_yoy_growth_pct"), show_plus=True),
            "備註": r.get("note") if (r.get("note") is not None and str(r.get("note")).strip() != "") else "—",
        })
    st.dataframe(pd.DataFrame(rev_rows), use_container_width=True, hide_index=True)


# ==============================================================================
# 9. 頁籤四：每日股價分析（K 線圖、成交量、均線、區間統計、明細表）
# ==============================================================================
def build_candlestick_and_volume_figure(
    stock_id: str,
    company_name: Optional[str],
    records: List[Dict[str, Any]],
    show_ma5: bool,
    show_ma20: bool,
    show_ma60: bool,
    show_ma120: bool,
    vol_unit: str,
) -> Tuple[go.Figure, int]:
    """
    使用 Plotly 繪製互動式日 K 線圖與成交量長條圖：
    - 台股慣例：上漲（收盤 > 開盤）使用紅色 #dc2626，下跌（收盤 < 開盤）使用綠色 #16a34a。
    - 嚴格檢查 ohlc_valid：無效或缺失之 OHLC 紀錄以 None 留空，不繪製虛假 K 線。
    - 直接使用 app.py 已經計算完成的 ma5、ma20、ma60、ma120 欄位，不重新計算。
    """
    dates = [r["trade_date"] for r in records]
    vol_divisor = 1000.0 if vol_unit == "lots" else 1.0
    vol_unit_label = "張" if vol_unit == "lots" else "股"

    open_vals: List[Optional[float]] = []
    high_vals: List[Optional[float]] = []
    low_vals: List[Optional[float]] = []
    close_vals: List[Optional[float]] = []
    invalid_ohlc_count = 0

    for r in records:
        if r.get("ohlc_valid"):
            open_vals.append(r["open_price"])
            high_vals.append(r["high_price"])
            low_vals.append(r["low_price"])
            close_vals.append(r["close_price"])
        else:
            invalid_ohlc_count += 1
            open_vals.append(None)
            high_vals.append(None)
            low_vals.append(None)
            close_vals.append(None)

    fig = make_subplots(
        rows=2,
        cols=1,
        shared_xaxes=True,
        vertical_spacing=0.06,
        row_heights=[0.72, 0.28],
    )

    # 1. 日 K 線圖（台股紅漲綠跌）
    fig.add_trace(
        go.Candlestick(
            x=dates,
            open=open_vals,
            high=high_vals,
            low=low_vals,
            close=close_vals,
            name="日K線",
            increasing=dict(line=dict(color="#dc2626"), fillcolor="#dc2626"),
            decreasing=dict(line=dict(color="#16a34a"), fillcolor="#16a34a"),
        ),
        row=1,
        col=1,
    )

    # 2. 移動平均線（直接使用 app.py 預先向前抓 119 筆計算完成的均線欄位）
    ma_specs = [
        ("ma5", "MA5", "#f59e0b", show_ma5),
        ("ma20", "MA20", "#2563eb", show_ma20),
        ("ma60", "MA60", "#8b5cf6", show_ma60),
        ("ma120", "MA120", "#ec4899", show_ma120),
    ]
    for field_key, label, line_color, enabled in ma_specs:
        if enabled:
            fig.add_trace(
                go.Scatter(
                    x=dates,
                    y=[r.get(field_key) for r in records],
                    mode="lines",
                    name=label,
                    line=dict(color=line_color, width=1.6),
                    connectgaps=False,
                ),
                row=1,
                col=1,
            )

    # 3. 成交量長條圖（顏色與當日 K 線紅漲綠跌一致）
    vol_vals: List[Optional[float]] = []
    vol_colors: List[str] = []
    for r in records:
        raw_v = r.get("trading_volume")
        vol_vals.append(raw_v / vol_divisor if is_valid_number(raw_v) else None)
        o_p = r.get("open_price")
        c_p = r.get("close_price")
        if is_valid_number(o_p) and is_valid_number(c_p):
            if float(c_p) > float(o_p):
                vol_colors.append("#dc2626")
            elif float(c_p) < float(o_p):
                vol_colors.append("#16a34a")
            else:
                vol_colors.append("#64748b")
        else:
            vol_colors.append("#64748b")

    fig.add_trace(
        go.Bar(
            x=dates,
            y=vol_vals,
            name=f"成交量 ({vol_unit_label})",
            marker_color=vol_colors,
        ),
        row=2,
        col=1,
    )

    title_name = f"{stock_id} {company_name}".strip()
    fig.update_layout(
        title=f"{title_name} 歷史每日股價 K 線與成交量",
        height=620,
        xaxis_rangeslider_visible=False,
        hovermode="x unified",
        legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
        margin=dict(l=20, r=20, t=55, b=20),
    )
    # 類別型 X 軸可自動跳過週末與國定假日非交易日空隙，維持 K 線連續美觀
    fig.update_xaxes(type="category", tickangle=-30, nticks=15, row=1, col=1)
    fig.update_xaxes(type="category", tickangle=-30, nticks=15, row=2, col=1)
    fig.update_yaxes(title_text="股價（元）", row=1, col=1)
    fig.update_yaxes(title_text=f"成交量（{vol_unit_label}）", row=2, col=1)

    return fig, invalid_ohlc_count


def render_stock_price_tab(stock_id: str) -> None:
    """渲染每日股價分析頁籤。"""
    try:
        range_info = query_stock_price_range(stock_id)
    except Exception as exc:
        st.error(f"查詢股價可用範圍時發生錯誤：{exc}")
        return

    if not range_info.get("has_data"):
        st.warning(
            range_info.get("message")
            or f"目前資料庫尚未包含 **{stock_id}** 的每日股價資料。"
        )
        return

    earliest_str: str = range_info["earliest_date"]
    latest_str: str = range_info["latest_date"]
    earliest_dt = parse_iso_to_date(earliest_str)
    latest_dt = parse_iso_to_date(latest_str)

    # 若切換了新的股票代號，重設股價預設日期區間為該股票的 3M
    if st.session_state.stock_range_stock_id != stock_id:
        default_start, default_end = compute_quick_range_dates("3M", earliest_str, latest_str)
        st.session_state.stock_range_stock_id = stock_id
        st.session_state.stock_quick_label = "3M"
        st.session_state.stock_start_date = default_start
        st.session_state.stock_end_date = default_end

    # 確保 session_state 中的日期落在有效範圍內
    if st.session_state.stock_start_date is None or st.session_state.stock_end_date is None:
        s_dt, e_dt = compute_quick_range_dates("3M", earliest_str, latest_str)
        st.session_state.stock_start_date = s_dt
        st.session_state.stock_end_date = e_dt

    st.info(
        f"📅 **{stock_id} {range_info.get('company_name') or ''} 資料庫可用股價期間**："
        f"`{earliest_str}` 至 `{latest_str}`"
        f"（共 **{fmt_int(range_info.get('total_rows'))}** 筆交易紀錄，"
        f"有效收盤價 **{fmt_int(range_info.get('valid_price_rows'))}** 筆）"
    )

    # 1. 快速期間按鈕列（1M、3M、6M、1Y、YTD、ALL）
    st.markdown("**快速期間選擇：**")
    quick_options = ["1M", "3M", "6M", "1Y", "YTD", "ALL"]
    q_cols = st.columns(len(quick_options))
    for idx, q_key in enumerate(quick_options):
        is_active = st.session_state.stock_quick_label == q_key
        btn_type = "primary" if is_active else "secondary"
        if q_cols[idx].button(q_key, key=f"quick_{stock_id}_{q_key}", type=btn_type, use_container_width=True):
            new_start, new_end = compute_quick_range_dates(q_key, earliest_str, latest_str)
            st.session_state.stock_quick_label = q_key
            st.session_state.stock_start_date = new_start
            st.session_state.stock_end_date = new_end
            st.rerun()

    # 2. 自訂起始與結束日期選擇列
    d_col1, d_col2, d_col3 = st.columns([2, 2, 1])
    with d_col1:
        picked_start = st.date_input(
            "起始日期",
            value=st.session_state.stock_start_date,
            min_value=earliest_dt,
            max_value=latest_dt,
            key=f"date_start_input_{stock_id}_{st.session_state.stock_quick_label}",
        )
    with d_col2:
        picked_end = st.date_input(
            "結束日期",
            value=st.session_state.stock_end_date,
            min_value=earliest_dt,
            max_value=latest_dt,
            key=f"date_end_input_{stock_id}_{st.session_state.stock_quick_label}",
        )
    with d_col3:
        st.markdown("<div style='height: 28px;'></div>", unsafe_allow_html=True)
        apply_custom_clicked = st.button("套用自訂區間", key=f"apply_date_{stock_id}", use_container_width=True)

    # 若使用者手動調整日期或點擊套用自訂區間，更新狀態並清除快速區間高亮
    if apply_custom_clicked or picked_start != st.session_state.stock_start_date or picked_end != st.session_state.stock_end_date:
        st.session_state.stock_start_date = picked_start
        st.session_state.stock_end_date = picked_end
        if picked_start != compute_quick_range_dates(
            st.session_state.stock_quick_label or "ALL", earliest_str, latest_str
        )[0] or picked_end != latest_dt:
            st.session_state.stock_quick_label = None

    start_iso = st.session_state.stock_start_date.strftime("%Y-%m-%d")
    end_iso = st.session_state.stock_end_date.strftime("%Y-%m-%d")

    if st.session_state.stock_start_date > st.session_state.stock_end_date:
        st.error(f"❌ 日期區間錯誤：起始日期（{start_iso}）不得晚於結束日期（{end_iso}），請重新選擇。")
        return

    # 3. 均線勾選與成交量單位選擇列
    ma_col1, ma_col2, ma_col3, ma_col4, unit_col = st.columns([1, 1, 1, 1, 2])
    with ma_col1:
        show_ma5 = st.checkbox("MA5（5日線）", value=True, key=f"ma5_{stock_id}")
    with ma_col2:
        show_ma20 = st.checkbox("MA20（20日線）", value=True, key=f"ma20_{stock_id}")
    with ma_col3:
        show_ma60 = st.checkbox("MA60（60日線）", value=False, key=f"ma60_{stock_id}")
    with ma_col4:
        show_ma120 = st.checkbox("MA120（120日線）", value=False, key=f"ma120_{stock_id}")
    with unit_col:
        vol_unit_choice = st.radio(
            "成交量顯示單位",
            options=["shares", "lots"],
            format_func=lambda x: "股（原始單位）" if x == "shares" else "張（1張 = 1,000股）",
            horizontal=True,
            key=f"vol_unit_{stock_id}",
        )

    # 4. 呼叫 app.py 的 query_stock_price_analysis() 取得股價與後端預先算好的均線
    try:
        price_data = query_stock_price_analysis(stock_id, start_iso, end_iso)
    except ValueError as val_err:
        st.error(f"❌ {val_err}")
        return
    except Exception as exc:
        st.error(f"❌ 查詢每日股價分析資料時發生錯誤：{exc}")
        return

    for warn_text in price_data.get("warnings", []):
        st.warning(f"⚠️ {warn_text}")

    records: List[Dict[str, Any]] = price_data.get("records", [])
    if not price_data.get("has_data") or not records:
        st.warning(price_data.get("message") or "指定日期區間內查無成交紀錄。")
        return

    stats: Dict[str, Any] = price_data.get("statistics", {})

    # 5. 區間統計指標卡片
    st.markdown("#### 選定期間股價統計摘要")
    s1, s2, s3, s4 = st.columns(4)
    s1.metric(
        "期間最高價（元）",
        fmt_float(stats.get("period_high"), 2),
        help="選定區間內 high_price 最大值",
    )
    s2.metric(
        "期間最低價（元）",
        fmt_float(stats.get("period_low"), 2),
        help="選定區間內 low_price 最小值",
    )
    s3.metric(
        "起始 / 結束收盤價（元）",
        f"{fmt_float(stats.get('start_close'), 2)} / {fmt_float(stats.get('end_close'), 2)}",
        help=f"有效交易起訖日：{stats.get('first_valid_date') or '—'} ~ {stats.get('last_valid_date') or '—'}",
    )
    s4.metric(
        "價格報酬率（未含股利／未除權息還原）",
        fmt_pct(stats.get("price_return_pct"), show_plus=True),
        help=stats.get("return_basis_note"),
    )

    s5, s6, s7, s8 = st.columns(4)
    s5.metric("平均收盤價（元）", fmt_float(stats.get("avg_close"), 2))
    avg_vol = stats.get("avg_daily_volume")
    if vol_unit_choice == "lots" and is_valid_number(avg_vol):
        s6.metric("平均日成交量（張）", fmt_float(float(avg_vol) / 1000.0, 1))
    else:
        s6.metric("平均日成交量（股）", fmt_int(avg_vol))
    s7.metric(
        "有效交易日數 / 區間總筆數",
        f"{fmt_int(stats.get('valid_price_count'))} / {fmt_int(stats.get('total_trading_days'))} 日",
    )
    s8.metric(
        "前置均線緩衝筆數",
        f"{fmt_int(price_data.get('pre_history_loaded', 0))} 日",
        help="後端自動向起始日前多抓取最多 119 筆歷史交易日計算 MA5~MA120，確保長期均線準確。",
    )

    st.caption(
        f"📌 **報酬率計算口徑**：{stats.get('return_basis_note', '未含股利、未進行除權息還原之價格報酬率')}。"
        "均線數值直接採用後端向前載入歷史交易日計算之結果；若資料庫前期交易日不足 N 日，該日均線維持空白（不以不足天數硬算）。"
    )

    # 6. Plotly 互動式 K 線圖與成交量圖
    fig, invalid_ohlc_cnt = build_candlestick_and_volume_figure(
        stock_id=stock_id,
        company_name=price_data.get("company_name"),
        records=records,
        show_ma5=show_ma5,
        show_ma20=show_ma20,
        show_ma60=show_ma60,
        show_ma120=show_ma120,
        vol_unit=vol_unit_choice,
    )
    if invalid_ohlc_cnt > 0:
        st.warning(
            f"⚠️ 選定區間內有 **{invalid_ohlc_cnt}** 筆交易日之 OHLC 價格缺漏或不符合高低價邏輯，"
            "圖表已自動跳過該日 K 線以避免繪製錯誤圖形。"
        )
    st.plotly_chart(fig, use_container_width=True)

    # 7. 每日股價明細表與日期排序控制
    tbl_header_col, sort_col = st.columns([3, 1])
    with tbl_header_col:
        st.markdown("#### 每日股價明細表")
    with sort_col:
        sort_order = st.selectbox(
            "日期排序",
            options=["desc", "asc"],
            format_func=lambda x: "由新到舊（降冪）" if x == "desc" else "由舊到新（升冪）",
            key=f"price_sort_{stock_id}",
        )

    ordered_records = list(reversed(records)) if sort_order == "desc" else records
    vol_div = 1000.0 if vol_unit_choice == "lots" else 1.0
    vol_col_title = "成交量 (張)" if vol_unit_choice == "lots" else "成交股數 (股)"

    detail_rows = []
    for r in ordered_records:
        raw_chg = r.get("raw_price_change")
        if raw_chg is not None and str(raw_chg).strip() != "":
            chg_str = str(raw_chg).strip()
        elif is_valid_number(r.get("price_change")):
            chg_val = float(r["price_change"])
            chg_str = f"{'+' if chg_val > 0 else ''}{chg_val:.2f}"
        else:
            chg_str = "—"

        raw_vol = r.get("trading_volume")
        vol_str = (
            fmt_float(float(raw_vol) / vol_div, 1)
            if (vol_unit_choice == "lots" and is_valid_number(raw_vol))
            else fmt_int(raw_vol)
        )

        detail_rows.append({
            "交易日期": r["trade_date"],
            "開盤價 (元)": fmt_float(r.get("open_price"), 2),
            "最高價 (元)": fmt_float(r.get("high_price"), 2),
            "最低價 (元)": fmt_float(r.get("low_price"), 2),
            "收盤價 (元)": fmt_float(r.get("close_price"), 2),
            "漲跌價差 (元)": chg_str,
            vol_col_title: vol_str,
            "成交金額 (元)": fmt_int(r.get("trading_value")),
            "成交筆數 (筆)": fmt_int(r.get("transaction_count")),
            "MA5": fmt_float(r.get("ma5"), 2),
            "MA20": fmt_float(r.get("ma20"), 2),
            "MA60": fmt_float(r.get("ma60"), 2),
            "MA120": fmt_float(r.get("ma120"), 2),
        })

    st.dataframe(pd.DataFrame(detail_rows), use_container_width=True, hide_index=True)


# ==============================================================================
# 10. 主程式進入點
# ==============================================================================
def main() -> None:
    init_session_state()

    # 頁面主標題
    st.title(f"📈 {PROJECT_NAME}")
    st.caption("臺灣證券交易所財報與歷史每日股價分析系統（Native Streamlit 唯讀資料庫版）")

    # 啟動時驗證資料庫存在與結構完整
    check_database_or_stop()

    # 顯示資料庫四種報表最新狀態
    render_database_status_section()
    st.divider()

    # 股票代號查詢列（使用 st.form 支援按 Enter 鍵或點擊查詢按鈕）
    with st.form(key="stock_search_form", clear_on_submit=False):
        in_col, btn_col, hint_col = st.columns([2, 1, 4])
        with in_col:
            raw_input = st.text_input(
                "請輸入股票代號",
                value=st.session_state.stock_input_text,
                max_chars=6,
                placeholder="例如：2330 或 0050",
            )
        with btn_col:
            st.markdown("<div style='height: 28px;'></div>", unsafe_allow_html=True)
            submitted = st.form_submit_button("🔍 查詢", type="primary", use_container_width=True)
        with hint_col:
            st.markdown("<div style='height: 32px;'></div>", unsafe_allow_html=True)
            st.caption("支援 4 至 6 碼台股代號（例如 `2330` 台積電、`0050` 元大台灣50），查詢後下方四個分析頁籤將同步更新。")

    if submitted:
        st.session_state.stock_input_text = raw_input
        try:
            clean_id = validate_stock_id(raw_input)
            st.session_state.active_stock_id = clean_id
        except ValueError as val_err:
            st.error(f"❌ {val_err}")
            return

    stock_id = st.session_state.active_stock_id

    # 查詢三大財務報表與股價範圍以顯示公司標題資訊
    try:
        company_data = query_company_financials(stock_id)
        range_summary = query_stock_price_range(stock_id)
    except Exception as exc:
        st.error(f"❌ 查詢股票代號 `{stock_id}` 時發生錯誤：{exc}")
        return

    company_name = company_data.get("company_name") or range_summary.get("company_name")
    has_any_data = (
        company_data.get("income_statement", {}).get("has_data")
        or company_data.get("balance_sheet", {}).get("has_data")
        or company_data.get("monthly_revenue", {}).get("has_data")
        or range_summary.get("has_data")
    )

    if not has_any_data:
        st.warning(
            f"⚠️ 資料庫中查無股票代號 **{stock_id}** 的任何財報或股價資料。"
            "請確認該股票代號是否已下載並匯入 `database/finsight.db`。"
        )
        return

    display_title = f"{stock_id} {company_name}" if company_name else f"{stock_id}（資料庫尚無公司中文名稱）"
    st.subheader(f"🏢 {display_title}")
    st.caption(
        f"綜合損益表：**{company_data['income_statement']['count']}** 期 ｜ "
        f"資產負債表：**{company_data['balance_sheet']['count']}** 期 ｜ "
        f"月營收：**{company_data['monthly_revenue']['count']}** 期 ｜ "
        f"每日股價：**{fmt_int(range_summary.get('total_rows', 0))}** 交易日"
    )

    # 四個原生 Streamlit 分析頁籤
    tab_income, tab_balance, tab_revenue, tab_stock = st.tabs([
        "1. 綜合損益分析",
        "2. 資產負債分析",
        "3. 月營收分析",
        "4. 股價分析",
    ])

    with tab_income:
        render_income_statement_tab(stock_id, company_data)

    with tab_balance:
        render_balance_sheet_tab(stock_id, company_data)

    with tab_revenue:
        render_monthly_revenue_tab(stock_id, company_data)

    with tab_stock:
        render_stock_price_tab(stock_id)


if __name__ == "__main__":
    main()
