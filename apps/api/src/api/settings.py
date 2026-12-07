from typing import Annotated

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class ApiSettings(BaseSettings):
    """Configuration for API behavior that is separate from the model settings."""

    model_config = SettingsConfigDict(
        env_prefix="API_",
        env_file=("../../.env", ".env"),
        env_ignore_empty=True,
        extra="ignore",
        frozen=True,
        str_strip_whitespace=True,
    )

    cors_origins: Annotated[tuple[str, ...], NoDecode] = Field(
        default=("http://localhost:5173",),
        description="Comma-separated browser origins allowed to call the API.",
        examples=[("http://localhost:5173",)],
        min_length=1,
    )

    dev_routes: bool = Field(
        default=False,
        description=(
            "Whether developer-only model routes are registered. "
            "Keep disabled in deployed copies of the API."
        ),
        examples=[False],
    )

    anon_retention_days: int = Field(
        default=30,
        ge=0,
        description=(
            "How many days an anonymous user may stay inactive before their data is due for "
            "deletion; 0 means the data is kept until the user deletes it. Shown to the browser "
            "through GET /v1/capabilities. The scheduled purge that enforces it is not built "
            "yet, so today the value is only advertised."
        ),
        examples=[30],
    )

    turn_timeout_seconds: float = Field(
        default=90,
        gt=0,
        le=600,
        description=(
            "Longest, in seconds, that asking for the next question may take, counting skill "
            "extraction and the model call. Past it the request answers 504 `llm_timeout` and "
            "can be retried. The model gateway has its own, longer limits per call."
        ),
        examples=[90],
    )
    grading_workers: int = Field(
        default=1,
        ge=1,
        le=2,
        description=(
            "How many answers may be graded at the same time. One is enough for a single "
            "interview and is gentlest on the model's rate limit; two clear a queue faster. "
            "The queue lives in the memory of one API process, so run the API with "
            "`--workers 1` however many grading workers are set here."
        ),
        examples=[1],
    )

    grading_timeout_seconds: float = Field(
        default=120,
        gt=0,
        le=600,
        description=(
            "Longest, in seconds, that grading one answer may take, counting every model call "
            "it makes. Past it the turn is marked `grading_failed` and can be regraded. "
            "The model gateway has its own, shorter limits per call."
        ),
        examples=[120],
    )

    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_cors_origins(cls, value: object) -> object:
        """Turn the comma-separated environment value into a clean tuple of origins."""
        if isinstance(value, str):
            return tuple(origin.strip() for origin in value.split(",") if origin.strip())
        return value
