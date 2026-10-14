"""layer3_stage1.py 的測試：只測純函數（prompt組裝、格式驗證、fallback），不呼叫真的LLM。"""

from layer3_stage1 import (
    build_candidate_flags_block,
    build_earnings_call_block,
    build_stage1_fallback,
    build_stage1_prompt,
    build_stock_facts_block,
    find_earnings_call_memo,
    validate_stage1_output,
)


def _sample_row(**overrides) -> dict:
    """比照 layer2_result.csv 的欄位型別（全部是字串），模擬 csv.DictReader 的輸出。"""

    row = {
        "rank": "40",
        "code": "2317",
        "name": "鴻海",
        "market_type": "上市",
        "sector_main": "電腦週邊業",
        "score_pct": "55.0",
        "total_score": "55",
        "max_possible_score": "100",
        "momentum_score": "40",
        "momentum_return_20d_pct": "4.12",
        "momentum_volume_ratio_5d": "1.6",
        "momentum_reason": "",
        "institutional_score": "15",
        "institutional_trust_buy_days_5d": "3",
        "institutional_foreign_trust_ratio": "0.0197",
        "institutional_reason": "",
        "revenue_acceleration_score": "0",
        "revenue_acceleration_pct": "-2.2",
        "revenue_acceleration_reason": "",
    }
    row.update(overrides)
    return row


# --- find_earnings_call_memo ---


def test_find_earnings_call_memo_finds_existing_file():
    path = find_earnings_call_memo("2317")
    assert path is not None
    assert path.name.startswith("2317_")


def test_find_earnings_call_memo_returns_none_for_unknown_code():
    assert find_earnings_call_memo("9999") is None


def test_find_earnings_call_memo_does_not_match_macro_report_file():
    # 資料夾裡的總經展望報告檔名以日期開頭（20260921_...），不該被誤判成
    # 代碼 2026 的法說會（2026 不是真實股票代碼，這裡純粹驗證檔名規則本身安全）
    assert find_earnings_call_memo("2026") is None


# --- build_stock_facts_block ---


def test_build_stock_facts_block_includes_key_numbers():
    block = build_stock_facts_block(_sample_row())
    assert "2317" in block
    assert "鴻海" in block
    assert "電腦週邊業" in block
    assert "55" in block  # total_score
    assert "+4.12%" in block  # momentum_return_20d_pct


def test_build_stock_facts_block_handles_momentum_data_insufficient():
    """5日均量比資料不足時，momentum_reason 非空，不該讓格式化直接爆掉。"""

    row = _sample_row(
        momentum_score="0",
        momentum_return_20d_pct="",
        momentum_volume_ratio_5d="",
        momentum_reason="5日均量比資料不足",
    )
    block = build_stock_facts_block(row)
    assert "5日均量比資料不足" in block


def test_build_stock_facts_block_shows_institutional_data_gap_reason():
    row = _sample_row(
        institutional_score="0",
        institutional_trust_buy_days_5d="",
        institutional_foreign_trust_ratio="",
        institutional_reason="法人買賣超資料不足（可能是上櫃股近5日歷史還沒累積夠）",
    )
    block = build_stock_facts_block(row)
    assert "資料不足" in block
    assert "上櫃股近5日歷史還沒累積夠" in block


# --- build_candidate_flags_block ---


def test_build_candidate_flags_block_lists_labels_for_ai_sector():
    block = build_candidate_flags_block("半導體業")
    assert "Fed升息＋長端利率維持高檔" in block
    assert "AI伺服器新世代放量出貨" in block


def test_build_candidate_flags_block_shows_none_for_unrelated_sector():
    block = build_candidate_flags_block("金融保險")
    assert "風險候選：無" in block
    assert "背書候選：無" in block


# --- build_earnings_call_block ---


def test_build_earnings_call_block_returns_full_text_when_memo_exists():
    block, path = build_earnings_call_block("2317")
    assert path is not None
    assert "鴻海" in block


def test_build_earnings_call_block_explicit_missing_note_when_no_memo():
    block, path = build_earnings_call_block("9999")
    assert path is None
    assert "查無" in block
    assert "不要臆測" in block


# --- validate_stage1_output ---


def test_validate_stage1_output_accepts_well_formed_result():
    result = {
        "code": "2317",
        "name": "鴻海",
        "macro_risk_flags": ["Fed升息＋長端利率維持高檔"],
        "macro_tailwind_flags": [],
        "earnings_call_highlights": ["Q3展望較Q2顯著成長"],
        "rationale": "法說會提及發債支應擴產",
    }
    is_valid, error = validate_stage1_output(result, "2317")
    assert is_valid
    assert error == ""


def test_validate_stage1_output_rejects_mismatched_code():
    result = {
        "code": "0000",
        "macro_risk_flags": [],
        "macro_tailwind_flags": [],
        "earnings_call_highlights": [],
        "rationale": "x",
    }
    is_valid, error = validate_stage1_output(result, "2317")
    assert not is_valid
    assert "code" in error


def test_validate_stage1_output_rejects_non_list_flags():
    result = {
        "code": "2317",
        "macro_risk_flags": "不是陣列",
        "macro_tailwind_flags": [],
        "earnings_call_highlights": [],
        "rationale": "x",
    }
    is_valid, error = validate_stage1_output(result, "2317")
    assert not is_valid


def test_validate_stage1_output_rejects_empty_rationale():
    result = {
        "code": "2317",
        "macro_risk_flags": [],
        "macro_tailwind_flags": [],
        "earnings_call_highlights": [],
        "rationale": "   ",
    }
    is_valid, error = validate_stage1_output(result, "2317")
    assert not is_valid


# --- build_stage1_fallback ---


def test_build_stage1_fallback_leaves_flags_empty_but_notes_candidates():
    fallback = build_stage1_fallback(_sample_row())
    assert fallback["macro_risk_flags"] == []
    assert fallback["macro_tailwind_flags"] == []
    assert fallback["earnings_call_highlights"] == []
    assert "Fed升息＋長端利率維持高檔" in fallback["rationale"]


# --- build_stage1_prompt（整合，確認組得起來、關鍵區塊都在） ---


def test_build_stage1_prompt_assembles_all_sections():
    prompt = build_stage1_prompt(_sample_row())
    assert "總經背景" in prompt or "玉山" in prompt  # 固定總經區塊有被帶入
    assert "2317" in prompt
    assert "本股候選總經旗標" in prompt
    assert "法說會重點摘要" in prompt


# --- 2026-10-14：讀最新一份、不偷看未來、不採用超過一年的法說會 ---


def _write_memos(tmp_path, monkeypatch, file_names):
    import layer3_stage1

    for name in file_names:
        (tmp_path / name).write_text("來源：https://example\n", encoding="utf-8")
    monkeypatch.setattr(layer3_stage1, "EARNINGS_CALL_DIR", tmp_path)


def test_find_earnings_call_memo_picks_latest_before_as_of(tmp_path, monkeypatch):
    """同一檔有多份：取截止日（含）以前最新的；截止日之後才發布的不能用（9/21 重建不可偷看 10/13 那份）。"""

    _write_memos(tmp_path, monkeypatch, ["2412_中華電_2026-04-16.txt", "2412_中華電_2026-10-13.txt"])
    assert find_earnings_call_memo("2412", "2026-09-21").name == "2412_中華電_2026-04-16.txt"
    assert find_earnings_call_memo("2412", "2026-10-14").name == "2412_中華電_2026-10-13.txt"


def test_find_earnings_call_memo_ignores_memos_older_than_one_year(tmp_path, monkeypatch):
    """超過一年的法說會不採用（2026-10-14 使用者決定），資料夾裡還有舊檔也不會被讀進去。"""

    _write_memos(tmp_path, monkeypatch, ["3665_貿聯-KY_2023-12-19.txt"])
    assert find_earnings_call_memo("3665", "2026-10-14") is None
    assert find_earnings_call_memo("3665", "2024-06-01").name == "3665_貿聯-KY_2023-12-19.txt"
