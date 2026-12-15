import React from 'react';
import { Info } from 'lucide-react';
import { describeStitch } from '@/lib/stitchSummary';

// One quiet line under the source strip for a video the server joined from
// several uploads: how it was joined, and (disclosed) where each recording
// starts in the result plus why a re-encode was needed. Renders nothing for a
// session that was not joined.
export default function JoinedRecordingsNote({ stitch }) {
  const summary = describeStitch(stitch);
  if (!summary) return null;
  return (
    <details className="mt-3 text-sm text-slate-600">
      <summary className="flex cursor-pointer items-center gap-1.5 rounded text-slate-600 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2">
        <Info className="h-4 w-4 shrink-0 text-slate-400" aria-hidden="true" />
        <span>{summary.headline}</span>
      </summary>
      <div className="mt-2 space-y-2 pl-6">
        {summary.detail.length > 0 ? (
          <ul className="list-disc space-y-0.5 pl-4 text-xs text-slate-500">
            {summary.detail.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        ) : null}
        {summary.parts.length > 0 ? (
          <ol className="space-y-0.5 text-xs text-slate-700">
            {summary.parts.map((part, index) => (
              <li key={`${index}-${part.name}`} className="flex gap-2">
                <span className="w-5 text-right text-slate-500">{index + 1}.</span>
                <span className="max-w-[20rem] truncate" title={part.name}>
                  {part.name}
                </span>
                <span className="text-slate-500">starts at {part.startsAt}</span>
              </li>
            ))}
          </ol>
        ) : null}
      </div>
    </details>
  );
}
