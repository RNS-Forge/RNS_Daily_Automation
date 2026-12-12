from __future__ import annotations

import json
import logging
import re
import time
from typing import Any, Optional, Type, TypeVar

import httpx
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableLambda
from langchain_google_genai import ChatGoogleGenerativeAI
from pydantic import BaseModel

from config.model_config import get_model_config
from config.settings import get_settings

logger = logging.getLogger(__name__)

TModel = TypeVar("TModel", bound=BaseModel)


class GeminiProviderError(RuntimeError):
    """Classified Gemini API error."""

    def __init__(self, category: str, message: str):
        super().__init__(message)
        self.category = category  # GEMINI_QUOTA_EXCEEDED | GEMINI_API_ERROR


def classify_gemini_error(exc: Exception) -> GeminiProviderError:
    msg = str(exc)
    lower = msg.lower()
    if any(tok in lower for tok in ("429", "quota", "resource_exhausted", "rate limit")):
        return GeminiProviderError("GEMINI_QUOTA_EXCEEDED", f"Gemini quota/rate limit: {msg}")
    return GeminiProviderError("GEMINI_API_ERROR", f"Gemini API error: {msg}")


class GeminiService:
    """LangChain ChatGoogleGenerativeAI factory with validation and bounded retry."""

    def __init__(self, model_name: Optional[str] = None, temperature: Optional[float] = None):
        self.settings = get_settings()
        self.model_cfg = get_model_config()
        self.model_name = model_name or self.model_cfg.model_name
        self.temperature = self.model_cfg.temperature if temperature is None else temperature
        self.last_provider: str = f"gemini:{self.model_name}"
        self.last_fallback_reason: Optional[str] = None

    def build_chat_model(self, temperature: Optional[float] = None) -> ChatGoogleGenerativeAI:
        api_key = self.settings.active_gemini_key
        if not api_key:
            raise GeminiProviderError(
                "GEMINI_API_ERROR",
                "GOOGLE_API_KEY / GEMINI_API_KEY is not configured in .env.",
            )

        kwargs: dict[str, Any] = {
            "model": self.model_name,
            "google_api_key": api_key,
            "timeout": self.model_cfg.timeout_seconds,
            "max_retries": 1,
        }
        # Gemini 2.5 / 3.x models use fixed sampling defaults in langchain-google-genai
        if not (self.model_name.startswith("gemini-2.5") or self.model_name.startswith("gemini-3")):
            kwargs["temperature"] = self.temperature if temperature is None else temperature

        return ChatGoogleGenerativeAI(**kwargs)

    def validate_connection(self) -> dict[str, Any]:
        try:
            llm = self.build_chat_model(temperature=0.0)
            resp = llm.invoke("Reply with exactly the single word: OK")
            raw_content = resp.content
            if isinstance(raw_content, list):
                text = " ".join(
                    str(b.get("text", "")) if isinstance(b, dict) else str(b)
                    for b in raw_content
                ).strip()
            else:
                text = str(raw_content).strip()
            return {
                "ok": True,
                "model": self.model_name,
                "response": text[:40],
            }
        except Exception as exc:
            err = classify_gemini_error(exc)
            return {
                "ok": False,
                "model": self.model_name,
                "category": err.category,
                "error": self.settings.redact_secrets(str(err)),
            }

    def _invoke_groq_structured(
        self,
        system_text: str,
        user_text: str,
        schema: Type[TModel],
        temperature: Optional[float] = None,
    ) -> TModel:
        groq_key = self.settings.active_groq_key
        if not groq_key:
            raise GeminiProviderError("GEMINI_API_ERROR", "GROQ_API_KEY backup is not configured.")

        schema_json = json.dumps(schema.model_json_schema(), ensure_ascii=False)
        groq_system = (
            f"{system_text}\n\n"
            "Return ONLY a single valid JSON object conforming strictly to this JSON Schema "
            f"(no markdown, no extra prose):\n{schema_json}"
        )
        payload = {
            "model": self.settings.GROQ_MODEL,
            "temperature": self.temperature if temperature is None else temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": groq_system},
                {"role": "user", "content": user_text},
            ],
        }
        url = f"{self.settings.GROQ_BASE_URL.rstrip('/')}/chat/completions"

        def _call_groq(_input: dict[str, Any]) -> str:
            resp = httpx.post(
                url,
                headers={
                    "Authorization": f"Bearer {groq_key}",
                    "Content-Type": "application/json",
                },
                json=_input,
                timeout=self.model_cfg.timeout_seconds,
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Groq HTTP {resp.status_code}: {self.settings.redact_secrets(resp.text[:300])}")
            body = resp.json()
            return body["choices"][0]["message"]["content"]

        raw_text = RunnableLambda(_call_groq).with_config({"run_name": f"groq_fallback_{schema.__name__}"}).invoke(payload)
        cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", (raw_text or "").strip(), flags=re.IGNORECASE)
        return schema.model_validate_json(cleaned)

    def invoke_structured(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: Type[TModel],
        variables: Optional[dict[str, Any]] = None,
        temperature: Optional[float] = None,
        max_attempts: int = 3,
    ) -> TModel:
        """Invoke Gemini through LangChain with structured Pydantic output, bounded backoff, and Groq fallback."""
        prompt = ChatPromptTemplate.from_messages(
            [
                ("system", system_prompt),
                ("human", user_prompt),
            ]
        )
        last_exc: Optional[Exception] = None
        if self.settings.active_gemini_key:
            llm = self.build_chat_model(temperature=temperature)
            structured_llm = llm.with_structured_output(schema)
            chain = prompt | structured_llm

            for attempt in range(1, max_attempts + 1):
                try:
                    result = chain.invoke(variables or {})
                    if result is None:
                        raise ValueError("Structured output returned None.")
                    if not isinstance(result, schema):
                        result = schema.model_validate(result)
                    self.last_provider = f"gemini:{self.model_name}"
                    self.last_fallback_reason = None
                    return result
                except Exception as exc:
                    last_exc = exc
                    classified = classify_gemini_error(exc)
                    # Do not blindly retry invalid API key or unavailable model errors
                    lower = str(exc).lower()
                    if any(tok in lower for tok in ("api_key_invalid", "not found", "404", "permission_denied")):
                        break

                    if attempt < max_attempts:
                        sleep_s = 2.0 * attempt
                        logger.warning(
                            "Gemini attempt %s/%s failed (%s). Retrying in %.1fs...",
                            attempt,
                            max_attempts,
                            classified.category,
                            sleep_s,
                        )
                        time.sleep(sleep_s)
        else:
            last_exc = GeminiProviderError("GEMINI_API_ERROR", "GEMINI_API_KEY is not configured.")

        classified = classify_gemini_error(last_exc or RuntimeError("Unknown Gemini failure"))
        if self.settings.active_groq_key:
            logger.warning(
                "Primary Gemini failed (%s). Switching to Groq backup model '%s'.",
                classified.category,
                self.settings.GROQ_MODEL,
            )
            try:
                formatted = prompt.format_messages(**(variables or {}))
                sys_txt = str(formatted[0].content)
                usr_txt = str(formatted[1].content)
                groq_result = self._invoke_groq_structured(
                    system_text=sys_txt,
                    user_text=usr_txt,
                    schema=schema,
                    temperature=temperature,
                )
                self.last_provider = f"groq:{self.settings.GROQ_MODEL}"
                self.last_fallback_reason = classified.category
                return groq_result
            except Exception as groq_exc:
                err_msg = (
                    f"{self.settings.redact_secrets(str(classified))} | "
                    f"Groq fallback failed: {self.settings.redact_secrets(str(groq_exc))}"
                )
                raise GeminiProviderError(classified.category, err_msg) from groq_exc

        raise classified from last_exc
