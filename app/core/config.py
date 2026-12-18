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

    @field_validator(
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
    def _empty_str_to_none(cls, value: str | None) -> str | None:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @model_validator(mode="after")
    def _validate_live_provider_credentials(self) -> "Settings":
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