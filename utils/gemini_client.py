"""
Gemini API 包裝

除了 Strategist（信心度敘述）與
Meta Agent（報告書開頭摘要）這兩個主線 pipeline 的用途外，stock_selection
的 Layer3（總經旗標判斷、跨股排序）也共用這支 client（見
config/settings.py 的 ENABLE_LLM_NARRATIVE 說明與開發計畫討論的「混合式」
設計）。

認證方式支援兩種，_get_client() 依 settings.GCP_PROJECT_ID /
settings.JSON_KEY_PATH 是否齊全自動判斷：
1. Vertex AI（優先）：GCP_PROJECT_ID + JSON_KEY_PATH 兩個都設定時，用
   service account 金鑰檔認證，打 Vertex AI 的 Gemini 端點。
2. Gemini Developer API（退回）：只有 GOOGLE_API_KEY 時，用這個。
兩種都是同一份 google-genai SDK，呼叫介面（call_agent / call_with_guardrail）
完全不受影響，差別只在 _get_client() 怎麼建立底層連線。
"""

import json
import time
from typing import Callable

from config import settings


class GeminiClient:
    def __init__(
        self,
        api_key: str | None = None,
        model: str | None = None,
        project: str | None = None,
        location: str | None = None,
        json_key_path: str | None = None,
    ) -> None:
        self.api_key = api_key or settings.GOOGLE_API_KEY
        self.model = model or settings.GEMINI_MODEL
        self.project = project or settings.GCP_PROJECT_ID
        self.location = location or settings.GCP_LOCATION
        self.json_key_path = json_key_path or settings.JSON_KEY_PATH
        self._client = None

    def is_available(self) -> bool:
        """是否可以呼叫 LLM：Vertex AI 設定（專案+金鑰檔）或 API key 任一種
        齊全即可，且系統設定允許使用 LLM 敘述。"""

        has_vertex_config = bool(self.project and self.json_key_path)
        has_api_key_config = bool(self.api_key)
        return (has_vertex_config or has_api_key_config) and settings.ENABLE_LLM_NARRATIVE

    def _get_client(self):
        if self._client is None:
            from google import genai  # 延遲載入，避免沒裝套件時整個專案無法 import
            from google.genai import types

            # SDK 預設不設逾時，連線卡住會一直等；逾時後丟例外，走下面 call_agent 的退避重試
            http_options = types.HttpOptions(timeout=settings.GEMINI_REQUEST_TIMEOUT_SECONDS * 1000)  # SDK 單位是毫秒

            if self.project and self.json_key_path:
                from google.oauth2 import service_account  # 同樣延遲載入

                credentials = service_account.Credentials.from_service_account_file(
                    self.json_key_path,
                    scopes=["https://www.googleapis.com/auth/cloud-platform"],
                )
                self._client = genai.Client(
                    vertexai=True,
                    project=self.project,
                    location=self.location,
                    credentials=credentials,
                    http_options=http_options,
                )
            else:
                self._client = genai.Client(api_key=self.api_key, http_options=http_options)
        return self._client

    def call_agent(self, prompt: str, json_mode: bool = True) -> dict:
        """呼叫 Gemini 執行一次文字生成，對應 spec 5.1 的 GeminiClient.call_agent。

        Args:
            prompt: 完整 prompt 內容。
            json_mode: True 時，會嘗試把回傳文字解析成 JSON dict。

        Returns:
            json_mode=True 時回傳解析後的 dict（解析失敗則回傳
            {"_parse_error": True, "raw_text": ...}）；json_mode=False 時回傳
            {"text": raw_text}。呼叫全部失敗（超時 3 次或未知錯誤）時回傳
            {"_call_error": True, "error": 錯誤訊息}，由呼叫端自行決定 fallback。
        """

        if not self.is_available():
            return {"_call_error": True, "error": "GOOGLE_API_KEY 未設定或 LLM 敘述已停用"}

        client = self._get_client()
        last_error: Exception | None = None

        for attempt, delay_seconds in enumerate(
            [0] + settings.GEMINI_TIMEOUT_RETRY_DELAYS_SECONDS
        ):
            if delay_seconds:
                time.sleep(delay_seconds)
            try:
                response = client.models.generate_content(model=self.model, contents=prompt)
                raw_text = (response.text or "").strip()
                if not json_mode:
                    return {"text": raw_text}
                return self._parse_json_response(raw_text)
            except Exception as exc:  # noqa: BLE001
                last_error = exc
                if self._is_rate_limit_error(exc):
                    time.sleep(settings.GEMINI_RATE_LIMIT_RETRY_DELAY_SECONDS)
                    continue
                # 其他錯誤（含逾時）沿用上面的 2/4/8 秒退避重試序列

        return {"_call_error": True, "error": str(last_error)}

    def call_with_guardrail(
        self,
        prompt: str,
        schema_validator: Callable[[dict], tuple[bool, str]],
        fallback_fn: Callable[[], dict],
        max_format_retries: int | None = None,
    ) -> tuple[dict, str]:
        """讓 LLM 真正「做決策」，但用確定性規則邏輯當圍籬與保底。

        流程：呼叫 LLM → 跑 schema_validator 檢查格式與語意合理性 →
        不合格就把錯誤訊息附進 prompt 請它重寫（最多 max_format_retries 次）→
        還是不行，或整個 LLM 都不可用，就呼叫 fallback_fn() 拿確定性結果。

        Args:
            prompt: 完整的 agent prompt（通常是 prompts/*.txt 內容 + 當下 state 資料）。
            schema_validator: 傳入 LLM 回傳的 dict，回傳 (是否通過, 不通過原因)。
            fallback_fn: 沒有引數的函式，回傳確定性規則邏輯算出的結果（格式需與
                schema_validator 期待的一致），LLM 不可用或驗證失敗時使用。
            max_format_retries: 格式錯誤時的糾正重試次數，預設用 settings 的值。

        Returns:
            (result, source)，source 是以下其中一種，刻意分開標記，
            避免「API 直接打不通」跟「LLM 有回應但寫得不合格」被混在一起，
            看 log 才查得出真正原因：
              "llm"                    - LLM 成功給出合格答案
              "fallback_no_llm"        - 沒有 API key 或功能被關閉，沒打電話出去
              "fallback_call_failed"   - 打了但失敗（逾時、額度、模型名稱錯誤等）
              "fallback_invalid_output" - LLM 有回應，但格式/內容不合格，重試後仍不行
        """

        if max_format_retries is None:
            max_format_retries = settings.MAX_LLM_FORMAT_RETRIES

        if not self.is_available():
            return fallback_fn(), "fallback_no_llm"

        current_prompt = prompt
        for _ in range(max_format_retries + 1):
            result = self.call_agent(current_prompt, json_mode=True)
            if result.get("_call_error") or result.get("_parse_error"):
                # 網路/解析層的重試已經在 call_agent 內做過了，不再重試格式，
                # 但把失敗原因記下來，方便呼叫端在 log 裡看到真正發生了什麼事
                return fallback_fn(), f"fallback_call_failed: {result.get('error', result.get('raw_text', ''))[:200]}"

            is_valid, error_message = schema_validator(result)
            if is_valid:
                return result, "llm"

            current_prompt = (
                f"{prompt}\n\n【上一次輸出不合格】{error_message}\n"
                "請修正後重新輸出完整、符合格式要求的 JSON。"
            )

        return fallback_fn(), "fallback_invalid_output"

    @staticmethod
    def _is_rate_limit_error(exc: Exception) -> bool:
        message = str(exc).lower()
        return "rate limit" in message or "429" in message or "quota" in message

    @staticmethod
    def _parse_json_response(raw_text: str) -> dict:
        """解析 Gemini 回傳的文字為 JSON；失敗時保留原文，不讓整個 pipeline 中斷。"""

        cleaned_text = raw_text.strip()
        if cleaned_text.startswith("```"):
            # 去掉常見的 ```json ... ``` 包裝
            cleaned_text = cleaned_text.strip("`")
            cleaned_text = cleaned_text.removeprefix("json").strip()
        try:
            return json.loads(cleaned_text)
        except json.JSONDecodeError:
            return {"_parse_error": True, "raw_text": raw_text}
