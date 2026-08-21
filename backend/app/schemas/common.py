"""Shared response envelopes.

Why DTOs at all, when the ORM models already have the fields
------------------------------------------------------------
Returning ORM objects from routes couples the wire format to the storage
schema.  Three concrete consequences we are avoiding:

* **Accidental disclosure.**  ``User`` has ``password_hash``.  A response model
  that lists fields explicitly cannot leak it; ``from_attributes`` on a model
  with ``__all__``-style behaviour eventually will.
* **Lazy-load explosions.**  Serialising an ORM object walks relationships.  In
  an async session that raises (or, with a sync session, silently issues N
  queries during response rendering — outside the transaction, unprofiled).
* **Schema evolution.**  Renaming a column should be a migration, not a
  breaking API change.  The DTO is the seam where the two can differ.

Every response model here is explicit about its fields for exactly that reason.
"""

from __future__ import annotations

from typing import Generic, Sequence, TypeVar

from pydantic import BaseModel, ConfigDict, Field

ItemT = TypeVar("ItemT")


class ApiModel(BaseModel):
    """Base for every request/response DTO.

    ``extra="forbid"`` on requests is a security choice, not tidiness: it means
    a client that sends ``{"organization_id": "<someone else's>"}`` to an
    endpoint that does not accept that field gets a 422, instead of the field
    being silently ignored — which is the failure mode that hides a real
    privilege-escalation attempt from the logs.
    """

    model_config = ConfigDict(
        extra="forbid",
        from_attributes=True,
        str_strip_whitespace=True,
        validate_assignment=True,
    )


class PaginatedResponse(ApiModel, Generic[ItemT]):
    items: Sequence[ItemT]
    total: int = Field(description="Total rows matching the filter, ignoring paging.")
    limit: int
    offset: int
    has_more: bool

    @classmethod
    def build(
        cls, items: Sequence[ItemT], *, total: int, limit: int, offset: int
    ) -> "PaginatedResponse[ItemT]":
        return cls(
            items=items,
            total=total,
            limit=limit,
            offset=offset,
            has_more=offset + len(items) < total,
        )


class ErrorDetail(ApiModel):
    code: str = Field(description="Stable machine-readable error code.")
    message: str = Field(description="Human-readable, safe to display.")
    details: dict | None = None
    request_id: str | None = Field(
        default=None,
        description="Correlates this response with the server logs.",
    )


class ErrorResponse(ApiModel):
    """The single error shape every failure returns.

    One envelope for 401/403/404/409/422/429/500 means the frontend has one
    error path, and support can ask for a request_id instead of a screenshot.
    """

    error: ErrorDetail


class MessageResponse(ApiModel):
    message: str
