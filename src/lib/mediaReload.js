// When a /media/ player should reload itself with a new stream ticket.
//
// A /media/ URL carries a short-lived stream ticket (STREAM_TICKET_TTL_SECONDS,
// 10 minutes by default), and the URL a <video> was given keeps the ticket it
// was given: re-resolving it on every render would restart the video each time
// the ticket rotates (and, with no fresh ticket cached, drop the ticket from the
// URL altogether, which is how an idle workspace used to lose its video). So the
// source is resolved once, and when the browser later asks for a range with the
// lapsed ticket and the server refuses it, the player gets one reload with a
// new ticket, resumed where it was. Only the server's refusal is retried: a
// format the browser cannot decode will not decode with a new ticket either.
//
// Pure: no DOM access beyond reading the plain objects it is handed.
import { MEDIA_FAILURE, classifyMediaError } from './mediaError.js';

export function isTicketedMediaUrl(url) {
  return typeof url === 'string' && url.startsWith('/media/');
}

/** One reload per failure; `retried` is cleared by the next successful load. */
export function shouldReloadWithNewTicket(url, mediaError, { retried = false } = {}) {
  if (retried || !isTicketedMediaUrl(url)) return false;
  const kind = classifyMediaError(mediaError);
  return kind === MEDIA_FAILURE.ACCESS || kind === MEDIA_FAILURE.NETWORK;
}

/** Where to pick up after the reload: the position, and whether it was playing. */
export function resumePoint(player) {
  const time = Number(player?.currentTime);
  return {
    time: Number.isFinite(time) && time > 0 ? time : 0,
    playing: Boolean(player) && player.paused === false,
  };
}
