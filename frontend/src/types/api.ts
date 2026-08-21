/**
 * DTOs mirroring the backend API contract exactly.
 *
 * These are hand-written rather than generated because the backend is being
 * built in parallel; if a shape here drifts from the server the typecheck is
 * the first place it should hurt, so nothing is loosened to `unknown` for
 * convenience.
 */

/* ---------------------------------------------------------------- enums --- */

export type Role = 'SUPER_ADMIN' | 'ORG_ADMIN' | 'ORG_USER';
export type TripStatus = 'NOT_STARTED' | 'RUNNING' | 'COMPLETED' | 'CANCELLED';
export type PresenceState = 'ONLINE' | 'STALE' | 'OFFLINE' | 'NEVER_SEEN';
export type AlertType = 'ROUTE_DEVIATION' | 'ROUTE_RETURN' | 'VEHICLE_OFFLINE';
export type AlertSeverity = 'INFO' | 'WARNING' | 'CRITICAL';
export type DeliveryStatus =
  | 'PENDING'
  | 'NOT_APPLICABLE'
  | 'SENT'
  | 'FAILED'
  | 'SUPPRESSED';
export type Permission =
  | 'manage_organizations'
  | 'manage_users'
  | 'view_all_organizations'
  | 'manage_vehicles'
  | 'manage_routes'
  | 'operate_trips'
  | 'read_fleet'
  | 'export_data';

/* ------------------------------------------------------------ envelopes --- */

/** Every non-2xx response body. */
export interface ApiErrorEnvelope {
  error: {
    code: string;
    message: string;
    details?: Record<string, unknown>;
    request_id?: string;
  };
}

export interface Paginated<T> {
  items: T[];
  total: number;
  limit: number;
  offset: number;
  has_more: boolean;
}

/* ----------------------------------------------------------------- auth --- */

export interface CurrentUser {
  id: string;
  email: string;
  full_name: string;
  role: Role;
  organization_id: string | null;
  organization_name: string | null;
  permissions: Permission[];
  receives_alerts: boolean;
  last_login_at: string | null;
}

export interface TokenResponse {
  access_token: string;
  token_type: string;
  expires_in: number;
  user: CurrentUser;
}

export interface LoginRequest {
  email: string;
  password: string;
}

export interface ChangePasswordRequest {
  current_password: string;
  new_password: string;
}

export interface MessageResponse {
  message: string;
}

/* --------------------------------------------------------- organizations --- */

export interface Organization {
  id: string;
  name: string;
  slug: string;
  contact_email: string | null;
  is_active: boolean;
  created_at: string;
  updated_at: string;
}

export interface OrganizationSummary extends Organization {
  user_count: number;
  vehicle_count: number;
  active_trip_count: number;
}

export interface CreateOrganizationRequest {
  name: string;
  slug: string;
  contact_email?: string;
}

export interface UpdateOrganizationRequest {
  name?: string;
  contact_email?: string;
  is_active?: boolean;
}

/* ---------------------------------------------------------------- users --- */

export interface User {
  id: string;
  email: string;
  full_name: string;
  role: Role;
  organization_id: string | null;
  is_active: boolean;
  receives_alerts: boolean;
  last_login_at: string | null;
  created_at: string;
}

/**
 * Returned only from the create-user endpoint. `generated_password` is the one
 * and only time the plaintext exists anywhere on the client.
 */
export interface UserCreated extends User {
  generated_password: string | null;
}

export interface CreateUserRequest {
  email: string;
  full_name: string;
  role: Role;
  password?: string;
  receives_alerts?: boolean;
}

export interface UpdateUserRequest {
  full_name?: string;
  role?: Role;
  is_active?: boolean;
  receives_alerts?: boolean;
}

/* ------------------------------------------------------------- vehicles --- */

export interface VehiclePosition {
  latitude: number;
  longitude: number;
  recorded_at: string;
}

export interface Vehicle {
  id: string;
  organization_id: string;
  device_code: string;
  name: string;
  make: string | null;
  model: string | null;
  license_plate: string | null;
  is_active: boolean;
  created_at: string;
  presence: PresenceState;
  last_seen_at: string | null;
  seconds_since_seen: number | null;
  last_position: VehiclePosition | null;
  active_trip_id: string | null;
  telemetry_topic: string | null;
}

export interface FleetSnapshot {
  vehicles: Vehicle[];
  generated_at: string;
  offline_threshold_seconds: number;
}

export interface CreateVehicleRequest {
  device_code: string;
  name: string;
  make?: string;
  model?: string;
  license_plate?: string;
  organization_id?: string;
}

export interface UpdateVehicleRequest {
  name?: string;
  make?: string;
  model?: string;
  license_plate?: string;
  is_active?: boolean;
}

/* ---------------------------------------------------------------- trips --- */

export interface TripVehicleRef {
  id: string;
  device_code: string;
  name: string;
}

export interface TripRouteRef {
  id: string;
  name: string;
  point_count: number;
  total_length_meters: number;
}

export interface Trip {
  id: string;
  organization_id: string;
  vehicle_id: string;
  planned_route_id: string | null;
  status: TripStatus;
  started_at: string | null;
  ended_at: string | null;
  notes: string | null;
  created_at: string;
  telemetry_count: number;
  distance_meters: number;
  deviation_count: number;
  max_deviation_meters: number | null;
  duration_seconds: number | null;
  vehicle: TripVehicleRef | null;
  planned_route: TripRouteRef | null;
  /** True when the server matched an existing trip instead of creating one. */
  idempotent_replay: boolean;
}

export interface StartTripRequest {
  planned_route_id?: string;
  notes?: string;
}

export interface StopTripRequest {
  notes?: string;
}

export interface AssignRouteRequest {
  planned_route_id: string;
}

/* ------------------------------------------------------------ telemetry --- */

export interface TelemetryReading {
  id: number;
  trip_id: string;
  vehicle_id: string;
  latitude: number;
  longitude: number;
  temperature_c: number;
  humidity_pct: number;
  dew_point_c: number;
  elevation_m: number;
  route_distance_meters: number | null;
  recorded_at: string;
  ingested_at: string;
}

export interface TripTrackPoint {
  latitude: number;
  longitude: number;
  recorded_at: string;
  route_distance_meters: number | null;
}

export interface TripTrack {
  trip_id: string;
  points: TripTrackPoint[];
  point_count: number;
  downsampled: boolean;
}

/* --------------------------------------------------------------- routes --- */

export interface RouteCoordinate {
  latitude: number;
  longitude: number;
}

export interface RouteBoundingBox {
  min_lon: number;
  min_lat: number;
  max_lon: number;
  max_lat: number;
}

export interface Route {
  id: string;
  organization_id: string;
  name: string;
  description: string | null;
  source_filename: string | null;
  source_format: string;
  point_count: number;
  total_length_meters: number;
  bbox: RouteBoundingBox;
  created_by_user_id: string | null;
  created_at: string;
}

export interface RouteDetail extends Route {
  coordinates: RouteCoordinate[];
  coordinates_truncated: boolean;
}

export interface RouteUpload {
  route: Route;
  warnings: string[];
}

/* ----------------------------------------------------------- deviations --- */

export interface RouteDeviation {
  id: string;
  organization_id: string;
  trip_id: string;
  vehicle_id: string;
  planned_route_id: string | null;
  detected_at: string;
  resolved_at: string | null;
  threshold_meters: number;
  detected_distance_meters: number;
  max_distance_meters: number;
  detected_latitude: number;
  detected_longitude: number;
  is_open: boolean;
  duration_seconds: number | null;
}

/* --------------------------------------------------------------- alerts --- */

export interface Alert {
  id: string;
  organization_id: string;
  alert_type: AlertType;
  severity: AlertSeverity;
  title: string;
  message: string;
  vehicle_id: string | null;
  trip_id: string | null;
  route_deviation_id: string | null;
  context: Record<string, unknown>;
  delivery_status: DeliveryStatus;
  delivery_attempts: number;
  delivered_at: string | null;
  created_at: string;
}

/* ------------------------------------------------ websocket server->client --- */

export interface WsConnectedMessage {
  type: 'connected';
  organization_id: string | null;
  scope: 'organization' | 'all';
  server_time: string;
}

export interface WsTelemetryMessage {
  type: 'telemetry';
  organization_id: string;
  vehicle_id: string;
  trip_id: string;
  message_id: string;
  latitude: number;
  longitude: number;
  temperature_c: number;
  humidity_pct: number;
  dew_point_c: number;
  elevation_m: number;
  route_distance_meters: number | null;
  off_route: boolean;
  recorded_at: string;
}

export interface WsAlertMessage {
  type: 'alert';
  organization_id: string;
  alert_id: string;
  alert_type: AlertType;
  severity: AlertSeverity;
  title: string;
  message: string;
  vehicle_id: string | null;
  trip_id: string | null;
  created_at: string;
}

export interface WsTripMessage {
  type: 'trip';
  organization_id: string;
  trip_id: string;
  vehicle_id: string;
  status: TripStatus;
  occurred_at: string;
}

export interface WsPongMessage {
  type: 'pong';
  server_time: string;
}

export interface WsErrorMessage {
  type: 'error';
  code: string;
  message: string;
}

/** Discriminated on `type` -- switch on it and TS narrows each branch. */
export type WsServerMessage =
  | WsConnectedMessage
  | WsTelemetryMessage
  | WsAlertMessage
  | WsTripMessage
  | WsPongMessage
  | WsErrorMessage;

/** The only message the client is allowed to send. */
export interface WsPingMessage {
  type: 'ping';
}
