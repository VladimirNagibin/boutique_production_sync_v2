"""
Модуль настроек для AI-сервисов.

Содержит конфигурацию OpenAI-совместимого API (DeepSeek, OpenAI и др.).
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


# ===== Константы =====
DEFAULT_OPENAI_API_KEY = "sk-..."
DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
DEFAULT_OPENAI_MODEL = "deepseek-chat"
DEFAULT_OPENAI_TEMPERATURE = 0.1
DEFAULT_OPENAI_MAX_TOKENS = 2000
DEFAULT_OPENAI_CACHE_TTL = 60 * 60 * 24 * 14  # 14 дней
DEFAULT_OPENAI_MAX_CONCURRENCY = 5
DEFAULT_OPENAI_BATCH_SIZE = 20


class AISettings(BaseSettings):
    """Настройки AI (переменные окружения с префиксом AI_)."""

    openai_api_key: str = Field(
        default=DEFAULT_OPENAI_API_KEY,
        description="API key for OpenAI-compatible service",
    )
    openai_base_url: str = Field(
        default=DEFAULT_OPENAI_BASE_URL,
        description="Base URL for OpenAI-compatible API",
    )
    openai_model: str = Field(
        default=DEFAULT_OPENAI_MODEL,
        description="Model name for OpenAI-compatible API",
    )
    openai_mock_mode: bool = Field(
        default=True,
        description="Return empty results without real API calls",
    )
    openai_temperature: float = Field(
        default=DEFAULT_OPENAI_TEMPERATURE,
        ge=0.0,
        le=1.0,
        description="Generation temperature",
    )
    openai_max_tokens: int = Field(
        default=DEFAULT_OPENAI_MAX_TOKENS,
        gt=0,
        description="Maximum tokens in response",
    )
    openai_cache_ttl: int = Field(
        default=DEFAULT_OPENAI_CACHE_TTL,
        gt=0,
        description="Cache TTL in seconds",
    )
    openai_max_concurrency: int = Field(
        default=DEFAULT_OPENAI_MAX_CONCURRENCY,
        gt=0,
        description="Maximum concurrent API batches",
    )
    openai_batch_size: int = Field(
        default=DEFAULT_OPENAI_BATCH_SIZE,
        gt=0,
        description="Number of products per AI request",
    )

    model_config = SettingsConfigDict(
        env_prefix="AI_",
        env_file=".env.price_flow",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )
