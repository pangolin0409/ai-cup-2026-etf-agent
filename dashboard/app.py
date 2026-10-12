"""投資組合儀表板（Streamlit MVP，唯讀）

用法：
    /Users/gordonfang/opt/anaconda3/envs/profolio/bin/streamlit run dashboard/app.py

只讀檔案，不執行 main.py／settle.py，也不改任何帳本。讀檔邏輯都在
dashboard/data_access.py，這裡只負責畫面。
"""

import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # streamlit 以腳本目錄為工作路徑

import altair as alt  # noqa: E402
import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

from config import settings  # noqa: E402
from dashboard import data_access as da  # noqa: E402
from utils.official_universe import load_official_stock_universe  # noqa: E402
from utils.trading_calendar import previous_trading_day  # noqa: E402

# 單一序列圖表用參考調色盤 slot 1（藍），深色模式用同色相的深色步階
SERIES_COLOR = {"light": "#2a78d6", "dark": "#3987e5"}
# 台股慣例：漲紅跌綠；數字一律帶正負號，不只靠顏色
GAIN_COLOR = {"light": "#e34948", "dark": "#e66767"}
LOSS_COLOR = {"light": "#008300", "dark": "#2fa82f"}
NAV_RANGE_DAYS = {"近 5 日": 5, "近 20 日": 20, "近 60 日": 60, "全部": None}

st.set_page_config(page_title="投資組合儀表板", page_icon="📈", layout="wide")


def _theme() -> str:
    theme = getattr(getattr(st, "context", None), "theme", None)
    return "dark" if getattr(theme, "type", "light") == "dark" else "light"


@st.cache_data(ttl=3600)
def _universe() -> dict:
    return load_official_stock_universe()


@st.cache_data(ttl=3600, show_spinner="抓取收盤價…")
def _closing_prices(date: str, codes: tuple[str, ...]) -> dict:
    return da.fetch_closing_prices(date, list(codes), _universe())


def _signed_color(value) -> str:
    if value is None or pd.isna(value) or value == 0:
        return ""
    palette = GAIN_COLOR if value > 0 else LOSS_COLOR
    return f"color: {palette[_theme()]}"


# ---------------------------------------------------------------------------
# 側邊欄
# ---------------------------------------------------------------------------

st.sidebar.title("投資組合儀表板")
mode = st.sidebar.radio("模式", [da.MODE_OFFICIAL, da.MODE_PRACTICE], horizontal=True)
paths = da.paths_for(mode)
snapshot_dates = da.list_snapshot_dates(paths, mode)
nav_range_label = st.sidebar.radio("淨值走勢範圍", list(NAV_RANGE_DAYS), index=1)
st.sidebar.caption(f"資料目錄：`{paths.data_dir.relative_to(settings.PROJECT_ROOT)}`")
st.sidebar.caption("唯讀：不會執行 main.py／settle.py，也不會改帳本。")

st.info(da.next_action(paths, datetime.now()), icon="🗓️")

if not snapshot_dates:
    hint = f"正式模式只顯示正賽開始日（{settings.COMPETITION_START}）之後的結算。" if mode == da.MODE_OFFICIAL else ""
    st.warning(f"{mode}模式還沒有任何結算紀錄。{hint}")
    st.stop()

selected_date = st.sidebar.selectbox("查閱日期（結算日）", list(reversed(snapshot_dates)))
snapshot = da.load_snapshot(paths, selected_date) or {}
nav = da.load_nav_history(paths, mode)
universe = _universe()

# ---------------------------------------------------------------------------
# 數字卡
# ---------------------------------------------------------------------------

nav_row = nav[nav["date"] == pd.Timestamp(selected_date)]
account_value = snapshot.get("account_value", 0.0)
cash = snapshot.get("cash", 0.0)
daily_return = nav_row["daily_return"].iloc[0] if not nav_row.empty else None
cumulative_return = nav_row["cumulative_return"].iloc[0] if not nav_row.empty else None

st.subheader(f"{selected_date}（{mode}）")
metric_columns = st.columns(5)
metric_columns[0].metric("淨值", f"{account_value:,.0f}")
metric_columns[1].metric(
    "當日漲跌",
    f"{daily_return:+.2%}" if daily_return is not None and pd.notna(daily_return) else "—",
    delta=f"{daily_return * (account_value / (1 + daily_return)):+,.0f}" if daily_return is not None and pd.notna(daily_return) else None,
    delta_color="inverse",  # Streamlit 預設漲綠跌紅，台股慣例相反
)
metric_columns[2].metric(
    "累積報酬",
    f"{cumulative_return:+.2%}" if cumulative_return is not None else "—",
    help=f"相對期初資金 {settings.INITIAL_CAPITAL:,.0f}",
)
metric_columns[3].metric(
    "現金比例",
    f"{cash / account_value:.2%}" if account_value else "—",
    help=f"官方上限 {settings.CASH_RATIO_MAX:.0%}",
)
metric_columns[4].metric("持股檔數", f"{len(snapshot.get('holdings', {}))}", help="官方規定 20–30 檔")

tab_holdings, tab_nav, tab_sector, tab_dplan, tab_compliance = st.tabs(
    ["持股明細", "淨值走勢", "產業分布", "當日 D-Plan", "合規追蹤"]
)

# ---------------------------------------------------------------------------
# 持股明細
# ---------------------------------------------------------------------------

holding_codes = tuple(sorted(snapshot.get("holdings", {})))
closes = da.resolve_closing_prices(snapshot, _closing_prices(selected_date, holding_codes))
previous_closes = _closing_prices(previous_trading_day(selected_date), holding_codes)
holdings_table = da.build_holdings_table(snapshot, closes, previous_closes, universe)

with tab_holdings:
    styled = (
        holdings_table.style.format(
            {
                "張數": "{:,.0f}",
                "成本均價": "{:,.2f}",
                "收盤價": "{:,.2f}",
                "漲跌%": "{:+.2%}",
                "市值": "{:,.0f}",
                "權重": "{:.2%}",
                "未實現損益": "{:+,.0f}",
                "損益%": "{:+.2%}",
                "持有天數": "{:.0f}",
            },
            na_rep="—",
        )
        .map(_signed_color, subset=["漲跌%", "未實現損益", "損益%"])
    )
    st.dataframe(styled, hide_index=True, width="stretch")
    sources = sorted(set(holdings_table["價格來源"]) - {""})
    st.caption(
        f"收盤價出處：{'、'.join(sources) or '查無'}。漲跌% 對照前一交易日收盤價；"
        "「結算快照」是結算當下存下的數字，跟淨值同一份。"
    )

# ---------------------------------------------------------------------------
# 淨值走勢
# ---------------------------------------------------------------------------

with tab_nav:
    range_days = NAV_RANGE_DAYS[nav_range_label]
    visible_nav = nav[nav["date"] <= pd.Timestamp(selected_date)]
    if range_days:
        visible_nav = visible_nav.tail(range_days)
    nav_chart = (
        alt.Chart(visible_nav)
        .mark_line(strokeWidth=2, color=SERIES_COLOR[_theme()], point=alt.OverlayMarkDef(size=64, filled=True))
        .encode(
            x=alt.X("date:T", title=None, axis=alt.Axis(format="%m/%d", grid=False)),
            y=alt.Y("account_value:Q", title="淨值", scale=alt.Scale(zero=False), axis=alt.Axis(format=",.0f")),
            tooltip=[
                alt.Tooltip("date:T", title="日期", format="%Y-%m-%d"),
                alt.Tooltip("account_value:Q", title="淨值", format=",.0f"),
                alt.Tooltip("daily_return:Q", title="當日漲跌", format="+.2%"),
                alt.Tooltip("cumulative_return:Q", title="累積報酬", format="+.2%"),
                alt.Tooltip("cash_ratio:Q", title="現金比例", format=".2%"),
            ],
        )
        .properties(height=360)
    )
    st.altair_chart(nav_chart, width="stretch")
    with st.expander("逐日數字"):
        st.dataframe(
            visible_nav.sort_values("date", ascending=False).style.format(
                {
                    "date": lambda d: d.strftime("%Y-%m-%d"),
                    "account_value": "{:,.0f}",
                    "cash": "{:,.0f}",
                    "cash_ratio": "{:.2%}",
                    "daily_return": "{:+.2%}",
                    "cumulative_return": "{:+.2%}",
                },
                na_rep="—",
            ),
            hide_index=True,
            width="stretch",
        )

# ---------------------------------------------------------------------------
# 產業分布
# ---------------------------------------------------------------------------

with tab_sector:
    sectors = da.sector_weights(holdings_table, cash, account_value)
    bars = alt.Chart(sectors).encode(
        y=alt.Y("產業:N", sort="-x", title=None),
        x=alt.X("權重:Q", title="占淨值比例", axis=alt.Axis(format=".0%")),
        tooltip=[alt.Tooltip("產業:N"), alt.Tooltip("權重:Q", format=".2%")],
    )
    sector_chart = bars.mark_bar(color=SERIES_COLOR[_theme()], cornerRadiusEnd=4, height={"band": 0.7}) + bars.mark_text(
        align="left", dx=4
    ).encode(text=alt.Text("權重:Q", format=".1%"))
    st.altair_chart(sector_chart.properties(height=max(200, 32 * len(sectors))), width="stretch")
    st.caption("產業別取自官方 150 檔名單的 sector_main。")

# ---------------------------------------------------------------------------
# 當日 D-Plan
# ---------------------------------------------------------------------------

with tab_dplan:
    dplan = da.load_dplan(paths, selected_date)
    if dplan is None:
        st.warning(f"找不到 {selected_date} 的 D-Plan（這天沒有寫出，或驗證沒過）。")
    else:
        market_view = dplan["market_view"]
        posture = market_view["posture"]
        view_columns = st.columns(4)
        view_columns[0].metric("市場研判 regime", market_view["regime"])
        view_columns[1].metric("操作姿態 stance", market_view["stance"])
        view_columns[2].metric("淨曝險意圖", posture["net_exposure_intent"])
        low, high = posture["target_cash_pct_range"]
        view_columns[3].metric("目標現金區間", f"{low:.1%}–{high:.1%}")
        st.markdown(f"**研判邏輯**：{market_view['logic']}")
        if market_view.get("counter_evidence"):
            st.markdown(f"**反方訊號**：{market_view['counter_evidence']}")

        orders = pd.DataFrame(dplan["orders"])
        st.markdown(f"**委託 {len(orders)} 筆**（決策 {len(dplan['decisions'])} 檔、不動 {len(dplan['no_trade_decisions'])} 檔）")
        if not orders.empty:
            orders.insert(1, "name", orders["ticker"].map(lambda c: universe.get(c, {}).get("name", "")))
            orders["lots"] = orders["shares"] / da.SHARES_PER_LOT
            st.dataframe(
                orders[["ticker", "name", "side", "lots", "decision_ref"]].rename(
                    columns={"ticker": "代號", "name": "名稱", "side": "方向", "lots": "張數", "decision_ref": "決策"}
                ),
                hide_index=True,
                width="stretch",
            )
        with st.expander("完整 D-Plan JSON"):
            st.json(dplan, expanded=False)

# ---------------------------------------------------------------------------
# 合規追蹤
# ---------------------------------------------------------------------------

with tab_compliance:
    trackers = da.load_trackers(paths, mode)
    warning_log = trackers["warning_log"]
    streak = trackers["active_share_streak"]
    compliance_columns = st.columns(3)
    compliance_columns[0].metric("累積警告", f"{len(warning_log)} / {settings.MAX_WARNING_STRIKES}", help="累積 3 次退賽")
    compliance_columns[1].metric(
        "Active Share 連續不及格",
        f"{streak.get('consecutive_fail_days', 0)} / {settings.ACTIVE_SHARE_MAX_CONSECUTIVE_FAIL_DAYS} 天",
        help=f"門檻 {settings.ACTIVE_SHARE_MINIMUM_RATIO:.0%}，連續 2 天退賽",
    )
    compliance_columns[2].metric("單股超限寬限中", f"{len(trackers['overage'])} 檔", help="價格波動超標有 5 個交易日寬限期")
    if mode == da.MODE_OFFICIAL:
        st.caption(f"正式模式只計算正賽開始日（{settings.COMPETITION_START}）之後的紀錄。")
    if warning_log:
        st.dataframe(
            pd.DataFrame(
                [{"日期": entry["date"], "原因": "、".join(entry["reasons"])} for entry in warning_log]
            ),
            hide_index=True,
            width="stretch",
        )
    if trackers["overage"]:
        st.dataframe(
            pd.DataFrame(
                [{"代號": code, "超標起始日": entry["over_since"]} for code, entry in trackers["overage"].items()]
            ),
            hide_index=True,
            width="stretch",
        )
