import {
  createContext,
  useCallback,
  useContext,
  useMemo,
  useState,
  type ReactNode,
} from 'react';
import { useAuth } from './useAuth';

interface OrgScopeValue {
  /**
   * The organization every list query should be filtered by.
   *
   * For a super admin this is the selector's value, where null means "all
   * organizations". For an org-scoped user it is always null -- the server
   * derives their tenant from the token, and sending it explicitly would just
   * be a redundant parameter we could get wrong.
   */
  organizationId: string | null;
  setOrganizationId: (id: string | null) => void;
  /** Whether the org selector should be rendered at all. */
  canSelectOrg: boolean;
}

const OrgScopeContext = createContext<OrgScopeValue | null>(null);

export function OrgScopeProvider({ children }: { children: ReactNode }): JSX.Element {
  const { isSuperAdmin } = useAuth();
  const [selected, setSelected] = useState<string | null>(null);

  const setOrganizationId = useCallback((id: string | null) => {
    setSelected(id);
  }, []);

  const value = useMemo<OrgScopeValue>(
    () => ({
      organizationId: isSuperAdmin ? selected : null,
      setOrganizationId,
      canSelectOrg: isSuperAdmin,
    }),
    [isSuperAdmin, selected, setOrganizationId],
  );

  return <OrgScopeContext.Provider value={value}>{children}</OrgScopeContext.Provider>;
}

export function useOrgScope(): OrgScopeValue {
  const context = useContext(OrgScopeContext);
  if (!context) {
    throw new Error('useOrgScope must be used inside an OrgScopeProvider.');
  }
  return context;
}
