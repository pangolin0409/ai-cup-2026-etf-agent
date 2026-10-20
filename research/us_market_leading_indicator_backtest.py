"""
驗證「美股隔夜表現 → 隔天台股反應」的領先關係是否存在，先給數字再決定要不要做
（跟軌道一的方法論一致：先驗證、不是先建）。

背景：目前投組半導體權重偏重（35.7%，台積電為最大單一部位），美股半導體
指數（費半 ^SOX）隔夜大跌，直覺上應該對隔天台股有領先效果。但「直覺上合理」
不等於「統計上看得到」，所以先用長期大盤資料驗證，而不是直接把這個規則
寫進Strategist。

時區對齊：美股交易日N（美東時間）收盤時刻換算成台灣時間，落在台灣日曆
日N+1的清晨（美東9:30收盤+13小時時差=次日台灣時間清晨），早於台股當天
9點開盤。所以「美股N日的報酬」在台股N+1交易日開盤前就已經成立、可以
合法地當作N+1交易日的領先資訊，不是look-ahead。

兩段驗證：
1. 大盤級長期驗證（^TWII vs ^SOX，近5年）：樣本夠大，才能看出統計上
   有沒有看得出來的領先關係，不是只看這組投組10幾天的歷史（樣本太小）。
2. 方向交叉檢查（這組投組實際8個交易日的報酬 vs 對應的SOX隔夜報酬）：
   樣本小，只能看方向是否一致，不能算顯著性，純粹當第2層佐證。
"""

import csv
import json
from pathlib import Path

import pandas as pd
import yfinance as yf

PROJECT_ROOT = Path(__file__).resolve().parent.parent
LOOKBACK_YEARS_FOR_LONG_TERM_TEST = 5
LARGE_DECLINE_THRESHOLD_PCT = -1.0  # 跟現有Strategist「大跌日」gate的量級對齊，不是新發明的門檻


def fetch_daily_returns(ticker: str, period_years: int) -> pd.Series:
    history = yf.Ticker(ticker).history(period=f"{period_years}y")
    close_price = history["Close"]
    daily_return_pct = close_price.pct_change() * 100
    daily_return_pct.index = daily_return_pct.index.tz_localize(None).normalize()
    return daily_return_pct.dropna()


def align_us_prior_day_to_tw_next_trading_day(
    us_return_pct: pd.Series, tw_return_pct: pd.Series
) -> pd.DataFrame:
    """對每個台股交易日，找「嚴格早於該日」最近一個美股交易日的報酬，
    用 merge_asof 的 backward 對齊自然處理掉週末/假日的日期落差。
    """

    tw_frame = tw_return_pct.rename("twii_return_pct").reset_index()
    tw_frame.columns = ["tw_date", "twii_return_pct"]

    us_frame = us_return_pct.rename("us_return_pct").reset_index()
    us_frame.columns = ["us_date", "us_return_pct"]

    merged = pd.merge_asof(
        tw_frame.sort_values("tw_date"),
        us_frame.sort_values("us_date"),
        left_on="tw_date",
        right_on="us_date",
        direction="backward",
        allow_exact_matches=False,  # 嚴格早於，不能用同一天
    )
    return merged.dropna(subset=["us_return_pct", "twii_return_pct"])


def summarize_conditional_relationship(merged: pd.DataFrame, us_column: str) -> None:
    correlation = merged[us_column].corr(merged["twii_return_pct"])
    print(f"\n[{us_column}] 全樣本相關係數（美股前一交易日報酬 vs 台股當日報酬）：{correlation:.4f}")
    print(f"[{us_column}] 樣本天數：{len(merged)}")

    large_decline_days = merged[merged[us_column] <= LARGE_DECLINE_THRESHOLD_PCT]
    normal_days = merged[merged[us_column] > LARGE_DECLINE_THRESHOLD_PCT]

    print(
        f"[{us_column}] 美股前一日跌幅 <= {LARGE_DECLINE_THRESHOLD_PCT}% 的天數："
        f"{len(large_decline_days)}（占比 {len(large_decline_days) / len(merged) * 100:.1f}%）"
    )
    if len(large_decline_days) > 0:
        print(
            f"  → 這些天，台股當日平均報酬：{large_decline_days['twii_return_pct'].mean():.3f}%"
            f"，中位數：{large_decline_days['twii_return_pct'].median():.3f}%"
            f"，台股當日也下跌的比例：{(large_decline_days['twii_return_pct'] < 0).mean() * 100:.1f}%"
        )
    print(
        f"[{us_column}] 其餘天數，台股當日平均報酬：{normal_days['twii_return_pct'].mean():.3f}%"
        f"，台股當日下跌的比例：{(normal_days['twii_return_pct'] < 0).mean() * 100:.1f}%"
    )


def run_long_term_index_level_validation() -> None:
    print("=" * 70)
    print(f"第1段：大盤級長期驗證（近{LOOKBACK_YEARS_FOR_LONG_TERM_TEST}年，^TWII vs ^SOX / ^IXIC）")
    print("=" * 70)

    twii_return_pct = fetch_daily_returns("^TWII", LOOKBACK_YEARS_FOR_LONG_TERM_TEST)

    us_indices_to_compare = [
        ("^SOX", "費城半導體指數"),
        ("^IXIC", "那斯達克綜合指數"),
        ("^GSPC", "S&P 500"),
        ("^DJI", "道瓊工業指數"),
        ("^RUT", "羅素2000（小型股）"),
    ]
    for us_ticker, us_label in us_indices_to_compare:
        us_return_pct = fetch_daily_returns(us_ticker, LOOKBACK_YEARS_FOR_LONG_TERM_TEST)
        merged = align_us_prior_day_to_tw_next_trading_day(us_return_pct, twii_return_pct)
        print(f"\n--- {us_ticker}（{us_label}）---")
        summarize_conditional_relationship(merged, "us_return_pct")


def load_practice_track_daily_returns() -> pd.Series:
    history_dir = PROJECT_ROOT / "data" / "test" / "portfolio_history"
    snapshots = sorted(history_dir.glob("portfolio_*.json"))

    dates, account_values = [], []
    for snapshot_path in snapshots:
        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        dates.append(pd.Timestamp(snapshot["date"]))
        account_values.append(snapshot["account_value"])

    account_value_series = pd.Series(account_values, index=pd.DatetimeIndex(dates)).sort_index()
    return account_value_series.pct_change().dropna() * 100


def run_practice_track_direction_cross_check() -> None:
    print("\n" + "=" * 70)
    print("第2段：這組投組實際8個交易日，報酬方向 vs 美股SOX隔夜報酬方向（樣本小，只看方向，不算顯著性）")
    print("=" * 70)

    portfolio_return_pct = load_practice_track_daily_returns()
    sox_return_pct = fetch_daily_returns("^SOX", LOOKBACK_YEARS_FOR_LONG_TERM_TEST)
    merged = align_us_prior_day_to_tw_next_trading_day(sox_return_pct, portfolio_return_pct.rename("twii_return_pct"))
    merged = merged.rename(columns={"twii_return_pct": "portfolio_return_pct"})

    merged["direction_matches"] = (merged["us_return_pct"] > 0) == (merged["portfolio_return_pct"] > 0)
    print(merged[["tw_date", "us_return_pct", "portfolio_return_pct", "direction_matches"]].to_string(index=False))
    print(f"\n方向一致天數：{merged['direction_matches'].sum()} / {len(merged)}")


def load_current_holding_codes_and_sectors() -> dict[str, str]:
    """現在軌道A實際持有哪些股票、分屬什麼產業——驗證「溢出資金留在既有持股
    裡重新分配」這個方案，既有的非半導體持股本身夠不夠防禦，不能只憑直覺
    猜（例如猜金融股防禦性夠），要拿真實歷史數據檢查。
    """

    holdings = json.loads(
        (PROJECT_ROOT / "data" / "test" / "current_portfolio.json").read_text(encoding="utf-8")
    )["holdings"]
    sector_by_code = load_universe_sector_map()
    return {code: sector_by_code.get(code, "未知產業") for code in holdings}


def load_universe_sector_map() -> dict[str, str]:
    sector_by_code = {}
    with open(PROJECT_ROOT / "official_doc" / "stock_150_list.csv", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            sector_by_code[row["stock_code"]] = row["sector_main"]
    return sector_by_code


def compute_risk_off_resilience_by_stock(sector_by_code: dict[str, str], sox_return_pct: pd.Series) -> pd.DataFrame:
    """對一批股票逐檔計算：美股費半risk-off日當天的平均報酬/下跌比例，
    跟平常日對照——兩個章節（現有持股驗證、候選防禦產業驗證）共用同一套算法，
    結果才能直接放在同一張表比較，不會因為算法細節不同而失真。
    """

    per_stock_rows = []
    for code, sector in sector_by_code.items():
        try:
            stock_return_pct = fetch_daily_returns(f"{code}.TW", LOOKBACK_YEARS_FOR_LONG_TERM_TEST)
        except Exception as exc:  # noqa: BLE001 - 單一個股抓取失敗不該中斷整批驗證
            print(f"  [略過] {code}（{sector}）抓取歷史價格失敗：{exc}")
            continue

        merged = align_us_prior_day_to_tw_next_trading_day(
            sox_return_pct, stock_return_pct.rename("twii_return_pct")
        )
        if merged.empty:
            continue

        risk_off_days = merged[merged["us_return_pct"] <= LARGE_DECLINE_THRESHOLD_PCT]
        normal_days = merged[merged["us_return_pct"] > LARGE_DECLINE_THRESHOLD_PCT]
        per_stock_rows.append(
            {
                "code": code,
                "sector": sector,
                "risk_off_avg_return_pct": risk_off_days["twii_return_pct"].mean(),
                "risk_off_down_day_rate_pct": (risk_off_days["twii_return_pct"] < 0).mean() * 100,
                "normal_avg_return_pct": normal_days["twii_return_pct"].mean(),
                "sample_days": len(merged),
            }
        )
    return pd.DataFrame(per_stock_rows)


def run_existing_holdings_sector_resilience_check() -> pd.DataFrame:
    print("\n" + "=" * 70)
    print("第3段：現有持股在「美股費半risk-off日」的歷史表現，按產業分組")
    print("（用來判斷：溢出資金留在既有持股裡重新分配，夠不夠防禦，還是要讓Selector另外挑防禦產業）")
    print("=" * 70)

    sector_by_code = load_current_holding_codes_and_sectors()
    sox_return_pct = fetch_daily_returns("^SOX", LOOKBACK_YEARS_FOR_LONG_TERM_TEST)
    per_stock_df = compute_risk_off_resilience_by_stock(sector_by_code, sox_return_pct)

    is_semiconductor = per_stock_df["sector"] == "半導體業"
    per_stock_df["group"] = is_semiconductor.map({True: "半導體", False: "非半導體（現有持股）"})

    print("\n--- 個股明細（美股費半risk-off日當天，台股個股平均報酬/下跌比例）---")
    print(
        per_stock_df.sort_values(["group", "risk_off_avg_return_pct"])[
            ["code", "sector", "risk_off_avg_return_pct", "risk_off_down_day_rate_pct", "normal_avg_return_pct"]
        ].to_string(index=False)
    )

    print("\n--- 分組彙總（簡單平均，等權重）---")
    group_summary = per_stock_df.groupby("group")[
        ["risk_off_avg_return_pct", "risk_off_down_day_rate_pct", "normal_avg_return_pct"]
    ].mean()
    print(group_summary.to_string())

    print("\n--- 非半導體持股，再拆到產業小類 ---")
    non_semi_by_sector = per_stock_df[~is_semiconductor].groupby("sector")[
        ["risk_off_avg_return_pct", "risk_off_down_day_rate_pct", "normal_avg_return_pct"]
    ].agg(["mean", "count"])
    print(non_semi_by_sector.to_string())

    return per_stock_df


# 150檔候選池裡，傳統定義上的「防禦產業」（電信/公用事業/食品/水泥/零售內需），
# 現在30檔持股完全沒碰到——這是方案B要驗證的對象：這些產業如果被Selector
# 額外挑進來，防禦力會不會比現有「金融保險」這個最佳替代更強。
CANDIDATE_DEFENSIVE_SECTORS = ["通信網路業", "油電燃氣", "食品工業", "水泥工業", "貿易百貨"]


def run_candidate_defensive_sector_resilience_check(existing_holdings_df: pd.DataFrame) -> None:
    print("\n" + "=" * 70)
    print("第4段：150檔候選池裡，傳統防禦產業（電信/公用事業/食品/水泥/零售）的歷史表現")
    print("（方案B要驗證的對象，跟現有持股裡最佳的「金融保險」防禦力比較，量化多做Selector改動值不值得）")
    print("=" * 70)

    universe_sector_by_code = load_universe_sector_map()
    defensive_codes = {
        code: sector
        for code, sector in universe_sector_by_code.items()
        if sector in CANDIDATE_DEFENSIVE_SECTORS
    }
    print(f"\n候選防禦產業股票（共{len(defensive_codes)}檔）：{defensive_codes}")

    sox_return_pct = fetch_daily_returns("^SOX", LOOKBACK_YEARS_FOR_LONG_TERM_TEST)
    defensive_df = compute_risk_off_resilience_by_stock(defensive_codes, sox_return_pct)

    print("\n--- 候選防禦產業個股明細 ---")
    print(
        defensive_df.sort_values("risk_off_avg_return_pct")[
            ["code", "sector", "risk_off_avg_return_pct", "risk_off_down_day_rate_pct", "normal_avg_return_pct"]
        ].to_string(index=False)
    )

    print("\n--- 候選防禦產業分組彙總（簡單平均，等權重）---")
    print(
        defensive_df.groupby("sector")[
            ["risk_off_avg_return_pct", "risk_off_down_day_rate_pct", "normal_avg_return_pct"]
        ]
        .agg(["mean", "count"])
        .to_string()
    )

    semiconductor_baseline = existing_holdings_df[existing_holdings_df["sector"] == "半導體業"][
        "risk_off_avg_return_pct"
    ].mean()
    financial_baseline = existing_holdings_df[existing_holdings_df["sector"] == "金融保險"][
        "risk_off_avg_return_pct"
    ].mean()
    defensive_overall = defensive_df["risk_off_avg_return_pct"].mean()

    print("\n--- 三組基準對照（risk-off日平均報酬）---")
    print(f"半導體（現有持股）：{semiconductor_baseline:.3f}%")
    print(f"金融保險（現有持股裡最佳防禦替代）：{financial_baseline:.3f}%")
    print(f"候選防禦產業（電信/公用事業/食品/水泥/零售，現在完全沒持有）：{defensive_overall:.3f}%")


if __name__ == "__main__":
    run_long_term_index_level_validation()
    run_practice_track_direction_cross_check()
    existing_holdings_df = run_existing_holdings_sector_resilience_check()
    run_candidate_defensive_sector_resilience_check(existing_holdings_df)
