from datetime import date, datetime
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_TOKEN_LENGTH = 22  # equals ~128 bits with base64url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "sqlite:///./data/mampfplan.db"
    space_token: str | None = None
    space_name: str = "Familie"
    members: str = "Person 1,Person 2"
    timezone: str = "Europe/Berlin"
    secure_cookies: bool = False
    public_url: str = "http://localhost:8000"
    spoonacular_api_key: str | None = None
    image_cache_dir: str | None = None  # Default: folder "imagecache" next to the database
    image_cache_max_mb: int = 300
    recipe_image_dir: str | None = None  # own photos of recipes (never pruned); default: next to the database

    @field_validator("space_token")
    @classmethod
    def _token_long_enough(cls, value: str | None) -> str | None:
        if value and len(value) < MIN_TOKEN_LENGTH:
            raise ValueError(f"SPACE_TOKEN muss mindestens {MIN_TOKEN_LENGTH} Zeichen lang sein")
        return value or None

    @property
    def image_cache_path(self) -> Path:
        if self.image_cache_dir:
            return Path(self.image_cache_dir)
        if self.database_url.startswith("sqlite:///") and ":memory:" not in self.database_url:
            return Path(self.database_url.removeprefix("sqlite:///")).parent / "imagecache"
        return Path("data") / "imagecache"

    @property
    def recipe_image_path(self) -> Path:
        if self.recipe_image_dir:
            return Path(self.recipe_image_dir)
        if self.database_url.startswith("sqlite:///") and ":memory:" not in self.database_url:
            return Path(self.database_url.removeprefix("sqlite:///")).parent / "recipe_images"
        return Path("data") / "recipe_images"

    @property
    def member_names(self) -> list[str]:
        names = [n.strip()[:50] for n in self.members.split(",") if n.strip()]
        return names or ["Person 1"]


@lru_cache
def get_settings() -> Settings:
    return Settings()


def now() -> datetime:
    """Current time (naive) in the configured time zone."""
    return datetime.now(ZoneInfo(get_settings().timezone)).replace(tzinfo=None)


def today() -> date:
    return now().date()
