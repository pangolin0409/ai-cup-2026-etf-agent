"""
端到端校準：半導體risk-off時「降半導體權重＋電信三雄保底配置」這個機制，
實際套用在投組權重上，近5年歷史報酬表現會怎樣，用來抓
SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER（半導體權重乘數 m）跟
TELECOM_DEFENSIVE_MINIMUM_WEIGHT_PCT（電信三雄保底權重 X%）的初始值。

這不是重跑Selector/Allocator agent本身（那需要完整Layer1-3歷史重建，
成本太高），是用「現在實際的30檔持股權重」當固定基準籌碼，模擬「如果
每天都用現在這組持股、按當天是否觸發風控訊號調整權重」會得到什麼報酬
序列——跟agents/allocator.py裡「按分數比例分錢」的實際機制不完全一樣
（這裡是對固定基準權重做比例調整，不是重新計算Layer2分數），但用來抓
m跟X%的量級已經足夠，細部還是要等真的接進Allocator後再微調。

已知限制（會在輸出裡提醒，不是bug）：
1. 權重固定用現在(2026-10-02)的基準，不是5年來每天實際持有的組合——
   這組股票5年前未必存在或未必是這個權重，是用「現在的持股結構」回測
   過去5年的美股訊號會怎麼反應，検視的是機制本身的效果，不是這組
   持股的歷史真實報酬。
2. 電信三雄假設「風控訊號一觸發當天就買、沒觸發就不持有」，沒有考慮
   交易成本、也沒有模擬訊號連續觸發時是否該持續持有——這會讓電信三雄
   的模擬成本被低估（真實下單有手續費跟買賣價差）。
3. 沒有套用20-30檔、單股10%等官方合規限制，純粹是權重機制的方向性驗證。
"""

from itertools import product

import pandas as pd

from stock_selection.us_market_leading_indicator_backtest import (
    LOOKBACK_YEARS_FOR_LONG_TERM_TEST,
    PROJECT_ROOT,
    align_us_prior_day_to_tw_next_trading_day,
    fetch_daily_returns,
    load_current_holding_codes_and_sectors,
)

TELECOM_DEFENSIVE_WHITELIST = ["2412", "3045", "4904"]  # 中華電/台灣大/遠傳

# 訊號定義修正版（取代單日-1%門檻）：單日報酬雜訊太重，90%以上的觸發都只
# 撐一天就恢復，冷卻機制接在後面完全沒用（撐不出連續平靜天數，反而卡死
# 在防禦模式）。改用近5天累積報酬，訊號才有真正的持續性，平均每次觸發
# 自然撐3天左右，冷卻機制才有意義接上去。
SOX_LOOKBACK_WINDOW_DAYS = 5
SOX_CUMULATIVE_DECLINE_THRESHOLD_PCT = -3.0
MIN_HOLD_DAYS = 2  # 進場後至少持有2天，不因為訊號本身的小幅波動立刻換回來（不因重複觸發而重新計時）


def load_current_holding_weights() -> dict[str, float]:
    """用現在(2026-10-02)持股的「股數 × 最近收盤價」算出基準權重，當這次
    回測的固定籌碼結構——用最近實際成交價，不是成本價，才能反映目前真正
    的資金占比。
    """

    import json

    holdings = json.loads(
        (PROJECT_ROOT / "data" / "dual_a" / "current_portfolio.json").read_text(encoding="utf-8")
    )["holdings"]

    market_value_by_code = {}
    for code, position in holdings.items():
        latest_close = _fetch_latest_close(code)
        market_value_by_code[code] = position["shares"] * latest_close

    total_market_value = sum(market_value_by_code.values())
    return {code: value / total_market_value for code, value in market_value_by_code.items()}


def _fetch_latest_close(code: str) -> float:
    import yfinance as yf

    close_price = yf.Ticker(f"{code}.TW").history(period="5d")["Close"]
    return float(close_price.iloc[-1])


def build_return_panel(codes: list[str]) -> pd.DataFrame:
    """把每檔股票的日報酬序列併成同一張表（inner join 共同交易日），
    回測需要同一天同時有所有股票的報酬才能算投組當日報酬。
    """

    series_by_code = {}
    for code in codes:
        series_by_code[code] = fetch_daily_returns(f"{code}.TW", LOOKBACK_YEARS_FOR_LONG_TERM_TEST)
    return pd.DataFrame(series_by_code).dropna(how="any")


def _apply_min_hold_state_machine(raw_trigger: list[bool], min_hold_days: int) -> list[bool]:
    """進場即觸發（單一根柱子就能進），出場要撐過 min_hold_days 天沒有新觸發
    才解除——重複觸發不重新計時（不然訊號稍微雜訊一點就會一直卡在防禦模式，
    見對話中驗證過的「冷卻機制在高頻訊號上會失控」的問題）。
    """

    active = False
    countdown = 0
    result = []
    for triggered in raw_trigger:
        if triggered and not active:
            active = True
            countdown = min_hold_days
        elif not triggered and active:
            countdown -= 1
            if countdown <= 0:
                active = False
        result.append(active)
    return result


def build_risk_off_trigger_series(tw_dates: pd.DatetimeIndex) -> pd.Series:
    """對每個台股交易日，判斷是否處於「半導體risk-off防禦模式」——用近
    SOX_LOOKBACK_WINDOW_DAYS天的^SOX累積報酬（不是單日報酬，單日雜訊太重，
    見對話中的驗證）判斷是否觸發，觸發後至少維持 MIN_HOLD_DAYS 天。
    """

    sox_daily_return_pct = fetch_daily_returns("^SOX", LOOKBACK_YEARS_FOR_LONG_TERM_TEST)
    sox_cumulative_return_pct = (
        (1 + sox_daily_return_pct / 100).rolling(SOX_LOOKBACK_WINDOW_DAYS).apply(lambda x: x.prod(), raw=True) - 1
    ) * 100
    sox_cumulative_return_pct = sox_cumulative_return_pct.dropna()

    dummy_tw_series = pd.Series(0.0, index=tw_dates)
    merged = align_us_prior_day_to_tw_next_trading_day(sox_cumulative_return_pct.rename("us_return_pct"), dummy_tw_series)
    raw_triggered = (merged.set_index("tw_date")["us_return_pct"] <= SOX_CUMULATIVE_DECLINE_THRESHOLD_PCT).reindex(
        tw_dates
    ).fillna(False)

    smoothed_triggered = _apply_min_hold_state_machine(raw_triggered.tolist(), MIN_HOLD_DAYS)
    return pd.Series(smoothed_triggered, index=tw_dates)


def compute_adjusted_weights(
    baseline_weights: pd.Series,
    sector_by_code: dict[str, str],
    semiconductor_multiplier: float,
    telecom_total_weight_pct: float,
) -> pd.Series:
    """風控觸發當天的權重調整：半導體權重乘上 semiconductor_multiplier，
    釋出的資金裡先保底撥 telecom_total_weight_pct 給電信三雄（均分），
    剩下的部分按比例灌回其餘非半導體持股。
    """

    semiconductor_codes = [c for c in baseline_weights.index if sector_by_code.get(c) == "半導體業"]
    non_semi_codes = [
        c for c in baseline_weights.index if c not in semiconductor_codes and c not in TELECOM_DEFENSIVE_WHITELIST
    ]

    semiconductor_weight_total = baseline_weights[semiconductor_codes].sum()
    non_semi_weight_total = baseline_weights[non_semi_codes].sum()
    freed_weight = semiconductor_weight_total * (1 - semiconductor_multiplier)

    telecom_weight_pct = min(telecom_total_weight_pct, freed_weight)  # 保底不能超過釋出的資金，避免槓桿
    remaining_freed_weight = freed_weight - telecom_weight_pct

    adjusted = baseline_weights.copy()
    adjusted[semiconductor_codes] *= semiconductor_multiplier
    if non_semi_weight_total > 0:
        scale_factor = (non_semi_weight_total + remaining_freed_weight) / non_semi_weight_total
        adjusted[non_semi_codes] *= scale_factor
    for code in TELECOM_DEFENSIVE_WHITELIST:
        adjusted[code] = telecom_weight_pct / len(TELECOM_DEFENSIVE_WHITELIST)

    return adjusted


def simulate_portfolio_returns(
    return_panel: pd.DataFrame,
    baseline_weights: pd.Series,
    sector_by_code: dict[str, str],
    risk_off_trigger: pd.Series,
    semiconductor_multiplier: float,
    telecom_total_weight_pct: float,
) -> pd.Series:
    if semiconductor_multiplier == 1.0 and telecom_total_weight_pct == 0.0:
        daily_weights_on = baseline_weights
        daily_weights_off = baseline_weights
    else:
        daily_weights_on = compute_adjusted_weights(
            baseline_weights, sector_by_code, semiconductor_multiplier, telecom_total_weight_pct
        )
        daily_weights_off = baseline_weights

    portfolio_returns = []
    for trading_date in return_panel.index:
        weights_today = daily_weights_on if risk_off_trigger.get(trading_date, False) else daily_weights_off
        portfolio_returns.append((return_panel.loc[trading_date] * weights_today).sum())
    return pd.Series(portfolio_returns, index=return_panel.index)


def summarize_strategy(returns_pct: pd.Series, risk_off_trigger: pd.Series, label: str) -> dict:
    cumulative_return_pct = ((1 + returns_pct / 100).prod() - 1) * 100
    annualized_vol_pct = returns_pct.std() * (252**0.5)
    worst_risk_off_day_pct = returns_pct[risk_off_trigger].min()
    avg_risk_off_day_pct = returns_pct[risk_off_trigger].mean()
    return {
        "策略": label,
        "累積報酬%": round(cumulative_return_pct, 2),
        "年化波動%": round(annualized_vol_pct, 2),
        "risk-off日平均報酬%": round(avg_risk_off_day_pct, 3),
        "risk-off日最差單日%": round(worst_risk_off_day_pct, 3),
    }


def run_calibration_grid_search() -> None:
    print("=" * 70)
    print("端到端校準：半導體權重乘數(m) × 電信三雄保底權重(X%) 參數搜尋")
    print("=" * 70)

    sector_by_code = load_current_holding_codes_and_sectors()
    baseline_weights_raw = load_current_holding_weights()

    all_codes = list(baseline_weights_raw.keys()) + TELECOM_DEFENSIVE_WHITELIST
    return_panel = build_return_panel(all_codes)
    print(f"\n共同交易日樣本數：{len(return_panel)}（5年歷史，33檔股票inner join後）")

    baseline_weights = pd.Series(baseline_weights_raw).reindex(return_panel.columns).fillna(0.0)
    risk_off_trigger = build_risk_off_trigger_series(return_panel.index)
    print(f"觸發risk-off的交易日數：{risk_off_trigger.sum()} / {len(risk_off_trigger)}")

    results = []
    baseline_returns = simulate_portfolio_returns(
        return_panel, baseline_weights, sector_by_code, risk_off_trigger, 1.0, 0.0
    )
    results.append(summarize_strategy(baseline_returns, risk_off_trigger, "基準（不調整）"))

    multiplier_grid = [0.3, 0.5, 0.7]
    telecom_weight_grid_pct = [3.0, 5.0, 8.0]
    for m, x_pct in product(multiplier_grid, telecom_weight_grid_pct):
        adjusted_returns = simulate_portfolio_returns(
            return_panel, baseline_weights, sector_by_code, risk_off_trigger, m, x_pct / 100
        )
        results.append(
            summarize_strategy(adjusted_returns, risk_off_trigger, f"m={m}, 電信保底={x_pct}%")
        )

    results_df = pd.DataFrame(results)
    print("\n" + results_df.to_string(index=False))


if __name__ == "__main__":
    run_calibration_grid_search()
