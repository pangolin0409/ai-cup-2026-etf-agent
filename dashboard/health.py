"""
「D-Plan 體檢」分頁的畫面：寫完 D-Plan 當晚看的——最上方的今日提醒，接著是這份計畫的交易、
下單後部位、淨值 vs 0050、週轉與成本、訊號 vs 最後動作、研判 vs 總經、訊號事後命中率。

不做什麼：不算數字（dashboard/health_data.py、dashboard/checks_data.py），只負責畫。
上游：dashboard/app.py 的「D-Plan 體檢」分頁呼叫 render_health_tab()；還沒有任何結算時也會呼叫。
"""

from pathlib import Path

import altair as alt
import pandas as pd
import streamlit as st

from config import settings

from dashboard import checks_data as cd
from dashboard import data_access as da
from dashboard import health_data as hd
from dashboard import review_data as rd

# 我方用參考調色盤 slot 1（藍）；0050 是對照組，用中性灰虛線，不搶主角
OUR_COLOR = {"light": "#2a78d6", "dark": "#3987e5"}
BENCHMARK_COLOR = {"light": "#8a9099", "dark": "#9aa0a6"}
PASS_LABELS = {True: "✅ 通過", False: "❌ 違規", None: "⚠️ 貼上限（估算誤差內，以資料包為準）"}


def _percent(value: float | None, signed: bool = False) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{value:+.2%}" if signed else f"{value:.2%}"


def _choose_paths(mode: str) -> tuple[da.ModePaths, rd.ReviewSource, str]:
    """(計畫與快照目錄, D-Plan 與日誌目錄, 讀淨值用的模式)。封存不限正賽日期，用練習模式讀。"""

    sources = rd.review_sources()
    if mode == da.MODE_PRACTICE and st.toggle("看開賽前封存的練習（9/21–10/23）", value=False, key="health_archive"):
        return hd.archived_practice_paths(), sources[rd.ARCHIVED_PRACTICE], da.MODE_PRACTICE
    return da.paths_for(mode), sources[mode], mode


@st.cache_data(ttl=3600, show_spinner="抓 0050 收盤價…")
def _benchmark(first_date: str, last_date: str) -> tuple[pd.Series, str | None]:
    return hd.fetch_benchmark_closes(first_date, last_date)


@st.cache_data(ttl=3600, show_spinner="讀日誌、抓各檔收盤價…")
def _signal_hit_rows(logs_dir: str, dates: tuple[str, ...], universe: dict) -> tuple[pd.DataFrame, str | None]:
    source = rd.ReviewSource("", settings.PROJECT_ROOT, Path(logs_dir))
    logs = {day: log for day in dates if (log := rd.load_day_log(source, day))}
    rows = cd.collect_signal_rows(logs)
    if rows.empty:
        return rows, None
    closes, error = cd.fetch_forward_closes(sorted(rows["代號"].unique()), rows["交易日"].min(), universe)
    return (rows, error) if error else (cd.attach_forward_returns(rows, closes), None)


def render_plan_trades(record: dict) -> None:
    """① 這份計畫：週轉率、交易成本、委託筆數、留倉天數。"""

    trades = hd.summarize_trades(record)
    holding = hd.holding_day_stats(record)
    buys = sum(1 for order in record.get("orders", []) if order["side"] == "BUY")
    sells = len(record.get("orders", [])) - buys
    columns = st.columns(4)
    columns[0].metric("週轉率", _percent(trades.turnover), help="(買進金額＋賣出金額) ÷ 2 ÷ 下單前淨值")
    columns[1].metric(
        "交易成本（估）",
        f"{trades.cost:,.0f}",
        help=f"手續費 {trades.fee:,.0f}＋證交稅 {trades.tax:,.0f}；占淨值 {trades.cost / trades.nav_before:.3%}" if trades.nav_before else None,
    )
    columns[2].metric("委託筆數", f"買 {buys}／賣 {sells}", help=f"買進 {trades.buy_amount:,.0f}、賣出 {trades.sell_amount:,.0f}")
    average = holding["average_days"]
    sold_out = holding["sold_out_average_days"]
    columns[3].metric(
        "平均留倉天數",
        "—" if average is None else f"{average:.1f} 天",
        help="下單前持股的平均持有天數"
        + ("" if sold_out is None else f"；今天出清的 {holding['sold_out_count']} 檔平均持有 {sold_out:.1f} 天"),
    )


def render_position(record: dict, universe: dict, theme: str) -> None:
    """② 下單後部位：集中度、三條硬規則、產業分布。"""

    position = hd.post_trade_position(record)
    stats = hd.concentration(position["weights"], universe)
    if not stats:
        st.info("照這份計畫下單後沒有任何持股。")
        return

    top_code, top_weight, top_limit = stats["top_stock"]
    sector_name, sector_weight = stats["top_sector"]
    columns = st.columns(4)
    columns[0].metric(f"前 {hd.TOP_N_CONCENTRATION} 大合計", _percent(stats["top_n_weight"]))
    columns[1].metric("最大單股", f"{top_code} {universe.get(top_code, {}).get('name', '')}", f"{top_weight:.2%}／上限 {top_limit:.0%}", delta_color="off")
    columns[2].metric("最大產業", sector_name, f"{sector_weight:.2%}", delta_color="off")
    columns[3].metric("有效檔數", f"{stats['effective_count']:.1f}", help="1 ÷ Σ權重²；等權 25 檔＝25，越小越集中")

    checks = pd.DataFrame(hd.hard_rule_checks(position))
    checks["結果"] = [PASS_LABELS[passed] for passed in checks.pop("通過")]  # map() 會把 None 當缺值
    st.dataframe(checks, hide_index=True, width="stretch")

    sectors = hd.sector_weights_after(position["weights"], universe).rename("權重").rename_axis("產業").reset_index()
    sectors = pd.concat([sectors, pd.DataFrame([{"產業": "現金", "權重": position["cash_ratio"]}])], ignore_index=True)
    bars = alt.Chart(sectors).encode(
        y=alt.Y("產業:N", sort="-x", title=None),
        x=alt.X("權重:Q", title="下單後占淨值比例", axis=alt.Axis(format=".0%")),
        tooltip=[alt.Tooltip("產業:N"), alt.Tooltip("權重:Q", format=".2%")],
    )
    chart = bars.mark_bar(color=OUR_COLOR[theme], cornerRadiusEnd=4, height={"band": 0.7}) + bars.mark_text(align="left", dx=4).encode(
        text=alt.Text("權重:Q", format=".1%")
    )
    st.altair_chart(chart.properties(height=max(200, 28 * len(sectors))), width="stretch")


def _comparison_chart(comparison: pd.DataFrame, theme: str) -> alt.Chart:
    long = comparison.melt(id_vars="date", value_vars=["我方", "0050"], var_name="序列", value_name="累積報酬")
    color = alt.Color(
        "序列:N",
        scale=alt.Scale(domain=["我方", "0050"], range=[OUR_COLOR[theme], BENCHMARK_COLOR[theme]]),
        legend=alt.Legend(orient="top", title=None),
    )
    return (
        alt.Chart(long)
        .mark_line(strokeWidth=2, point=alt.OverlayMarkDef(size=64, filled=True))
        .encode(
            x=alt.X("date:T", title=None, axis=alt.Axis(format="%m/%d", grid=False)),
            y=alt.Y("累積報酬:Q", title="累積報酬", axis=alt.Axis(format="+.1%")),
            color=color,
            strokeDash=alt.StrokeDash("序列:N", scale=alt.Scale(domain=["我方", "0050"], range=[[1, 0], [6, 4]]), legend=None),
            tooltip=[alt.Tooltip("date:T", title="日期", format="%Y-%m-%d"), alt.Tooltip("序列:N"), alt.Tooltip("累積報酬:Q", format="+.2%")],
        )
        .properties(height=320)
    )


def _benchmark_comparison(nav: pd.DataFrame) -> tuple[pd.DataFrame | None, str | None]:
    if nav.empty:
        return None, None
    first_date, last_date = nav["date"].iloc[0].date().isoformat(), nav["date"].iloc[-1].date().isoformat()
    closes, error = _benchmark(first_date, last_date)
    return hd.compare_with_benchmark(nav, closes), error


def render_benchmark(comparison: pd.DataFrame | None, error: str | None, theme: str) -> None:
    """③ 淨值 vs 0050：累積報酬、超額報酬、最大回撤、波動度。"""

    if comparison is None:
        st.info("這份計畫之前還沒有任何結算。第一次 settle.py 跑完，這裡就會出現跟 0050 的比較。")
        return
    if error:
        st.warning(f"{error}；只顯示我方數字。")

    ours = hd.risk_stats(comparison["我方"])
    benchmark = hd.risk_stats(comparison["0050"])
    latest = comparison.iloc[-1]
    columns = st.columns(4)
    columns[0].metric("累積報酬", _percent(latest["我方"], signed=True), f"0050 {_percent(latest['0050'], signed=True)}", delta_color="off")
    columns[1].metric("超額報酬", _percent(latest["超額報酬"], signed=True))
    columns[2].metric("最大回撤", _percent(ours["max_drawdown"]), f"0050 {_percent(benchmark['max_drawdown'])}", delta_color="off", help="官方同淨值時比這個，越低越好")
    columns[3].metric(
        "年化波動度",
        _percent(ours["volatility"]) if ours["volatility"] is not None else "樣本不足",
        f"0050 {_percent(benchmark['volatility'])}",
        delta_color="off",
        help=f"至少 {hd.MIN_RETURNS_FOR_VOLATILITY} 個日報酬才計算；報酬波動比 "
        + ("—" if ours["return_to_volatility"] is None else f"{ours['return_to_volatility']:.2f}"),
    )
    st.altair_chart(_comparison_chart(comparison, theme), width="stretch")
    st.caption("0050 用 yfinance 還原收盤價（含配息），只供比較；起跑點是第一個結算日的前一個交易日收盤。")


def _latest_for_alerts(comparison: pd.DataFrame | None, error: str | None) -> dict | None:
    if comparison is None or error:
        return None
    return {
        "excess": comparison["超額報酬"].iloc[-1],
        "our_drawdown": hd.risk_stats(comparison["我方"])["max_drawdown"],
        "benchmark_drawdown": hd.risk_stats(comparison["0050"])["max_drawdown"] if comparison["0050"].notna().any() else None,
    }


def render_history(records: dict[str, dict], theme: str) -> None:
    """④ 每份計畫的週轉率與累計成本。"""

    history = hd.build_trade_history(records)
    bars = (
        alt.Chart(history)
        .mark_bar(color=OUR_COLOR[theme], cornerRadiusEnd=4)
        .encode(
            x=alt.X("交易日:O", title=None),
            y=alt.Y("週轉率:Q", title="週轉率", axis=alt.Axis(format=".0%")),
            tooltip=[alt.Tooltip("交易日:O"), alt.Tooltip("週轉率:Q", format=".2%"), alt.Tooltip("交易成本:Q", format=",.0f"), alt.Tooltip("委託筆數:Q")],
        )
        .properties(height=240)
    )
    st.altair_chart(bars, width="stretch")
    total = history["累計成本"].iloc[-1]
    st.caption(f"累計交易成本 {total:,.0f}，占期初資金 {history['累計成本占期初資金'].iloc[-1]:.3%}（這部分直接吃掉報酬）。")
    with st.expander("逐日數字"):
        st.dataframe(
            history.style.format({"週轉率": "{:.2%}", "交易成本": "{:,.0f}", "累計成本": "{:,.0f}", "累計成本占期初資金": "{:.3%}"}),
            hide_index=True,
            width="stretch",
        )


def render_alerts(alerts: list[cd.Alert]) -> None:
    """今日提醒：有燈才列，沒燈一句話帶過。"""

    if not alerts:
        st.success("✅ 今天沒有要特別看的")
        return
    with st.container(border=True):
        st.markdown(f"**⚠️ 今日提醒 {len(alerts)} 項**")
        for alert in alerts:
            st.markdown(f"- {alert.message}　→ 看 **{alert.where}**")


def render_signal_conflicts(matrix: pd.DataFrame, conflicts: pd.DataFrame, has_log: bool) -> None:
    """⑤ Strategist 訊號 vs D-Plan 最後動作。"""

    if not has_log:
        st.info("找不到這天的日誌，沒有 Strategist 訊號可以比。")
        return
    st.dataframe(matrix, width="stretch")
    if conflicts.empty:
        st.success("買訊號全部照做（新買或加碼）。")
        return
    st.markdown(f"**買訊號沒照做 {len(conflicts)} 檔**（最後不動、減碼或出清）：")
    st.dataframe(conflicts.style.format({"信心": "{:.2f}"}, na_rep="—"), hide_index=True, width="stretch")
    st.caption("這裡只列出落差，不判斷是 Allocator 重算權重、容忍區間、風控還是合規擋下的。")


def render_market_view_checks(view_conflicts: list[str], freshness: pd.DataFrame) -> None:
    """⑥ 研判 vs 總經、法說會新鮮度。"""

    if view_conflicts:
        for text in view_conflicts:
            st.warning(text)
        st.caption("只標記，不判對錯：建倉日本來就要淨買；D-Plan 的反方訊號有寫理由，到「交易決策」分頁看。")
    else:
        st.success("研判跟總經沒有矛盾。")
    if freshness.empty:
        st.caption("這份 D-Plan 沒有引用法說會。")
        return
    stale = int(freshness["過舊"].sum())
    st.markdown(f"**法說會 {len(freshness)} 則，超過 {cd.EARNINGS_CALL_STALE_DAYS} 天的 {stale} 則**")
    table = freshness.assign(狀態=freshness.pop("過舊").map({True: "🟡 過舊", False: ""}))
    st.dataframe(table, hide_index=True, width="stretch")


def render_signal_hits(rows: pd.DataFrame, error: str | None) -> None:
    """⑦ 訊號方向事後命中率：買／持有／賣三組之後的報酬，以及買訊號的信心分組。"""

    if error:
        st.warning(f"{error}；這區暫時算不出來。")
        return
    last = f"{cd.FORWARD_HORIZONS[-1]} 日後"
    if rows.empty or f"{cd.FORWARD_HORIZONS[0]} 日後" not in rows or rows[f"{cd.FORWARD_HORIZONS[0]} 日後"].notna().sum() == 0:
        st.info("還沒有足夠的交易日可以評估（訊號隔天收盤後才有 1 日報酬）。")
        return
    percent_columns = {column: "{:+.2%}" for column in (f"{h} 日後平均" for h in cd.FORWARD_HORIZONS)}
    st.markdown("**訊號方向**：方向對的話，買 > 持有 > 賣")
    st.dataframe(cd.summarize_by_signal(rows).style.format({**percent_columns, f"{cd.FORWARD_HORIZONS[-1]} 日勝率": "{:.0%}"}, na_rep="—"), width="stretch")
    buckets = cd.summarize_buy_confidence(rows)
    if not buckets.empty:
        st.markdown("**買訊號的信心分組**：信心高的應該比較準")
        st.dataframe(buckets.style.format({**percent_columns, "平均信心": "{:.2f}", f"{cd.FORWARD_HORIZONS[-1]} 日勝率": "{:.0%}"}, na_rep="—"), width="stretch")
    st.caption(
        f"起點是交易日前一個收盤（委託參考價），報酬用 yfinance 還原收盤價，只供評估。"
        f"{last}的數字要等 {cd.FORWARD_HORIZONS[-1]} 個交易日；樣本少、窗口重疊，只看方向。"
    )


def _gather_day(paths: da.ModePaths, source: rd.ReviewSource, nav_mode: str, selected_date: str, record: dict, universe: dict) -> dict:
    """選定那份計畫要用的 D-Plan、日誌與各區結果，順便組好今日提醒（提醒要先畫，所以先算齊）。"""

    dplan_path = rd.list_dplans(source).get(selected_date)
    dplan = rd.load_dplan(dplan_path) if dplan_path else None
    daily_log = rd.load_day_log(source, selected_date)
    signals = cd.strategist_signals(daily_log)
    finals = cd.final_actions(dplan or {})
    conflicts = cd.buy_signal_conflicts(signals, finals, universe, da.ACTION_LABELS)
    view_conflicts = cd.market_view_conflicts(dplan, cd.semiconductor_risk_off_active(daily_log)) if dplan else []
    nav = da.load_nav_history(paths, nav_mode)
    settled_before = nav[nav["date"] < pd.Timestamp(selected_date)] if not nav.empty else nav  # 寫計畫當下已知的淨值
    comparison, benchmark_error = _benchmark_comparison(settled_before)
    alerts = cd.build_alerts(
        hd.summarize_trades(record).turnover,
        not record.get("current_holdings"),
        hd.hard_rule_checks(hd.post_trade_position(record)),
        len(conflicts),
        view_conflicts,
        _latest_for_alerts(comparison, benchmark_error),
    )
    return {
        "dplan": dplan,
        "has_log": daily_log is not None,
        "matrix": cd.signal_action_matrix(signals, finals, da.ACTION_LABELS),
        "conflicts": conflicts,
        "view_conflicts": view_conflicts,
        "comparison": comparison,
        "benchmark_error": benchmark_error,
        "alerts": alerts,
    }


def render_health_tab(mode: str, universe: dict, theme: str) -> None:
    """體檢分頁進入點：選一份計畫 → 今日提醒 → 七塊。"""

    paths, source, nav_mode = _choose_paths(mode)
    records = hd.list_plan_records(paths.plan_records_dir, official_only=mode == da.MODE_OFFICIAL)
    if not records:
        st.warning(f"{mode}模式還沒有任何計畫紀錄（main.py 寫完 D-Plan 才會有）。")
        return

    dates = list(records)
    selected_date = dates[-1] if len(dates) == 1 else st.select_slider("交易日（D-Plan 日期）", options=dates, value=dates[-1], key="health_date")
    record = records[selected_date]
    st.caption(f"{selected_date} 的計畫，以 {record.get('portfolio_date', '—')} 結算後的持股為起點；數字是照參考收盤價全部成交的估算。")

    day = _gather_day(paths, source, nav_mode, selected_date, record, universe)
    render_alerts(day["alerts"])
    st.markdown("### ① 這份計畫的交易")
    render_plan_trades(record)
    st.markdown("### ② 下單後的部位")
    render_position(record, universe, theme)
    st.markdown("### ③ 淨值 vs 0050")
    render_benchmark(day["comparison"], day["benchmark_error"], theme)
    st.markdown("### ④ 週轉與成本的歷史")
    render_history(records, theme)
    st.markdown("### ⑤ 訊號 vs 最後動作")
    render_signal_conflicts(day["matrix"], day["conflicts"], day["has_log"])
    st.markdown("### ⑥ 研判 vs 總經")
    if day["dplan"] is None:
        st.info(f"找不到 {selected_date} 的 D-Plan。")
    else:
        render_market_view_checks(day["view_conflicts"], cd.earnings_call_freshness(day["dplan"], universe))
    st.markdown("### ⑦ 訊號事後命中率（全期間）")
    render_signal_hits(*_signal_hit_rows(str(source.logs_dir), tuple(dates), universe))
