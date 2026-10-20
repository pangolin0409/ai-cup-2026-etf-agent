"""
市場數據加載

MarketDataLoader：行情、技術指標與大盤代理。技術指標公式沿用
專案 CLAUDE.md 規定的「易讀」寫法：每個中間步驟都用有意義的變數名。

MVP 簡化說明：
- load_current_holdings() 讀取的是「目前持倉快照」(data/current_portfolio.json)，
  不是「指定日期當天」的歷史持倉，因為系統目前沒有逐日持倉歷史資料庫。
  之後若要做事後回測重播，需要另外擴充逐日持倉紀錄。
"""

import json
from datetime import date as date_cls

import pandas as pd
import yfinance as yf

from config import settings
from utils.data import tpex_data, twse_data
from utils.data.exchange_common import ExchangeFetchError
from utils.data.official_universe import load_official_stock_universe
from utils.runtime.trading_calendar import previous_trading_day


class MarketDataError(Exception):
    """市場資料加載失敗時拋出。"""


# order_sizing_close 的出處：交易所官方收盤價才跟主辦方 C2 重算委託股數的基準一致
ORDER_SIZING_SOURCE_TWSE = "twse"
ORDER_SIZING_SOURCE_TPEX = "tpex"
ORDER_SIZING_SOURCE_YFINANCE = "yfinance"


def _exchange_or_empty(errors: list[str], fetch, *args, **kwargs) -> dict:
    """交易所連線失敗時回空 dict，原因記進 errors；呼叫端照「查不到」的路徑降級。"""

    try:
        return fetch(*args, **kwargs)
    except ExchangeFetchError as exc:
        errors.append(str(exc))
        return {}


class MarketDataLoader:
    def __init__(self) -> None:
        self._candidate_pool_cache: list | None = None
        self._historical_return_cache: dict | None = None
        self._active_etf_holdings_cache: dict | None = None

    # ------------------------------------------------------------------
    # 技術指標計算
    # ------------------------------------------------------------------
    @staticmethod
    def _calculate_indicators(price_history: pd.DataFrame, date: str) -> dict:
        """從一支股票的歷史 K 線，算出 Selector / Strategist / Allocator 需要的技術指標。

        【2026-09-25 修正 lookahead bias】以前這裡用 iloc[-1]/iloc[-2] 位置索引取
        「今天收盤價」跟「前一日收盤價」，實際上代表哪一天完全取決於「執行當下 date
        自己的那根K棒存不存在」——如果照規則在 T-1 晚上（T 還沒開盤）寫 D-Plan，
        yfinance 根本抓不到 T 的資料，iloc[-1] 會變成 T-1、iloc[-2] 變成 T-2，這樣
        算出來的 order_sizing_close 就會是 T-2 的收盤價，比官方公式要求的「前日收盤
        價」（T-1）整整晚了一天；只有在「T 已經收盤後才執行」（練習期一直是這樣跑）
        這個特例下，原本的位置索引才會剛好算對。

        現在改成明確按「日期」切，不管實際執行時間是哪一刻都算出同一個結果：
        - order_sizing_close：嚴格早於 date 的最後一筆收盤價（=前日收盤價，算下單
          股數、P&L、現有部位市值用，全部都不該偷看到 date 當天還沒發生的資料）
        - close：date 當天自己的收盤價（如果已經收盤、資料存在的話），沒有的話
          退回最近已知的收盤價——這個是給 NAV／結算用的，跟 order_sizing_close
          是兩個不同時間點的東西，不能混用。

        Args:
            price_history: 需含 High, Low, Close 欄位的 DataFrame，依日期由舊到新排序，
                index 是日期，可能含 date 當天的資料（如果已經收盤），也可能不含。
            date: 這批技術指標對應的交易日（YYYY-MM-DD）。

        Returns:
            單一股票的技術指標 dict：MA20、MA60、K、D、K_90_percentile、K_10_percentile、
            bb_pct_b、close、order_sizing_close。
        """

        target_date = date_cls.fromisoformat(date)
        index_dates = price_history.index.date
        strictly_before_date = price_history[index_dates < target_date]
        up_to_and_including_date = price_history[index_dates <= target_date]

        # 技術指標／下單股數全部只能用 date 之前的資料算，避免用到「還沒發生的那天」；
        # 理論上不該發生資料完全不夠的情況（呼叫端已經抓了400天緩衝），這裡只是防呆，
        # 不讓下面的計算對空 Series 報錯。
        indicator_basis = strictly_before_date if not strictly_before_date.empty else price_history

        close_price = indicator_basis["Close"]
        high_price = indicator_basis["High"]
        low_price = indicator_basis["Low"]

        ma_short = close_price.rolling(window=settings.MA_SHORT_WINDOW).mean()  # 短期均線反映近期動能
        ma_long = close_price.rolling(window=settings.MA_LONG_WINDOW).mean()  # 長期均線反映中期趨勢

        # KD 指標：RSV = 相對強度值，衡量收盤價在近期高低區間的相對位置
        lowest_low = low_price.rolling(window=settings.KD_RSV_WINDOW).min()
        highest_high = high_price.rolling(window=settings.KD_RSV_WINDOW).max()
        raw_stochastic_value = 100 * (close_price - lowest_low) / (highest_high - lowest_low)
        k_line = raw_stochastic_value.ewm(com=settings.KD_SMOOTHING_COM).mean()
        d_line = k_line.ewm(com=settings.KD_SMOOTHING_COM).mean()

        k_90_percentile = k_line.rolling(window=settings.KD_PERCENTILE_LOOKBACK_DAYS).quantile(
            settings.OVERBOUGHT_PERCENTILE
        )
        k_10_percentile = k_line.rolling(window=settings.KD_PERCENTILE_LOOKBACK_DAYS).quantile(
            settings.OVERSOLD_PERCENTILE
        )

        # 布林通道%B（2026-09-28新增）：K值有0-100的天花板，強勢股一旦發動
        # 很容易長期貼著90分位線鈍化，同一部位連續好幾天都被判定超買（見
        # config/settings.py MIN_HOLDING_DAYS_BEFORE_TECHNICAL_SELL 旁的說明、
        # commit 13233bc 的 strategist_turnover_backtest.py 驗證）。布林通道用「收盤價
        # 相對N日均價±標準差」的相對位置算超買，沒有K值這種有界指標的鈍化
        # 問題。%B = (收盤價-下軌) / (上軌-下軌)：0=貼下軌，1=貼上軌，>1=已經
        # 站上上軌。
        bb_middle = close_price.rolling(window=settings.BB_WINDOW).mean()
        bb_std = close_price.rolling(window=settings.BB_WINDOW).std()
        bb_upper = bb_middle + settings.BB_STD_MULTIPLIER * bb_std
        bb_lower = bb_middle - settings.BB_STD_MULTIPLIER * bb_std
        bb_pct_b = (close_price - bb_lower) / (bb_upper - bb_lower)

        latest = -1
        order_sizing_close = float(close_price.iloc[latest])
        order_sizing_date = indicator_basis.index[latest].date().isoformat()

        settlement_basis = up_to_and_including_date["Close"] if not up_to_and_including_date.empty else close_price
        settlement_close = float(settlement_basis.iloc[-1])

        return {
            "close": round(settlement_close, 2),
            "order_sizing_close": round(order_sizing_close, 2),
            "order_sizing_date": order_sizing_date,
            "order_sizing_close_source": ORDER_SIZING_SOURCE_YFINANCE,
            "MA20": round(float(ma_short.iloc[latest]), 2),
            "MA60": round(float(ma_long.iloc[latest]), 2),
            "K": round(float(k_line.iloc[latest]), 2),
            "D": round(float(d_line.iloc[latest]), 2),
            "K_90_percentile": round(float(k_90_percentile.iloc[latest]), 2),
            "K_10_percentile": round(float(k_10_percentile.iloc[latest]), 2),
            "bb_pct_b": round(float(bb_pct_b.iloc[latest]), 4),
            "recent_3day_change_pct": MarketDataLoader._recent_trend_pct(close_price),
            # 前幾天的指標（由舊到新，不含最新一天）：Strategist 用來確認 BUY↔HOLD
            # 是否連續成立（#6，見 agents/strategist.py decide_buy_signal）
            "indicator_history": MarketDataLoader._indicator_history(
                ma_short, ma_long, k_line, d_line, bb_pct_b, settings.SIGNAL_HISTORY_DAYS
            ),
        }

    @staticmethod
    def _indicator_history(
        ma_short: pd.Series, ma_long: pd.Series, k_line: pd.Series, d_line: pd.Series, bb_pct_b: pd.Series,
        history_days: int,
    ) -> list[dict]:
        """最新一天之前 history_days 天的 MA20、MA60、K、D、%B；指標還算不出來（NaN）的天數跳過。"""

        history_frame = pd.DataFrame(
            {"MA20": ma_short, "MA60": ma_long, "K": k_line, "D": d_line, "bb_pct_b": bb_pct_b}
        ).iloc[-history_days - 1:-1].dropna()
        return [
            {field: round(float(value), 4) for field, value in row.items()}
            for _, row in history_frame.iterrows()
        ]

    @staticmethod
    def _recent_trend_pct(close_price: pd.Series, lookback_days: int = 3) -> float:
        """近 N 天累計漲跌幅，供 Selector 的「規避條件：近期持續下跌」使用。"""

        if len(close_price) <= lookback_days:
            return 0.0
        past_close = close_price.iloc[-(lookback_days + 1)]
        latest_close = close_price.iloc[-1]
        if past_close == 0:
            return 0.0
        return round(float((latest_close - past_close) / past_close), 4)

    # ------------------------------------------------------------------
    # 公開介面
    # ------------------------------------------------------------------
    def _resolve_ticker_symbol(self, code: str, official_universe: dict[str, dict]) -> str:
        """台股 yfinance 代碼後綴：上市股 .TW、上櫃股 .TWO（例如 3293.TWO 鈊象）。

        查不到市場別（理論上不該發生，candidate_pool/current_holdings 都該是
        官方150檔名單 official_doc/stock_150_list.csv 的子集）時保守當成上市股
        處理，不讓抓資料這一步直接掛掉——真的抓不到會在 yfinance 那層報錯，
        會進到下面的 errors 清單，不會被靜默吃掉。
        """

        market_type = official_universe.get(code, {}).get("market_type", "上市")
        suffix = ".TWO" if market_type == "上櫃" else ".TW"
        return f"{code}{suffix}"

    @staticmethod
    def _fill_missing_basis_bar(
        price_history: pd.DataFrame, date: str, basis_date: str, exchange_quote: dict | None
    ) -> pd.DataFrame | None:
        """yfinance 缺「前日」（basis_date）那根K棒時，用交易所當天的開高低收補上。

        2026-10-13 實測：yfinance 整個漏掉 10/12（所有股票都從 10/8 直接跳到 10/13），
        原本用「yfinance 最後一根K棒」當前日，系統就把 10/8 當成前日——委託股數用 10/8
        收盤價、技術指標少算一天，而且完全沒有警告。前日改由交易日曆決定，缺的那根用
        交易所官方數字補。補不到回傳 None，呼叫端把這檔排除並記錄錯誤，不能默默改用更舊的價格。
        """

        target_date = date_cls.fromisoformat(date)
        basis = date_cls.fromisoformat(basis_date)
        bar_dates = price_history.index.date
        if (bar_dates == basis).any():
            return price_history
        bars_before_date = bar_dates[bar_dates < target_date]
        if len(bars_before_date) and bars_before_date.max() > basis:
            return price_history  # yfinance 比交易日曆多出交易日（休市清單漏列），以實際K棒為準
        if exchange_quote is None:
            return None

        timestamp = pd.Timestamp(basis_date)
        if price_history.index.tz is not None:
            timestamp = timestamp.tz_localize(price_history.index.tz)
        filled_bar = pd.DataFrame([exchange_quote], index=pd.DatetimeIndex([timestamp]))
        return pd.concat([price_history, filled_bar]).sort_index()

    @staticmethod
    def _apply_exchange_order_sizing_close(market_data: dict, official_universe: dict, errors: list[str]) -> None:
        """把 order_sizing_close（前日收盤價）換成交易所官方數字。

        技術指標繼續用 yfinance 的K線，但委託股數 = floor(權重 × 淨值 ÷ 前日收盤價
        ÷ 1000) × 1000 的「前日收盤價」，主辦方 C2 用交易所公布值重算——yfinance
        在除權息／分割前後會回溯調整，即使 auto_adjust=False（2026-10-12 真實比對：
        2890、6669），算出來的股數會跟主辦方差好幾張。查不到交易所數字才保留
        yfinance 值，並記進 errors 提醒這檔可能跟 C2 對不上。

        前日是哪一天以 yfinance K線實際用到的最後一根為準（order_sizing_date），
        不另外推算交易日曆，兩者才不會指向不同天。
        """

        twse_closes_by_date: dict[str, dict[str, float]] = {}
        tpex_closes_by_date: dict[str, dict[str, float]] = {}
        for code, indicators in market_data.items():
            sizing_date = indicators["order_sizing_date"]
            is_otc = official_universe.get(code, {}).get("market_type") == "上櫃"
            if is_otc:
                if sizing_date not in tpex_closes_by_date:
                    tpex_closes_by_date[sizing_date] = _exchange_or_empty(errors, tpex_data.load_closing_prices, sizing_date)
                exchange_close = tpex_closes_by_date[sizing_date].get(code)
                source = ORDER_SIZING_SOURCE_TPEX
            else:
                if sizing_date not in twse_closes_by_date:
                    twse_closes_by_date[sizing_date] = _exchange_or_empty(errors, twse_data.load_closing_prices, sizing_date)
                exchange_close = twse_closes_by_date[sizing_date].get(code)
                source = ORDER_SIZING_SOURCE_TWSE

            if exchange_close is None:
                errors.append(
                    f"{code}: 查不到交易所 {sizing_date} 收盤價，委託股數改用 yfinance 的 "
                    f"{indicators['order_sizing_close']}，可能跟主辦方 C2 重算結果不一致"
                )
                continue
            indicators["order_sizing_close"] = exchange_close
            indicators["order_sizing_close_source"] = source

    def load_market_data(self, stock_codes: list[str], date: str, include_trade_date_prices: bool = True) -> dict:
        """加載一批股票在指定日期（含）之前的技術面數據。

        Args:
            stock_codes: 股票代碼清單（不含 .TW/.TWO 後綴），例如 ["2330", "3293"]。
            date: 交易日，格式 YYYY-MM-DD；抓取的歷史資料會截止到這一天。
            include_trade_date_prices: 要不要抓 date 當天的成交均價／收盤價。
                寫 D-Plan（main.py，T-1 晚上到 T 開盤前）時傳 False：T 的價格
                還不存在，average_price 與 close 一律用前日收盤價，跟主辦方 C12
                用 T-1 收盤價估算淨買賣、現金比的基準一致。

        Returns:
            {stock_code: indicators_dict}，抓取失敗的股票會被跳過並記錄在
            回傳值的 "_errors" 鍵底下，方便呼叫端記錄到 state['errors']。
        """

        market_data: dict = {}
        errors: list[str] = []
        official_universe = load_official_stock_universe()

        # 需要足夠長的歷史才能算穩定的 MA60 與 120 天分位數，抓 250 個交易日的緩衝
        history_start = (pd.Timestamp(date) - pd.Timedelta(days=400)).strftime("%Y-%m-%d")
        history_end = (pd.Timestamp(date) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")

        basis_date = previous_trading_day(date)
        exchange_quotes_by_market: dict[str, dict] = {}

        def exchange_quote_for(code: str) -> dict | None:
            market = "上櫃" if official_universe.get(code, {}).get("market_type") == "上櫃" else "上市"
            if market not in exchange_quotes_by_market:
                loader = tpex_data.load_daily_quotes if market == "上櫃" else twse_data.load_daily_quotes
                exchange_quotes_by_market[market] = _exchange_or_empty(errors, loader, basis_date)
            return exchange_quotes_by_market[market].get(code)

        for code in stock_codes:
            ticker_symbol = self._resolve_ticker_symbol(code, official_universe)
            try:
                # auto_adjust=False：比賽辦法要求「交易所公布的前日收盤價」，是原始
                # 收盤價，不是 yfinance 預設會做的股利/分割回溯調整後的合成價格——
                # 兩者在除權息附近會對不起來，2026-09-25 確認過改用原始值。
                price_history = yf.Ticker(ticker_symbol).history(
                    start=history_start, end=history_end, auto_adjust=False
                )
                # yfinance 偶爾會回傳最新一個交易日「還沒完全結算」的列（OHLC 全是 NaN）。
                # 不濾掉的話，_calculate_indicators() 會把這個 NaN 當成當天收盤價往後傳，
                # 一路傳到 Allocator 算股數時 int(NaN) 直接噴例外，讓整個 pipeline 掛掉。
                price_history = price_history.dropna(subset=["Open", "High", "Low", "Close"])
                if price_history.empty:
                    errors.append(f"{code}: 沒有取得任何歷史資料")
                    continue
                needs_fill = not (price_history.index.date == date_cls.fromisoformat(basis_date)).any()
                filled_history = self._fill_missing_basis_bar(
                    price_history, date, basis_date, exchange_quote_for(code) if needs_fill else None
                )
                if filled_history is None:
                    errors.append(f"{code}: yfinance 缺 {basis_date} 行情，交易所也查不到，排除這檔（不用更舊的價格下單）")
                    continue
                market_data[code] = self._calculate_indicators(filled_history, date)
            except Exception as exc:  # noqa: BLE001 - 對外統一包裝成資料錯誤清單
                errors.append(f"{code}: {exc}")

        self._apply_exchange_order_sizing_close(market_data, official_universe, errors)

        if not include_trade_date_prices:
            for indicators in market_data.values():
                indicators["average_price"] = indicators["order_sizing_close"]
                indicators["close"] = indicators["order_sizing_close"]
            if errors:
                market_data["_errors"] = errors
            return market_data

        # 初賽官方規則：當日交易的成交價格用「當日成交均價」，不是收盤價
        # （收盤價只用在算 NAV，見 agents/allocator/、utils/settle/portfolio_writer.py）。
        # 上市股查 TWSE、上櫃股查 TPEx——兩個交易所各自的API，不能混用同一份
        # 端點。查不到均價（連線失敗、當天沒交易）就退回收盤價當備援並記錄下來，
        # 不能讓整個 pipeline 因為這個次要資料源掛掉。
        fetched_codes = list(market_data.keys())
        twse_codes = [c for c in fetched_codes if official_universe.get(c, {}).get("market_type") != "上櫃"]
        tpex_codes = [c for c in fetched_codes if official_universe.get(c, {}).get("market_type") == "上櫃"]
        average_prices = _exchange_or_empty(errors, twse_data.load_average_prices, twse_codes, date)
        average_prices.update(_exchange_or_empty(errors, tpex_data.load_average_prices, tpex_codes))
        for code, indicators in market_data.items():
            if code in average_prices:
                indicators["average_price"] = average_prices[code]
            else:
                indicators["average_price"] = indicators["close"]
                errors.append(f"{code}: 查不到當日成交均價，改用收盤價當備援")

        if errors:
            market_data["_errors"] = errors
        return market_data

    MARKET_PROXY_CODE = "0050"

    def _market_proxy_history(self, date: str) -> pd.DataFrame | None:
        """0050 在 T 日以前的K棒，並確保「前一交易日」與「再前一交易日」兩根都在。

        前一交易日由交易日曆決定，不是「yfinance 最後一根」：2026-10-14 實測 yfinance 的 0050
        漏掉 10/13，系統把 10/12 當成前一交易日、漏看當天 -2.09%。缺的K棒用交易所官方數字補
        （跟個股同一套 _fill_missing_basis_bar）；補不到回傳 None，不拿更舊的日子充數。
        """

        history_start = (pd.Timestamp(date) - pd.Timedelta(days=15)).strftime("%Y-%m-%d")
        index_history = yf.Ticker(f"{self.MARKET_PROXY_CODE}.TW").history(start=history_start, end=date, auto_adjust=False)
        index_history = index_history.dropna(subset=["Open", "High", "Low", "Close"])

        basis_date = previous_trading_day(date)
        for needed_date, as_of in ((basis_date, date), (previous_trading_day(basis_date), basis_date)):
            if (index_history.index.date == date_cls.fromisoformat(needed_date)).any():
                continue
            quote = twse_data.load_daily_quotes(needed_date).get(self.MARKET_PROXY_CODE)
            index_history = self._fill_missing_basis_bar(index_history, as_of, needed_date, quote)
            if index_history is None:
                return None
        return index_history

    def load_market_condition(self, date: str) -> dict:
        """用 0050（台灣 50 ETF）當大盤代理，算出 T 日開盤前看得到的前一交易日漲跌幅。

        只取 T 日以前的K棒（yfinance 的 end 不含當天）：D-Plan 是 T-1 晚上寫的，不能用到 T 日行情。
        2026-10-14 以前 end 設成 T+1，練習重跑或收盤後才執行時會偷看到 T 日當天的漲跌。
        index_as_of_date 記錄實際用到哪一天；抓不到資料時用 0% 讓 pipeline 能繼續跑，
        但 index_data_available=False，D-Plan 照實寫「資料未取得」。
        """

        change_pct, as_of_date = 0.0, None
        try:
            index_history = self._market_proxy_history(date)
            if index_history is None:
                raise MarketDataError("大盤代理缺前一交易日行情，交易所也查不到")
            closing_prices = index_history["Close"]
            if len(closing_prices) < 2:
                raise MarketDataError("大盤代理資料不足，無法計算漲跌幅")
            change_pct = float(closing_prices.iloc[-1] / closing_prices.iloc[-2] - 1)
            if change_pct != change_pct:  # NaN 檢查（NaN 是唯一不等於自己的浮點數）
                raise MarketDataError("大盤漲跌幅計算結果為 NaN")
            as_of_date = closing_prices.index[-1].strftime("%Y-%m-%d")
        except Exception:  # noqa: BLE001 - 抓不到大盤資料時，用中性值讓 pipeline 能繼續跑
            change_pct, as_of_date = 0.0, None

        is_large_decline = change_pct <= settings.LARGE_MARKET_DECLINE_PCT
        volatility_level = "HIGH" if abs(change_pct) >= 0.02 else "NORMAL"
        return {
            "index_change_pct": round(change_pct, 4),
            "index_as_of_date": as_of_date,
            "index_data_available": as_of_date is not None,
            "is_large_decline": is_large_decline,
            "volatility_level": volatility_level,
        }

    def load_current_holdings(self) -> dict:
        """讀取目前持倉快照（data/current_portfolio.json）。"""

        with open(settings.CURRENT_PORTFOLIO_PATH, encoding="utf-8") as f:
            portfolio = json.load(f)
        return portfolio

    def load_candidate_pool(self) -> list[dict]:
        """讀取候選股池（含產業別），供 Selector / Risk Checker 使用。

        載入時會跟主辦方公告的 150 檔名單（official_doc/stock_150_list.csv）
        交叉比對：候選池理論上一定要是這份官方名單的子集，2026-09-21 發現
        candidate_pool.json 混進一檔不在名單內的股票（6805）才補上這個檢查——
        candidate_pool.json 本身沒有任何跟官方名單對帳的機制，抓到就要大聲
        失敗，不能讓壞資料靜默流到 Selector / Compliance。
        """

        if self._candidate_pool_cache is None:
            with open(settings.CANDIDATE_POOL_PATH, encoding="utf-8") as f:
                candidate_pool = json.load(f)["stocks"]

            official_universe = load_official_stock_universe()
            out_of_universe = [c["code"] for c in candidate_pool if c["code"] not in official_universe]
            if out_of_universe:
                raise MarketDataError(
                    f"candidate_pool.json 有股票不在官方 150 檔名單內：{out_of_universe}，"
                    "請確認 data/candidate_pool.json 內容"
                )

            self._candidate_pool_cache = candidate_pool
        return self._candidate_pool_cache

    def load_historical_return(self) -> dict:
        """讀取每支股票的 6 年歷史累積報酬率跟交易次數，供方案 A（報酬優先）選股/配置使用。"""

        if self._historical_return_cache is None:
            with open(settings.HISTORICAL_RETURN_PATH, encoding="utf-8") as f:
                raw_data = json.load(f)
            self._historical_return_cache = {
                code: value for code, value in raw_data.items() if not code.startswith("_")
            }
        return self._historical_return_cache

    def load_active_etf_holdings(self) -> dict:
        """讀取台灣目前市面上流通的主動型 ETF 前 N 大持股權重（N見
        settings.ACTIVE_ETF_HOLDINGS_TOP_N），供 Compliance Checker 計算
        Active Share（主動投資比率）使用。

        Returns:
            {etf_code: {code: weight, ...}}，只含前 N 大持股的權重（不是完整持股）。
        """

        if self._active_etf_holdings_cache is None:
            with open(settings.ACTIVE_ETF_HOLDINGS_PATH, encoding="utf-8") as f:
                raw_data = json.load(f)
            self._active_etf_holdings_cache = {
                etf_code: etf_info["top_holdings"] for etf_code, etf_info in raw_data["etfs"].items()
            }
        return self._active_etf_holdings_cache
