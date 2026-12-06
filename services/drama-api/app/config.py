"""Environment configuration; errors never include credential values."""

from decimal import Decimal
from typing import Literal

from pydantic import Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class ConfigurationError(RuntimeError):
    pass


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", extra="ignore", env_ignore_empty=True, case_sensitive=False
    )

    db_host: str = Field(min_length=1)
    db_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = Field(min_length=1)
    postgres_user: str = Field(min_length=1)
    postgres_password: SecretStr
    minio_endpoint: str = Field(min_length=1)
    minio_root_user: str = Field(min_length=3)
    minio_root_password: SecretStr
    minio_bucket: str = Field(min_length=3)
    deepseek_api_key: SecretStr | None = None
    deepseek_base_url: str = Field(default="https://api.deepseek.com", min_length=1)
    deepseek_model: str = Field(default="deepseek-flash", min_length=1)
    gemini_api_key: SecretStr | None = None
    gemini_base_url: str = Field(default="https://generativelanguage.googleapis.com", min_length=1)
    gemini_text_model: str = Field(default="gemini-3.1-pro-preview", min_length=1)
    gemini_image_model: str = Field(default="gemini-2.5-flash-image", min_length=1)
    outline_llm_provider: Literal["deepseek", "gemini"] = "deepseek"
    episode_llm_provider: Literal["deepseek", "gemini"] = "gemini"
    storyboard_llm_provider: Literal["deepseek", "gemini"] = "deepseek"
    final_review_enabled: bool = False
    capcut_handoff_enabled: bool = False
    capcut_default_edit: bool = False
    gemini_review_model: str = Field(
        default="gemini-3.5-flash-lite", pattern=r"^gemini-[a-z0-9.-]+$"
    )
    image_provider: str = Field(default="mock", min_length=1)
    tts_provider: str = Field(default="mock", min_length=1)
    gptsovits_base_url: str = Field(default="http://127.0.0.1:9880", min_length=1)
    gptsovits_voices_json: str | None = None
    gptsovits_default_text_lang: str = Field(default="zh", min_length=1)
    gptsovits_timeout_sec: int = Field(default=120, ge=5, le=600)
    video_provider: str = Field(default="mock", min_length=1)
    rembg_bin: str | None = None
    rembg_model: str = Field(default="isnet-anime", min_length=1)
    rembg_timeout_sec: int = Field(default=120, ge=5, le=600)
    asset_library_dir: str = Field(default="/data/library", min_length=1)
    fx_mode: Literal["custom_only", "all"] = "custom_only"
    require_script_approval: bool = False
    budget_limit_usd: Decimal = Field(default=Decimal("10.00"), ge=0, allow_inf_nan=False)
    usd_cny_rate: Decimal = Field(default=Decimal("7.2"), gt=0, allow_inf_nan=False)

    @field_validator("postgres_password", "minio_root_password")
    @classmethod
    def nonempty_secret(cls, value: SecretStr) -> SecretStr:
        if not value.get_secret_value().strip():
            raise ValueError("must not be blank")
        return value


def load_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part).upper() for part in error['loc'])}: {error['type']}"
            for error in exc.errors(include_input=False, include_url=False)
        )
        raise ConfigurationError(f"Invalid environment configuration: {details}") from None
