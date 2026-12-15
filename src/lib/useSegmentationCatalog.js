import { useEffect, useState } from 'react';

import { apiJson } from './apiFetch.js';

/**
 * The backend's occupancy-preset catalogue, fetched once per mount. The labels
 * and the numbers each preset stands for live there so retuning never needs a
 * frontend release. Non-fatal when it cannot be read: with no catalogue the
 * picker is hidden and the backend applies its own default preset.
 */
export function useSegmentationCatalog() {
  const [catalog, setCatalog] = useState(null);

  useEffect(() => {
    let cancelled = false;
    apiJson('/api/settings/segmentation-presets', {
      fallbackMessage: 'Failed to load segmentation presets.',
    })
      .then((body) => {
        if (!cancelled) setCatalog(body);
      })
      .catch((presetLoadError) => {
        console.warn('Could not load segmentation presets:', presetLoadError);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const presets = Array.isArray(catalog?.presets) ? catalog.presets : [];
  return { catalog, presets };
}
