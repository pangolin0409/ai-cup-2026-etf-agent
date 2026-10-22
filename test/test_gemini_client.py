"""utils/llm/gemini_client.py 的逾時保護（#2）：連線卡住時要在逾時後放棄，讓 D-Plan 文字退回模板。

用真的 google-genai SDK 打本機一個「收到請求就不回」的假伺服器，不連外網、不花 API 額度。"""

import threading
from pathlib import Path
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from config import settings
from utils.llm.gemini_client import GeminiClient
from utils.dplan.inference_narrator import narrate_inference
from test_inference_narrator import FakeJudge, _blackboard

SERVER_HANG_SECONDS = 10  # 遠大於測試用的逾時，代表「永遠不回」
TEST_TIMEOUT_SECONDS = 1


class HangingHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        time.sleep(SERVER_HANG_SECONDS)

    def log_message(self, *args):
        pass


@pytest.fixture
def hanging_server_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), HangingHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture
def client_pointing_at(monkeypatch):
    """讓 GeminiClient 照常建立 SDK client（含逾時設定），只把網址換成本機假伺服器。"""

    from google import genai

    real_client_class = genai.Client

    def build(base_url):
        def client_with_local_url(**kwargs):
            kwargs["http_options"].base_url = base_url
            return real_client_class(**kwargs)

        monkeypatch.setattr(genai, "Client", client_with_local_url)
        monkeypatch.setattr(settings, "ENABLE_LLM_NARRATIVE", True)
        monkeypatch.setattr(settings, "GEMINI_REQUEST_TIMEOUT_SECONDS", TEST_TIMEOUT_SECONDS)
        monkeypatch.setattr(settings, "GEMINI_TIMEOUT_RETRY_DELAYS_SECONDS", [])  # 只試一次，測試不必等退避
        return GeminiClient(api_key="test-key", project="", json_key_path="")

    return build


def test_gem01_hanging_call_gives_up_after_timeout(hanging_server_url, client_pointing_at):
    client = client_pointing_at(hanging_server_url)

    started = time.monotonic()
    reply = client.call_agent("hello", json_mode=False)
    elapsed = time.monotonic() - started

    assert reply.get("_call_error") is True
    assert elapsed < SERVER_HANG_SECONDS / 2  # 逾時 1 秒就放棄，沒有等伺服器 10 秒


def test_gem02_timed_out_writer_falls_back_to_template(hanging_server_url, client_pointing_at):
    writer = client_pointing_at(hanging_server_url)

    result = narrate_inference(_blackboard(), writer, FakeJudge(["YES"]), max_rewrites=0)

    assert result["narrative"] is None and result["source"] == "fallback"  # utils/dplan/ 收到 None 就用模板
    assert "寫手輸出無法使用" in result["failures"][0]  # 逾時原因會寫進 inference_narration 紀錄


# GEM-03: 依任務分級用模型（2026-10-22）：改寫句子用 lite、選股用旗艦、其餘用主模型
def test_gem03_model_tier_by_task(monkeypatch):
    import stock_selection.layer3_plain_summary as plain
    import stock_selection.run_layer3 as run_layer3
    from agents.meta_agent import MetaAgent
    from agents.strategist import StrategistAgent

    assert MetaAgent().gemini_client.model == settings.GEMINI_LITE_MODEL
    assert StrategistAgent().gemini_client.model == settings.GEMINI_MODEL

    seen = {}
    monkeypatch.setattr(plain, "rewrite_plain_summary", lambda row, client: seen.setdefault("plain", client.model) and (None, "no_material"))
    plain.build_plain_summaries([{"code": "1101"}])
    assert seen["plain"] == settings.GEMINI_LITE_MODEL

    source = Path(run_layer3.__file__).read_text(encoding="utf-8")
    assert "GeminiClient(model=settings.GEMINI_SELECTION_MODEL)" in source
    assert "build_plain_summaries(stage1_results)" in source  # 改寫不能沿用選股模型
