import React, { useState } from 'react';
import { UploadCloud } from 'lucide-react';

const carriesFiles = (event) => Boolean(event.dataTransfer?.types?.includes('Files'));

/**
 * The dashed "choose or drop" target every upload picker shares: a click
 * opens the file dialog (`onPick`), a drop hands the dropped files to
 * `onFiles`. What a file must be is judged by the caller's own checks, as it
 * is for a picked one: a drop does not pass through an input's `accept`.
 * A drag that carries no file (selected text, a card being sorted) is not one
 * this zone can take, so it neither lights up nor accepts it.
 */
export function FileDropZone({ label, onPick, onFiles, disabled = false, className = '', children }) {
  const [dragging, setDragging] = useState(false);

  return (
    <button
      type="button"
      disabled={disabled}
      onClick={onPick}
      onDragOver={(event) => {
        if (!carriesFiles(event)) return;
        event.preventDefault();
        if (!disabled) setDragging(true);
      }}
      onDragLeave={(event) => {
        // Moving over the icon or the text inside fires a leave on the zone.
        if (!event.currentTarget.contains(event.relatedTarget)) setDragging(false);
      }}
      onDrop={(event) => {
        if (!carriesFiles(event)) return;
        event.preventDefault();
        setDragging(false);
        const files = Array.from(event.dataTransfer?.files || []);
        if (!disabled && files.length > 0) onFiles(files);
      }}
      aria-label={label}
      className={`flex min-h-28 w-full flex-col items-center justify-center gap-2 rounded-xl border-2 border-dashed text-slate-600 transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-cyan-500 focus-visible:ring-offset-2 disabled:opacity-60 ${
        dragging ? 'border-cyan-500 bg-cyan-50' : 'border-slate-300 bg-white hover:border-cyan-500 hover:bg-cyan-50'
      } ${className}`}
    >
      <UploadCloud className="h-6 w-6" aria-hidden="true" />
      {children}
    </button>
  );
}
