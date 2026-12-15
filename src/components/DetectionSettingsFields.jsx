import { BellRing, User, Users } from 'lucide-react';

import OccupancyPresetGlyph from '@/components/OccupancyPresetGlyph.jsx';
import RegionFocusPreview from '@/components/RegionFocusPreview.jsx';
import {
  CUSTOM_PRESET_ID,
  isDetectionRegionFocusOffered,
  selectDetectionMethod,
  selectDetectionPreset,
  setDetectionCustomValue,
  setDetectionRegionRatio,
  toggleDetectionRegionSide,
} from '@/lib/detectionSettings';
import { SegmentationMethod } from '@/lib/enums';
import { clampRegionRatio } from '@/lib/regionFocus';

/**
 * How a recording is split into stations: method, occupancy rule, custom
 * numbers and region focus. Controlled over one `detectionSettings` value
 * (lib/detectionSettings.js, which owns every transition), so the upload form
 * and the workspace's re-detection render the same fields. `presets` is the
 * backend catalogue; `videoUrl` the recording the region preview draws over.
 */
export default function DetectionSettingsFields({ value, onChange, presets, videoUrl }) {
  return (
    <div className="rounded-xl border border-slate-200 bg-white p-3">
      <div className="mb-2 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
        Auto-split method
      </div>
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2" role="radiogroup" aria-label="Auto-split method">
        <button
          type="button"
          role="radio"
          aria-checked={value.method === SegmentationMethod.BELLS}
          onClick={() => onChange(selectDetectionMethod(value, SegmentationMethod.BELLS))}
          className={`flex items-start gap-2 rounded-lg border p-3 text-left transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet-500 focus-visible:ring-offset-2 ${
            value.method === SegmentationMethod.BELLS
              ? 'border-violet-400 bg-violet-50 ring-2 ring-violet-200'
              : 'border-slate-200 bg-white hover:border-slate-300'
          }`}
        >
          <BellRing className="mt-0.5 h-4 w-4 shrink-0 text-violet-600" aria-hidden="true" />
          <span className="min-w-0">
            <span className="block text-sm font-medium text-slate-800">Bell detection</span>
            <span className="block text-xs text-slate-500">
              Splits at station bell sounds (audio). Best when bells are clearly audible.
            </span>
          </span>
        </button>
        <button
          type="button"
          role="radio"
          aria-checked={value.method === SegmentationMethod.PERSON}
          onClick={() => onChange(selectDetectionMethod(value, SegmentationMethod.PERSON))}
          className={`flex items-start gap-2 rounded-lg border p-3 text-left transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet-500 focus-visible:ring-offset-2 ${
            value.method === SegmentationMethod.PERSON
              ? 'border-violet-400 bg-violet-50 ring-2 ring-violet-200'
              : 'border-slate-200 bg-white hover:border-slate-300'
          }`}
        >
          <Users className="mt-0.5 h-4 w-4 shrink-0 text-violet-600" aria-hidden="true" />
          <span className="min-w-0">
            <span className="block text-sm font-medium text-slate-800">Human detection</span>
            <span className="block text-xs text-slate-500">
              AI vision (RT-DETR) splits when a student leaves the frame. Best when bells are unreliable.
            </span>
          </span>
        </button>
      </div>
      {value.method === SegmentationMethod.PERSON && presets.length > 0 && (
        <div className="mt-3 border-t border-slate-100 pt-3">
          <div className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
            Who is on screen during a station
          </div>
          <p className="mb-2 text-[11px] text-slate-500">
            Pick the rule that matches this camera angle. A hand or shoulder at the edge
            of the frame is a person to the detector, so a one-student angle needs a
            different rule from a wide two-person shot.
          </p>
          <p className="mb-2 flex items-center gap-1.5 text-[11px] text-slate-400">
            <User className="h-3 w-3 shrink-0 text-violet-600" aria-hidden="true" />
            Solid figure counts
            <User className="h-3 w-3 shrink-0 text-slate-300" aria-hidden="true" />
            faint one at the edge is seen but ignored
          </p>
          <div className="grid grid-cols-1 gap-2" role="radiogroup" aria-label="Occupancy rule">
            {presets.map((preset) => (
              <button
                key={preset.id}
                type="button"
                role="radio"
                aria-checked={value.preset === preset.id}
                onClick={() => onChange(selectDetectionPreset(value, preset.id))}
                className={`flex items-center gap-3 rounded-lg border p-2.5 text-left transition focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet-500 focus-visible:ring-offset-2 ${
                  value.preset === preset.id
                    ? 'border-violet-400 bg-violet-50 ring-2 ring-violet-200'
                    : 'border-slate-200 bg-white hover:border-slate-300'
                }`}
              >
                <OccupancyPresetGlyph presetId={preset.id} />
                <span className="min-w-0 flex-1">
                  <span className="flex items-center justify-between gap-2">
                    <span className="text-sm font-medium text-slate-800">{preset.label}</span>
                    {preset.id !== CUSTOM_PRESET_ID && (
                      <span className="shrink-0 rounded bg-slate-100 px-1.5 py-0.5 text-[11px] font-medium text-slate-500">
                        {preset.minPeople}+ on screen
                      </span>
                    )}
                  </span>
                  <span className="mt-0.5 block text-xs text-slate-500">{preset.description}</span>
                </span>
              </button>
            ))}
          </div>
        </div>
      )}
      {isDetectionRegionFocusOffered(value) && (
        <div className="mt-3 border-t border-slate-100 pt-3">
          <div className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
            Where to look in the frame
          </div>
          <p className="mb-2 text-[11px] text-slate-500">
            Restrict detection to one side of the frame when a third party — another
            examiner, a doorway — is half cut off at the other edge and would otherwise
            get counted as an occupant. Leave both at 100% to use the whole frame.
          </p>
          <RegionFocusPreview videoUrl={videoUrl} regionFocus={value.regionFocus} />
          <div className="mt-3 grid grid-cols-1 gap-2 sm:grid-cols-2">
            {[
              { side: 'left', label: 'Left side', enabledKey: 'leftEnabled', ratioKey: 'leftRatio' },
              { side: 'right', label: 'Right side', enabledKey: 'rightEnabled', ratioKey: 'rightRatio' },
            ].map(({ side, label, enabledKey, ratioKey }) => (
              <div
                key={side}
                className={`rounded-lg border p-2.5 transition ${
                  value.regionFocus[enabledKey] ? 'border-violet-200 bg-violet-50/50' : 'border-slate-200 bg-white'
                }`}
              >
                <label className="flex items-center gap-2 text-sm font-medium text-slate-800">
                  <input
                    type="checkbox"
                    checked={Boolean(value.regionFocus[enabledKey])}
                    onChange={() => onChange(toggleDetectionRegionSide(value, side))}
                    className="h-4 w-4 rounded border-slate-300 text-violet-600 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-violet-500"
                  />
                  {label}
                </label>
                <label className="mt-2 block">
                  <span className="block text-[11px] text-slate-500">
                    Width of frame counted, measured from the {side} edge
                  </span>
                  <div className="mt-1 flex items-center gap-1">
                    <input
                      type="number"
                      min={5}
                      max={100}
                      step={5}
                      disabled={!value.regionFocus[enabledKey]}
                      value={Math.round(clampRegionRatio(value.regionFocus[ratioKey]) * 100)}
                      onChange={(event) =>
                        onChange(setDetectionRegionRatio(value, ratioKey, Number(event.target.value) / 100))
                      }
                      className="w-20 rounded-md border border-slate-300 px-2 py-1 text-sm disabled:cursor-not-allowed disabled:bg-slate-100 disabled:text-slate-400"
                    />
                    <span className="text-xs text-slate-500">%</span>
                  </div>
                </label>
              </div>
            ))}
          </div>
          <p className="mt-2 text-[11px] text-slate-500">
            At least one side must stay on — the last enabled checkbox cannot be turned off.
          </p>
        </div>
      )}
      {value.method === SegmentationMethod.PERSON && value.preset === CUSTOM_PRESET_ID && (
        <div className="mt-3 border-t border-slate-100 pt-3">
          <div className="mb-1 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
            Who counts as a person
          </div>
          <p className="mb-2 text-[11px] text-slate-500">
            How many people must be detected in the area above, and how big and how long, for a station to count.
          </p>
          <div className="grid grid-cols-1 gap-2 rounded-lg border border-slate-200 bg-slate-50 p-3 sm:grid-cols-3">
            <label className="block">
              <span className="block text-[11px] font-medium text-slate-600">People on screen</span>
              <input
                type="number"
                min={1}
                max={10}
                step={1}
                value={value.custom.minPeople}
                onChange={(event) =>
                  onChange(setDetectionCustomValue(value, 'minPeople', event.target.value))
                }
                className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm"
              />
              <span className="mt-1 block text-[11px] text-slate-500">
                Minimum for a station to count as running.
              </span>
            </label>
            <label className="block">
              <span className="block text-[11px] font-medium text-slate-600">Min person height</span>
              <input
                type="number"
                min={0}
                max={0.95}
                step={0.05}
                value={value.custom.minBoxHeightRatio}
                onChange={(event) =>
                  onChange(setDetectionCustomValue(value, 'minBoxHeightRatio', event.target.value))
                }
                className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm"
              />
              <span className="mt-1 block text-[11px] text-slate-500">
                Fraction of frame height. 0 counts every detection, limbs included.
              </span>
            </label>
            <label className="block">
              <span className="block text-[11px] font-medium text-slate-600">Min station length</span>
              <input
                type="number"
                min={0}
                max={3600}
                step={10}
                value={value.custom.minSessionSeconds}
                onChange={(event) =>
                  onChange(setDetectionCustomValue(value, 'minSessionSeconds', event.target.value))
                }
                className="mt-1 w-full rounded-md border border-slate-300 px-2 py-1 text-sm"
              />
              <span className="mt-1 block text-[11px] text-slate-500">
                Seconds. Shorter detections are discarded as false starts.
              </span>
            </label>
          </div>
        </div>
      )}
      {value.method === SegmentationMethod.PERSON && (
        <p className="mt-2 text-[11px] text-slate-500">
          Falls back to bell detection automatically if the vision model is unavailable on the worker.
        </p>
      )}
    </div>
  );
}
