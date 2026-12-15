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
 */
export function createDriveTokenSource({ request, now = () => Date.now() }) {
  let cached = null;
  let pending = null;
  let consented = false;
  return {
    async getAccessToken() {
      if (cached && cached.expiresAt - RENEW_MARGIN_MS > now()) return cached.accessToken;
      if (!pending) {
        pending = request({ prompt: consented ? '' : 'consent' })
          .then(({ accessToken, expiresInSeconds }) => {
            consented = true;
            cached = { accessToken, expiresAt: now() + Number(expiresInSeconds || 0) * 1000 };
            return accessToken;
          })
          .finally(() => {
            pending = null;
          });
      }
      return pending;
    },
    forget() {
      cached = null;
    },
  };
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

/** The tab's token source for this OAuth client (Google Identity Services token model). */
export function driveTokenSource(config) {
  if (tokenSource && tokenSourceClientId === config.clientId) return tokenSource;
  tokenSourceClientId = config.clientId;
  tokenSource = createDriveTokenSource({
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
