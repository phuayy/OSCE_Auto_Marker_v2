// React binding for lib/joinedRecordings.js: the ordered parts of a recording
// to be joined. Called by the dashboard, not the panel, so the list survives
// the confirm dialog and the form unmounting while a session is open.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';

import { apiJson } from './apiFetch.js';
import { readIsoBmffInfo } from './isoBmff.js';
import {
  addParts,
  describePartDifferences,
  joinBlockReason,
  movePart,
  removePart,
  summarizeParts,
} from './joinedRecordings.js';
import { fetchUploadLimits, shouldReadContainer } from './uploadPreview.js';

export function useJoinedRecordings({ enabled }) {
  const [limits, setLimits] = useState(null);
  const [items, setItems] = useState([]);
  const [rejected, setRejected] = useState([]);
  // What each part's container says (duration, codec, frame), by part id. Only
  // read for the summary and the advisory; a part it cannot read has no entry.
  const [infos, setInfos] = useState({});
  const requested = useRef(new Set());
  // Ids are never reused within the hook's life: `infos` and `requested` are
  // keyed by them, and a removed part's details must not reach a new file.
  const nextSerial = useRef(1);

  useEffect(() => {
    if (!enabled || limits) return undefined;
    let cancelled = false;
    fetchUploadLimits(apiJson).then((value) => {
      if (!cancelled && value) setLimits(value);
    });
    return () => {
      cancelled = true;
    };
  }, [enabled, limits]);

  useEffect(() => {
    for (const item of items) {
      if (requested.current.has(item.id) || !shouldReadContainer(item.file, limits)) continue;
      requested.current.add(item.id);
      readIsoBmffInfo(item.file).then((info) => {
        if (info) setInfos((current) => ({ ...current, [item.id]: info }));
      });
    }
  }, [items, limits]);

  const addFiles = useCallback(
    (files) => {
      const planned = addParts(files, limits, items, { nextSerial: nextSerial.current });
      nextSerial.current = planned.nextSerial;
      setItems(planned.items);
      setRejected(planned.rejected);
    },
    [limits, items],
  );
  const move = useCallback((from, to) => setItems((current) => movePart(current, from, to)), []);
  const remove = useCallback((id) => setItems((current) => removePart(current, id)), []);
  const clear = useCallback(() => {
    setItems([]);
    setRejected([]);
  }, []);

  const summary = useMemo(() => summarizeParts(items, infos), [items, infos]);
  const differences = useMemo(() => describePartDifferences(items.map((item) => infos[item.id] ?? null)), [items, infos]);

  return {
    limits,
    items,
    infos,
    rejected,
    summary,
    differences,
    blockReason: joinBlockReason(items, limits),
    addFiles,
    move,
    remove,
    clear,
  };
}
