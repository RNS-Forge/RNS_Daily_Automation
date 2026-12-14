from __future__ import annotations

import os
import shutil
from functools import lru_cache
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse

from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = PROJECT_ROOT / ".env"


def detect_chrome_executable() -> Optional[str]:
    """Locate installed Google Chrome / Chromium executable across Windows and Linux."""
    candidates = [
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        os.path.join(
            os.environ.get("LOCALAPPDATA", ""),
            "Google",
            "Chrome",
            "Application",
            "chrome.exe",
        ),
        "/usr/bin/google-chrome",
        "/usr/bin/google-chrome-stable",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for path in candidates:
        if path and Path(path).is_file():
            return str(Path(path))
    for binary in ("google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(binary)
        if found:
            return found
    return None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(ENV_FILE) if ENV_FILE.exists() else None,
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Gemini API (Primary) & Groq API (Backup Fallback)
    GOOGLE_API_KEY: str = ""
    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-3.5-flash-lite"
    VISION_MODEL: str = "gemini-2.5-flash"
    GEMINI_TEMPERATURE: float = 0.25
    GEMINI_TIMEOUT_SECONDS: int = 90
    GROQ_API_KEY: str = ""
    DEFAULT_GROQ_KEY: str = ""
    GROQ_MODEL: str = "llama-3.3-70b-versatile"
    GROQ_BASE_URL: str = "https://api.groq.com/openai/v1"

    # LangSmith
    LANGSMITH_TRACING: bool = True
    LANGSMITH_API_KEY: str = ""
    LANGSMITH_PROJECT: str = "AI-Content-Automation"
    LANGSMITH_ENDPOINT: str = "https://api.smith.langchain.com"

    # Supabase PostgreSQL
    DATABASE_URL: str = ""
    DATABASE_POOLER_URL: str = ""
    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = ""
    SUPABASE_STORAGE_BUCKET: str = "content-images"

    # Google Chrome via Playwright
    CHROME_EXECUTABLE_PATH: str = ""
    CHROME_HEADLESS: bool = True
    BROWSER_TIMEOUT_MS: int = 30000

    # SMTP Email Reporting (supports SMTP_USERNAME/SMTP_USER & SMTP_PASSWORD/SMTP_PASS)
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_PASS: str = ""
    SMTP_FROM: str = ""
    SMTP_TO: str = ""
    SMTP_USE_TLS: bool = True
    SEND_DRAFT_READY_EMAIL: bool = False

    # Independent Image Sourcing (Google Images multi-agent search — no synthetic generation)
    IMAGE_PROVIDER: str = "google_search"
    IMAGE_FALLBACK_PROVIDER: str = "none"
    ALLOW_GENERATED_IMAGES: bool = False
    IMAGE_MODEL: str = "gemini-2.5-flash-image"
    IMAGE_API_KEY: str = ""
    GEMINI_CHAT_URL: str = "https://gemini.google.com/u/1/app?hl=en-IN&pageId=none"
    ALLOW_TEXT_ONLY_IF_IMAGE_FAILS: bool = True

    # Workflow Policies
    REQUIRE_HUMAN_APPROVAL: bool = True
    RELATED_TOPIC_COOLDOWN_DAYS: int = 2
    DUPLICATE_SIMILARITY_THRESHOLD: float = 0.99
    MAX_REVISION_LOOPS: int = 1
    MAX_FACT_CHECK_LOOPS: int = 1
    MINIMAL_API_CALLS: bool = True
    TEST_MODE: bool = False

    # AWS Daily Scheduler & One-Click Email Approval Webhook
    APPROVAL_PUBLIC_BASE_URL: str = "http://127.0.0.1:8080"
    APPROVAL_WEBHOOK_SECRET: str = ""
    APPROVAL_SERVER_HOST: str = "0.0.0.0"
    APPROVAL_SERVER_PORT: int = 8080
    DAILY_SCHEDULE_ENABLED: bool = True
    DAILY_RUN_TIME: str = "10:00"
    DAILY_TIMEZONE: str = "Asia/Kolkata"
    DAILY_COMMAND: str = "linkedin"
    DAILY_RANDOM_WINDOW_ENABLED: bool = True
    DAILY_WINDOW_START: str = "08:00"
    DAILY_WINDOW_END: str = "11:00"
    DAILY_PEAK_START: str = "08:00"
    DAILY_PEAK_END: str = "11:00"
    DAILY_PEAK_WEIGHT: float = 1.0
    DAILY_SECOND_SLOT_ENABLED: bool = True
    DAILY_EVENING_WINDOW_START: str = "16:00"
    DAILY_EVENING_WINDOW_END: str = "19:00"

    # LinkedIn Official API
    LINKEDIN_CLIENT_ID: str = ""
    LINKEDIN_CLIENT_SECRET: str = ""
    LINKEDIN_REDIRECT_URI: str = "http://127.0.0.1:8000/callback"
    LINKEDIN_ACCESS_TOKEN: str = ""
    LINKEDIN_PERSON_URN: str = ""
    LINKEDIN_API_VERSION: str = "202610"

    # X (Twitter) Official API & Local TagUI Fallback
    X_API_KEY: str = ""
    X_API_SECRET: str = ""
    X_ACCESS_TOKEN: str = ""
    X_ACCESS_TOKEN_SECRET: str = ""
    X_BEARER_TOKEN: str = ""
    X_USE_PLAYWRIGHT: bool = True
    X_CHROME_PROFILE_DIR: str = ""
    X_USE_TAGUI: bool = False
    TAGUI_CMD: str = "tagui"
    TAGUI_WAIT_LOAD_SECONDS: int = 10
    TAGUI_WAIT_UPLOAD_SECONDS: int = 20
    TAGUI_TIMEOUT_SECONDS: int = 300
    TAGUI_DISPLAY: str = ":10.0"
    X_POST_WAIT_BEFORE_REPORT_SECONDS: int = 120

    @property
    def active_gemini_key(self) -> str:
        return (self.GEMINI_API_KEY or self.GOOGLE_API_KEY or "").strip()

    @property
    def active_groq_key(self) -> str:
        return (self.GROQ_API_KEY or self.DEFAULT_GROQ_KEY or "").strip()

    @property
    def active_smtp_username(self) -> str:
        return (self.SMTP_USERNAME or self.SMTP_USER or "").strip()

    @property
    def active_smtp_password(self) -> str:
        return (self.SMTP_PASSWORD or self.SMTP_PASS or "").strip()

    @property
    def active_smtp_to(self) -> str:
        return (self.SMTP_TO or self.SMTP_FROM or self.active_smtp_username).strip()

    @property
    def active_image_api_key(self) -> str:
        return (self.IMAGE_API_KEY or self.active_gemini_key).strip()

    @property
    def resolved_chrome_path(self) -> Optional[str]:
        if self.CHROME_EXECUTABLE_PATH and Path(self.CHROME_EXECUTABLE_PATH).is_file():
            return self.CHROME_EXECUTABLE_PATH
        return detect_chrome_executable()

    @property
    def storage_dir(self) -> Path:
        p = PROJECT_ROOT / "storage"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def downloads_dir(self) -> Path:
        p = PROJECT_ROOT / "downloads"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def articles_dir(self) -> Path:
        p = self.storage_dir / "articles"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def generated_content_dir(self) -> Path:
        p = self.storage_dir / "generated_content"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def images_dir(self) -> Path:
        p = self.storage_dir / "images"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def reports_dir(self) -> Path:
        p = self.storage_dir / "reports"
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def logs_dir(self) -> Path:
        p = PROJECT_ROOT / "logs"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def sync_provider_env(self) -> None:
        """Synchronize non-secret runtime environment variables expected by LangChain/LangSmith."""
        key = self.active_gemini_key
        if key:
            os.environ["GOOGLE_API_KEY"] = key
            os.environ["GEMINI_API_KEY"] = key

        if self.LANGSMITH_TRACING and self.LANGSMITH_API_KEY:
            os.environ["LANGSMITH_TRACING"] = "true"
            os.environ["LANGCHAIN_TRACING_V2"] = "true"
            os.environ["LANGSMITH_API_KEY"] = self.LANGSMITH_API_KEY
            os.environ["LANGSMITH_PROJECT"] = self.LANGSMITH_PROJECT
            os.environ["LANGSMITH_ENDPOINT"] = self.LANGSMITH_ENDPOINT
        else:
            os.environ.pop("LANGCHAIN_TRACING_V2", None)

    def redact_secrets(self, text: str) -> str:
        """Scrub known secret values and URL passwords from logs and traces."""
        if not text:
            return text
        masked = text
        secret_values = [
            self.GOOGLE_API_KEY,
            self.GEMINI_API_KEY,
            self.GROQ_API_KEY,
            self.DEFAULT_GROQ_KEY,
            self.IMAGE_API_KEY,
            self.LANGSMITH_API_KEY,
            self.SUPABASE_KEY,
            self.SMTP_PASSWORD,
            self.SMTP_PASS,
            self.APPROVAL_WEBHOOK_SECRET,
            self.LINKEDIN_CLIENT_SECRET,
            self.LINKEDIN_ACCESS_TOKEN,
            self.X_API_SECRET,
            self.X_ACCESS_TOKEN_SECRET,
            self.X_BEARER_TOKEN,
        ]
        for val in secret_values:
            if val and len(val) >= 6:
                masked = masked.replace(val, "[REDACTED]")
        for db_url in (self.DATABASE_URL, self.DATABASE_POOLER_URL):
            if db_url:
                parsed = urlparse(db_url)
                if parsed.password:
                    masked = masked.replace(parsed.password, "[REDACTED]")
        return masked


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.sync_provider_env()
    return settings


def reset_settings_cache() -> Settings:
    get_settings.cache_clear()
    return get_settings()
