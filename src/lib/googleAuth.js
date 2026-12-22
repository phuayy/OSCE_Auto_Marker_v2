// Google sign-in and the Drive Picker, loaded on demand from Google's own
// scripts. Only the token cache and the Picker-answer reader are pure (and
// tested); the rest is DOM glue around Google Identity Services and the
// Picker API, which only run in a real browser.
//
// The token is the user's own short-lived OAuth access token for Drive. It
// stays in this tab's memory, goes to our server only inside an import or
// resolve request body, and is never stored by either side.

const GIS_SRC = 'https://accounts.google.com/gsi/client';
const GAPI_SRC = 'https://apis.google.com/js/api.js';
const DRIVE_ID = /^[A-Za-z0-9_-]{10,200}$/;
// Renew a minute early, so a token never expires between asking and using it.
const RENEW_MARGIN_MS = 60 * 1000;

/**
 * One cached token per tab. `request({prompt})` asks Google for a token and
 * resolves `{accessToken, expiresInSeconds}`; the first ask may show the
 * consent screen, later ones renew silently.
 *
 * `reset()` is for the app's sign-out: the token, the consent and any ask
 * still in flight belong to whoever was signed in, so the next ask starts
 * over with the consent screen (where Google lets the next person choose
 * their own account), and the old token is handed to `revoke` (best effort).
 * `close()` is `reset()` for good: the source is being discarded, and work
 * that still holds it (a running batch of imports) must not ask Google again.
 */
export function createDriveTokenSource({ request, revoke = () => {}, now = () => Date.now() }) {
  let cached = null;
  let pending = null;
  let consented = false;
  // Bumped by reset(): an ask that lands afterwards answered the previous
  // person, so it must not be cached for the next one.
  let generation = 0;
  let closed = false;
  return {
    async getAccessToken() {
      if (closed) throw new Error('Google Drive access ended when you signed out.');
      if (cached && cached.expiresAt - RENEW_MARGIN_MS > now()) return cached.accessToken;
      if (!pending) {
        const askedIn = generation;
        const ask = request({ prompt: consented ? '' : 'consent' })
          .then(({ accessToken, expiresInSeconds }) => {
            if (askedIn !== generation) {
              revokeQuietly(revoke, accessToken);
              throw new Error('Google sign-in was cancelled by signing out.');
            }
            consented = true;
            cached = { accessToken, expiresAt: now() + Number(expiresInSeconds || 0) * 1000 };
            return accessToken;
          })
          .finally(() => {
            if (pending === ask) pending = null;
          });
        pending = ask;
      }
      return pending;
    },
    forget() {
      cached = null;
    },
    reset() {
      const token = cached?.accessToken;
      generation += 1;
      cached = null;
      pending = null;
      consented = false;
      if (token) revokeQuietly(revoke, token);
    },
    close() {
      closed = true;
      this.reset();
    },
  };
}

function revokeQuietly(revoke, token) {
  try {
    Promise.resolve(revoke(token)).catch(() => {});
  } catch {
    /* best effort: the token expires within the hour regardless */
  }
}

/** The Drive ids the user picked, from the Picker's callback payload. */
export function pickedDocsToIds(data) {
  if (!data || data.action !== 'picked' || !Array.isArray(data.docs)) return [];
  return data.docs.map((doc) => doc?.id).filter((id) => typeof id === 'string' && DRIVE_ID.test(id));
}

// ---------------------------------------------------------------------------
// DOM glue
// ---------------------------------------------------------------------------

const scripts = new Map();

function loadScript(src) {
  if (!scripts.has(src)) {
    scripts.set(
      src,
      new Promise((resolve, reject) => {
        const element = document.createElement('script');
        element.src = src;
        element.async = true;
        element.onload = () => resolve();
        element.onerror = () => {
          scripts.delete(src);
          reject(new Error('Could not load Google sign-in. Check your connection and try again.'));
        };
        document.head.appendChild(element);
      }),
    );
  }
  return scripts.get(src);
}

let tokenSource = null;
let tokenSourceClientId = null;
let listeningForSignOut = false;

/**
 * Drop the tab's Drive access: forget the token and the consent, revoke the
 * token with Google (best effort), and discard the token source. Called on
 * the app's sign-out (and an expired session), so a shared exam-room PC never
 * hands the next marker the previous one's Drive.
 */
export function forgetDriveAccess() {
  const source = tokenSource;
  tokenSource = null;
  tokenSourceClientId = null;
  source?.close();
}

// Auth transitions arrive as window events (as in changeStream.js), which
// keeps this module free of an import of auth.js. Registered with the first
// token source: nothing needs forgetting before one exists.
function listenForSignOut() {
  if (listeningForSignOut || typeof window === 'undefined' || !window.addEventListener) return;
  listeningForSignOut = true;
  window.addEventListener('osce:auth:expired', forgetDriveAccess);
  window.addEventListener('osce:auth:required', forgetDriveAccess);
}

function revokeWithGoogle(token) {
  window.google?.accounts?.oauth2?.revoke?.(token, () => {});
}

/** The tab's token source for this OAuth client (Google Identity Services token model). */
export function driveTokenSource(config) {
  if (tokenSource && tokenSourceClientId === config.clientId) return tokenSource;
  listenForSignOut();
  tokenSource?.close();
  tokenSourceClientId = config.clientId;
  tokenSource = createDriveTokenSource({
    revoke: revokeWithGoogle,
    request: async ({ prompt }) => {
      await loadScript(GIS_SRC);
      return new Promise((resolve, reject) => {
        const client = window.google.accounts.oauth2.initTokenClient({
          client_id: config.clientId,
          scope: config.scope,
          callback: (response) => {
            if (response?.error || !response?.access_token) {
              reject(new Error('Google sign-in was not completed.'));
              return;
            }
            resolve({ accessToken: response.access_token, expiresInSeconds: response.expires_in });
          },
          error_callback: (failure) => reject(new Error(failure?.type === 'popup_closed' ? 'Google sign-in was closed.' : 'Google sign-in failed.')),
        });
        client.requestAccessToken({ prompt });
      });
    },
  });
  return tokenSource;
}

/**
 * Open Google's Drive Picker (videos, several at once), starting in
 * `parentId` when given. Resolves the picked Drive ids; [] when cancelled.
 */
export async function openDrivePicker({ config, accessToken, parentId = null }) {
  if (!config.pickerApiKey) {
    throw new Error('The Google Drive picker is not configured on this server. Paste a Drive link instead.');
  }
  await loadScript(GAPI_SRC);
  await new Promise((resolve, reject) => {
    window.gapi.load('picker', { callback: resolve, onerror: () => reject(new Error('Could not load the Google Drive picker.')) });
  });
  const { picker } = window.google;
  return new Promise((resolve) => {
    const view = new picker.DocsView(picker.ViewId.DOCS)
      .setIncludeFolders(true)
      .setSelectFolderEnabled(false)
      .setMimeTypes('video/mp4,video/quicktime,video/x-matroska,video/webm,video/x-msvideo,video/x-m4v');
    if (parentId) view.setParent(parentId);
    let builder = new picker.PickerBuilder()
      .addView(view)
      .enableFeature(picker.Feature.MULTISELECT_ENABLED)
      .enableFeature(picker.Feature.SUPPORT_DRIVES)
      .setOAuthToken(accessToken)
      .setDeveloperKey(config.pickerApiKey)
      .setTitle('Choose station recordings')
      .setCallback((data) => {
        if (data.action === picker.Action.PICKED) resolve(pickedDocsToIds(data));
        else if (data.action === picker.Action.CANCEL) resolve([]);
      });
    if (config.appId) builder = builder.setAppId(config.appId);
    builder.build().setVisible(true);
  });
}
