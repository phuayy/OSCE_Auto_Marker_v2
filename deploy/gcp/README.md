# On-demand hosting on Google Cloud

The whole marker runs on **one GPU VM** that is off most of the time. A tiny
**start gate** on Cloud Run is the address people bookmark:

1. They open the gate. It says whether the marker is running.
2. If it is off, they sign in with Google and press **Start the marker**.
3. The page shows each stage of the start (reserving the GPU machine,
   starting the operating system, preparing the database, loading) with the
   time elapsed and an estimate of what is left.
4. When the marker answers, the page sends them to its normal login.
5. Once nobody has used the marker for `IDLE_SHUTDOWN_MINUTES` and no job is
   queued or running, the VM switches itself off. A stopped VM bills only its
   disk; all data stays on it.

```
Browser ──► Cloud Run: start gate (min instances 0)
               │  Compute API: get / start / guest attributes
               ▼
            GCE VM with GPU: the whole app (API + frontend + local queue + Postgres or SQLite)
               │  writes its boot stage to the guest attribute osce/boot
               └─ switches itself off when idle
```

How long a start takes depends on the machine and the image. Expect a few
minutes. The gate measures every start (from the VM's start time to the app
reporting ready) and uses the median of the recent ones as its estimate.

"Ready" needs the readiness probe to pass *and* the VM not to be saying
`updating` (the install script is replacing the app) or `stopping` (an idle
shutdown is under way) in `osce/boot`: the old app keeps answering until the
moment it is stopped, so the probe alone would send people to a dying app.
A value left from the previous run is ignored. When setup re-runs it counts
the GPU its own running VM holds as available, so the L4 profile is kept.

## Automated setup

`bash deploy/gcp/setup.sh` does every step below in a project of your choice,
from Google Cloud Shell, with no local installs. A non-technical walkthrough
(with an *Open in Cloud Shell* link) is [QUICKSTART.md](QUICKSTART.md).
`bash deploy/gcp/teardown.sh` removes it again. The rest of this page is what
the script does, for anyone setting it up by hand or debugging it.

| Step in this guide | What `setup.sh` does |
|---|---|
| Project, billing, APIs | Picks or creates the project, links a billing account, enables Compute, Cloud Run, Cloud Build, Artifact Registry, Secret Manager, IAM and Storage |
| GPU and zone | Reads the region's L4/T4 quota and picks a zone offering both, so the T4 fallback can work. It sets `GATE_MACHINE_PROFILES` to whichever of `g2-standard-8` and `n1-standard-8+nvidia-tesla-t4` have quota. With no quota it stops and says which quotas to request |
| 1. The VM | Creates a Deep Learning VM image (NVIDIA driver preinstalled; newest CUDA 12.8+ family) on a `pd-balanced` disk (N1-compatible), with guest attributes on, a static IP and its own service account. Its startup script ([setup/vm-startup.sh](setup/vm-startup.sh)) installs the app on first boot: ffmpeg, PostgreSQL, uv, Node 22, `uv sync`, `npm run build`, the systemd unit from `deploy/systemd/`, the shutdown sudoers rule and the `.env` above. On later boots it does nothing unless setup shipped a new code bundle |
| Backups | Creates the snapshot schedule `osce-marker-daily` and attaches it to the VM's disk. An existing deployment gets it on its next `setup.sh` or `setup.sh --update` (see **Daily backups** below) |
| HTTPS and DNS | Caddy on the VM gets its own certificate. With no `--domain`, the name is `<ip>.sslip.io`, which resolves to the static IP with no DNS setup. `TRUSTED_PROXY_COUNT=1` and `TRUSTED_PROXY_IPS=127.0.0.1` are set for it |
| 2. The gate | Creates `osceGate` (bound on the instance only) plus `osceGateOps` (`compute.zoneOperations.get`, on the project), the session secret in Secret Manager and a history bucket. It deploys the gate with `--env-vars-file`, because `--set-env-vars` splits the profile list at its comma |
| Google sign-in | **Not automatable.** Google has no API for OAuth Web clients. The script prints the clicks and the exact origin (`https://osce-gate-<project-number>.<region>.run.app`, Cloud Run's deterministic URL), then waits for the client ID |
| Weights | `TRANSCRIPTION_PREFETCH_MODELS` (on by default) downloads them in the background on the first boot |

Settings that are not secret are saved to `gs://<project>-osce-deploy/config.env`, so a run from another computer finds them. Secrets (first admin password, gate cookie key, HuggingFace token) are in Secret Manager. `AUTH_SECRET`, `CREDENTIAL_ENCRYPTION_KEY` and the database password are generated on the VM once, in `/var/lib/osce-marker/secrets.env`, and never leave it. Put your own `.env` overrides in `/var/lib/osce-marker/extra.env` (see **Your own settings** below). `setup.sh --update` ships the current commit; the VM applies it on its next start. `setup.sh --no-gate` builds everything except the start page and its Google sign-in client: the VM is created and started as usual, and once it has switched itself off you start it with `gcloud compute instances start osce-marker --zone <zone>`. Run setup again without the flag to add the start page.

### Your own settings (`extra.env`)

`/var/lib/osce-marker/extra.env` holds `NAME=value` lines. They win over the values setup generates, survive updates, and are read at each install or update, not at every start.

- **No comment after a value.** `NAME=5  # why` sets the value to `5  # why`. Put comments on their own line, starting with `#`.
- **The first of two lines with the same name wins**, so change a line rather than adding a second one.
- **A blank value does not clear a generated one.** `NAME=` is as if the line were not there.
- **Switching off.** `IDLE_SHUTDOWN_MINUTES` must be a plain number (`0` means never switch off). Any other `IDLE_SHUTDOWN_` line is ignored, so a typing mistake cannot leave the GPU running; `/var/log/osce-install.log` then says `IGNORED line`.
- **Lines from before this version.** They used to have no effect when setup generated the same name. They take effect at the next update, so read the file through before you update.

### The optional Cohere Transcribe engine (`--cohere`)

WhisperX is installed by default. Cohere Transcribe has a Python environment of its own (`engines/cohere-transcribe`), because it needs package versions WhisperX cannot use. Until it is installed, Settings → Transcription shows it as unavailable and a run that selects it goes to WhisperX (the transcription step then records `fallbackFrom`).

```bash
bash deploy/gcp/setup.sh --update --cohere     # existing deployment
bash deploy/gcp/setup.sh --cohere              # or on a first setup
```

The choice is saved as `ENGINES=cohere-transcribe` in `config.env` and sent to the VM as the `osce-engines` metadata. Every later run and `--update` keeps it, and `--no-cohere` removes it. The VM brings the environment in line at every start, after the app is serving, so the app never waits for it: right after an install or update the engine takes a few more minutes to become available. If it cannot be installed the app is unaffected, `/var/log/osce-install.log` says why, and the next start tries again. Once installed, choose it in Settings → Transcription. The weights are downloaded on the first Cohere run, or at boot once it is the selected engine.

A deployment that used the former `--canary` option loses that engine at its next update: Canary-Qwen was removed, and a selection that still names it means WhisperX.

## What counts as "in use"

Implemented in `fastapi_backend/app/services/idle_shutdown_service.py` and
`app/core/activity.py`.

- **A signed-in person acting**: any authenticated request, except the ones
  an open tab makes on its own (the change stream, the notification poll,
  stream tickets, health probes). A forgotten browser tab does not keep the
  GPU running overnight.
- **Work in flight**: a job queued or running, or an upload assembling. This
  also restarts the window, so the marker stays up for a full
  `IDLE_SHUTDOWN_MINUTES` after the last job finishes.
- An upload in progress sends a request per part, so it counts as activity
  too.

Admins can see the countdown in `GET /api/admin/health/diagnostics` under
`idleShutdown`.

## When a start or an update goes wrong

Idle shutdown lives inside the app, so a VM whose app never gets healthy would
bill its GPU until someone noticed. Two host-level safety nets, both in
[setup/vm-startup.sh](setup/vm-startup.sh) and both independent of the app:

- **Boot watchdog.** Installed on every boot, before any step that can fail,
  as `osce-boot-watchdog.timer` (checks every 10 minutes). If the marker never
  answered `/api/health/ready` within `osce-watchdog-minutes` of boot (instance
  metadata, default 60), it publishes `failed` to the guest attribute
  `osce/boot` (the start page then says the marker did not finish starting) and
  runs `shutdown -h now`. Once the app has been ready it stays quiet, because
  the app's own idle shutdown owns the VM; it only fires again if the app then
  stops answering for three checks in a row (about 30 minutes: a crash-loop, not
  a restart).
- **Delayed power-off after a failed install or update.** The failure is
  reported (`osce/install`, `failed <step>`) and, unless the previous version is
  serving again, `shutdown -h +15` is scheduled (`osce-failure-grace-minutes`).
  The install log prints how to keep the machine up to investigate:
  `sudo shutdown -c` and `sudo systemctl stop osce-boot-watchdog.timer` (the
  watchdog would otherwise power it off at its next check).
  Log: `/var/log/osce-install.log`.

**An update is a transaction.** The old code is not deleted until the new app
answers ready.

1. The new bundle is downloaded and unpacked beside the old code.
2. The old app is stopped and the database is backed up with
   `scripts/backup_database.py` (SQLite online backup or `pg_dump`) into
   `/var/lib/osce-marker/backups/pre-update-<time>-<old bundle>/`. The three
   newest are kept. If the backup fails the update is abandoned, the old app is
   restarted and `osce/install` says `failed backup rolled-back`.
3. The old tree becomes `/opt/osce-marker.old`; the new one is installed and
   started (the app runs Alembic at boot).
4. Ready: `.old` is deleted, the new bundle is recorded, old backups are pruned.
   Not ready, or any step failing: the new copy is moved to
   `/opt/osce-marker.failed` (kept for inspection), the old code and its
   environments are put back, the database is restored from the backup (only if
   the new app may have started), the old app is restarted, and the install
   reports `failed <step> rolled-back`. The recorded bundle stays the old one, so
   the next start tries the update again.
5. If the rollback itself fails nothing is deleted, `failed <step>
   rollback-failed` is reported, the delayed power-off applies, and later
   updates are refused (`/var/lib/osce-marker/update-needs-operator`) until an
   operator fixes the VM and removes that file.

## Daily backups

Videos, scores, accounts and the database all live on the VM's one disk.
`setup.sh` gives that disk a daily snapshot, taken by Google between 18:00 and
19:00 UTC and kept for 14 days (`OSCE_SNAPSHOT_DAYS` and `OSCE_SNAPSHOT_TIME` in
[setup/common.sh](setup/common.sh); change the days and run setup again).
A new number of days applies to snapshots taken from then on. The ones that
already exist keep the days they were made with, so delete those by hand if they
must go sooner.

- **The VM can be off.** The schedule belongs to the disk, not to the VM.
  Check it once, the day after setup:
  `gcloud compute snapshots list --filter=labels.osce_backup=daily`.
- **Deleted videos stay in the snapshots.** A video deleted in the app, or
  removed by `SESSION_VIDEO_RETENTION_DAYS`, can still be recovered from a
  snapshot for up to 14 more days. Google then keeps the deleted snapshot in the
  project's [recycle bin](https://docs.cloud.google.com/compute/docs/disks/retain-deleted-resources)
  for 3 days more, whether the schedule, you or `teardown.sh` deleted it. So
  count about **17 days** in what you tell students. The same goes for
  transcripts, scores and accounts. Anyone who may read snapshots in the project
  can read this data. The snapshots are stored in the VM's own region.
- **To remove something at once**, delete the snapshots that hold it and then
  empty them from the recycle bin. This cannot be undone:

  ```bash
  gcloud compute snapshots list --filter=labels.osce_backup=daily
  gcloud compute snapshots delete NAME ...
  gcloud beta compute recoverable-snapshots list --format="yaml(name, purgeTimestamp, originalResource)"
  gcloud beta compute recoverable-snapshots delete RECOVERABLE_NAME
  ```

  The name in the recycle bin is the one its list shows. Setup leaves the bin's
  3 days as they are, because the setting covers the whole project. To turn the
  bin off for standard snapshots deleted from then on (not for those already in
  it): `gcloud beta compute snapshot-recycle-bin-policy update --set-rule=default --standard-snapshots-retention-duration-days=0`.
  The recycle bin is a Google preview feature, so check
  [its page](https://docs.cloud.google.com/compute/docs/disks/configure-recycle-bin)
  if a command is refused.
- **Cost.** About US$0.05 per GB per month. The first snapshot holds what is in
  use on the disk and later ones only what changed, so expect a few US dollars a
  month, up to about US$10 for a full 200 GB disk, plus the videos deleted in
  the last 14 days.
- **Permissions.** No extra Google Cloud service is needed. The person who runs
  setup needs *Compute Instance Admin (v1)*, which an owner or editor has. The
  VM's and the gate's own accounts get nothing new.
- **Removal.** `teardown.sh` deletes the VM with its disks, checks that the
  disks are gone, and then deletes their scheduled snapshots. If a run stops half
  way, run it again on the same computer and it finishes the rest. The recycle
  bin still holds the snapshots for 3 days. With `--keep-disk` it keeps the
  disks, their snapshots and the schedule.
- **What it leaves, it lists.** At the end it names every disk that still exists
  in the project: the marker's (backed up by the schedule, or on the VM until
  now) with the commands to remove them, and any other as possibly the marker's,
  because it cannot tell. Scheduled snapshots it does not know to be of a disk it
  deleted (one you kept earlier, the old one after a restore, or after a second
  run from another computer) are listed and left. The schedule then stays too,
  because a snapshot whose schedule is gone never expires. Snapshots you took by
  hand hold student data as well and are never touched: look for them with
  `gcloud compute snapshots list`.

To go back to a snapshot, with the VM switched off:

```bash
gcloud compute disks create osce-marker-restored --zone ZONE --type pd-balanced --source-snapshot SNAPSHOT
gcloud compute instances detach-disk osce-marker --zone ZONE --disk osce-marker
gcloud compute instances attach-disk osce-marker --zone ZONE --disk osce-marker-restored --boot
bash deploy/gcp/setup.sh --update      # also gives the new disk its daily backup
```

Keep the old disk until the marker works on the new one, then delete it: it goes
on being backed up, and `teardown.sh` lists it but leaves it.

## 1. The VM

Create a GPU VM (for example `g2-standard-8` with one L4) from an image with
the NVIDIA driver installed. Then:

- **Enable guest attributes** so the app can publish its boot stage:
  `gcloud compute instances add-metadata osce --zone ZONE --metadata enable-guest-attributes=TRUE`
- **Reserve a static external IP** and point a DNS name at it, so the gate's
  link never changes. Serve the app over HTTPS, either with the
  nginx example in `deploy/nginx/` plus a certificate, or with the Cloudflare
  tunnel in `deploy/cloudflared/`.
- Install the app as in `docs/deployment-vm.md` and run it as a service
  (`deploy/systemd/osce-marker.service.example`), so it starts on every boot.
  Bake the WhisperX weights into the disk by running one transcription before
  you rely on the gate, so a start never waits for a multi-GB download.

Add to the app's `.env`:

```
SERVE_FRONTEND=true
IDLE_SHUTDOWN_MINUTES=30
BOOT_STAGE_REPORTING=true
# default; shown for clarity
IDLE_SHUTDOWN_COMMAND=sudo -n /usr/sbin/shutdown -h now
```

Let the service user run that one command without a password
(`sudo visudo -f /etc/sudoers.d/osce-shutdown`):

```
osce ALL=(root) NOPASSWD: /usr/sbin/shutdown -h now
```

A shutdown from inside the guest leaves the instance **stopped**
(`TERMINATED`), exactly as if it were stopped from the console.

## 2. The gate

Everything is in `deploy/gcp/gate/`.

**Google sign-in.** In *APIs & Services → Credentials*, create an OAuth client
ID of type *Web application*. Add the gate's URL (after the first deploy) as an
*Authorized JavaScript origin*. Use the client ID as `GATE_GOOGLE_CLIENT_ID`.

**A service account that can only start this VM:**

```bash
gcloud iam roles create osceGate --project PROJECT \
  --permissions=compute.instances.get,compute.instances.start,compute.instances.getGuestAttributes,compute.zoneOperations.get,compute.instances.setMachineType,compute.instances.setMachineResources
gcloud iam service-accounts create osce-gate --project PROJECT
gcloud compute instances add-iam-policy-binding osce --zone ZONE \
  --member=serviceAccount:osce-gate@PROJECT.iam.gserviceaccount.com \
  --role=projects/PROJECT/roles/osceGate
```

`compute.zoneOperations.get` is project-level, so also grant the role on the
project, or grant `roles/compute.viewer` there if you prefer a predefined role
for the read side.

**Deploy:**

```bash
cd deploy/gcp/gate
gcloud run deploy osce-gate --source . --region REGION \
  --service-account osce-gate@PROJECT.iam.gserviceaccount.com \
  --allow-unauthenticated --min-instances 0 --max-instances 1 \
  --set-env-vars GATE_PROJECT=PROJECT,GATE_ZONE=ZONE,GATE_INSTANCE=osce \
  --set-env-vars GATE_APP_URL=https://marker.example.org \
  --set-env-vars GATE_GOOGLE_CLIENT_ID=xxxx.apps.googleusercontent.com \
  --set-env-vars GATE_ALLOWED_DOMAINS=school.edu \
  --set-env-vars GATE_ALLOWED_EMAILS=someone@gmail.com \
  --set-secrets GATE_SESSION_SECRET=osce-gate-session:latest
```

`--allow-unauthenticated` is right here: the page must load for people
who are not signed in yet. The gate itself checks the allowlist before it
starts anything.

| Variable | Required | Meaning |
|---|---|---|
| `GATE_PROJECT` / `GATE_ZONE` / `GATE_INSTANCE` | yes | The VM to start |
| `GATE_APP_URL` | yes | Where people are sent once it is ready (the app's HTTPS address) |
| `GATE_PROBE_URL` | no | Where the gate checks `/api/health/ready`; defaults to `GATE_APP_URL` |
| `GATE_GOOGLE_CLIENT_ID` | yes | OAuth Web client ID for Google sign-in |
| `GATE_ALLOWED_EMAILS` / `GATE_ALLOWED_DOMAINS` | one of them | Who may start it. Both empty means nobody can |
| `GATE_SESSION_SECRET` | yes | 32+ random characters, signs the gate's cookie. Keep it in Secret Manager |
| `GATE_HISTORY_BUCKET` | no | GCS bucket for start durations, so the estimate survives the gate scaling to zero. The service account needs object read/write on it |
| `GATE_EXPECTED_START_SECONDS` | no | Estimate before any start has been measured (default 240) |
| `GATE_APP_NAME` | no | Title on the page |
| `GATE_MACHINE_PROFILES` | no | GPU machines to try, in order (see **GPU fallback** below). Empty: start the VM as it is |

The gate's tests run with the app's suite:
`cd fastapi_backend && uv run --no-sync pytest tests/test_start_gate.py tests/test_idle_shutdown.py`.

## GPU fallback: L4 first, T4 when no L4 is free

A zone runs out of a GPU model from time to time, and the start then fails
with `ZONE_RESOURCE_POOL_EXHAUSTED`. Set

```
GATE_MACHINE_PROFILES=g2-standard-8, n1-standard-8+nvidia-tesla-t4
```

and every start does this (`gate/osce_gate/hardware.py`):

1. Switch the stopped VM to the first profile if it is not already on it
   (`g2-standard-8`, which carries one L4), and start it.
2. If Google Cloud answers "no GPU free" (or "GPU quota used up"), switch the
   still-stopped VM to the next profile (`n1-standard-8` + one T4) and start
   that instead.
3. If none is free, the page says which GPUs it tried and offers *Try again*.

Each start begins at the top of the list again, so a VM that fell back to a T4
yesterday goes back to an L4 today. Any other start failure is reported as it
is, without trying the next profile. The page shows which GPU the marker is
running on, and says so when it is the fallback. Switching takes a few seconds
per step, so a fallback start costs about a minute more than a normal one.

Only the machine type and GPU change. The disk, its data, the static IP and the
DNS name stay the same, because all of them stay in the same zone. Profiles in
another zone are not supported: a disk belongs to one zone, so moving the VM
means snapshotting and recreating the disk, which is a migration, not a start.

The same logic from a terminal, instead of `gcloud compute instances start`:

```bash
cd deploy/gcp/gate
uv run --no-project --with google-auth --with requests \
  python -m osce_gate.cli --project PROJECT --zone asia-southeast1-b --instance osce-marker
```

### One-time setup for the fallback

1. **Disk type.** N1 machines cannot boot from Hyperdisk. Check that the boot
   disk is `pd-balanced` or `pd-ssd`:
   `gcloud compute disks describe osce-marker --zone ZONE --format='value(type)'`.
2. **T4 quota.** In *IAM & Admin → Quotas*, check *NVIDIA T4 GPUs* for the
   region is at least 1 (and *GPUs (all regions)* at least 1). New projects
   often have 0.
3. **Gate permissions.** Add `compute.instances.setMachineType` and
   `compute.instances.setMachineResources` to the gate's role:
   `gcloud iam roles update osceGate --project PROJECT --add-permissions=compute.instances.setMachineType,compute.instances.setMachineResources`
4. **Rehearse the T4 once** while the VM is stopped, so a problem shows up
   now rather than on a busy morning: run the CLI above with
   `--profiles "n1-standard-8+nvidia-tesla-t4"`, check that the marker
   transcribes a short video, stop the VM, then run the CLI again without
   `--profiles` to go back to the L4.
5. **Deploy the gate** again with `GATE_MACHINE_PROFILES` added to its
   `--set-env-vars`.

### Running on a T4

The app needs no change. A T4 has 16 GB of video memory (an L4 has 24 GB),
and one job at a time holds the GPU (`GPU_SLOTS=1`):

| Step | Model | Video memory | On a T4 |
|---|---|---|---|
| Transcription | WhisperX `large-v3`, `float16` | about 4-5 GB with alignment and diarisation | fits; about 1.5-2x slower than on an L4 |
| Person detection | RT-DETRv2 r18 | about 1.5 GB | fits |
| Cohere Transcribe (optional engine) | 2.0 | about 4-5 GB in 16-bit | fits; it uses `float16` there, because the T4 has no native bfloat16. Not yet tried on a real T4 |

The CUDA stack carries over: the same NVIDIA driver supports both cards, and
the PyTorch cu128 wheels and CTranslate2 (WhisperX) include the T4's compute
capability 7.5. `n1-standard-8` has 30 GB of RAM against 32 GB on
`g2-standard-8`, which is ample. Keep `WHISPERX_COMPUTE_TYPE=float16`; if you
raised `WHISPERX_BATCH_SIZE` for the L4, 8 or below is safe on a T4.

## Limits worth knowing

- **GPU capacity.** A zone can run out of GPUs. The start then fails with
  `ZONE_RESOURCE_POOL_EXHAUSTED`, and the page says so in plain words and
  offers *Try again*. `GATE_MACHINE_PROFILES` (above) falls back to another
  GPU in the same zone first. If both run out often, use a reservation, or
  move to a zone with more capacity.
- **Two accounts.** People sign in twice: once with Google at the gate (it
  costs money to start the machine), then with their marker account in the
  app. The app's accounts live on the VM, which is off when the gate needs
  to decide.
- **Nobody is warned before shutdown.** The window only closes after
  `IDLE_SHUTDOWN_MINUTES` with no action from anyone, so a person who comes
  back after that finds the page unreachable and starts it again from the
  gate.
