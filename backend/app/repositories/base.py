"""Repository foundations.

Contract every repository in this package honours
------------------------------------------------
1. **Never commit.**  Repositories ``add``, ``flush`` and ``select``.  The
   transaction boundary belongs to the caller (see ``core/database.py``), which
   is what lets a service compose several repository calls into one atomic
   operation.

2. **No tenant-blind reads.**  Every method that returns organization-owned rows
   takes a ``TenantScope`` and applies it.  There is deliberately no
   ``get_by_id(id)`` convenience method on tenant-owned entities — the unscoped
   variant is the bug the brief warns about, so it simply does not exist to be
   called.

3. **Return models or ``None``, never HTTP concerns.**  Whether a missing row is
   a 404 or a legitimate empty result is the service's decision.

Pagination uses limit/offset with a hard cap.  Keyset ("seek") pagination is
strictly better for deep pages over the telemetry table and is used there
(``telemetry_repository.stream_for_trip``); for the org/vehicle/trip lists,
offsets are bounded by how much a human scrolls and the simpler API is worth
more than the deep-page performance nobody exercises.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Generic, Sequence, TypeVar

from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import Base

ModelT = TypeVar("ModelT", bound=Base)

#: Hard ceiling on any page size.  Prevents a client from turning a list
#: endpoint into a full-table export (and into an OOM for the API process).
MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50


@dataclass(frozen=True, slots=True)
class Page(Generic[ModelT]):
    """A slice of results plus the total, so clients can render a pager."""

    items: Sequence[ModelT]
    total: int
    limit: int
    offset: int

    @property
    def has_more(self) -> bool:
        return self.offset + len(self.items) < self.total


def clamp_pagination(limit: int | None, offset: int | None) -> tuple[int, int]:
    resolved_limit = DEFAULT_PAGE_SIZE if limit is None else limit
    resolved_limit = max(1, min(resolved_limit, MAX_PAGE_SIZE))
    resolved_offset = max(0, offset or 0)
    return resolved_limit, resolved_offset


class SqlAlchemyRepository:
    """Shared plumbing.  Holds the session; owns no transaction."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @property
    def session(self) -> AsyncSession:
        return self._session

    async def _count(self, stmt: Select) -> int:
        """Total row count for a filtered statement.

        ``order_by`` is stripped because ordering is meaningless for a count and
        PostgreSQL would otherwise be forced to sort before aggregating.
        """
        count_stmt = select(func.count()).select_from(
            stmt.order_by(None).subquery()
        )
        return int((await self._session.execute(count_stmt)).scalar_one())

    async def _paginate(
        self, stmt: Select, limit: int, offset: int
    ) -> tuple[Sequence, int]:
        total = await self._count(stmt)
        rows = (
            (await self._session.execute(stmt.limit(limit).offset(offset)))
            .scalars()
            .all()
        )
        return rows, total
