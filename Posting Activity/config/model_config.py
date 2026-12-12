from __future__ import annotations

from dataclasses import dataclass

from config.settings import get_settings


@dataclass(frozen=True)
class ModelConfig:
    model_name: str
    temperature: float
    timeout_seconds: int
    max_retries: int = 2
    image_provider: str = "editorial_pillow"
    image_fallback_provider: str = "editorial_pillow"
    image_model: str = "gemini-2.5-flash-image"


def get_model_config() -> ModelConfig:
    s = get_settings()
    return ModelConfig(
        model_name=s.GEMINI_MODEL,
        temperature=s.GEMINI_TEMPERATURE,
        timeout_seconds=s.GEMINI_TIMEOUT_SECONDS,
        max_retries=2,
        image_provider=s.IMAGE_PROVIDER,
        image_fallback_provider=s.IMAGE_FALLBACK_PROVIDER,
        image_model=s.IMAGE_MODEL,
    )
