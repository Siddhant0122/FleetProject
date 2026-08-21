export * from './api';

/** Latest known live state for one vehicle, accumulated from WS telemetry. */
export interface LiveTelemetry {
  vehicleId: string;
  tripId: string;
  latitude: number;
  longitude: number;
  temperatureC: number;
  humidityPct: number;
  dewPointC: number;
  elevationM: number;
  routeDistanceMeters: number | null;
  offRoute: boolean;
  recordedAt: string;
  /** Client receive time -- used to age a marker when the stream goes quiet. */
  receivedAt: number;
}

/** One entry in the bounded rolling event log shown in the UI. */
export interface LiveEvent {
  id: string;
  kind: 'telemetry' | 'alert' | 'trip' | 'connected' | 'error';
  label: string;
  detail: string;
  at: string;
}

export type WsStatus = 'connecting' | 'open' | 'closed' | 'reconnecting';

export interface ToastMessage {
  id: string;
  kind: 'success' | 'error' | 'info';
  text: string;
}
