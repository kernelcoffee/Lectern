import { apiGet } from "./client";

/** The six timeline categories the backend files every event under. */
export type EventCategory =
  | "lifecycle"
  | "backups"
  | "schedules"
  | "players"
  | "changes"
  | "console";

export interface ServerEvent {
  id: number;
  server_id: string;
  created_at: string; // UTC, possibly without a zone suffix: parse with parseUtc
  /** Open string: a kind this build does not know is shown under its category. */
  kind: string;
  /** Display text composed by the backend; never parsed, may be "". */
  message: string;
  category: EventCategory;
  /** True or false on changes written by this version; null when unknown. */
  touches_files: boolean | null;
}

export interface ServerEventWithName extends ServerEvent {
  server_name: string;
}

export interface ServerEventsQuery {
  /** Page size; the backend clamps it to 1..300 (default 50). */
  limit?: number;
  /** Only events with an id below this one (the next older page). */
  beforeId?: number;
  /** Only these categories; absent or empty means every category. */
  categories?: readonly EventCategory[];
}

/** URL of one page of a server's timeline: one `category=` per category. */
export function serverEventsUrl(serverId: string, query: ServerEventsQuery = {}): string {
  const params = new URLSearchParams();
  if (query.limit !== undefined) params.set("limit", String(query.limit));
  if (query.beforeId !== undefined) params.set("before_id", String(query.beforeId));
  for (const category of query.categories ?? []) params.append("category", category);
  const search = params.toString();
  return `/api/servers/${encodeURIComponent(serverId)}/events${search ? `?${search}` : ""}`;
}

export const getServerEvents = (serverId: string, query: ServerEventsQuery = {}) =>
  apiGet<ServerEvent[]>(serverEventsUrl(serverId, query));

export const getRecentEvents = (limit = 30) =>
  apiGet<ServerEventWithName[]>(`/api/events?limit=${limit}`);
