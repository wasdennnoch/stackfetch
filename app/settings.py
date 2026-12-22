from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

from cronsim import CronSim, CronSimError
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

DEFAULT_WAIT_TIMEOUT_SECONDS = 120


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="STACKFETCH_",
        env_file=".env",
        extra="ignore",
    )

    repo_dir: Path
    branch: str = "main"
    remote: str = "origin"
    sync_cron: str = "*/2 * * * *"
    skip_dirs: Annotated[list[str], NoDecode] = Field(default_factory=list)
    prune_cron: str | None = "0 4 * * *"
    prune_all_images: bool = True
    wait_timeout_seconds: int = Field(default=DEFAULT_WAIT_TIMEOUT_SECONDS, ge=0)
    healthchecks_io_sync_url: str | None = None
    healthchecks_io_prune_url: str | None = None
    log_level: str = "INFO"

    @field_validator("skip_dirs", mode="before")
    @classmethod
    def parse_skip_dirs(cls, value: str | list[str] | None) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return [item.strip() for item in value if item.strip()]

    @field_validator(
        "prune_cron",
        "healthchecks_io_sync_url",
        "healthchecks_io_prune_url",
        mode="before",
    )
    @classmethod
    def empty_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("sync_cron", "prune_cron")
    @classmethod
    def validate_cron(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            CronSim(value, datetime.now(UTC))
        except CronSimError as exc:
            raise ValueError(f"Invalid cron expression {value!r}: {exc}") from exc
        return value
