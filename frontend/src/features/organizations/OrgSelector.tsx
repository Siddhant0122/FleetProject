import { useQuery } from '@tanstack/react-query';
import { listOrganizations } from '../../api/organizations';
import { useOrgScope } from '../../hooks/useOrgScope';
import { errorMessage } from '../../utils/errors';

/**
 * Super-admin org scope switcher. Renders nothing for org-scoped users, whose
 * tenant is fixed by their token -- there is nothing for them to choose.
 */
export function OrgSelector(): JSX.Element | null {
  const { organizationId, setOrganizationId, canSelectOrg } = useOrgScope();

  const { data, isPending, isError, error } = useQuery({
    queryKey: ['organizations', 'selector'],
    queryFn: ({ signal }) => listOrganizations({ limit: 100 }, signal),
    enabled: canSelectOrg,
  });

  if (!canSelectOrg) return null;

  if (isError) {
    return (
      <span className="org-selector-error" role="alert">
        Could not load organizations: {errorMessage(error)}
      </span>
    );
  }

  return (
    <label className="org-selector" htmlFor="org-scope-select">
      <span className="org-selector-label">Organization</span>
      <select
        id="org-scope-select"
        value={organizationId ?? ''}
        disabled={isPending}
        onChange={(event) => {
          // Empty string is the "All organizations" sentinel; the query layer
          // wants null so the param is omitted entirely.
          const value = event.target.value;
          setOrganizationId(value === '' ? null : value);
        }}
      >
        <option value="">{isPending ? 'Loading…' : 'All organizations'}</option>
        {data?.items.map((org) => (
          <option key={org.id} value={org.id}>
            {org.name}
            {org.is_active ? '' : ' (inactive)'}
          </option>
        ))}
      </select>
    </label>
  );
}

export default OrgSelector;
