import React from 'react';
import { versionOptionLabel } from '@/lib/communicationRubricChoice';

/**
 * The one communication-rubric version picker, shared by the upload form, the
 * workspace dialog and the Re-score dialog. `emptyLabel` adds a first option
 * with the value '' ("no version named"), which Re-score uses to mean "keep
 * each session's pin".
 */
export default function CommunicationRubricVersionSelect({ value, onChange, versions, isLoading, disabled, id, emptyLabel }) {
  const empty = !isLoading && versions.length === 0;
  return (
    <select
      id={id}
      value={value || ''}
      onChange={(event) => onChange(event.target.value)}
      disabled={disabled || isLoading || empty}
      className="mt-1 w-full rounded-lg border border-slate-300 bg-white px-3 py-2 text-sm text-slate-800 outline-none focus:border-cyan-500 focus:ring-2 focus:ring-cyan-100 disabled:opacity-60"
    >
      {isLoading ? <option value="">Loading versions…</option> : null}
      {!isLoading && emptyLabel ? <option value="">{emptyLabel}</option> : null}
      {empty && !emptyLabel ? <option value="">Latest version (list unavailable)</option> : null}
      {versions.map((version) => (
        <option key={version.id} value={version.id}>
          {versionOptionLabel(version)}
        </option>
      ))}
    </select>
  );
}
