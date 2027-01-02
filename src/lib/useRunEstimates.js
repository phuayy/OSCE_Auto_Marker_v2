import { useEffect, useMemo, useRef, useState } from 'react';

import { apiJson } from './apiFetch.js';
import { coalesceAsync } from './coalesce.js';
import { estimateAllFinished, estimateRemaining } from './runEstimate.js';

export const RUN_ESTIMATES_ENDPOINT = '/api/sessions/run-estimates';
// How often the countdowns re-render while anything is in flight; the
// under-a-minute wording moves in 5 s steps, so this is as fine as it needs.
const TICK_MS = 5000;
// A floor under the refetch, which otherwise follows the dashboard's own
// index refreshes: a clip run writes its own row, which the dashboard's list
// of recordings does not show.
const REFETCH_FLOOR_MS = 30000;

/**
 * Finish estimates for the dashboard: `estimateFor(entry)` for one card (a
 * queued run's wait included), and `total` for everything in flight (clip
 * runs included).
 *
 * Refetches the estimate inputs whenever `refreshSignal` changes (the session
 * index after each refresh), coalesced, and on a floor while anything runs.
 * Non-fatal: with no answer the cards simply show no estimate.
 */
export function useRunEstimates(refreshSignal, enabled = true) {
  const [model, setModel] = useState(null);
  const [now, setNow] = useState(() => Date.now());
  const fetchRef = useRef(null);
  if (fetchRef.current === null) {
    fetchRef.current = coalesceAsync(async () => {
      try {
        const body = await apiJson(RUN_ESTIMATES_ENDPOINT, { fallbackMessage: 'Failed to load run estimates.' });
        setModel(body && typeof body === 'object' ? body : null);
        setNow(Date.now());
      } catch {
        // No estimate is a fine answer; the gauge still says how far a run is.
      }
    });
  }

  useEffect(() => {
    if (enabled) fetchRef.current();
  }, [refreshSignal, enabled]);

  const busy = enabled && Array.isArray(model?.inFlight) && model.inFlight.length > 0;
  useEffect(() => {
    if (!busy) return undefined;
    const tick = window.setInterval(() => setNow(Date.now()), TICK_MS);
    const refetch = window.setInterval(() => {
      if (typeof document === 'undefined' || document.visibilityState !== 'hidden') fetchRef.current();
    }, REFETCH_FLOOR_MS);
    return () => {
      window.clearInterval(tick);
      window.clearInterval(refetch);
    };
  }, [busy]);

  const total = useMemo(
    () => (busy ? estimateAllFinished(model.inFlight, model, now) : null),
    [busy, model, now],
  );

  return {
    now,
    total,
    // A run the queue schedule placed finishes when its slot reaches it (a
    // queued run waits for the ones ahead); any other is its own time left.
    estimateFor: (entry) => {
      if (!model) return null;
      const scheduled = total?.finishes?.get(String(entry?.id));
      const own = estimateRemaining(entry, model, now);
      return scheduled === undefined || !own ? own : { ...own, seconds: scheduled };
    },
  };
}
