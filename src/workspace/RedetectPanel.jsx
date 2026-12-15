import React, { useEffect, useState } from 'react';
import { Loader2, ScanSearch } from 'lucide-react';
import DetectionSettingsFields from '@/components/DetectionSettingsFields.jsx';
import { Button } from '@/components/ui/button';
import { apiJson } from '@/lib/apiFetch';
import { buildDetectionRequest, describeDetectionSettings, detectionSettingsFromSession } from '@/lib/detectionSettings';
import { redetectAvailability, redetectEndpoint } from '@/lib/redetectAction';
import { useSegmentationCatalog } from '@/lib/useSegmentationCatalog';

/**
 * Split this recording again with different detection settings. The form is
 * the upload form's (`DetectionSettingsFields`), seeded from what the current
 * split used. The queued run puts the session in flight, which the workspace
 * cannot show, so on success the dashboard is told (`onQueued`) and takes the
 * user back to the list; this panel never navigates itself.
 */
export default function RedetectPanel({ session, videoUrl, mayMutate, exportRunning, onQueued }) {
  const { catalog, presets } = useSegmentationCatalog();
  const [settings, setSettings] = useState(() => detectionSettingsFromSession(session, null));
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  // Seed again once the catalogue arrives: the custom numbers and a preset the
  // catalogue no longer has depend on it.
  useEffect(() => {
    if (catalog) setSettings(detectionSettingsFromSession(session, catalog));
    // Only the session's identity and the catalogue seed the form; later
    // session writes (a clip checkpoint) must not discard the user's edits.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [catalog, session?.id]);

  const availability = redetectAvailability({ mayMutate, exportRunning });
  const current = describeDetectionSettings(detectionSettingsFromSession(session, catalog), presets);

  async function submit() {
    setBusy(true);
    setError('');
    try {
      await apiJson(redetectEndpoint(session.id), {
        method: 'POST',
        json: buildDetectionRequest(settings),
        fallbackMessage: 'The re-detect could not be queued.',
      });
      onQueued();
    } catch (failure) {
      setError(failure.message || 'The re-detect could not be queued.');
      setConfirming(false);
      setBusy(false);
    }
  }

  return (
    <div className="space-y-4">
      <div className="rounded-xl border border-violet-200/80 bg-gradient-to-br from-violet-50/80 to-white p-4 text-sm leading-relaxed text-violet-950 shadow-sm">
        <span className="font-semibold text-violet-900">Re-detect</span> splits this recording again with the
        settings below and replaces the proposed split. Exported clips and finished clip assessments stay.
        <dl className="mt-2 space-y-0.5 text-xs text-violet-900">
          <div>
            <dt className="inline font-semibold">Current split: </dt>
            <dd className="inline">{current.method}</dd>
          </div>
          {current.rule ? <div>{current.rule}</div> : null}
          {current.region ? <div>{current.region}</div> : null}
        </dl>
      </div>

      <fieldset disabled={!availability.allowed || busy} className="min-w-0 space-y-4">
        <DetectionSettingsFields value={settings} onChange={setSettings} presets={presets} videoUrl={videoUrl} />
      </fieldset>

      {availability.reason ? <p className="text-xs text-slate-500">{availability.reason}</p> : null}
      {error ? (
        <div className="rounded-xl border border-rose-200 bg-rose-50 p-3 text-sm text-rose-700" role="alert">
          {error}
        </div>
      ) : null}

      {confirming ? (
        <div className="flex flex-wrap items-center gap-2 rounded-xl border border-amber-200 bg-amber-50 p-3 text-sm text-amber-900">
          <span className="mr-auto">Replace the proposed split? Your crop edits to it will be lost.</span>
          <Button variant="outline" onClick={() => setConfirming(false)} disabled={busy}>
            Cancel
          </Button>
          <Button className="gap-2" onClick={submit} disabled={busy}>
            {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : null}
            Yes, re-detect
          </Button>
        </div>
      ) : (
        <Button className="gap-2" onClick={() => setConfirming(true)} disabled={!availability.allowed || busy}>
          <ScanSearch className="h-4 w-4" aria-hidden="true" />
          Re-detect clips
        </Button>
      )}
    </div>
  );
}
