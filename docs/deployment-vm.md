# Deploying on a single VM (local storage)

One machine runs the API, the job queue, the GPU steps and — optionally — the
built frontend. Other devices open it in a browser and upload to it over the
network. This is the deployment the default settings are built for; the only
thing that stops it working out of the box is that those defaults bind
loopback, on purpose.

## What already works

Uploads never assume the browser is on the server. With `STORAGE_BACKEND=local`
the browser sends the video in parts to `PUT /api/uploads/{id}/parts/{n}`, the
API writes them under `storage/objects/.uploads/`, assembles them, verifies the
SHA-256 and hands the file to the pipeline. The client never names a path or a
URL; the server owns the disk. Every URL the frontend uses is relative
(`/api/...`, `/media/...`), resolved against whatever origin the page was
loaded from, and nothing in the upload path needs a secure context, so plain
`http://<vm-address>` from a phone or a laptop on the same network works.

What does not, until configured: the API listens on `127.0.0.1` and nothing
serves the built frontend.

## Steps

1. **Install** — as in [LOCAL_SETUP.md](../LOCAL_SETUP.md): `uv sync`
   (and `uv sync --frozen --project engines/cohere-transcribe` for the optional engine), `npm ci`, ffmpeg on PATH
   or in `FFMPEG_BIN`.

2. **Build the frontend once**: `npm run build` → `dist/`. Rebuild after every
   pull; the API serves whatever is there, no restart needed.

3. **`.env`** (copy `.env.example`). The lines that make it reachable:

   ```dotenv
   API_HOST=0.0.0.0            # every interface; or one address, e.g. 10.0.0.12
   API_PORT=8787
   SERVE_FRONTEND=true         # the API serves dist/ at /
   APP_PUBLIC_URL=http://10.0.0.12:8787     # what the browser loads; used in emailed links
   CORS_ALLOW_ORIGINS=http://10.0.0.12:8787 # same origin as above; clears the '*' warning
   STORAGE_ROOT=/var/lib/osce-marker        # data off the checkout (optional)
   ```

   The rest — credentials, the LLM keys, `AUTH_SECRET`,
   `CREDENTIAL_ENCRYPTION_KEY` — as for any install. `MAX_VIDEO_UPLOAD_MB`
   bounds a single upload; `UPLOAD_PART_SIZE_MB` is the size of each part the
   browser sends and matters again in step 6.

   **Database: SQLite is fine for one marker, not for a real cohort.**
   `DATABASE_URL` unset means SQLite — correct under concurrent access (WAL
   plus `ensure_write_locked`'s `BEGIN IMMEDIATE`), but still one writer, so
   upload parts, job events, session progress and notifications all serialise
   behind that one lock. A single marker never notices; several markers
   uploading and processing at once will feel it as queueing latency.
   `ENVIRONMENT=production` on SQLite prints a startup warning for exactly
   this, but the fix is cheapest decided before the first deploy: point
   `DATABASE_URL` at PostgreSQL instead (`postgresql+psycopg://...` — this repo
   installs psycopg, not asyncpg; see the `DATABASE_URL` row in CLAUDE.md's
   "Key Environment Variables" for the accepted schemes — an unrecognised one
   refuses to start rather than silently falling back to a local SQLite
   file) — no code
   change, migrations run the same way at startup. Reserve SQLite for a
   single-marker or evaluation deployment.

4. **Open the port** on the VM's firewall (`ufw allow 8787/tcp`; on Windows
   `netsh advfirewall firewall add rule name="OSCE AI Marker" dir=in action=allow protocol=TCP localport=8787`)
   and in the cloud provider's security group.

5. **Run it**: `uv run --no-sync python scripts/run_api.py` — or as a service:
   [deploy/systemd/osce-marker.service.example](../deploy/systemd/osce-marker.service.example).
   The startup log lists configuration warnings; a missing `dist/` is one of
   them.

   Check from another device: `curl http://10.0.0.12:8787/api/health` answers
   `{"ok": true}`, and `http://10.0.0.12:8787/` in a browser shows the login
   page.

6. **Optional: a reverse proxy** for TLS or a hostname —
   [deploy/nginx/osce-marker.conf.example](../deploy/nginx/osce-marker.conf.example).
   Three of its settings are load-bearing for this app and wrong by default in
   every proxy:

   | Setting | Why |
   |---|---|
   | request body limit ≥ `UPLOAD_PART_SIZE_MB` (`client_max_body_size 16m`) | nginx's default is 1 MB; every 8 MB part is refused before the API sees it |
   | no buffering and a long read timeout on `/api/events` | the change feed is an open SSE stream; buffering delays every event, the default 60 s timeout cuts it |
   | `TRUSTED_PROXY_COUNT=1` in `.env` | behind a proxy the socket peer is the proxy, so every login shares one rate-limit bucket until `X-Forwarded-For` is trusted to that depth |
   | `TRUSTED_PROXY_IPS=127.0.0.1` in `.env` | hop-counting alone cannot tell a header nginx added from one a client forged by reaching the API port directly; this names nginx's own address so only *its* `X-Forwarded-For` is trusted |

   With a proxy in front, put the API back on `API_HOST=127.0.0.1` — nothing
   else needs to reach it — and set `APP_PUBLIC_URL` / `CORS_ALLOW_ORIGINS` to
   the proxied origin.

## Resource admission and URL credentials

`RATE_LIMIT_RERUN_PER_HOUR=10` sets one shared hourly budget per signed-in
account for session rerun/process/auto-crop, clip assessment/export/recrop, job
rerun, and upload initiation. "Run selected" on a recording's clip list is one
`POST /sessions/{id}/clips/assess` for every selected clip and costs one unit, not
one per clip. Administrators have the same budget; changing IP,
session, or endpoint does not reset it. Only admitted work spends it: a request
the server refuses (the session is already in flight, the upload cap is reached,
the body is invalid, the server failed) gives its unit back, and so do a batch
whose every clip was refused and a crop saved on a clip not cut yet. Ownership
is checked before charging session/job operations. A request over the budget
returns HTTP 429 through the normal API error path; mutating requests are not
automatically retried by the browser.
The unchanged in-memory limiter resets on API restart and requires the existing
single-API-process deployment restriction. It is not a distributed billing quota.

`MAX_CONCURRENT_UPLOADS_PER_USER=3` independently caps active uploads per account.
Admission counts persisted `uploads.status` under the same transaction that
creates the upload, session, and waiting job. PostgreSQL serializes admission on
the account row; SQLite uses `BEGIN IMMEDIATE`. Unexpired `initiated`/`uploading`/
`failed` records and all `assembling` records consume capacity. Failed uploads
retain their reservation because their parts can be retried through `/complete`;
abort them to release it immediately. Committed, aborted, and expired uploads
release capacity. Expired transfers do not block a new transfer, but expired
assembly still does until it finishes or recovery marks it failed. Values below one for
either knob are clamped to one, not interpreted as disabling protection.

These controls bound admission, not exact GPU time or money: jobs differ in cost,
clip exports may contain multiple clips, and committed uploads release their
transfer slots before processing finishes. Existing queue concurrency and file
size limits still apply. Adjust the hourly budget for legitimate cohort marking.

**The hourly budget is per account, not a shared pool — plan capacity from
`GPU_SLOTS` instead.** Every signed-in marker gets their own `RATE_LIMIT_RERUN_PER_HOUR`
budget, so N markers marking at once can admit up to N times that many expensive
operations in the same hour; nothing here caps the *total* rate across accounts.
That is by design — it is an abuse guard, not a capacity plan. Actual throughput
is bounded elsewhere and shared by everyone regardless of how many accounts are
admitting work: `GPU_SLOTS` (default 1) serialises the one step that needs the
accelerator (transcription, person detection) and `JOB_WORKER_CONCURRENCY`
bounds jobs in flight. A larger cohort does not overrun the machine — GPU-bound
jobs still queue for the lease — but it does mean queue latency grows roughly
with the number of markers running sessions at the same time, not just with
upload volume. `GET /api/admin/health/diagnostics` (admin-only) reports the
GPU lease's current `inUse`/`waiting` counts, which is the number to watch if
sessions feel slow to start under load.

Bearer tokens are accepted only in the `Authorization` header, never through
`?token=` (including media and SSE). The frontend never downgrades a failed
stream-ticket request to a bearer URL; media reports unavailable and live updates
use their normal reconnect path. Rebuild the frontend when deploying this change.

Keep the nginx `log_format` unchanged. Application-generated query strings are
**free of long-lived bearer tokens, not credential-free**: `/media/*` and SSE
still use short-lived `?ticket=` credentials. Access logs containing those URLs
remain sensitive until ticket expiry; restrict log access and retention. Emailed
invitation and reset tokens never appear in a request path (the browser posts
them in the body), and the API's own access log redacts one if an old client
sends it there. TLS is required on shared networks.

## Backup and data retention

**Two things make up all of this deployment's state, and a backup is only
consistent if both are captured together.** The database (session rows,
assessment results, accounts, settings) and `STORAGE_ROOT` (uploaded videos,
case-study PDFs, transcripts, score JSON — everything a session's payload
points at by `absolutePath`). Restoring one without the other breaks artifact
reads: a database from before a video was deleted, replayed against a
storage tree from after, points at a file that is no longer there, and vice
versa. Snapshot both at the same time, on the same schedule. To restore, stop
the app, put the files back first and the database last: with SQLite the copy
of `STORAGE_ROOT` contains a database of its own
(`database/*.sqlite3`, `-wal`, `-shm`), which must not land on the one you
restore. Leave that folder out of the copy
([deploy/windows/README.md](../deploy/windows/README.md), "Restoring a backup",
has the commands for Windows).

- **SQLite** (the single-marker default): the file lives at
  `STORAGE_ROOT/database/*.sqlite3`. It is written in WAL mode, so a plain
  file copy taken while the API is running can capture a torn, unusable
  snapshot — use `sqlite3 <path> ".backup <dest>"` (SQLite's own online
  backup, safe against a live writer) or stop the process first for a plain
  copy.
- **PostgreSQL** (the multi-marker deployment): back it up the way you back
  up any other Postgres database — `pg_dump` for a logical snapshot,
  `pg_basebackup` / your provider's automated snapshots for a physical one.
  Nothing here is OSCE-AI-Marker-specific.
  `scripts/backup_database.py --restore <dump> --confirm` puts a dump back all or
  nothing: exit 0, or exit 2 with the database as it was. Give this app a
  database of its own, owned by its role: the restore first drops **every table in
  the app's schema**, another application's included, with the views and foreign
  keys (in any schema) that use them, and only what is in the dump comes back. Grants are not restored;
  repeat any `GRANT` you made to another role, such as a read-only reporting one.
- **When that restore is refused for something that is not the app's** (`must be
  owner of extension …`, `must be owner of table …`: an extension a superuser
  installed, another owner's table in another schema), or because the app lives in
  a schema other than `public` (`permission denied for database …`: its role does
  not own the database; `cannot drop schema …`: something that is not in the dump
  was added there), the live data is untouched. Restore by hand into a new, empty
  database instead:

  ```bash
  createdb --owner=<app role> osce_restored        # as a superuser
  pg_restore --no-owner --no-privileges --dbname=postgresql://<app role>@<host>/osce_restored <dump>
  ```

  For an app in a schema of its own, also run `ALTER ROLE <app role> IN DATABASE
  osce_restored SET search_path = <schema>` as a superuser.
  An error that names only that extension or table can be ignored; any other
  cannot. Then point `APP_DATABASE_URL` at the new database and run
  `npm run db:check` before starting the app.
- **`STORAGE_ROOT`**: a filesystem backup (`rsync`, a snapshotting volume) on
  `STORAGE_BACKEND=local`. On `STORAGE_BACKEND=gcs` the bytes live in the
  bucket, not on this VM — back up the bucket with GCS's own tools (object
  versioning, a scheduled bucket-to-bucket copy), and only the local
  `GCS_CACHE_ROOT` (a disposable, re-downloadable copy) stays out of scope.
- **`AUTH_SECRET` and `CREDENTIAL_ENCRYPTION_KEY` are part of the backup too**,
  even though they are `.env` values, not rows. Every operator-saved LLM
  provider key is AES-256-GCM ciphertext keyed off `CREDENTIAL_ENCRYPTION_KEY`
  (or `AUTH_SECRET` when that is unset) — restore the database without the
  same key material and every saved key comes back unreadable (the settings
  screen shows it as needing re-entry, same as a rotated key), not merely
  missing.

**The video-retention sweep is a scheduled deletion, not a backup or a
substitute for one.** `SESSION_VIDEO_RETENTION_DAYS` (default 365; `0`
disables it) deletes a session's stored video (and, for a long recording, every clip cut from it; the clip assessments keep their marks) — the one artifact that is both
the biggest thing on disk and the one carrying a student's face and voice —
that many days after the session was created, on a timer
(`SESSION_RETENTION_SWEEP_INTERVAL_SECONDS`, default every 6 hours; see
`core/config.py`). It never touches the transcript, scores or feedback a run
produced, so the assessment record a deployment needs to keep — the marks,
not the recording — outlives the video indefinitely. A session whose video is in use (a run, a
clip export, a playable copy being made) is skipped and purged by a later
sweep. It runs automatically;
the only decision an operator makes is the window (or turning it off for a
deployment with its own, longer-lived policy). A request to erase a session
entirely — video, transcript, scores, everything — is `DELETE
/api/sessions/{id}` (see **Session storage lifecycle contracts** in
[CLAUDE.md](../CLAUDE.md)), not this sweep. Neither reaches a backup: the
Windows nightly backup keeps a deleted file for up to `backupRetentionDays`
more ([deploy/windows/README.md](../deploy/windows/README.md), "Files deleted
from storage").

## Two things to know

**Plain HTTP is fine for uploads, not for secrets.** The bearer token and the
provider API keys entered in Settings travel over whatever the page is served
on. On a shared network put TLS in front (step 6). The one browser feature
that needs HTTPS is the copy-to-clipboard button on the webhooks page.

**Local storage is one filesystem.** The API, the job queue and every
subprocess read the same `STORAGE_ROOT`, which is what makes a single VM
simple. It is also the limit: a Hatchet worker on a *second* machine never
sees the uploaded parts. That deployment is what `STORAGE_BACKEND=gcs` is for
(see `.env.example`), not a bigger disk.
