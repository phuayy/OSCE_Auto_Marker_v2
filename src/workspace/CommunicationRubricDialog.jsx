import React, { useState } from 'react';
import { Loader2 } from 'lucide-react';
import CommunicationRubricVersionSelect from '@/components/CommunicationRubricVersionSelect';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import { Modal } from '@/components/ui/dialog';
import { apiJson } from '@/lib/apiFetch';
import { communicationRubricEndpoint, defaultVersionId } from '@/lib/communicationRubricChoice';
import { useCommunicationRubricVersions } from '@/lib/useCommunicationRubricVersions';

/**
 * Choose which communication rubric version this session is marked against.
 * Owns its own request (busy and error live here); `onDone(session)` receives
 * the server's updated session.
 */
export default function CommunicationRubricDialog({ session, onClose, onDone }) {
  const { versions, isLoading, error: loadError } = useCommunicationRubricVersions();
  const [chosen, setChosen] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const value = chosen || session?.communicationRubric?.versionId || defaultVersionId(versions) || '';

  async function submit() {
    if (!value || busy) return;
    setBusy(true);
    setError('');
    try {
      const body = await apiJson(communicationRubricEndpoint(session.id), {
        method: 'PUT',
        json: { versionId: value },
        fallbackMessage: 'The communication rubric could not be changed.',
      });
      onDone(body.session);
    } catch (failure) {
      setError(failure.message || 'The communication rubric could not be changed.');
      setBusy(false);
    }
  }

  return (
    <Modal
      onClose={() => (busy ? null : onClose())}
      labelledBy="communication-rubric-title"
      describedBy="communication-rubric-description"
    >
      <Card className="border-slate-200 bg-white shadow-xl">
        <CardContent className="space-y-4 p-6 pt-6">
          <h2 id="communication-rubric-title" className="text-lg font-semibold text-slate-900">
            Communication rubric
          </h2>
          <p id="communication-rubric-description" className="text-sm text-slate-600">
            Choose the rubric version this session's communication is marked against. This is only possible before
            it has been marked.
          </p>
          <CommunicationRubricVersionSelect
            id="communication-rubric-select"
            value={value}
            onChange={setChosen}
            versions={versions}
            isLoading={isLoading}
            disabled={busy}
          />
          {loadError ? (
            <p className="text-xs text-rose-700" role="alert">
              {loadError}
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
            <Button className="gap-2" onClick={submit} disabled={!value || busy}>
              {busy ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden="true" /> : null}
              Save
            </Button>
          </div>
        </CardContent>
      </Card>
    </Modal>
  );
}
