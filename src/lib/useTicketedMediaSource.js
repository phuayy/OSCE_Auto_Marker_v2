import { useEffect, useMemo, useRef, useState } from 'react';
import { resolveMediaUrl } from '@/auth';
import { isTicketedMediaUrl, resumePoint, shouldReloadWithNewTicket } from '@/lib/mediaReload';
import { refreshMediaTicket, useMediaTicket } from '@/lib/useMediaTicket';

// A <video> source on a /media/ URL that outlives its stream ticket.
//
// The URL is resolved once per source (and once per reload), never per render
// or per ticket rotation: see lib/mediaReload.js for why, and for the one
// reload a refused range request earns. Subscribing to the shared ticket store
// keeps a fresh ticket cached for everything else the page resolves on render
// (the poster) and for that reload.
//
// Returns `{ src, ticketError, revision, onError, onLoadedMetadata }`.
// `onError(event)` answers true when it has handled the failure by reloading;
// otherwise the caller explains it. `revision` changes with each reload, for
// URLs that should be re-resolved with the video (its subtitle track).
export function useTicketedMediaSource(url) {
  const ticketed = isTicketedMediaUrl(url);
  const { ready: ticketReady, error: ticketError } = useMediaTicket(ticketed);
  const [revision, setRevision] = useState(0);
  const resumeRef = useRef(null);
  const retriedRef = useRef(false);

  useEffect(() => {
    resumeRef.current = null;
    retriedRef.current = false;
  }, [url]);

  const src = useMemo(
    () => (!ticketed ? url || null : ticketReady ? resolveMediaUrl(url) : null),
    // Deliberately not keyed on the ticket: a new ticket in the URL restarts the video.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [url, ticketed, ticketReady, revision],
  );

  function onError(event) {
    const player = event.currentTarget;
    if (!shouldReloadWithNewTicket(url, player?.error, { retried: retriedRef.current })) return false;
    retriedRef.current = true;
    resumeRef.current = resumePoint(player);
    refreshMediaTicket().finally(() => setRevision((value) => value + 1));
    return true;
  }

  function onLoadedMetadata(event) {
    retriedRef.current = false;
    const resume = resumeRef.current;
    resumeRef.current = null;
    if (!resume) return;
    const player = event.currentTarget;
    if (resume.time > 0) player.currentTime = resume.time;
    if (resume.playing) player.play().catch(() => {});
  }

  return { src, ticketError: ticketed ? ticketError : null, revision, onError, onLoadedMetadata };
}
