// The amber "Check these marks" box over a score sheet whose scorer had to
// fill in, or drop, something the AI did not answer (lib/sheetWarnings.js).
import React from 'react';

export default function SheetWarningsNote({ notes, className = '' }) {
  if (!notes?.length) return null;
  return (
    <div role="note" className={`rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-700 ${className}`}>
      <p className="font-semibold">Check these marks</p>
      <ul className="mt-1 list-disc space-y-1 pl-5">
        {notes.map((note) => (
          <li key={note} className="break-words">
            {note}
          </li>
        ))}
      </ul>
    </div>
  );
}
