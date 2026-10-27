"""
復盤分頁的畫面：跨天故事線、當天決策傳導桑基圖、個股多空卡。

不做什麼：不讀檔、不整理資料（dashboard/review_data.py），只負責畫。
上游：dashboard/app.py 的「復盤」分頁呼叫 render_review_tab()。
ECharts 從 CDN 載入（使用者 2026-10-22 選定，免裝套件）；離線時桑基圖與信心度儀表顯示不出來，其餘照常。
"""

import html
import json
from pathlib import Path

import altair as alt
import streamlit as st

from dashboard import data_access as da
from dashboard import review_data as rd

ECHARTS_CDN = "https://cdn.jsdelivr.net/npm/echarts@5.5.1/dist/echarts.min.js"
# 台股慣例：買進紅、賣出綠；同一條線同時通往買和賣時用中性灰
LINK_COLORS = {
    "light": {"buy": "#e34948", "sell": "#008300", "mixed": "#9aa0a6"},
    "dark": {"buy": "#e66767", "sell": "#2fa82f", "mixed": "#80868b"},
}
LAYER_COLORS = {"light": ["#5b6b7f", "#2a78d6", "#1f2328"], "dark": ["#9aa7b8", "#3987e5", "#e6e8eb"]}
REGIME_BADGES = {"risk_on": ("偏多", "🟥"), "neutral": ("中性", "⬜"), "risk_off": ("防禦", "🟩")}
STANCE_LABELS = {"aggressive": "積極", "neutral": "中性", "defensive": "保守"}
EXPOSURE_LABELS = {"increase": "淨買超", "hold": "大致持平", "reduce": "淨賣超"}
SANKEY_ROW_HEIGHT = 26  # 每個節點約占的高度（px），節點多時圖跟著拉高


def _link_color(action: str, theme: str) -> str:
    if action in rd.BUY_ACTIONS:
        return LINK_COLORS[theme]["buy"]
    if action in rd.SELL_ACTIONS:
        return LINK_COLORS[theme]["sell"]
    return LINK_COLORS[theme]["mixed"]


def _safe_json(option: dict) -> str:
    """option 裡有 LLM 寫的推論文字：先轉成 JSON，再把 </ 跳脫，文字不會提早結束 <script>。"""

    return json.dumps(option, ensure_ascii=False).replace("</", "<\\/")


def _echarts_html(option: dict, height: int, theme: str) -> str:
    """把 ECharts option 包成一段 HTML；tooltip 讀資料上的 tooltip 欄位（option 是 JSON，放不了函數）。

    tooltip 會被 ECharts 當 HTML 顯示，呼叫端要先用 html.escape 跳脫。
    """

    return f"""
<div id="chart" style="width:100%;height:{height}px;"></div>
<script src="{ECHARTS_CDN}"></script>
<script>
  const option = {_safe_json(option)};
  option.tooltip = Object.assign(option.tooltip || {{}}, {{
    confine: true,
    extraCssText: "max-width:420px;white-space:normal;",
    formatter: (p) => (p.data && p.data.tooltip) ? p.data.tooltip : p.name,
  }});
  const chart = echarts.init(document.getElementById("chart"), {json.dumps("dark" if theme == "dark" else None)}, {{renderer: "svg"}});
  chart.setOption(option);
  window.addEventListener("resize", () => chart.resize());
</script>"""


def render_storyline(storyline, history, selected_date: str) -> None:
    """畫面一：選中那天的市場研判大字，下方是各產業目標權重的消長。"""

    day = storyline.set_index("交易日").loc[selected_date]
    label, badge = REGIME_BADGES.get(day["regime"], (day["regime"], "⬜"))
    with st.container(border=True):
        columns = st.columns(4)
        columns[0].metric("市場研判", f"{badge} {label}")
        columns[1].metric("操作姿態", STANCE_LABELS.get(day["stance"], day["stance"]))
        columns[2].metric("淨買賣", EXPOSURE_LABELS.get(day["淨買賣"], day["淨買賣"]))
        columns[3].metric("買／賣筆數", f"{day['買進筆數']}／{day['賣出筆數']}")
        st.markdown(f"### {day['研判邏輯']}")
        if day["反方訊號"]:
            st.markdown(f"⚠️ **反方訊號**：{day['反方訊號']}")
        st.caption(f"目標現金區間 {day['現金區間']}")

    if history.empty:
        st.info("找不到這段期間的日誌，畫不出產業權重消長。")
        return
    chart = alt.Chart(history).mark_area().encode(
        x=alt.X("交易日:O", title=None),
        y=alt.Y("權重:Q", stack="normalize", axis=alt.Axis(format="%"), title="目標權重"),
        color=alt.Color("產業:N", legend=alt.Legend(orient="bottom", columns=6)),
        tooltip=["交易日", "產業", alt.Tooltip("權重:Q", format=".1%")],
    )
    rule = alt.Chart(history.head(1).assign(交易日=selected_date)).mark_rule(strokeDash=[4, 4]).encode(x="交易日:O")
    st.altair_chart((chart + rule).properties(height=320), width="stretch")
    st.caption("各產業的目標權重（Allocator 送出的版本），現金也算一塊；虛線是目前選的那天。")


def render_transmission(graph: dict, theme: str) -> None:
    """畫面二：觀察 → 推論 → 決策的桑基圖；滑過線看推導，紅線買、綠線賣。"""

    if not graph["links"]:
        st.info("這天沒有交易，沒有傳導可畫。")
        return
    nodes = [
        {"name": node["name"], "depth": node["layer"], "tooltip": html.escape(node["tooltip"] or node["name"]),
         "itemStyle": {"color": LAYER_COLORS[theme][node["layer"]]}}
        for node in graph["nodes"]
    ]
    links = [
        {**{key: link[key] for key in ("source", "target", "value")}, "tooltip": html.escape(link["tooltip"] or link["target"]),
         "lineStyle": {"color": _link_color(link["action"], theme), "opacity": 0.45}}
        for link in graph["links"]
    ]
    option = {
        "backgroundColor": "transparent",
        "series": [{
            "type": "sankey", "data": nodes, "links": links, "nodeAlign": "justify", "layoutIterations": 32,
            "emphasis": {"focus": "adjacency"}, "nodeGap": 6, "label": {"fontSize": 11},
        }],
    }
    widest_layer = max(sum(1 for node in graph["nodes"] if node["layer"] == layer) for layer in range(3))
    height = max(420, SANKEY_ROW_HEIGHT * widest_layer)
    st.iframe(_echarts_html(option, height, theme), height=height + 10)
    st.caption("左：總經、美股、法說會（個股技術面合成一格）→ 中：推論 → 右：當天的交易。紅線買、綠線賣、灰線兩者都有。")


def _confidence_gauge(confidence: float, theme: str) -> None:
    option = {
        "backgroundColor": "transparent",
        "series": [{
            "type": "gauge", "min": 0, "max": 100, "radius": "95%", "progress": {"show": True},
            "detail": {"formatter": "{value}%", "fontSize": 20}, "axisLabel": {"fontSize": 9},
            "data": [{"value": round(confidence * 100), "name": "信心度", "tooltip": f"Strategist 信心度 {confidence:.0%}"}],
        }],
    }
    st.iframe(_echarts_html(option, 200, theme), height=210)


def render_stock_card(card: dict, ticker: str, name: str, theme: str) -> None:
    """畫面三：大字動作與股數，左欄支持理由、右欄反方訊號，旁邊是信心度。"""

    lots = f"{card['shares'] / da.SHARES_PER_LOT:,.0f} 張" if card["shares"] else "股數不變"
    side = {"BUY": "買進", "SELL": "賣出"}.get(card["side"], "")
    weight = f"，目標權重 {card['target_weight']:.1%}" if card["target_weight"] is not None else ""
    with st.container(border=True):
        head, gauge = st.columns([3, 1])
        with head:
            st.markdown(f"## {ticker} {name}　{card['action']}")
            st.markdown(f"### {side} {lots}{weight}")
        with gauge:
            if card["confidence"] is None:
                st.caption("這檔沒有 Strategist 信心度（日誌找不到）。")
            else:
                _confidence_gauge(card["confidence"], theme)
        pros, cons = st.columns(2, gap="large")
        with pros:
            st.markdown("#### ✅ 支持理由")
            for text in card["supports"] or ["（沒有寫出推論）"]:
                st.markdown(f"- {text}")
        with cons:
            st.markdown("#### ⚠️ 風險與反方訊號")
            for text in card["risks"] or ["（這檔沒有寫反方訊號）"]:
                st.markdown(f"- {text}")


def _choose_source(mode: str) -> rd.ReviewSource:
    sources = rd.review_sources()
    if mode == da.MODE_PRACTICE and st.toggle("看開賽前封存的練習（9/21–10/23，10/21 帳本重設，線會斷）", value=False):
        return sources[rd.ARCHIVED_PRACTICE]
    return sources[mode]


@st.cache_data(ttl=600, show_spinner="讀取 D-Plan 與日誌…")
def _load_period(reports_dir: str, logs_dir: str, label: str) -> tuple[dict, dict, dict]:
    source = rd.ReviewSource(label, Path(reports_dir), Path(logs_dir))
    dplans = {day: rd.load_dplan(path) for day, path in rd.list_dplans(source).items()}
    dplans = {day: plan for day, plan in dplans.items() if plan}
    logs = {day: rd.load_day_log(source, day) for day in dplans}
    weights = {day: rd.planned_weights(log) for day, log in logs.items() if log}
    confidences = {day: rd.signal_confidences(log) for day, log in logs.items()}
    return dplans, weights, confidences


def render_review_tab(mode: str, universe: dict, theme: str) -> None:
    """復盤分頁進入點：選故事線 → 選一天 → 三個畫面。"""

    source = _choose_source(mode)
    dplans, weights, confidences = _load_period(str(source.reports_dir), str(source.logs_dir), source.label)
    if not dplans:
        st.warning(f"{source.label}還沒有任何 D-Plan。")
        return

    dates = list(dplans)
    selected_date = st.select_slider("交易日（D-Plan 日期）", options=dates, value=dates[-1])
    st.markdown("### ① 故事線：這段期間大方向怎麼調")
    render_storyline(rd.build_storyline(dplans), rd.sector_weight_history(weights, universe), selected_date)

    dplan = dplans[selected_date]
    st.markdown(f"### ② {selected_date} 的決策傳導：哪些事實推出哪些交易")
    render_transmission(rd.build_transmission_graph(dplan, universe, da.ACTION_LABELS), theme)

    st.markdown("### ③ 個股多空卡")
    tickers = [d["ticker"] for d in dplan["decisions"]] + [n["ticker"] for n in dplan["no_trade_decisions"]]
    ticker = st.selectbox(
        "選一檔股票（先列有交易的，再列不動的）", tickers,
        format_func=lambda code: f"{code} {universe.get(code, {}).get('name', '')}",
    )
    chain = da.build_reasoning_chain(dplan, ticker)
    if chain:
        card = rd.build_stock_card(chain, confidences.get(selected_date, {}).get(ticker))
        render_stock_card(card, ticker, universe.get(ticker, {}).get("name", ""), theme)
