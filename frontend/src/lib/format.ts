/** Byte count → human string ("512 B", "3 KB", "1.2 MB", "4.7 GB"). */
export function formatBytes(bytes: number): string {
  if (bytes >= 1 << 30) return `${(bytes / (1 << 30)).toFixed(1)} GB`;
  if (bytes >= 1 << 20) return `${(bytes / (1 << 20)).toFixed(1)} MB`;
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${bytes} B`;
}

/**
 * Parse a backend timestamp as UTC. Depending on the SQLAlchemy/pydantic
 * versions installed, `created_at` arrives either naive
 * ("2026-10-16T16:30:41.768635") or with a zone suffix ("…Z" / "…+00:00").
 * Appending "Z" to the latter would make an invalid date, so only add it
 * when no zone is present.
 */
export function parseUtc(iso: string): Date {
  return new Date(/(?:Z|[+-]\d{2}:?\d{2})$/i.test(iso) ? iso : iso + "Z");
}

/**
 * Backend timestamp → the UTC instant as a full ISO string with its zone
 * ("2026-12-18T12:00:00.000Z"), for a `<time dateTime>` attribute: a naive
 * value there would read as a floating local time. A value that does not
 * parse is returned unchanged rather than throwing during render.
 */
export function utcDateTime(iso: string): string {
  const d = parseUtc(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toISOString();
}

/**
 * Backend timestamp → short relative time ("just now", "5m ago", "3h ago",
 * "2d ago"), or the local date once it is a week old. `now` is for tests.
 */
export function timeAgo(iso: string, now: number = Date.now()): string {
  const then = parseUtc(iso);
  const mins = Math.round((now - then.getTime()) / 60000);
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  if (mins < 60 * 24) return `${Math.round(mins / 60)}h ago`;
  if (mins < 60 * 24 * 7) return `${Math.round(mins / (60 * 24))}d ago`;
  return then.toLocaleDateString();
}
