import { useCallback, useMemo, useState } from 'react';
import { DEFAULT_PAGE_SIZE } from '../utils/constants';

export interface PaginationState {
  limit: number;
  offset: number;
  page: number;
  setLimit: (limit: number) => void;
  setOffset: (offset: number) => void;
  next: () => void;
  previous: () => void;
  reset: () => void;
  /** Total pages for a given item count, floored at 1 so the UI reads "1 of 1". */
  pageCount: (total: number) => number;
}

export function usePagination(initialLimit: number = DEFAULT_PAGE_SIZE): PaginationState {
  const [limit, setLimitState] = useState(initialLimit);
  const [offset, setOffset] = useState(0);

  // Changing page size while deep in a list would land the user on an
  // arbitrary offset, so it always returns to the first page.
  const setLimit = useCallback((next: number) => {
    setLimitState(next);
    setOffset(0);
  }, []);

  const next = useCallback(() => setOffset((current) => current + limit), [limit]);

  const previous = useCallback(
    () => setOffset((current) => Math.max(0, current - limit)),
    [limit],
  );

  const reset = useCallback(() => setOffset(0), []);

  const pageCount = useCallback(
    (total: number) => Math.max(1, Math.ceil(total / limit)),
    [limit],
  );

  return useMemo(
    () => ({
      limit,
      offset,
      page: Math.floor(offset / limit) + 1,
      setLimit,
      setOffset,
      next,
      previous,
      reset,
      pageCount,
    }),
    [limit, offset, setLimit, next, previous, reset, pageCount],
  );
}
