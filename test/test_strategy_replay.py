"""strategy_replay.py：回放的資料挑選、結算價、統計與表格（純函數，不跑 pipeline、不碰真實資料）。"""

import strategy_replay as replay


def _record(date: str, trades: list[tuple[str, str]], transaction_cost: float = 0.0, account_value: float = 100.0,
            compliance_status: str = "PASS") -> dict:
    return {
        "date": date,
        "trades": [{"code": code, "action": action, "shares": 1000} for code, action in trades],
        "transaction_cost": transaction_cost,
        "compliance_status": compliance_status,
        "account_value": account_value,
    }


# --- 挑回放日 ---


def test_replayable_days_need_previous_snapshot_and_next_log():
    """RPL-01：第一天沒有前一天的持股快照、最後一天沒有隔天收盤價，都不能回放。"""

    log_dates = ["2026-09-21", "2026-09-22", "2026-09-23", "2026-09-24"]
    snapshot_dates = ["2026-09-21", "2026-09-22", "2026-09-23"]
    assert replay.list_replayable_days(log_dates, snapshot_dates) == ["2026-09-22", "2026-09-23"]


def test_replayable_days_skip_day_without_starting_snapshot():
    """RPL-02：前一天沒有快照（起點不明）就跳過那天。"""

    log_dates = ["2026-09-21", "2026-09-22", "2026-09-23", "2026-09-24"]
    snapshot_dates = ["2026-09-22"]
    assert replay.list_replayable_days(log_dates, snapshot_dates) == ["2026-09-23"]


def test_choose_replay_days_takes_most_recent_n():
    """RPL-03：N 天取最近的 N 天。"""

    days, warning = replay.choose_replay_days(["d1", "d2", "d3"], 2)
    assert days == ["d2", "d3"]
    assert warning is None


def test_choose_replay_days_warns_when_n_exceeds_available():
    """RPL-04：N 超過可用天數，用全部天數並提醒。"""

    days, warning = replay.choose_replay_days(["d1", "d2"], 5)
    assert days == ["d1", "d2"]
    assert "只有 2 天" in warning


def test_choose_replay_days_defaults_to_all():
    """RPL-05：不給 N 就用全部天數。"""

    assert replay.choose_replay_days(["d1", "d2"], None) == (["d1", "d2"], None)


# --- 讀日誌 ---


def test_parse_daily_log_restores_risk_off_from_allocator_output():
    """RPL-06：risk-off 狀態從 Allocator 的 semiconductor_risk_off_applied 還原，取最後一次執行的輸出。"""

    log = {
        "events": [
            {"agent": "load_market_data", "output_summary": {"market_data": {"2330": {"close": 1.0}}, "market_condition": {"x": 1}}},
            {"agent": "allocator", "output_summary": {"adjustment_history": {"semiconductor_risk_off_applied": False}}},
            {"agent": "allocator", "output_summary": {"adjustment_history": {"semiconductor_risk_off_applied": True}}},
        ]
    }
    parsed = replay.parse_daily_log(log)
    assert parsed["market_data"] == {"2330": {"close": 1.0}}
    assert parsed["market_condition"] == {"x": 1}
    assert parsed["semiconductor_risk_off_active"] is True


# --- 結算價 ---


def test_settlement_prices_old_log_uses_logged_average_and_next_close():
    """RPL-07：舊日誌（沒有 order_sizing_date）有 T 日均價就用；收盤價看下一份日誌的前日收盤價。"""

    today = {"2330": {"close": 2480.0, "average_price": 2472.43, "order_sizing_close": 2460.0}}
    next_day = {"2330": {"order_sizing_close": 2480.0}}
    prices = replay.build_settlement_prices(today, next_day)
    assert prices["2330"] == {"average_price": 2472.43, "close": 2480.0}


def test_settlement_prices_plan_only_log_uses_next_close_for_both():
    """RPL-08：只寫 D-Plan 的日誌，close／均價都是 T-1 收盤價，T 日改用下一份日誌的 order_sizing_close。"""

    today = {"2330": {"close": 2550.0, "average_price": 2550.0, "order_sizing_close": 2550.0,
                      "order_sizing_date": "2026-10-08"}}
    next_day = {"2330": {"order_sizing_close": 2540.0, "order_sizing_date": "2026-10-12"}}
    prices = replay.build_settlement_prices(today, next_day)
    assert prices["2330"] == {"average_price": 2540.0, "close": 2540.0}


def test_settlement_prices_fall_back_to_today_close_when_next_log_missing_code():
    """RPL-09：下一份日誌查不到這檔，退回 T 日誌自己的 close，不能讓淨值算成 0。"""

    today = {"9999": {"close": 50.0, "average_price": 49.0, "order_sizing_close": 48.0}}
    prices = replay.build_settlement_prices(today, {})
    assert prices["9999"] == {"average_price": 49.0, "close": 50.0}


# --- 交易與統計 ---


def test_extract_trades_lists_buys_and_sells_by_share_change():
    """RPL-10：結算前後股數變多＝買、變少＝賣、不變不算交易。"""

    trades = replay.extract_trades({"A": 1000, "B": 2000, "C": 500}, {"A": 3000, "C": 500, "D": 1000})
    assert trades == [
        {"code": "A", "action": "BUY", "shares": 2000},
        {"code": "B", "action": "SELL", "shares": 2000},
        {"code": "D", "action": "BUY", "shares": 1000},
    ]


def test_round_trip_counts_buyback_within_window():
    """RPL-11：第 0 天賣 A、第 2 天買回 → 1 次來回；第 0 天賣 B、第 7 天才買回 → 超過 5 日窗口，不算。"""

    records = [
        _record("d0", [("A", "SELL"), ("B", "SELL")]),
        _record("d1", []),
        _record("d2", [("A", "BUY")]),
        _record("d3", []),
        _record("d4", []),
        _record("d5", []),
        _record("d6", []),
        _record("d7", [("B", "BUY")]),
    ]
    assert replay.count_round_trips(records, window_trading_days=5) == 1


def test_round_trip_buy_without_prior_sell_not_counted():
    """RPL-12：先買後賣不是「賣了又買回」。"""

    records = [_record("d0", [("A", "BUY")]), _record("d1", [("A", "SELL")])]
    assert replay.count_round_trips(records) == 0


def test_summarize_replay_hand_calculated():
    """RPL-13：手算預期——3 筆交易（2 買 1 賣）、成本 100+50、1 天合規沒過、淨值取最後一天。"""

    replay_result = {
        "start": {"date": "d0", "account_value": 1000.0},
        "daily": [
            _record("d1", [("A", "BUY"), ("B", "SELL")], transaction_cost=100.0, account_value=990.0),
            _record("d2", [("C", "BUY")], transaction_cost=50.0, account_value=1010.0,
                    compliance_status="FAIL_BUT_PROCEED"),
        ],
    }
    assert replay.summarize_replay(replay_result) == {
        "trade_count": 3,
        "buy_count": 2,
        "sell_count": 1,
        "round_trip_count": 0,
        "transaction_cost": 150.0,
        "compliance_fail_days": 1,
        "final_account_value": 1010.0,
        "buy_hold_flip_count": 0,  # 舊格式紀錄沒有這些欄位，視為 0
        "hold_signal_buy_count": 0,
        "max_cash_ratio": 0.0,
        "min_cash_ratio": 0.0,
        "max_tsmc_weight": 0.0,
        "relaxation_days": 0,
    }


def test_agreement_rate_is_intersection_over_union():
    """RPL-14：回放 {A買, B賣}、實際 {A買, C買} → 交集 1 ÷ 聯集 3。"""

    replay_records = [_record("d1", [("A", "BUY"), ("B", "SELL")])]
    actual_records = [_record("d1", [("A", "BUY"), ("C", "BUY")])]
    assert replay.compute_agreement_rate(replay_records, actual_records) == 1 / 3


def test_agreement_rate_none_when_no_trades_either_side():
    """RPL-15：兩邊都沒交易，吻合率無法計算。"""

    assert replay.compute_agreement_rate([_record("d1", [])], [_record("d1", [])]) is None


def test_actual_daily_trades_diff_consecutive_snapshots():
    """RPL-16：實際交易＝相鄰兩天真實持股快照的股數差。"""

    snapshots = {
        "d0": {"holdings": {"A": {"shares": 1000}}},
        "d1": {"holdings": {"A": {"shares": 3000}}},
        "d2": {"holdings": {}},
    }
    records = replay.actual_daily_trades(["d1", "d2"], "d0", snapshots)
    assert [r["trades"] for r in records] == [
        [{"code": "A", "action": "BUY", "shares": 2000}],
        [{"code": "A", "action": "SELL", "shares": 3000}],
    ]


# --- 表格 ---


def test_comparison_table_shows_signed_difference():
    """RPL-17：差異欄帶正負號，沒變寫 0。"""

    before = {"trade_count": 10, "buy_count": 4, "sell_count": 6, "round_trip_count": 2,
              "transaction_cost": 1000.0, "compliance_fail_days": 0, "final_account_value": 5000.0,
              "buy_hold_flip_count": 0, "hold_signal_buy_count": 0, "max_cash_ratio": 0.12,
              "min_cash_ratio": 0.05, "max_tsmc_weight": 0.2, "relaxation_days": 0}
    after = {**before, "trade_count": 7, "final_account_value": 5200.0}
    table = replay.render_comparison_table(before, after)
    assert "| 交易筆數 | 10 | 7 | −3 |" in table
    assert "| 期末淨值（元） | 5,000 | 5,200 | +200 |" in table
    assert "| 合規沒過的天數 | 0 | 0 | 0 |" in table


def test_daily_differences_only_lists_changed_days():
    """RPL-18：逐日差異只列改前改後交易不同的日子。"""

    before = [_record("d1", [("A", "BUY")]), _record("d2", [("B", "SELL")])]
    after = [_record("d1", [("A", "BUY")]), _record("d2", [])]
    text = replay.render_daily_differences(before, after)
    assert "d1" not in text
    assert "| d2 | 賣 B | — |" in text


def test_daily_differences_says_identical_when_nothing_changed():
    """RPL-19：完全一樣時明講，不輸出空表格。"""

    records = [_record("d1", [("A", "BUY")])]
    assert replay.render_daily_differences(records, records) == "（每天的交易都一樣）"


def test_summarize_counts_hold_signal_buys_and_max_cash():
    """RPL-20：HOLD 信號卻買進 d1 有 2 檔、d2 有 1 檔 → 3；現金比例取最高 18%（#6）。"""

    first_day = {**_record("d1", []), "hold_signal_buy_codes": ["A", "B"], "cash_ratio": 0.12}
    second_day = {**_record("d2", []), "hold_signal_buy_codes": ["C"], "cash_ratio": 0.18}
    summary = replay.summarize_replay({"start": {"date": "d0", "account_value": 100.0}, "daily": [first_day, second_day]})
    assert summary["hold_signal_buy_count"] == 3
    assert summary["max_cash_ratio"] == 0.18


def test_setting_override_rejects_unknown_name():
    """RPL-21：--setting 只能覆寫 settings 已有的名稱，打錯直接報錯，不能默默跑錯組。"""

    class FakeSettings:
        SOME_MODE = "a"
        SOME_RATIO = 0.02

    settings = FakeSettings()
    assert replay._apply_setting_overrides(settings, ["SOME_MODE=b"]) == {"SOME_MODE": "b"}
    assert settings.SOME_MODE == "b"
    replay._apply_setting_overrides(settings, ["SOME_RATIO=0.01"])
    assert settings.SOME_RATIO == 0.01  # 數字照原本型別轉換，不會變字串
    try:
        replay._apply_setting_overrides(settings, ["SOME_MOD=b"])
    except ValueError:
        return
    raise AssertionError("打錯名稱應該報錯")


def test_multi_comparison_table_diffs_against_first_group():
    """RPL-22：多組並排，第一組當基準，其他欄附差異。"""

    baseline = {"start": {"date": "d0", "account_value": 100.0}, "daily": [_record("d1", [("A", "BUY"), ("B", "BUY")])]}
    variant = {"start": {"date": "d0", "account_value": 100.0}, "daily": [_record("d1", [("A", "BUY")])]}
    table = replay.render_multi_comparison_table([("①", baseline), ("②", variant)])
    assert "| 指標 | ① | ② |" in table
    assert "| 交易筆數 | 2 | 1（−1） |" in table


def test_attach_indicator_history_uses_only_previous_logs():
    """RPL-23：當天的 indicator_history 只含前幾份日誌（由舊到新），不含當天、不含未來。"""

    def day(k):
        return {"market_data": {"A": {"MA20": 1, "MA60": 1, "K": k, "D": 0, "bb_pct_b": 0.5}}}

    daily_inputs = {"d1": day(10), "d2": day(20), "d3": day(30)}
    replay.attach_indicator_history(daily_inputs, history_days=10)
    assert daily_inputs["d1"]["market_data"]["A"]["indicator_history"] == []
    assert [h["K"] for h in daily_inputs["d3"]["market_data"]["A"]["indicator_history"]] == [10, 20]


def test_count_buy_hold_flips():
    """RPL-24：A 走 BUY→HOLD→BUY 算 2 次；B 走 HOLD→SELL→HOLD 不算（SELL 不屬於 BUY↔HOLD）。"""

    records = [
        {"signal_actions": {"A": "BUY", "B": "HOLD"}},
        {"signal_actions": {"A": "HOLD", "B": "SELL"}},
        {"signal_actions": {"A": "BUY", "B": "HOLD"}},
    ]
    assert replay.count_buy_hold_flips(records) == 2


def test_holding_weight_hand_calculated():
    """RPL-25：2330 持股 1,000 股 × 收盤 1,000 元 ÷ 淨值 4,000,000 = 25%；沒持股或查不到價格是 0。"""

    holdings = {"2330": {"shares": 1000}}
    prices = {"2330": {"close": 1000.0}}
    assert replay._holding_weight("2330", holdings, prices, 4_000_000.0) == 0.25
    assert replay._holding_weight("2317", holdings, prices, 4_000_000.0) == 0.0
    assert replay._holding_weight("2330", holdings, {}, 4_000_000.0) == 0.0


def test_summarize_ledger_and_relaxation_days():
    """RPL-26：當天限制帳有 relax 筆就算一天觸發讓步；限制帳上線前的程式沒有欄位，回傳空的。"""

    final_state = {
        "trade_limits": [
            {"code": "A", "kind": "hold_no_add"},
            {"code": "A", "kind": "relax", "for_rule": "cash_max"},
        ],
        "adjustment_history": {"unresolved_rules": []},
    }
    assert replay.summarize_ledger(final_state) == {"relaxations": [{"code": "A", "for_rule": "cash_max"}], "unresolved_rules": []}
    assert replay.summarize_ledger({}) == {"relaxations": [], "unresolved_rules": []}

    result = {
        "start": {"date": "d0", "account_value": 100.0},
        "daily": [{**_record("d1", []), "relaxations": [{"code": "A", "for_rule": "cash_max"}]}, _record("d2", [])],
    }
    assert replay.summarize_replay(result)["relaxation_days"] == 1


def test_empty_start_portfolio_is_all_cash():
    """RPL-27：--start-empty 起點＝同一天淨值全部現金，沒有持股、沒有跨天記憶。"""

    portfolio = replay.build_empty_start_portfolio({"account_value": 1_000.0, "cash": 200.0, "holdings": {"A": {"shares": 1}}})
    assert portfolio["holdings"] == {} and portfolio["cash"] == portfolio["account_value"] == 1_000.0
    assert portfolio["overage_tracker"] == {} and portfolio["reentry_cooldown_tracker"] == {}


def test_rule_only_client_accepts_model_argument():
    """RPL-28：Agent 建 GeminiClient 會傳 model=（#15），替身要收得下，回放才不會一開始就掛掉。"""

    client = replay.RuleOnlyGeminiClient(model="any-model")
    assert client.call_with_guardrail("prompt", None, lambda: {"ok": True}) == ({"ok": True}, "fallback_no_llm")


def test_disable_risk_off_turns_every_day_off():
    """RPL-29：--risk-off-disabled 把日誌記的防禦開關每天都蓋成沒開，其他輸入不動（#35）。"""

    daily_inputs = {
        "d1": {"semiconductor_risk_off_active": True, "market_data": {"2330": {"close": 1.0}}},
        "d2": {"semiconductor_risk_off_active": False, "market_data": {}},
    }
    replay.disable_risk_off(daily_inputs)
    assert [d["semiconductor_risk_off_active"] for d in daily_inputs.values()] == [False, False]
    assert daily_inputs["d1"]["market_data"] == {"2330": {"close": 1.0}}


def test_practice_dirs_follow_data_set_name():
    """RPL-30：--data-set 指定封存的那一輪，日誌、持股快照、記憶庫都讀同名資料夾（#35）。"""

    dirs = replay.practice_dirs("test_archive_1023")
    assert dirs["logs"] == replay.DATA_ROOT / "logs" / "test_archive_1023"
    assert dirs["portfolio_history"] == replay.DATA_ROOT / "data" / "test_archive_1023" / "portfolio_history"
    assert dirs["memory_history"] == replay.DATA_ROOT / "data" / "test_archive_1023" / "memory_history"
