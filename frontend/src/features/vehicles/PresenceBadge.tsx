import Badge from '../../components/Badge';
import { presenceColor, presenceLabel } from '../../utils/presence';
import { formatRelative } from '../../services/format';
import type { PresenceState } from '../../types/api';

interface PresenceBadgeProps {
  presence: PresenceState;
  lastSeenAt?: string | null;
}

const TONES: Record<PresenceState, 'success' | 'warning' | 'danger' | 'muted'> = {
  ONLINE: 'success',
  STALE: 'warning',
  OFFLINE: 'danger',
  NEVER_SEEN: 'muted',
};

export function PresenceBadge({ presence, lastSeenAt }: PresenceBadgeProps): JSX.Element {
  return (
    <Badge
      tone={TONES[presence]}
      dotColor={presenceColor(presence)}
      title={
        lastSeenAt === undefined
          ? undefined
          : 'Last seen ' + formatRelative(lastSeenAt)
      }
    >
      {presenceLabel(presence)}
    </Badge>
  );
}

export default PresenceBadge;
