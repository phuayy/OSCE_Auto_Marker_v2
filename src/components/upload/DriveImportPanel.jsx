import React, { useState } from 'react';
import { HardDrive, Link2 } from 'lucide-react';

import { Button } from '@/components/ui/button';
import { apiJson } from '@/lib/apiFetch';
import { driveTokenSource, openDrivePicker } from '@/lib/googleAuth';
import { DRIVE_KIND, driveUploadFile, parseDriveReference, resolveDriveReferences } from '@/lib/googleDrive';
import { formatFileSize } from '@/lib/uploadPreview';

/**
 * "Import from Google Drive": paste a link to a recording or a folder, or
 * browse Drive in Google's own picker. The chosen recordings are handed to
 * `onChoose` as upload files; the server then fetches each from Drive itself,
 * so the user's own connection never carries the video.
 *
 * `multiple` (the batch list) lets several be chosen at once; otherwise
 * choosing one replaces the form's recording.
 */
export function DriveImportPanel({ config, multiple = false, disabled = false, onChoose }) {
  const [link, setLink] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [result, setResult] = useState(null);
  const [selected, setSelected] = useState(() => new Set());

  const tokens = driveTokenSource(config);

  async function run(work) {
    setBusy(true);
    setError('');
    try {
      await work();
    } catch (failure) {
      setError(failure?.message || 'Google Drive could not be reached.');
    } finally {
      setBusy(false);
    }
  }

  function show(next) {
    setResult(next);
    setSelected(new Set(multiple ? next.importable.map((item) => item.driveFileId) : []));
    if (!next.importable.length) {
      setError(next.skipped.length ? 'Nothing there can be imported as a recording.' : 'No recordings found there.');
    }
  }

  const find = () =>
    run(async () => {
      const reference = parseDriveReference(link);
      if (!reference) throw new Error('That is not a Google Drive link to a file or folder.');
      const accessToken = await tokens.getAccessToken();
      show(await resolveDriveReferences({ apiJson, references: [link.trim()], accessToken }));
    });

  const browse = () =>
    run(async () => {
      const accessToken = await tokens.getAccessToken();
      const pasted = parseDriveReference(link);
      const parentId = pasted?.kind === DRIVE_KIND.FOLDER ? pasted.id : null;
      const ids = await openDrivePicker({ config, accessToken, parentId });
      if (!ids.length) return;
      show(await resolveDriveReferences({ apiJson, references: ids, accessToken }));
    });

  function choose(items) {
    if (!items.length) return;
    onChoose(items.map((item) => driveUploadFile(item, tokens.getAccessToken)));
    if (multiple) {
      setResult(null);
      setLink('');
    }
  }

  function toggle(id) {
    setSelected((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  const locked = disabled || busy;

  return (
    <section aria-labelledby="drive-import-heading" className="space-y-3 rounded-xl border border-slate-200 bg-slate-50 p-4">
      <div className="flex items-center gap-2">
        <HardDrive className="h-4 w-4 text-slate-400" aria-hidden="true" />
        <h3 id="drive-import-heading" className="text-sm font-semibold text-slate-800">
          Or import from Google Drive
        </h3>
      </div>
      <p className="text-xs text-slate-500">
        The server downloads the video from Drive directly, so it does not go through this computer's connection.
      </p>
      <form
        className="flex flex-wrap items-center gap-2"
        onSubmit={(event) => {
          event.preventDefault();
          if (!locked) find();
        }}
      >
        <label htmlFor="drive-link" className="sr-only">Google Drive link to a recording or a folder</label>
        <input
          id="drive-link"
          type="url"
          value={link}
          onChange={(event) => setLink(event.target.value)}
          disabled={locked}
          placeholder="Paste a Drive link to a recording or a folder"
          className="min-w-0 flex-1 rounded-lg border border-slate-300 bg-white px-3 py-1.5 text-sm text-slate-800 outline-none focus:border-cyan-500 focus:ring-2 focus:ring-cyan-100 disabled:bg-slate-50"
        />
        <Button type="submit" variant="outline" size="sm" className="gap-1" disabled={locked || !link.trim()}>
          <Link2 className="h-4 w-4" aria-hidden="true" />
          Find
        </Button>
        {config.pickerApiKey ? (
          <Button type="button" variant="outline" size="sm" onClick={browse} disabled={locked}>
            Browse Drive
          </Button>
        ) : null}
      </form>

      {busy ? <p className="text-xs text-slate-500" role="status">Asking Google Drive…</p> : null}
      {error ? <p className="text-xs text-rose-700" role="alert">{error}</p> : null}

      {result && result.importable.length > 0 ? (
        <div className="space-y-2">
          {result.folder ? (
            <p className="text-xs text-slate-600">
              In <span className="font-medium">{result.folder.name}</span>:
            </p>
          ) : null}
          <ul className="max-h-56 space-y-1 overflow-y-auto">
            {result.importable.map((item) => (
              <li key={item.driveFileId} className="flex items-center gap-2 rounded-lg bg-white px-3 py-2 text-sm">
                {multiple ? (
                  <input
                    type="checkbox"
                    id={`drive-${item.driveFileId}`}
                    checked={selected.has(item.driveFileId)}
                    onChange={() => toggle(item.driveFileId)}
                    disabled={locked}
                  />
                ) : null}
                <label htmlFor={multiple ? `drive-${item.driveFileId}` : undefined} className="min-w-0 flex-1 truncate text-slate-800" title={item.name}>
                  {item.name}
                </label>
                <span className="text-xs text-slate-500">{formatFileSize(item.sizeBytes)}</span>
                {!multiple ? (
                  <Button type="button" size="sm" variant="outline" onClick={() => choose([item])} disabled={locked}>
                    Use this
                  </Button>
                ) : null}
              </li>
            ))}
          </ul>
          {multiple ? (
            <Button
              type="button"
              size="sm"
              onClick={() => choose(result.importable.filter((item) => selected.has(item.driveFileId)))}
              disabled={locked || selected.size === 0}
            >
              Add {selected.size} recording{selected.size === 1 ? '' : 's'}
            </Button>
          ) : null}
        </div>
      ) : null}

      {result && result.skipped.length > 0 ? (
        <details className="text-xs text-slate-500">
          <summary>{result.skipped.length} file{result.skipped.length === 1 ? '' : 's'} skipped</summary>
          <ul className="mt-1 space-y-0.5">
            {result.skipped.map((item) => (
              <li key={item.name}>
                {item.name}: {item.reason}
              </li>
            ))}
          </ul>
        </details>
      ) : null}
    </section>
  );
}

export default DriveImportPanel;
