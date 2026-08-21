import { PAGE_SIZE_OPTIONS } from '../utils/constants';

interface PaginationProps {
  limit: number;
  offset: number;
  total: number;
  hasMore: boolean;
  onNext: () => void;
  onPrevious: () => void;
  onLimitChange: (limit: number) => void;
  /** Distinguishes the page-size select when several tables share a screen. */
  idPrefix: string;
}

export function Pagination({
  limit,
  offset,
  total,
  hasMore,
  onNext,
  onPrevious,
  onLimitChange,
  idPrefix,
}: PaginationProps): JSX.Element {
  const first = total === 0 ? 0 : offset + 1;
  const last = Math.min(offset + limit, total);
  const selectId = idPrefix + '-page-size';

  return (
    <div className="pagination">
      <div className="pagination-summary" aria-live="polite">
        {total === 0
          ? 'No results'
          : 'Showing ' + first + '-' + last + ' of ' + total}
      </div>

      <div className="pagination-controls">
        <label className="pagination-size" htmlFor={selectId}>
          Per page
          <select
            id={selectId}
            value={limit}
            onChange={(event) => onLimitChange(Number(event.target.value))}
          >
            {PAGE_SIZE_OPTIONS.map((option) => (
              <option key={option} value={option}>
                {option}
              </option>
            ))}
          </select>
        </label>

        <button
          type="button"
          className="btn btn-secondary"
          onClick={onPrevious}
          disabled={offset === 0}
        >
          Previous
        </button>
        <button
          type="button"
          className="btn btn-secondary"
          onClick={onNext}
          disabled={!hasMore}
        >
          Next
        </button>
      </div>
    </div>
  );
}

export default Pagination;
