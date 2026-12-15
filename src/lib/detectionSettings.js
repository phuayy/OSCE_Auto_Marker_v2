// How a recording is split into stations: the one value the upload form and
// the session workspace's re-detection both edit, so the rules for it live
// here once instead of in whichever screen happens to render the form.
//
//   { method, preset, custom: {minPeople, minBoxHeightRatio, minSessionSeconds},
//     regionFocus }
//
// `method` picks bell or person detection; `preset` names the occupancy rule
// (the catalogue, with the numbers each preset stands for, comes from the
// backend so retuning never needs a frontend release); `custom` holds the
// three numbers only the "custom" preset reads; `regionFocus` is the
// horizontal region of interest (see regionFocus.js). Pure: no React (see
// test/detectionSettings.test.mjs).

import { SegmentationMethod, Workflow } from './enums.js';
import { lookupTable } from './lookupTable.js';
import {
  buildRegionFocusOptions,
  defaultRegionFocus,
  describeRegionFocus,
  isRegionFocusLocked,
  toggleRegionSide,
} from './regionFocus.js';

export const CUSTOM_PRESET_ID = 'custom';
const FALLBACK_PRESET_ID = 'pair';

const METHOD_LABELS = lookupTable({
  [SegmentationMethod.PERSON]: 'Human detection (AI vision, RT-DETR)',
  [SegmentationMethod.BELLS]: 'Bell detection (audio)',
});

export function defaultDetectionSettings() {
  return {
    method: SegmentationMethod.BELLS,
    preset: FALLBACK_PRESET_ID,
    custom: { minPeople: 2, minBoxHeightRatio: 0.4, minSessionSeconds: 120 },
    regionFocus: defaultRegionFocus(),
  };
}

export function selectDetectionMethod(settings, method) {
  return { ...settings, method };
}

/**
 * Choosing a preset also decides whether region focus is the operator's to
 * set. A predefined preset can name a people count the enabled zone(s) can
 * never satisfy, and that failure is silent (zero clips degrades to bells),
 * so leaving "custom" snaps the region back to the full frame here — the one
 * place the rule lives, whichever path changed the preset.
 */
export function selectDetectionPreset(settings, presetId) {
  const next = { ...settings, preset: presetId };
  return isRegionFocusLocked(presetId) ? { ...next, regionFocus: defaultRegionFocus() } : next;
}

export function setDetectionCustomValue(settings, field, value) {
  return { ...settings, custom: { ...settings.custom, [field]: value } };
}

export function toggleDetectionRegionSide(settings, side) {
  return { ...settings, regionFocus: toggleRegionSide(settings.regionFocus, side) };
}

/** `ratioKey` is `leftRatio` or `rightRatio`; `ratio` a fraction of the frame width. */
export function setDetectionRegionRatio(settings, ratioKey, ratio) {
  return { ...settings, regionFocus: { ...settings.regionFocus, [ratioKey]: ratio } };
}

/** Region focus is only offered for person detection under the custom preset. */
export function isDetectionRegionFocusOffered(settings) {
  return settings.method === SegmentationMethod.PERSON && !isRegionFocusLocked(settings.preset);
}

function presetsOf(catalogBody) {
  return Array.isArray(catalogBody?.presets) ? catalogBody.presets : [];
}

function customNumbersOf(catalogBody) {
  const custom = presetsOf(catalogBody).find(
    (preset) => preset.id === (catalogBody.customPreset || CUSTOM_PRESET_ID),
  );
  return custom
    ? {
        minPeople: custom.minPeople,
        minBoxHeightRatio: custom.minBoxHeightRatio,
        minSessionSeconds: custom.minSessionSeconds,
      }
    : null;
}

/**
 * Fold the backend's catalogue into the settings: the custom numbers start at
 * the ones the server would have used, a preset the catalogue no longer has
 * falls back to its default, and region focus starts at the catalogue's bounds.
 */
export function applySegmentationCatalog(settings, catalogBody) {
  const presets = presetsOf(catalogBody);
  let next = { ...settings };
  const customNumbers = customNumbersOf(catalogBody);
  if (customNumbers) {
    next.custom = customNumbers;
  }
  if (catalogBody?.regionFocus?.defaults) {
    next.regionFocus = catalogBody.regionFocus.defaults;
  }
  if (catalogBody?.defaultPreset && !presets.some((preset) => preset.id === next.preset)) {
    next = selectDetectionPreset(next, catalogBody.defaultPreset);
  }
  return next;
}

/** The request fields of a recording that is not split at all (a standard upload). */
export const NO_DETECTION_REQUEST = Object.freeze({
  segmentation: null,
  segmentationOptions: null,
  regionFocusOptions: null,
});

/**
 * What the upload and re-detection requests carry. The option blocks are null
 * unless the method is person, the only method that reads them (the backend
 * validates them strictly).
 */
export function buildDetectionRequest(settings) {
  const { method, preset, custom, regionFocus } = settings;
  if (method !== SegmentationMethod.PERSON) {
    return { segmentation: method, segmentationOptions: null, regionFocusOptions: null };
  }
  const segmentationOptions =
    preset === CUSTOM_PRESET_ID
      ? {
          preset,
          minPeople: Number(custom.minPeople),
          minBoxHeightRatio: Number(custom.minBoxHeightRatio),
          minSessionSeconds: Number(custom.minSessionSeconds),
        }
      : { preset };
  return {
    segmentation: method,
    segmentationOptions,
    regionFocusOptions: buildRegionFocusOptions(regionFocus, {
      workflow: Workflow.LONG,
      segmentationMethod: method,
    }),
  };
}

/**
 * The settings a stored session was split with. The session keeps the resolved
 * numbers beside the preset's name; a preset the catalogue no longer has falls
 * back to the catalogue's default, as the server does, and a session recorded
 * before region focus existed reads as the full frame.
 */
export function detectionSettingsFromSession(session, catalogBody) {
  const seeded = applySegmentationCatalog(defaultDetectionSettings(), catalogBody);
  const method =
    session?.segmentation === SegmentationMethod.PERSON ? SegmentationMethod.PERSON : SegmentationMethod.BELLS;
  const stored = session?.segmentationOptions;
  const region = session?.regionFocusOptions;
  let next = { ...seeded, method };
  if (stored?.preset && presetsOf(catalogBody).some((preset) => preset.id === stored.preset)) {
    next = selectDetectionPreset(next, stored.preset);
  }
  if (next.preset === CUSTOM_PRESET_ID) {
    next.custom = {
      minPeople: stored?.minPeople ?? next.custom.minPeople,
      minBoxHeightRatio: stored?.minBoxHeightRatio ?? next.custom.minBoxHeightRatio,
      minSessionSeconds: stored?.minSessionSeconds ?? next.custom.minSessionSeconds,
    };
    if (region) {
      next.regionFocus = { ...defaultRegionFocus(), ...region };
    }
  }
  return next;
}

/**
 * The summary lines the review card shows: the method, and for person
 * detection the occupancy rule and any region narrowing (each null when there
 * is nothing to say).
 */
export function describeDetectionSettings(settings, presets) {
  const label = METHOD_LABELS[settings.method];
  if (settings.method !== SegmentationMethod.PERSON) {
    return { method: label, rule: null, region: null };
  }
  const { preset, custom, regionFocus } = settings;
  const rule =
    preset === CUSTOM_PRESET_ID
      ? `Custom rule — ${custom.minPeople}+ on screen, min height `
        + `${custom.minBoxHeightRatio}, min ${custom.minSessionSeconds}s`
      : presets.find((candidate) => candidate.id === preset)?.label || preset;
  return { method: label, rule, region: describeRegionFocus(regionFocus) };
}
