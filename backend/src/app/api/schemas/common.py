"""Base model, pagination and error envelope schemas."""

from pydantic import BaseModel, ConfigDict


class ApiModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Pagination(ApiModel):
    page: int
    pageSize: int
    totalItems: int
    totalPages: int


class ErrorDetail(ApiModel):
    code: str
    message: str
    details: dict[str, list[str]] | None = None


class ErrorResponse(ApiModel):
    error: ErrorDetail
