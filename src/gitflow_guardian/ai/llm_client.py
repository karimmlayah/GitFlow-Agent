from __future__ import annotations

import json
from typing import Any, Optional

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

from ..config import settings


class LLMError(RuntimeError):
    pass


class LLMClient:
    """
    OpenAI-compatible chat completions client.
    Works with Groq via `LLM_BASE_URL=https://api.groq.com/openai/v1`.
    """

    def __init__(
        self,
        *,
        api_key: Optional[str] = None,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        temperature: float = 0.2,
        timeout_s: float = 60.0,
        fallback_models: Optional[list[str]] = None,
    ):
        self._api_key = api_key or settings.llm_api_key
        self._base_url = (base_url or settings.llm_base_url).rstrip("/")
        self._model = model or settings.llm_model
        self._temperature = temperature
        self._timeout = timeout_s
        self._fallback_models = fallback_models or ["llama-3.3-70b-versatile", "llama-3.2-90b-versatile"]

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}

    async def chat_completion(self, *, messages: list[dict[str, Any]], response_format: str | None = None) -> str:
        """
        Calls OpenAI-compatible chat completions.

        Special handling: Groq can return a 400 with `model_decommissioned`.
        In that case we retry with a fallback model (to keep the UI stable).
        """
        url = f"{self._base_url}/chat/completions"

        models_to_try = [self._model] + [m for m in self._fallback_models if m != self._model]
        last_error: Exception | None = None

        for model in models_to_try:
            payload: dict[str, Any] = {
                "model": model,
                "messages": messages,
                "temperature": self._temperature,
            }
            if response_format:
                payload["response_format"] = {"type": response_format}

            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.post(url, headers=self._headers(), json=payload)

                if resp.status_code >= 400:
                    text = resp.text or ""
                    if "model_decommissioned" in text or "decommissioned" in text:
                        # Try next model.
                        continue
                    raise LLMError(f"LLM error {resp.status_code}: {text[:600]}")

                data = resp.json()
                return str(data["choices"][0]["message"]["content"])
            except Exception as e:
                last_error = e
                # For network/transient errors, keep trying other models too.
                continue

        raise LLMError(f"LLM failed for all models. Last error: {last_error!r}")

    def parse_json_strict(self, raw: str) -> Any:
        # LLMs often wrap JSON in text; attempt to extract first JSON object/array.
        raw = raw.strip()
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass

        start = raw.find("{")
        end = raw.rfind("}")
        if start != -1 and end != -1 and end > start:
            return json.loads(raw[start : end + 1])
        start = raw.find("[")
        end = raw.rfind("]")
        if start != -1 and end != -1 and end > start:
            return json.loads(raw[start : end + 1])
        raise LLMError("Could not parse JSON from LLM output")

