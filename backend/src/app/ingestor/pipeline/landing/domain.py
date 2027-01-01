"""Values a source hands over for raw landing."""

from dataclasses import dataclass


# Landed payloads live under this prefix of the ingestion container.
RAW_PREFIX = "raw/"


@dataclass(slots=True, kw_only=True, frozen=True)
class RawPayload:
    """One fetched response, byte for byte."""

    external_key: str
    content: bytes
    content_type: str
