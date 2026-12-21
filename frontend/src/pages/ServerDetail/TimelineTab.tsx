// Timeline tab — everything Lectern recorded for one server: lifecycle,
// backups, schedule runs, player joins and leaves, changes made in Lectern,
// and console commands typed by hand.
//
// Data flow:
//   * One effect per (server, selected categories, retry) fetches the newest
//     page, then polls it 10 s after each response (never two polls in
//     flight, so an older response cannot land after a newer one). Each poll
//     goes through applyNewestPage in a functional update, so older pages
//     loaded with "Load older" stay and a row the backend replaced (a merged
//     file-change burst) disappears. A full page that does not reach the rows
//     shown (more than a page arrived between two polls) replaces them and
//     offers "Load older" again, so the events in between stay reachable.
//   * The category filter is applied by the backend (`category=` parameters);
//     nothing is filtered in the browser. Changing it resets the list to
//     Loading…, and a late response of the previous filter is ignored: the
//     filter handler, every effect run and the cleanup bump `generation`, and
//     every response (first page, poll, "Load older") is applied only while
//     the generation it started under is still the current one.
//   * Whether "Load older" is offered is derived from the pages: a page
//     shorter than PAGE means the oldest kept event has been reached, until a
//     newest page that does not reach the rows shown replaces them.
//
// Messages are rendered as React text only; a row opens in place to show the
// whole message and the full date.

import { useEffect, useId, useRef, useState } from "react";
import { errorMessage } from "../../api/client";
import { EventCategory, getServerEvents, ServerEvent } from "../../api/events";
import { useToast } from "../../components/Toasts";
import { parseUtc, timeAgo, utcDateTime } from "../../lib/format";
import {
  applyNewestPage,
  applyOlderPage,
  CATEGORIES,
  describeKind,
  LoadedRows,
  lowestId,
  messageLine,
  PAGE,
} from "../../lib/timeline";

const POLL_MS = 10_000;

type ListState =
  | { phase: "loading"; retrying: boolean }
  | { phase: "error"; message: string }
  | (LoadedRows & {
      phase: "ready";
      olderBusy: boolean;
      /** Last poll failed; the rows shown are those loaded earlier. */
      refreshError: string | null;
    });

const SECONDARY_BUTTON =
  "rounded-sm bg-slate-800 px-3 py-1.5 text-sm hover:bg-slate-700 disabled:opacity-50";

export default function TimelineTab({
  serverId,
  isProxy,
}: {
  serverId: string;
  isProxy: boolean;
}) {
  const toast = useToast();
  const baseId = useId();
  // Selected categories, in CATEGORIES order; empty = every category.
  const [selected, setSelected] = useState<EventCategory[]>([]);
  const [list, setList] = useState<ListState>({ phase: "loading", retrying: false });
  const [attempt, setAttempt] = useState(0);
  const [expanded, setExpanded] = useState<ReadonlySet<number>>(() => new Set());
  // Bumped by every run of the loading effect, its cleanup, a filter change
  // and a retry: a response is applied only while its generation is current.
  const generation = useRef(0);

  // No player events are recorded on a proxy, so no Players chip there.
  const available = isProxy ? CATEGORIES.filter((c) => c.key !== "players") : CATEGORIES;

  useEffect(() => {
    generation.current += 1;
    const gen = generation.current;
    // False once this run is cleaned up or a filter change or retry started
    // another one (handlers bump `generation` before React re-runs this).
    const current = () => generation.current === gen;
    let timer: number | undefined;
    const query = { limit: PAGE, categories: selected };

    const poll = async () => {
      try {
        const page = await getServerEvents(serverId, query);
        if (!current()) return;
        setList((prev) =>
          prev.phase === "ready"
            ? { ...prev, ...applyNewestPage(prev, page, PAGE), refreshError: null }
            : prev,
        );
      } catch (e) {
        if (!current()) return;
        const message = errorMessage(e);
        setList((prev) => (prev.phase === "ready" ? { ...prev, refreshError: message } : prev));
      }
    };

    // The next poll is armed only once the previous one settled (poll never
    // rejects), so a slow backend never has two polls racing.
    const schedule = () => {
      timer = window.setTimeout(() => {
        poll().then(() => {
          if (current()) schedule();
        });
      }, POLL_MS);
    };

    getServerEvents(serverId, query).then(
      (page) => {
        if (!current()) return;
        setList({
          phase: "ready",
          rows: page,
          end: page.length < PAGE,
          olderBusy: false,
          refreshError: null,
        });
        schedule();
      },
      (e: unknown) => {
        if (current()) setList({ phase: "error", message: errorMessage(e) });
      },
    );

    return () => {
      generation.current += 1;
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [serverId, selected, attempt]);

  function changeFilter(next: EventCategory[]) {
    generation.current += 1;
    setSelected(next);
    setList({ phase: "loading", retrying: false });
    setExpanded(new Set());
  }

  function toggleCategory(key: EventCategory) {
    const has = selected.includes(key);
    changeFilter(
      available.map((c) => c.key).filter((k) => (k === key ? !has : selected.includes(k))),
    );
  }

  function retry() {
    generation.current += 1;
    setList({ phase: "loading", retrying: true });
    setAttempt((n) => n + 1);
  }

  function toggleRow(id: number) {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  async function loadOlder() {
    if (list.phase !== "ready" || list.olderBusy) return;
    const beforeId = lowestId(list.rows);
    if (beforeId === null) return;
    const gen = generation.current;
    setList((prev) => (prev.phase === "ready" ? { ...prev, olderBusy: true } : prev));
    try {
      const page = await getServerEvents(serverId, {
        limit: PAGE,
        beforeId,
        categories: selected,
      });
      if (generation.current !== gen) return;
      setList((prev) =>
        prev.phase === "ready"
          ? { ...prev, ...applyOlderPage(prev, beforeId, page, PAGE), olderBusy: false }
          : prev,
      );
    } catch (e) {
      if (generation.current !== gen) return;
      toast.error(errorMessage(e));
      setList((prev) => (prev.phase === "ready" ? { ...prev, olderBusy: false } : prev));
    }
  }

  const filtered = selected.length > 0;

  return (
    <section aria-label="Timeline events" className="rounded-lg border border-slate-800">
      <div className="rounded-t-lg border-b border-slate-800 bg-slate-950/50 px-4 py-3">
        <fieldset className="flex min-w-0 flex-wrap items-center gap-1.5">
          <legend className="sr-only">Filter by category</legend>
          {available.map((c) => {
            const checked = selected.includes(c.key);
            return (
              <label
                key={c.key}
                className={
                  "relative inline-flex cursor-pointer items-center gap-1.5 rounded-full px-2 py-0.5 text-xs " +
                  "has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-emerald-500 " +
                  (checked
                    ? "bg-emerald-600 font-medium text-slate-900"
                    : "bg-slate-800 text-slate-400 hover:text-slate-200")
                }
              >
                <input
                  type="checkbox"
                  className="sr-only"
                  checked={checked}
                  onChange={() => toggleCategory(c.key)}
                />
                {checked ? (
                  <span aria-hidden className="w-2 text-center leading-none">
                    ✓
                  </span>
                ) : (
                  <span aria-hidden className={`h-2 w-2 rounded-full ${c.dot}`} />
                )}
                {c.label}
              </label>
            );
          })}
          {filtered ? (
            <button
              type="button"
              onClick={() => changeFilter([])}
              className="ml-1 text-xs text-slate-400 hover:text-slate-200"
            >
              Clear filter
            </button>
          ) : (
            <span className="ml-1 text-xs text-slate-500">All categories</span>
          )}
        </fieldset>
      </div>

      {list.phase === "loading" && (
        <div className="space-y-2 p-4">
          <p className="text-sm text-slate-500">Loading…</p>
          {list.retrying && (
            <button type="button" disabled aria-busy="true" className={SECONDARY_BUTTON}>
              Retry
            </button>
          )}
        </div>
      )}

      {list.phase === "error" && (
        <div className="space-y-2 p-4">
          <p className="text-sm text-red-400">Could not load the timeline: {list.message}</p>
          <button type="button" onClick={retry} className={SECONDARY_BUTTON}>
            Retry
          </button>
        </div>
      )}

      {list.phase === "ready" && list.refreshError !== null && (
        <p role="status" className="px-4 pt-3 text-xs text-amber-400">
          Could not refresh: {list.refreshError}. Showing the events loaded earlier.
        </p>
      )}

      {list.phase === "ready" && list.rows.length === 0 && (
        <p className="p-4 text-sm text-slate-500">
          {filtered ? "No events in the selected categories." : "Nothing recorded yet."}
        </p>
      )}

      {list.phase === "ready" && list.rows.length > 0 && (
        <>
          <ul className="divide-y divide-slate-800/60">
            {list.rows.map((e) => (
              <EventRow
                key={e.id}
                event={e}
                open={expanded.has(e.id)}
                detailId={`${baseId}-event-${e.id}`}
                onToggle={() => toggleRow(e.id)}
              />
            ))}
          </ul>
          <div className="flex flex-wrap items-center gap-2 border-t border-slate-800/60 px-4 py-3">
            {list.end ? (
              <p className="text-xs text-slate-500">
                No older events. Older events are deleted after the period set in Settings →
                Timeline.
              </p>
            ) : (
              <>
                <button
                  type="button"
                  onClick={loadOlder}
                  disabled={list.olderBusy}
                  aria-busy={list.olderBusy}
                  className={SECONDARY_BUTTON}
                >
                  Load older
                </button>
                {list.olderBusy && <span className="text-xs text-slate-500">Loading…</span>}
              </>
            )}
          </div>
        </>
      )}
    </section>
  );
}

function EventRow({
  event: e,
  open,
  detailId,
  onToggle,
}: {
  event: ServerEvent;
  open: boolean;
  detailId: string;
  onToggle: () => void;
}) {
  const kind = describeKind(e.kind, e.category);
  const full = parseUtc(e.created_at).toLocaleString();
  return (
    <li className="px-4 py-2 text-sm">
      <button
        type="button"
        aria-expanded={open}
        aria-controls={open ? detailId : undefined}
        onClick={onToggle}
        className="grid w-full min-w-0 grid-cols-[auto_minmax(0,1fr)_auto] items-baseline gap-x-2 text-left"
      >
        <span className="flex shrink-0 items-baseline gap-2">
          <span aria-hidden className={`h-2 w-2 shrink-0 self-center rounded-full ${kind.dot}`} />
          <span className="text-slate-200">{kind.label}</span>
        </span>
        <span className="min-w-0 truncate text-xs text-slate-500">{messageLine(e.message)}</span>
        <span className="flex shrink-0 items-baseline gap-2">
          {e.touches_files === true && (
            <span
              title="Changed files in the server directory"
              className="rounded-sm border border-slate-700 px-1.5 text-[11px] text-slate-400"
            >
              files
            </span>
          )}
          <time
            dateTime={utcDateTime(e.created_at)}
            title={full}
            className="text-xs tabular-nums text-slate-500"
          >
            {timeAgo(e.created_at)}
          </time>
          <span aria-hidden className="text-xs text-slate-500">
            {open ? "▾" : "▸"}
          </span>
        </span>
      </button>
      {open && (
        <div
          id={detailId}
          className="mt-1 max-h-64 space-y-1 overflow-y-auto rounded-sm bg-slate-950/50 p-2 text-xs"
        >
          <p className="text-slate-500">{full}</p>
          {e.message !== "" && (
            <p className="whitespace-pre-wrap wrap-anywhere text-slate-300">{e.message}</p>
          )}
        </div>
      )}
    </li>
  );
}
