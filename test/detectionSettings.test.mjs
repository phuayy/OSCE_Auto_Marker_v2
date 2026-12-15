// Unit tests for the detection configuration shared by the upload form and
// the workspace's re-detection.
//
// Run with: npm run test:ui
import assert from 'node:assert/strict';
import test from 'node:test';

import {
  applySegmentationCatalog,
  buildDetectionRequest,
  defaultDetectionSettings,
  describeDetectionSettings,
  detectionSettingsFromSession,
  isDetectionRegionFocusOffered,
  selectDetectionMethod,
  selectDetectionPreset,
  setDetectionCustomValue,
  setDetectionRegionRatio,
  toggleDetectionRegionSide,
} from '../src/lib/detectionSettings.js';

const CATALOG = {
  defaultPreset: 'pair',
  customPreset: 'custom',
  presets: [
    { id: 'pair', label: 'Two people', minPeople: 2, minBoxHeightRatio: 0, minSessionSeconds: 0 },
    { id: 'solo', label: 'One student', minPeople: 1, minBoxHeightRatio: 0.4, minSessionSeconds: 120 },
    { id: 'custom', label: 'Custom', minPeople: 3, minBoxHeightRatio: 0.3, minSessionSeconds: 60 },
  ],
  regionFocus: { defaults: { leftEnabled: true, rightEnabled: true, leftRatio: 1, rightRatio: 1 } },
};

const person = (settings) => selectDetectionMethod(settings, 'person');
const custom = (settings) => selectDetectionPreset(person(settings), 'custom');

test('a fresh form is bell detection, the pair preset, the full frame', () => {
  const settings = defaultDetectionSettings();
  assert.equal(settings.method, 'bells');
  assert.equal(settings.preset, 'pair');
  assert.deepEqual(settings.custom, { minPeople: 2, minBoxHeightRatio: 0.4, minSessionSeconds: 120 });
});

test('the catalogue seeds the custom numbers and keeps a known preset', () => {
  const settings = applySegmentationCatalog(selectDetectionPreset(defaultDetectionSettings(), 'solo'), CATALOG);
  assert.equal(settings.preset, 'solo');
  assert.deepEqual(settings.custom, { minPeople: 3, minBoxHeightRatio: 0.3, minSessionSeconds: 60 });
});

test('a preset the catalogue dropped falls back to its default', () => {
  const settings = applySegmentationCatalog(selectDetectionPreset(defaultDetectionSettings(), 'gone'), CATALOG);
  assert.equal(settings.preset, 'pair');
});

test('a catalogue fallback away from custom snaps the region to the full frame', () => {
  const narrowed = setDetectionRegionRatio(custom(defaultDetectionSettings()), 'leftRatio', 0.6);
  const settings = applySegmentationCatalog(
    narrowed,
    { ...CATALOG, presets: CATALOG.presets.filter((preset) => preset.id !== 'custom'), customPreset: 'none' },
  );
  assert.equal(settings.preset, 'pair');
  assert.equal(settings.regionFocus.leftRatio, 1);
});

test('an empty or missing catalogue changes nothing', () => {
  const settings = defaultDetectionSettings();
  assert.deepEqual(applySegmentationCatalog(settings, {}), settings);
  assert.deepEqual(applySegmentationCatalog(settings, null), settings);
});

test('leaving custom resets a narrowed region; staying on custom keeps it', () => {
  const narrowed = setDetectionRegionRatio(custom(defaultDetectionSettings()), 'leftRatio', 0.6);
  assert.equal(selectDetectionPreset(narrowed, 'custom').regionFocus.leftRatio, 0.6);
  assert.equal(selectDetectionPreset(narrowed, 'solo').regionFocus.leftRatio, 1);
});

test('region focus is offered only for person detection under custom', () => {
  const base = defaultDetectionSettings();
  assert.equal(isDetectionRegionFocusOffered(base), false);
  assert.equal(isDetectionRegionFocusOffered(person(base)), false);
  assert.equal(isDetectionRegionFocusOffered(custom(base)), true);
  assert.equal(isDetectionRegionFocusOffered(selectDetectionMethod(custom(base), 'bells')), false);
});

test('the last enabled side cannot be turned off', () => {
  let settings = toggleDetectionRegionSide(custom(defaultDetectionSettings()), 'right');
  assert.equal(settings.regionFocus.rightEnabled, false);
  settings = toggleDetectionRegionSide(settings, 'left');
  assert.equal(settings.regionFocus.leftEnabled, true);
});

test('bells send no option blocks', () => {
  assert.deepEqual(buildDetectionRequest(defaultDetectionSettings()), {
    segmentation: 'bells',
    segmentationOptions: null,
    regionFocusOptions: null,
  });
});

test('a predefined person preset sends its name and a full-frame region', () => {
  const request = buildDetectionRequest(selectDetectionPreset(person(defaultDetectionSettings()), 'solo'));
  assert.deepEqual(request.segmentationOptions, { preset: 'solo' });
  assert.equal(request.segmentation, 'person');
  assert.equal(request.regionFocusOptions.leftRatio, 1);
});

test('the custom preset sends its numbers as numbers', () => {
  const settings = setDetectionCustomValue(custom(defaultDetectionSettings()), 'minPeople', '3');
  assert.deepEqual(buildDetectionRequest(settings).segmentationOptions, {
    preset: 'custom',
    minPeople: 3,
    minBoxHeightRatio: 0.4,
    minSessionSeconds: 120,
  });
});

test('a stored custom session hydrates its numbers and region', () => {
  const settings = detectionSettingsFromSession(
    {
      segmentation: 'person',
      segmentationOptions: { preset: 'custom', minPeople: 1, minBoxHeightRatio: 0.5, minSessionSeconds: 90 },
      regionFocusOptions: { leftEnabled: true, rightEnabled: false, leftRatio: 0.6, rightRatio: 1 },
    },
    CATALOG,
  );
  assert.equal(settings.method, 'person');
  assert.equal(settings.preset, 'custom');
  assert.deepEqual(settings.custom, { minPeople: 1, minBoxHeightRatio: 0.5, minSessionSeconds: 90 });
  assert.equal(settings.regionFocus.rightEnabled, false);
});

test('a stored session round-trips through the request builder', () => {
  const session = {
    segmentation: 'person',
    segmentationOptions: { preset: 'custom', minPeople: 1, minBoxHeightRatio: 0.5, minSessionSeconds: 90 },
    regionFocusOptions: { leftEnabled: false, rightEnabled: true, leftRatio: 1, rightRatio: 0.5 },
  };
  const request = buildDetectionRequest(detectionSettingsFromSession(session, CATALOG));
  assert.deepEqual(request.segmentationOptions, session.segmentationOptions);
  assert.deepEqual(request.regionFocusOptions, session.regionFocusOptions);
});

test('a stored unknown preset falls back to the catalogue default', () => {
  const settings = detectionSettingsFromSession(
    { segmentation: 'person', segmentationOptions: { preset: 'retired', minPeople: 9 } },
    CATALOG,
  );
  assert.equal(settings.preset, 'pair');
});

test('a stored predefined preset ignores its resolved numbers and region', () => {
  const settings = detectionSettingsFromSession(
    { segmentation: 'person', segmentationOptions: { preset: 'solo', minPeople: 1 } },
    CATALOG,
  );
  assert.equal(settings.preset, 'solo');
  assert.deepEqual(settings.custom, { minPeople: 3, minBoxHeightRatio: 0.3, minSessionSeconds: 60 });
});

test('a session with no detection record reads as bells', () => {
  assert.equal(detectionSettingsFromSession({}, CATALOG).method, 'bells');
  assert.equal(detectionSettingsFromSession(null, CATALOG).method, 'bells');
});

test('the summary names the method, the rule and a narrowed region', () => {
  assert.deepEqual(describeDetectionSettings(defaultDetectionSettings(), CATALOG.presets), {
    method: 'Bell detection (audio)',
    rule: null,
    region: null,
  });
  const solo = selectDetectionPreset(person(defaultDetectionSettings()), 'solo');
  assert.deepEqual(describeDetectionSettings(solo, CATALOG.presets), {
    method: 'Human detection (AI vision, RT-DETR)',
    rule: 'One student',
    region: null,
  });
  const narrowed = setDetectionRegionRatio(custom(defaultDetectionSettings()), 'leftRatio', 0.6);
  const lines = describeDetectionSettings(narrowed, CATALOG.presets);
  assert.equal(lines.rule, 'Custom rule — 2+ on screen, min height 0.4, min 120s');
  assert.equal(lines.region, 'left 60%, right 100%');
});

test('an unknown preset is named by its id in the summary', () => {
  const settings = selectDetectionPreset(person(defaultDetectionSettings()), 'mystery');
  assert.equal(describeDetectionSettings(settings, []).rule, 'mystery');
});
