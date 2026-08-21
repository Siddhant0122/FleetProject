import Badge, { type BadgeTone } from '../../components/Badge';
import { humanizeEnum } from '../../services/format';
import type { TripStatus } from '../../types/api';

const TONES: Record<TripStatus, BadgeTone> = {
  NOT_STARTED: 'muted',
  RUNNING: 'success',
  COMPLETED: 'info',
  CANCELLED: 'danger',
};

export function TripStatusBadge({ status }: { status: TripStatus }): JSX.Element {
  return <Badge tone={TONES[status]}>{humanizeEnum(status)}</Badge>;
}

export default TripStatusBadge;
