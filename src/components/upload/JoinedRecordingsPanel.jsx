import React, { useRef, useState } from 'react';
import { ArrowLeft, ArrowRight, GripVertical, UploadCloud, X } from 'lucide-react';

import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { formatRuntime } from '@/lib/format';
import { maxStitchParts } from '@/lib/joinedRecordings';
import { formatFileSize } from '@/lib/uploadPreview';

function PartCard({ item, index, count, info, locked, dragging, onMove, onRemove, onDragStart, onDragEnd, onDropOn }) {
  const name = item.file.name;
  return (
    <li
      draggable={!locked}
      onDragStart={(event) => {
        // Not a file drag: the drop zone above ignores it, and Firefox will not
        // start a drag that carries no data.
        event.dataTransfer?.setData('text/plain', item.id);
        onDragStart(index);
      }}
      onDragEnd={onDragEnd}
      onDragOver={(event) => event.preventDefault()}
      onDrop={(event) => {
        event.preventDefault();
        onDropOn(index);
      }}
      className={`flex w-44 shrink-0 flex-col gap-2 rounded-xl border bg-white p-3 ${
        dragging ? 'border-cyan-500 opacity-60' : 'border-slate-200'
      }`}
    >
      <div className="flex items-center justify-between gap-2">
        <Badge variant="info" aria-label={`Position ${index + 1}`}>{index + 1}</Badge>
        <GripVertical className="h-4 w-4 text-slate-400" aria-hidden="true" />
        <Button
          variant="ghost"
          size="icon-sm"
          disabled={locked}
          onClick={() => onRemove(item.id)}
          aria-label={`Remove ${name}`}
        >
          <X className="h-4 w-4" aria-hidden="true" />
        </Button>
      </div>
      <div className="min-w-0">
        <div className="truncate text-sm font-medium text-slate-800" title={name}>{name}</div>
        <div className="text-xs text-slate-500">
          {formatFileSize(item.file.size)}
          {Number.isFinite(info?.durationSeconds) ? ` · ${formatRuntime(info.durationSeconds)}` : ''}
        </div>
      </div>
      <div className="mt-auto flex justify-between">
        <Button
          variant="outline"
          size="icon-sm"
          disabled={locked || index === 0}
          onClick={() => onMove(index, index - 1)}
          aria-label={`Move ${name} left`}
        >
          <ArrowLeft className="h-4 w-4" aria-hidden="true" />
        </Button>
        <Button
          variant="outline"
          size="icon-sm"
          disabled={locked || index === count - 1}
          onClick={() => onMove(index, index + 1)}
          aria-label={`Move ${name} right`}
        >
          <ArrowRight className="h-4 w-4" aria-hidden="true" />
        </Button>
      </div>
    </li>
  );
}

/**
 * The recordings of one session, in the order they are joined: a drop zone and
 * a row of cards the user sorts by dragging or with the arrow buttons. All
 * state lives in `joined` (lib/useJoinedRecordings.js), owned by the
 * dashboard so the list outlives the confirm dialog.
 */
export function JoinedRecordingsPanel({ joined, locked = false }) {
  const inputRef = useRef(null);
  const [dropActive, setDropActive] = useState(false);
  const [dragIndex, setDragIndex] = useState(null);
  const [announcement, setAnnouncement] = useState('');
  const { items, infos, rejected, summary, differences, limits } = joined;
  const accept = (limits?.videoExtensions || []).join(',');

  const move = (from, to) => {
    if (from === to || locked) return;
    joined.move(from, to);
    setAnnouncement(`Moved ${items[from].file.name} to position ${to + 1} of ${items.length}.`);
  };
  const pick = (fileList) => joined.addFiles(Array.from(fileList || []));

  return (
    <div className="space-y-3">
      <div
        onDragOver={(event) => {
          // Only a drag of files lights the zone; a card being sorted is not one.
          if (!event.dataTransfer?.types?.includes('Files')) return;
          event.preventDefault();
          setDropActive(true);
        }}
        onDragLeave={(event) => {
          // Moving over the icon, text or button inside fires a leave on the zone.
          if (!event.currentTarget.contains(event.relatedTarget)) setDropActive(false);
        }}
        onDrop={(event) => {
          if (!event.dataTransfer?.types?.includes('Files')) return;
          event.preventDefault();
          setDropActive(false);
          if (!locked) pick(event.dataTransfer.files);
        }}
        className={`flex min-h-24 flex-col items-center justify-center gap-2 rounded-xl border-2 border-dashed bg-white p-3 text-slate-600 transition ${
          dropActive ? 'border-cyan-500 bg-cyan-50' : 'border-slate-300'
        }`}
      >
        <UploadCloud className="h-6 w-6" aria-hidden="true" />
        <span className="text-sm font-medium">Drop the parts of one recording here</span>
        <Button variant="outline" size="sm" disabled={locked} onClick={() => inputRef.current?.click()}>
          Choose recordings
        </Button>
        <span className="text-xs text-slate-500">
          Two to {maxStitchParts(limits)} files. Several new files are put in file-name order; drag the cards to change it.
        </span>
      </div>
      <input
        ref={inputRef}
        type="file"
        multiple
        className="hidden"
        accept={accept}
        onChange={(event) => {
          pick(event.target.files);
          event.target.value = '';
        }}
      />

      {rejected.length > 0 ? (
        <div role="alert" className="rounded-xl border border-amber-300 bg-amber-50 p-3 text-sm text-amber-800">
          <p className="font-medium">{rejected.length} file{rejected.length === 1 ? ' was' : 's were'} left out:</p>
          <ul className="mt-1 list-disc pl-5 text-xs">
            {rejected.map((entry, index) => (
              <li key={`${entry.name}-${index}`}>{entry.name} — {entry.reason}</li>
            ))}
          </ul>
        </div>
      ) : null}

      {items.length > 0 ? (
        <>
          <ol className="flex gap-3 overflow-x-auto pb-2" aria-label="Recordings in joining order, first to last">
            {items.map((item, index) => (
              <PartCard
                key={item.id}
                item={item}
                index={index}
                count={items.length}
                info={infos[item.id]}
                locked={locked}
                dragging={dragIndex === index}
                onMove={move}
                onRemove={joined.remove}
                onDragStart={setDragIndex}
                onDragEnd={() => setDragIndex(null)}
                onDropOn={(to) => {
                  if (dragIndex !== null) move(dragIndex, to);
                  setDragIndex(null);
                }}
              />
            ))}
          </ol>
          <p className="text-sm text-slate-600">
            {summary.count} recording{summary.count === 1 ? '' : 's'} · {formatFileSize(summary.totalBytes)}
            {summary.durationLabel ? ` · ${summary.durationLabel} in total` : ''}
          </p>
          {differences ? (
            <p className="rounded-xl border border-amber-300 bg-amber-50 p-3 text-xs text-amber-800">{differences}</p>
          ) : null}
        </>
      ) : null}
      <p className="sr-only" role="status">{announcement}</p>
    </div>
  );
}
