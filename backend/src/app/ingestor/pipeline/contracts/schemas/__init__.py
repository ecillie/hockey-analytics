"""Validated contract source documents and boundary types."""

from app.ingestor.pipeline.contracts.schemas.documents import (
    SourceDocument as SourceDocument,
)
from app.ingestor.pipeline.contracts.schemas.documents import (
    parse_source_document as parse_source_document,
)
from app.ingestor.pipeline.contracts.schemas.documents import (
    extract_tag_attribute,
)
from app.ingestor.pipeline.contracts.schemas.documents import (
    extract_tag_text,
)
from app.ingestor.pipeline.contracts.schemas.documents import (
    validate_page as validate_page,
)


tag_text = extract_tag_text


tag_attribute = extract_tag_attribute
