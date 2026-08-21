import { useMemo } from 'react';
import { useQuery } from '@tanstack/react-query';
import {
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from 'recharts';
import { fetchTelemetrySeries } from '../../api/telemetry';
import Spinner from '../../components/Spinner';
import EmptyState from '../../components/EmptyState';
import { errorMessage } from '../../utils/errors';
import { formatTime } from '../../services/format';

interface ChartPoint {
  /** Epoch ms, so the axis can be a true numeric time scale. */
  t: number;
  temperature: number;
  humidity: number;
  dewPoint: number;
  elevation: number;
}

interface ChartSpec {
  key: keyof Omit<ChartPoint, 't'>;
  label: string;
  unit: string;
  color: string;
}

const CHARTS: ChartSpec[] = [
  { key: 'temperature', label: 'Temperature', unit: '°C', color: '#dc2626' },
  { key: 'humidity', label: 'Humidity', unit: '%', color: '#2563eb' },
  { key: 'dewPoint', label: 'Dew point', unit: '°C', color: '#0891b2' },
  { key: 'elevation', label: 'Elevation', unit: 'm', color: '#7c3aed' },
];

export function TelemetryCharts({ tripId }: { tripId: string }): JSX.Element {
  const query = useQuery({
    queryKey: ['trips', tripId, 'telemetry-series'],
    queryFn: ({ signal }) => fetchTelemetrySeries(tripId, {}, signal),
  });

  const points = useMemo<ChartPoint[]>(() => {
    if (!query.data) return [];
    return query.data.readings
      .map((reading) => ({
        t: new Date(reading.recorded_at).getTime(),
        temperature: reading.temperature_c,
        humidity: reading.humidity_pct,
        dewPoint: reading.dew_point_c,
        elevation: reading.elevation_m,
      }))
      // The API does not guarantee ordering across pages, and an unsorted
      // series renders as a scribble on a time axis.
      .sort((a, b) => a.t - b.t);
  }, [query.data]);

  if (query.isPending) return <Spinner block label="Loading telemetry" />;

  if (query.isError) {
    return (
      <EmptyState
        variant="error"
        title="Could not load telemetry"
        description={errorMessage(query.error)}
        onRetry={() => void query.refetch()}
      />
    );
  }

  if (points.length === 0) {
    return (
      <EmptyState
        title="No sensor readings yet"
        description="Charts appear once the vehicle reports telemetry for this trip."
      />
    );
  }

  return (
    <div className="telemetry-charts">
      {query.data?.truncated ? (
        <p className="inline-note">
          Showing the first {points.length} of {query.data.total} readings. Export
          the CSV for the complete series.
        </p>
      ) : null}

      <div className="chart-grid">
        {CHARTS.map((spec) => (
          <section className="chart-card" key={spec.key} aria-label={spec.label}>
            <h3 className="chart-title">
              {spec.label} <span className="chart-unit">({spec.unit})</span>
            </h3>
            <div className="chart-body">
              <ResponsiveContainer width="100%" height={220}>
                <LineChart data={points} margin={{ top: 8, right: 16, bottom: 4, left: 0 }}>
                  <CartesianGrid strokeDasharray="3 3" stroke="var(--chart-grid)" />
                  <XAxis
                    dataKey="t"
                    type="number"
                    domain={['dataMin', 'dataMax']}
                    scale="time"
                    tickFormatter={(value: number) => formatTime(new Date(value).toISOString())}
                    tick={{ fontSize: 11 }}
                    stroke="var(--chart-axis)"
                  />
                  <YAxis
                    tick={{ fontSize: 11 }}
                    stroke="var(--chart-axis)"
                    width={48}
                    domain={['auto', 'auto']}
                  />
                  <Tooltip
                    labelFormatter={(value) =>
                      formatTime(new Date(Number(value)).toISOString())
                    }
                    formatter={(value) => [String(value) + ' ' + spec.unit, spec.label]}
                  />
                  <Legend />
                  <Line
                    type="monotone"
                    dataKey={spec.key}
                    name={spec.label}
                    stroke={spec.color}
                    strokeWidth={2}
                    // Per-point dots turn a long series into a solid smear.
                    dot={false}
                    activeDot={{ r: 4 }}
                    isAnimationActive={false}
                  />
                </LineChart>
              </ResponsiveContainer>
            </div>
          </section>
        ))}
      </div>
    </div>
  );
}

export default TelemetryCharts;
