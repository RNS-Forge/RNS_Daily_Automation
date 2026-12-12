from __future__ import annotations

from enum import Enum
from typing import Any


class FailureCategory(str, Enum):
    WEBSITE_UNAVAILABLE = "WEBSITE_UNAVAILABLE"
    ARTICLE_EXTRACTION_FAILED = "ARTICLE_EXTRACTION_FAILED"
    NO_TRENDING_TOPICS = "NO_TRENDING_TOPICS"
    GEMINI_API_ERROR = "GEMINI_API_ERROR"
    GEMINI_QUOTA_EXCEEDED = "GEMINI_QUOTA_EXCEEDED"
    RESEARCH_INCOMPLETE = "RESEARCH_INCOMPLETE"
    FACT_CHECK_FAILED = "FACT_CHECK_FAILED"
    CONTENT_GENERATION_FAILED = "CONTENT_GENERATION_FAILED"
    IMAGE_GENERATION_FAILED = "IMAGE_GENERATION_FAILED"
    QUALITY_REVIEW_FAILED = "QUALITY_REVIEW_FAILED"
    LINKEDIN_PUBLISH_FAILED = "LINKEDIN_PUBLISH_FAILED"
    X_PUBLISH_FAILED = "X_PUBLISH_FAILED"
    DATABASE_CONNECTION_FAILED = "DATABASE_CONNECTION_FAILED"
    CHECKPOINT_FAILED = "CHECKPOINT_FAILED"
    SMTP_DELIVERY_FAILED = "SMTP_DELIVERY_FAILED"


PERMANENT_MARKERS = (
    "api_key_invalid",
    "invalid credentials",
    "unauthorized",
    "401",
    "403",
    "not configured",
)


def classify_error(default_category: FailureCategory, exc: Exception) -> FailureCategory:
    msg = str(exc).lower()
    if any(tok in msg for tok in ("429", "quota", "resource_exhausted")):
        return FailureCategory.GEMINI_QUOTA_EXCEEDED
    if "checkpoint" in msg:
        return FailureCategory.CHECKPOINT_FAILED
    if any(tok in msg for tok in ("psycopg", "database", "connection refused", "pool")):
        return FailureCategory.DATABASE_CONNECTION_FAILED
    if "smtp" in msg:
        return FailureCategory.SMTP_DELIVERY_FAILED
    return default_category


def is_transient_error(exc: Exception) -> bool:
    msg = str(exc).lower()
    return not any(tok in msg for tok in PERMANENT_MARKERS)


def build_error_record(
    agent: str,
    category: FailureCategory,
    message: str,
    attempt: int = 1,
) -> dict[str, Any]:
    return {
        "agent": agent,
        "category": category.value,
        "message": message[:500],
        "attempt": attempt,
    }
