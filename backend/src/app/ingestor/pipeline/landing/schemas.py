"""The validated record of one landed payload."""

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class RawLanding(BaseModel):
    """What source_records says about a payload; content_type has no column."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: str = Field(pattern=r"^[a-z0-9_-]+$")
    external_key: str = Field(min_length=1)
    raw_uri: str
    payload_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    fetched_at: AwareDatetime
    content_type: str = Field(min_length=1)
