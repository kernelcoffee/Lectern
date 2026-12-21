// Dashboard "Recent events" panel: the cross-server feed of the events that
// matter at a glance (starts/stops, crashes and auto-restarts, backup results,
// failed schedules, mod updates), so a 3am crash is still visible in the
// morning. The backend returns only those kinds; the full per-server story is
// the server page's Timeline tab (pages/ServerDetail/TimelineTab.tsx).
// Polls every 10 s; a failed poll keeps the list shown and says so.

import { useEffect, useState } from "react";
import { errorMessage } from "../api/client";
import { getRecentEvents, ServerEventWithName } from "../api/events";
import { parseUtc, timeAgo } from "../lib/format";
import { describeKind } from "../lib/timeline";

const POLL_MS = 10000;

export default function EventsPanel() {
  const [events, setEvents] = useState<ServerEventWithName[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let live = true;
    const tick = async () => {
      try {
        const rows = await getRecentEvents();
        if (!live) return;
        setEvents(rows);
        setError(null);
      } catch (e) {
        if (live) setError(errorMessage(e));
      }
    };
    tick();
    const id = setInterval(tick, POLL_MS);
    return () => {
      live = false;
      clearInterval(id);
    };
  }, []);

  return (
    <section className="rounded-lg border border-slate-800 overflow-hidden">
      <div className="border-b border-slate-800 bg-slate-950/50 px-4 py-3">
        <h3 className="text-sm font-medium text-slate-300">Recent events</h3>
      </div>

      {events === null ? (
        error !== null ? (
          <p className="p-4 text-sm text-red-400">Could not load recent events: {error}</p>
        ) : (
          <p className="p-4 text-sm text-slate-500">Loading…</p>
        )
      ) : (
        <>
          {error !== null && (
            <p role="status" className="px-4 pt-3 text-xs text-amber-400">
              Could not refresh: {error}. Showing the events loaded earlier.
            </p>
          )}
          {events.length === 0 ? (
            <p className="p-4 text-sm text-slate-500">
              Nothing yet — starts, stops, crashes, and backup results will show up
              here.
            </p>
          ) : (
            <ul className="divide-y divide-slate-800/60">
              {events.map((e) => {
                const kind = describeKind(e.kind, e.category);
                return (
                  <li
                    key={e.id}
                    className="flex items-baseline gap-2 px-4 py-2 text-sm"
                  >
                    <span
                      className={`h-2 w-2 shrink-0 self-center rounded-full ${kind.dot}`}
                    />
                    <span className="shrink-0 text-slate-400">{e.server_name}</span>
                    <span className="text-slate-200">{kind.label}</span>
                    {e.message && (
                      <span className="min-w-0 flex-1 truncate text-xs text-slate-500">
                        {e.message}
                      </span>
                    )}
                    <span
                      className="ml-auto shrink-0 text-xs text-slate-500"
                      title={parseUtc(e.created_at).toLocaleString()}
                    >
                      {timeAgo(e.created_at)}
                    </span>
                  </li>
                );
              })}
            </ul>
          )}
        </>
      )}
    </section>
  );
}
