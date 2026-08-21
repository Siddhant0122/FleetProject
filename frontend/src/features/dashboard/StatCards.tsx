import { formatNumber } from '../../services/format';

interface StatCardsProps {
  vehicleCount: number;
  onlineCount: number;
  activeTripCount: number;
  openAlertCount: number;
  isLoading: boolean;
}

interface Stat {
  label: string;
  value: number;
  tone: string;
  hint: string;
}

export function StatCards({
  vehicleCount,
  onlineCount,
  activeTripCount,
  openAlertCount,
  isLoading,
}: StatCardsProps): JSX.Element {
  const stats: Stat[] = [
    {
      label: 'Vehicles',
      value: vehicleCount,
      tone: 'neutral',
      hint: 'Registered in scope',
    },
    {
      label: 'Online now',
      value: onlineCount,
      tone: 'success',
      hint: 'Reporting within the offline threshold',
    },
    {
      label: 'Active trips',
      value: activeTripCount,
      tone: 'info',
      hint: 'Currently running',
    },
    {
      label: 'Recent alerts',
      value: openAlertCount,
      tone: openAlertCount > 0 ? 'danger' : 'muted',
      hint: 'In the latest alert feed',
    },
  ];

  return (
    <div className="stat-cards">
      {stats.map((stat) => (
        <div className={'stat-card stat-card-' + stat.tone} key={stat.label}>
          <span className="stat-label">{stat.label}</span>
          <span className="stat-value" aria-live="polite">
            {isLoading ? '—' : formatNumber(stat.value)}
          </span>
          <span className="stat-hint">{stat.hint}</span>
        </div>
      ))}
    </div>
  );
}

export default StatCards;
