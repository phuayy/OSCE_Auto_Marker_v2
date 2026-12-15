import React, { useEffect, useRef, useState } from 'react';
import { Loader2 } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Modal } from '@/components/ui/dialog';
import { apiJson } from '@/lib/apiFetch';
import { buildCaseStudyForm, caseStudyEndpoint } from '@/lib/caseStudySwap';
import { formatFileSize, fetchUploadLimits } from '@/lib/uploadPreview';

/**
 * Pick a replacement case-study PDF and send it. Owns its own request (busy
 * and error live here); `onDone(session)` receives the server's updated
 * session once it accepted the file. The size check is a courtesy from the
 * published upload limits; the server's 413 is the authority.
 */
export default function CaseStudySwapDialog({ sessionId, onClose, onDone }) {
  const [file, setFile] = useState(null);
  const [maxPdfBytes, setMaxPdfBytes] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const inputRef = useRef(null);

  useEffect(() => {
    let cancelled = false;
    fetchUploadLimits(apiJson).then((limits) => {
      if (!cancelled) setMaxPdfBytes(limits?.maxPdfBytes ?? null);
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const tooLarge = Boolean(file && maxPdfBytes && file.size > maxPdfBytes);

  async function submit() {
    if (!file || tooLarge || busy) return;
    setBusy(true);
    setError('');
    try {
      const body = await apiJson(caseStudyEndpoint(sessionId), {
        method: 'PUT',
        // No Content-Type: the browser sets the multipart boundary.
        body: buildCaseStudyForm(file),
        fallbackMessage: 'The case study could not be replaced.',
      });
      onDone(body.session);
    } catch (failure) {
      setError(failure.message || 'The case study could not be replaced.');
      setBusy(false);
    }
  }

  return (
    <Modal
      onClose={() => (busy ? null : onClose())}
      labelledBy="case-study-swap-title"
      describedBy="case-study-swap-description"
      initialFocus={inputRef}
    >
      <Card className="border-slate-200 bg-white shadow-xl">
        <CardContent className="space-y-4 p-6 pt-6">
        <h2 id="case-study-swap-title" className="text-lg font-semibold text-slate-900">
          Replace the case study
        </h2>
        <p id="case-study-swap-description" className="text-sm text-slate-600">
          Choose the correct case-study PDF. This is only possible before the session is marked; the recording is
          not uploaded again.
        </p>
        <input
          ref={inputRef}
          type="file"
          accept="application/pdf"
          aria-label="Case study PDF"
          disabled={busy}
          onChange={(event) => setFile(event.target.files?.[0] || null)}
          className="block w-full text-sm text-slate-700"
        />
        {tooLarge ? (
          <p className="text-xs text-rose-700" role="alert">
            This PDF is {formatFileSize(file.size)}, over the {formatFileSize(maxPdfBytes)} limit.
          </p>
        ) : null}
        {error ? (
          <div className="rounded-xl border border-rose-200 bg-rose-50 p-3 text-sm text-rose-700" role="alert">
            {error}
          </div>
        ) : null}
        <div className="flex justify-end gap-2">
          <Button variant="outline" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button className="gap-2" onClick={submit} disabled={!file || tooLarge || busy}>
            {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : null}
            Replace
          </Button>
        </div>
        </CardContent>
      </Card>
    </Modal>
  );
}
