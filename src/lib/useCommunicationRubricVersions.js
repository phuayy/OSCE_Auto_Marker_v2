import { useEffect, useState } from 'react';

import { apiJson } from './apiFetch.js';
import { VERSIONS_ENDPOINT } from './rubricVersions.js';

/**
 * Every communication rubric version, newest first, fetched once per mount.
 * Non-fatal: on failure the list is empty and `error` says why, so the form
 * still submits and the server applies the active version.
 */
export function useCommunicationRubricVersions() {
  const [state, setState] = useState({ versions: [], isLoading: true, error: '' });

  useEffect(() => {
    let cancelled = false;
    apiJson(`${VERSIONS_ENDPOINT}?limit=200`, { fallbackMessage: 'Failed to load rubric versions.' })
      .then((body) => {
        if (!cancelled) {
          setState({ versions: Array.isArray(body?.versions) ? body.versions : [], isLoading: false, error: '' });
        }
      })
      .catch((failure) => {
        if (!cancelled) {
          setState({ versions: [], isLoading: false, error: failure.message || 'Failed to load rubric versions.' });
        }
      });
    return () => {
      cancelled = true;
    };
  }, []);

  return state;
}
