from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    redis_url: str
    jwt_secret: str = Field(min_length=32)
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 60 * 24
    upi_webhook_secret: str = Field(min_length=16)

    # --- Runtime & Perimeter Hardening (Track 2) ---
    app_env: Literal["development", "staging", "production"] = "development"
    cors_origins: str = "http://localhost:8081,http://localhost:19006,http://localhost:3000"
    enable_docs: bool | None = None
    trust_proxy_headers: bool = False
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    log_format: Literal["json", "text"] = "json"

    rate_limit_enabled: bool = True
    rate_limit_auth_per_minute: int = Field(default=20, ge=1, le=10000)
    rate_limit_orders_per_minute: int = Field(default=30, ge=1, le=10000)
    rate_limit_webhooks_per_minute: int = Field(default=120, ge=1, le=10000)

    idempotency_ttl_hours: int = Field(default=24, ge=1, le=168)

    # --- Phone OTP & Refresh Tokens (Track 4 / OQ-013) ---
    otp_ttl_seconds: int = Field(default=300, ge=60, le=900)
    otp_cooldown_seconds: int = Field(default=30, ge=5, le=300)
    otp_max_attempts: int = Field(default=5, ge=1, le=10)
    refresh_token_expire_days: int = Field(default=30, ge=1, le=90)

    sms_provider: Literal["dev", "msg91"] = "dev"
    msg91_auth_key: str | None = None
    msg91_template_id: str | None = None
    msg91_sender_id: str = "GHARBH"

    # --- Payments (dev | razorpay) ---
    payment_provider: Literal["dev", "razorpay"] = "dev"
    razorpay_key_id: str | None = None
    razorpay_key_secret: str | None = None
    razorpay_webhook_secret: str | None = None

    # --- Push Notifications (dev | expo) ---
    push_provider: Literal["dev", "expo"] = "dev"
    expo_access_token: str | None = None

    # --- Object Storage (dev | s3 — compatible with Cloudflare R2, AWS S3, MinIO) ---
    storage_provider: Literal["dev", "s3"] = "dev"
    storage_bucket: str | None = None
    storage_region: str = "auto"
    storage_endpoint_url: str | None = None
    storage_access_key_id: str | None = None
    storage_secret_access_key: str | None = None
    storage_public_base_url: str | None = None
    storage_presign_expires_seconds: int = Field(default=900, ge=60, le=3600)

    # --- Road Routing (haversine | google | osrm) ---
    routing_provider: Literal["haversine", "google", "osrm"] = "haversine"
    google_maps_api_key: str | None = None
    osrm_base_url: str | None = None
    routing_timeout_seconds: float = Field(default=2.0, gt=0.1, le=10.0)

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.cors_origins.split(",") if origin.strip()]

    @property
    def docs_enabled(self) -> bool:
        if self.enable_docs is not None:
            return self.enable_docs
        return self.app_env != "production"

    @field_validator("database_url", mode="before")
    @classmethod
    def _normalize_database_url(cls, value: object) -> object:
        if isinstance(value, str):
            raw = value.strip()
            if raw.startswith("postgres://"):
                return "postgresql+asyncpg://" + raw.removeprefix("postgres://")
            if raw.startswith("postgresql://"):
                return "postgresql+asyncpg://" + raw.removeprefix("postgresql://")
        return value

    @field_validator(
        "enable_docs",
        "msg91_auth_key",
        "msg91_template_id",
        "razorpay_key_id",
        "razorpay_key_secret",
        "razorpay_webhook_secret",
        "expo_access_token",
        "storage_bucket",
        "storage_endpoint_url",
        "storage_access_key_id",
        "storage_secret_access_key",
        "storage_public_base_url",
        "google_maps_api_key",
        "osrm_base_url",
        mode="before",
    )
    @classmethod
    def _empty_str_to_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate_runtime_and_live_providers(self) -> "Settings":
        if self.app_env == "production" and "*" in self.cors_origins_list:
            raise ValueError(
                "CORS_ORIGINS='*' is not permitted when APP_ENV=production and credentials are enabled"
            )
        if self.sms_provider == "msg91":
            if not (self.msg91_auth_key and self.msg91_template_id):
                raise ValueError("SMS_PROVIDER=msg91 requires MSG91_AUTH_KEY and MSG91_TEMPLATE_ID")
        if self.payment_provider == "razorpay":
            if not (self.razorpay_key_id and self.razorpay_key_secret and self.razorpay_webhook_secret):
                raise ValueError(
                    "PAYMENT_PROVIDER=razorpay requires RAZORPAY_KEY_ID, RAZORPAY_KEY_SECRET, and RAZORPAY_WEBHOOK_SECRET"
                )
        if self.storage_provider == "s3":
            if not (
                self.storage_bucket
                and self.storage_endpoint_url
                and self.storage_access_key_id
                and self.storage_secret_access_key
            ):
                raise ValueError(
                    "STORAGE_PROVIDER=s3 requires STORAGE_BUCKET, STORAGE_ENDPOINT_URL, "
                    "STORAGE_ACCESS_KEY_ID, and STORAGE_SECRET_ACCESS_KEY"
                )
        if self.routing_provider == "google" and not self.google_maps_api_key:
            raise ValueError("ROUTING_PROVIDER=google requires GOOGLE_MAPS_API_KEY")
        if self.routing_provider == "osrm" and not self.osrm_base_url:
            raise ValueError("ROUTING_PROVIDER=osrm requires OSRM_BASE_URL")
        return self


settings = Settings()  # type: ignore[call-arg]