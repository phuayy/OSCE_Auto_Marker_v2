# Importing recordings from Google Drive

A marker can fill an upload's video from Google Drive instead of from their
own computer. The browser sends only the case-study PDF; the **server**
downloads the video from the Drive API, so a slow home connection is out of the
path and a recording already in Drive is never downloaded and re-uploaded.

## How it works

1. The marker signs in to Google in a popup (Google Identity Services, token
   model) and either pastes a Drive link — to one recording or to a folder of
   them — or picks files in Google's Drive Picker.
2. `POST /api/uploads/drive/resolve {reference, accessToken}` reads the
   metadata (name, size, type, Drive's SHA-256) and says which files can be
   imported. A folder lists its files.
3. The upload is reserved as usual (`POST /api/uploads/initiate`), with the
   video declared at Drive's size and with Drive's SHA-256, and the PDF is sent.
4. `POST /api/uploads/{id}/files/{fileId}/import {driveFileId, accessToken,
   complete: true}` answers 202. A background task streams the file from
   `www.googleapis.com/drive/v3/files/<id>?alt=media` into the same part
   ledger a browser transfer fills (local storage) or straight into the
   object's key (GCS), then completes the upload itself. From there it is an
   ordinary upload: assembly, checksum, ffprobe, the playable copy, scoring.
5. The browser follows `GET /api/uploads/{id}` (`files[].uploadedBytes`,
   `files[].import`) until the upload is assembling. It may close at any time
   after step 4; the server finishes on its own.

Batch mode ("Several recordings") takes Drive files the same way: paste a
folder link, tick the recordings, **Add**.

## Safety

* The server never fetches the pasted link. It reads the id out of it
  (`app/domain/drive_reference.py`, mirrored in `src/lib/googleDrive.js`, both
  pinned to `test/fixtures/drive_references.json`) and calls the one fixed
  Drive API host. A redirect is followed only to `*.googleusercontent.com`.
* The user's Google access token lives in the tab's memory and in the request
  body of resolve/import; the server holds it only for the download and never
  stores or logs it. It is short-lived (about an hour).
* A Drive refusal is never answered as 401 (which would sign the user out of
  this app); an expired Google sign-in is a 403 that says to sign in again.
* The import is owner-gated like every other `/api/uploads/{id}` route, and
  the Drive file's size must match the declaration.

## Setting it up (Google Cloud console)

1. In a Google Cloud project, enable the **Google Drive API** and the
   **Google Picker API**.
2. **OAuth consent screen**: add the scope you will use (below). While the app
   is in *Testing*, add each marker's Google account as a test user.
3. **Credentials → OAuth client ID → Web application**: add this deployment's
   origin (e.g. `https://marker.example.edu`) under *Authorised JavaScript
   origins*. Copy the client id.
4. **Credentials → API key**: restrict it to the Picker API and to this site's
   HTTP referrer. Copy it.
5. Copy the project **number** (not the id) from the project dashboard.
6. Set, and restart the API:

```
GOOGLE_DRIVE_IMPORT_ENABLED=true
GOOGLE_OAUTH_CLIENT_ID=<client id>.apps.googleusercontent.com
GOOGLE_PICKER_API_KEY=<browser API key>
GOOGLE_CLOUD_PROJECT_NUMBER=<project number>
```

The page's Content-Security-Policy admits Google's sign-in and Picker origins
automatically when the feature is on (`app/core/security_headers.py`). If you
set `CONTENT_SECURITY_POLICY` yourself, add them there.

### Which scope

`GOOGLE_DRIVE_OAUTH_SCOPE` defaults to
`https://www.googleapis.com/auth/drive.readonly`, which is what lets a pasted
**folder** link list its recordings. Google classes it as *restricted*: fine
for an app in Testing mode with listed test users, but a public production app
needs Google's restricted-scope verification.

`https://www.googleapis.com/auth/drive.file` needs no verification but only
reaches files the user picked in the Drive Picker. With it, use **Browse
Drive** (a pasted folder link opens the Picker in that folder); a pasted link
to a file the user never picked answers "not found".

### Public files without sign-in (optional)

`GOOGLE_DRIVE_API_KEY` (a server-side key with the Drive API enabled) lets the
server read files shared as "Anyone with the link" when no token is sent.

## Verify

```
cd fastapi_backend && uv run --no-sync pytest tests/test_google_drive_reference.py tests/test_google_drive_client.py tests/test_drive_import.py
node --test test/googleDrive.test.mjs test/googleAuth.test.mjs test/driveImportSubmission.test.mjs
```
