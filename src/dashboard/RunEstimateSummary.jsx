import React from 'react';
import { Clock3 } from 'lucide-react';

import { formatEstimate, formatFinishClock } from '@/lib/runEstimate';

// The one line above the Saved sessions list while anything runs: when all of
// it (clip runs included) should be done. `total` is estimateAllFinished's.
export function RunEstimateSummary({ total, now }) {
  if (!total || total.seconds === null) return null;
  const runs = total.counted + total.unknown;
  const noun = runs === 1 ? 'task' : 'tasks';
  return (
    <div role="status" className="flex items-start gap-2 rounded-xl border border-cyan-200 bg-cyan-50 p-3 text-xs text-cyan-900">
      <Clock3 className="mt-0.5 h-3.5 w-3.5 shrink-0" aria-hidden="true" />
      <span>
        {runs} {noun} in progress or queued · all done {formatEstimate(total.seconds)}
        {total.seconds >= 60 ? ` (around ${formatFinishClock(total.seconds, now)})` : ''}
        {total.unknown > 0 ? ` · ${total.unknown} not yet estimated` : ''}
      </span>
    </div>
  );
}
