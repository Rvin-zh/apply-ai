import os
from pathlib import Path
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment or .env."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "ApplyAI"
    database_url: str = "sqlite+aiosqlite:///./apply_ai.db"

    llm_default_model: str = "google:gemini-4-hydrogen"
    llm_fast_model: str = "google:gemini-3.8-flash"
    llm_reasoning_model: str = "openai:gpt-6.1-terra"
    openai_model: str = "openai:gpt-6.1-terra"
    gemini_api_key: str = ""
    openai_api_key: str = ""

    log_level: str = "INFO"
    max_daily_usd_per_user: float = 1.50
    max_daily_usd_global: float = 50.00

    phoenix_collector_endpoint: str = ""
    phoenix_project_name: str = "apply-ai"

    openalex_email: str = "apply-ai@example.com"
    searxng_url: str = ""
    university_cache_ttl_days: int = 60

    queue_backend: Literal["local", "arq"] = "local"
    redis_url: str = "redis://localhost:6379/0"
    max_scrape_workers: int = 2
    max_llm_workers: int = 4
    max_pdf_workers: int = 3

    telegram_bot_token: str = ""

    # Iran Card-to-Card (Blu Bank) & SMS Forwarder payment settings
    payment_card_number: str = "6219-8618-4464-5951"
    payment_card_holder: str = "فایق ظاهری"
    payment_iban: str = "IR580560611828005500395501"
    payment_sms_webhook_secret: str = ""
    payment_admin_api_secret: str = ""
    admin_telegram_username: str = "@applify_support"
    admin_telegram_chat_id: str = ""
    required_channel: str = "@applify_news"
    required_channel_url: str = "https://t.me/applify_news"
    free_user_ids: str = "5445439135,8281142691"
    payment_default_amount_toman: int = 3_000_000

    def is_free_user(self, user_id: str) -> bool:
        allowed = {x.strip() for x in (self.free_user_ids or "").split(",") if x.strip()}
        return str(user_id).strip() in allowed

    data_dir: Path = Path("./data")

    @property
    def logos_dir(self) -> Path:
        return self.data_dir / "logos"

    @property
    def outputs_dir(self) -> Path:
        return self.data_dir / "outputs"


settings = Settings()
if settings.gemini_api_key and not os.environ.get("GEMINI_API_KEY"):
    os.environ["GEMINI_API_KEY"] = settings.gemini_api_key
if settings.openai_api_key and not os.environ.get("OPENAI_API_KEY"):
    os.environ["OPENAI_API_KEY"] = settings.openai_api_key
