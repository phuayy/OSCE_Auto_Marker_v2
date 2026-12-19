from __future__ import annotations

import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from app.core.env import read_bool_env, read_csv_env, read_float_env, read_int_env
from app.domain.enums import PlaybackEncoder
from app.domain.session_names import SESSION_NAME_MAX_LENGTH
from app.pipeline.audio_filters import validate_filter_chain
from app.database.db_url import (
    POSTGRES_SCHEMES,
    SQLITE_SCHEMES,
    looks_like_a_url,
    normalize_database_url,
)


def load_env_file(root_dir: Path, file_name: str = ".env") -> bool:
    env_path = root_dir / file_name
    if not env_path.exists():
        return False

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if not key.replace("_", "").isalnum() or key[0].isdigit():
            continue
        if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
            value = value[1:-1]
        if os.getenv(key) in {None, ""}:
            os.environ[key] = value
    return True


PROJECT_ROOT = Path(__file__).resolve().parents[3]
load_env_file(PROJECT_ROOT)

# Where uvicorn listens. Loopback is the development default: the Vite dev
# server proxies to it and nothing else on the network can reach a half-set-up
# instance. A deployment that other devices upload to binds 0.0.0.0 (or one
# interface) through API_HOST — see docs/deployment-vm.md. Both the launcher
# (scripts/run_api.py) and Settings read these, so the two cannot disagree.
DEFAULT_API_HOST = "127.0.0.1"
DEFAULT_API_PORT = 8787
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def server_bind_from_env() -> tuple[str, int]:
    """``(host, port)`` the API should listen on, from API_HOST / API_PORT.

    Read after the .env file above has been applied, so a launcher that imports
    this module gets the same answer whether the values came from the shell or
    from the file.
    """
    host = os.getenv("API_HOST", "").strip() or DEFAULT_API_HOST
    return host, read_int_env("API_PORT", DEFAULT_API_PORT)


def winget_packages_dir() -> Path:
    """Root of winget's per-user package installs; a non-existent path when unset."""
    local_appdata = os.getenv("LOCALAPPDATA", "").strip()
    if os.name != "nt" or not local_appdata:
        return Path("winget-packages-root-not-available")
    return Path(local_appdata) / "Microsoft" / "WinGet" / "Packages"


def resolve_binary_from_candidates(
    env_value: str | None,
    fallback_command: str,
    candidates: list[Path] | None = None,
) -> str:
    explicit_value = str(env_value or "").strip()
    if explicit_value:
        explicit_path = Path(explicit_value).expanduser()
        has_path_marker = explicit_path.is_absolute() or any(separator in explicit_value for separator in ("/", "\\"))
        if has_path_marker:
            return str(explicit_path)
        if shutil.which(explicit_value):
            return explicit_value

    for candidate in candidates or []:
        if candidate.exists():
            return str(candidate)

    return explicit_value or fallback_command


# Name of the panel sub-directory under ``scores/``. One string in one place:
# it is both the filesystem segment and the URL segment the /media/scores mount
# serves a panel's sheets at.
SCORES_PANEL_SUBDIRECTORY = "panel"


@dataclass(frozen=True)
class StoragePaths:
    root_dir: Path
    # Provide storage_root_override to redirect ALL data storage outside the project tree.
    # Set via the STORAGE_ROOT env var; defaults to {root_dir}/storage.
    storage_root_override: Path | None = None

    @property
    def storage_root(self) -> Path:
        return self.storage_root_override if self.storage_root_override is not None else self.root_dir / "storage"

    @property
    def sessions_dir(self) -> Path:
        return self.storage_root / "sessions"

    @property
    def input_videos_dir(self) -> Path:
        return self.storage_root / "input" / "videos"

    @property
    def input_case_studies_dir(self) -> Path:
        return self.storage_root / "input" / "case_studies"

    @property
    def input_rubrics_dir(self) -> Path:
        return self.storage_root / "input" / "rubrics"

    @property
    def output_audio_dir(self) -> Path:
        return self.storage_root / "output" / "audio"

    @property
    def output_audio_professionalism_dir(self) -> Path:
        return self.storage_root / "output" / "audio_professionalism"

    @property
    def output_whisperx_dir(self) -> Path:
        return self.storage_root / "output" / "whisperx"

    @property
    def output_transcripts_dir(self) -> Path:
        return self.storage_root / "output" / "transcripts"

    @property
    def output_scores_dir(self) -> Path:
        return self.storage_root / "output" / "scores"

    @property
    def output_scores_panel_dir(self) -> Path:
        """Parent of each panel session's own directory (``<here>/<session id>``):
        one file per marker, ``adjudication.json``, and the markers' checkpoint
        sidecars. Spelled in the storage layout rather than only in the marking
        package because two layers own it — the strategy writes it, session
        teardown removes it — and a service must not import a pipeline strategy
        to learn where a session's own files are."""
        return self.output_scores_dir / SCORES_PANEL_SUBDIRECTORY

    @property
    def output_case_study_rubrics_dir(self) -> Path:
        """Rubrics extracted from case-study PDFs, keyed by a digest of the PDF's
        bytes (see ``scripts/case_study_rubric.py``).

        Not per session: the point is that the markers of one panel, and every
        clip child of one long recording, share a single extraction. Entries are
        content-addressed and small, so nothing here goes stale and nothing has
        to be swept — deleting the directory only costs the next run one parse."""
        return self.storage_root / "output" / "case_study_rubrics"

    @property
    def output_llm_preprocess_dir(self) -> Path:
        return self.storage_root / "output" / "llm_preprocess"

    @property
    def output_communication_scores_dir(self) -> Path:
        return self.storage_root / "output" / "communication_scores"

    @property
    def output_clips_dir(self) -> Path:
        return self.storage_root / "output" / "clips"

    @property
    def output_stitch_dir(self) -> Path:
        """Where ``stitch_recording`` joins a session's recordings before the
        result is published as an object. One directory per session, so
        ``SessionArtifacts`` cleans it up by convention."""
        return self.storage_root / "output" / "stitch"

    @property
    def output_playback_dir(self) -> Path:
        """Browser-playable H.264 copies of source videos a browser cannot
        decode (HEVC, 10-bit H.264, ProRes). One directory per session, so
        ``SessionArtifacts`` cleans it up by convention."""
        return self.storage_root / "output" / "playback"

    @property
    def auth_dir(self) -> Path:
        return self.storage_root / "auth"

    @property
    def uploads_dir(self) -> Path:
        return self.storage_root / "uploads"

    @property
    def jobs_dir(self) -> Path:
        return self.storage_root / "jobs"

    @property
    def database_dir(self) -> Path:
        return self.storage_root / "database"

    @property
    def run_dir(self) -> Path:
        return self.storage_root / "run"

    @property
    def api_lock_path(self) -> Path:
        """Advisory lock a second API process would contend on — see
        app/core/single_instance.py."""
        return self.run_dir / "api.lock"

    @property
    def database_path(self) -> Path:
        return self.database_dir / "osce_marker.sqlite3"

    @property
    def credentials_path(self) -> Path:
        return self.auth_dir / "credentials.json"

    @property
    def auth_secret_path(self) -> Path:
        return self.auth_dir / "secret.key"

    @property
    def secrets_path(self) -> Path:
        return self.auth_dir / "secrets.json"

    @property
    def communication_rubric_pdf_path(self) -> Path:
        return self.auth_dir / "communication_rubric.pdf"

    @property
    def communication_rubric_json_path(self) -> Path:
        return self.auth_dir / "communication_rubric.json"

    @property
    def default_rubric_source_pdf(self) -> Path:
        return self.root_dir / "rubrics" / "PHR1012 OSCE Rubric.pdf"

    @property
    def bell_sample_path(self) -> Path:
        return self.storage_root / "input" / "bell_sample.wav"

    def ensure_layout(self) -> None:
        for directory in [
            self.storage_root,
            self.sessions_dir,
            self.input_videos_dir,
            self.input_case_studies_dir,
            self.input_rubrics_dir,
            self.output_audio_dir,
            self.output_audio_professionalism_dir,
            self.output_whisperx_dir,
            self.output_transcripts_dir,
            self.output_scores_dir,
            self.output_case_study_rubrics_dir,
            self.output_llm_preprocess_dir,
            self.output_communication_scores_dir,
            self.output_clips_dir,
            self.output_playback_dir,
            self.auth_dir,
            self.uploads_dir,
            self.jobs_dir,
            self.database_dir,
            self.run_dir,
        ]:
            directory.mkdir(parents=True, exist_ok=True)


@dataclass(frozen=True)
class Settings:
    backend_root: Path = Path(__file__).resolve().parents[2]
    root_dir: Path = Path(__file__).resolve().parents[3]
    # Declares the deployment shape rather than any one behaviour. Most
    # config here stays a warning either way (collect_runtime_warnings) so a
    # local checkout is never surprised by a hard failure; "production" is
    # reserved for the handful of combinations where starting anyway would be
    # actively unsafe rather than merely worth flagging — see
    # startup_fatal_errors().
    environment: str = os.getenv("ENVIRONMENT", "development").strip().lower() or "development"
    api_host: str = os.getenv("API_HOST", "").strip() or DEFAULT_API_HOST
    api_port: int = read_int_env("API_PORT", DEFAULT_API_PORT)
    # Serve the built frontend (``npm run build`` -> dist/) from this process,
    # so a single-box deployment needs no second web server: the browser loads
    # the app and calls /api and /media on the same origin, which is also what
    # keeps CORS out of the picture. Off in development, where Vite serves the
    # sources and proxies to this API instead. FRONTEND_DIST_DIR points at a
    # build kept outside the checkout.
    serve_frontend: bool = read_bool_env("SERVE_FRONTEND", False)
    frontend_dist_dir_override: str = os.getenv("FRONTEND_DIST_DIR", "").strip()
    max_video_upload_mb: int = read_int_env("MAX_VIDEO_UPLOAD_MB", 2048)
    # Bounds every PDF this deployment accepts: the per-session caseStudy slot
    # (a size *declared* at /api/uploads/initiate) and the admin communication
    # rubric (bytes streamed straight through). One knob rather than two
    # because they are the same artefact to an operator sizing a disk — and
    # because two spellings of "how big may a PDF be" is exactly how the
    # caseStudy slot came to have none. ``MAX_CASE_STUDY_UPLOAD_MB`` is the
    # name this shipped under while nothing read it; still honoured so an
    # operator who set it then gets the value they asked for now.
    max_pdf_upload_mb: int = read_int_env("MAX_PDF_UPLOAD_MB", read_int_env("MAX_CASE_STUDY_UPLOAD_MB", 50))
    auth_token_ttl_seconds: int = read_int_env("AUTH_TOKEN_TTL_SECONDS", 60 * 60 * 8)
    default_admin_username: str = os.getenv("DEFAULT_ADMIN_USERNAME", "admin")
    default_admin_password: str = os.getenv("DEFAULT_ADMIN_PASSWORD", "")
    # Optional: gives the bootstrap admin an address so a password reset can
    # reach it. Without one the admin can still sign in and set an address later.
    default_admin_email: str = os.getenv("DEFAULT_ADMIN_EMAIL", "").strip().lower()
    auth_bcrypt_rounds: int = read_int_env("AUTH_BCRYPT_ROUNDS", 12)

    # --- accounts and the emailed links that activate them -----------------
    # Where the links in an invitation or a password-reset email point. Must
    # be the origin the browser loads the app from (https://osce.example.edu);
    # the development default is the Vite dev server.
    app_public_url: str = os.getenv("APP_PUBLIC_URL", "").strip() or "http://localhost:5173"
    # How long an invitation link may sit unread in an inbox, and how long a
    # password-reset link may. Days for one, minutes for the other: an
    # invitation is expected to wait for someone's next working day; a reset
    # is asked for and used in the same sitting.
    invite_token_ttl_hours: int = read_int_env("INVITE_TOKEN_TTL_HOURS", 72)
    password_reset_token_ttl_minutes: int = read_int_env("PASSWORD_RESET_TOKEN_TTL_MINUTES", 30)
    # Whether the admin screen may show an invitation link to copy. Unset, it
    # follows the mail backend: shown when nothing can deliver the email
    # (console), hidden once a relay is configured. "true"/"false" overrides.
    invite_link_visible_to_admin: str = os.getenv("INVITE_LINK_VISIBLE_TO_ADMIN", "").strip().lower()
    # Per-IP throttle on the public token endpoints (accept an invitation,
    # request/confirm a password reset). The tokens are unguessable; this is
    # for the mailbox-flooding and hammering cases.
    token_rate_limit_max_attempts: int = read_int_env("TOKEN_RATE_LIMIT_MAX_ATTEMPTS", 20)
    token_rate_limit_window_seconds: int = read_int_env("TOKEN_RATE_LIMIT_WINDOW_SECONDS", 600)

    # --- outbound email ---------------------------------------------------
    # console (the default) writes each message to the server log instead of
    # sending it; smtp delivers through a relay with aiosmtplib.
    email_backend: str = os.getenv("EMAIL_BACKEND", "console").strip().lower() or "console"
    email_from: str = os.getenv("EMAIL_FROM", "").strip()
    smtp_host: str = os.getenv("SMTP_HOST", "").strip()
    smtp_port: int = read_int_env("SMTP_PORT", 587)
    smtp_username: str = os.getenv("SMTP_USERNAME", "").strip()
    smtp_password: str = os.getenv("SMTP_PASSWORD", "")
    smtp_starttls: bool = read_bool_env("SMTP_STARTTLS", True)
    smtp_use_tls: bool = read_bool_env("SMTP_USE_TLS", False)
    smtp_timeout_seconds: float = read_float_env("SMTP_TIMEOUT_SECONDS", 15.0)
    # Master key for the provider API keys the settings screen stores, as 32
    # bytes in base64 or 64 hex characters. Left empty, the key is derived from
    # this deployment's auth secret (HKDF, separate info label), which keeps a
    # fresh install encrypted at rest with no extra setup. Set it explicitly in
    # production: a key held by the platform's secret store rather than derived
    # from a file next to the database is what makes a stolen database dump
    # useless on its own. Changing it makes existing stored keys unreadable, and
    # the settings screen asks for them to be re-entered.
    credential_encryption_key: str = os.getenv("CREDENTIAL_ENCRYPTION_KEY", "").strip()
    # When True, /media/* static artifacts require a valid bearer token or a
    # short-lived stream ticket. Disable only for fully trusted local setups.
    # ENVIRONMENT=production refuses to start with this off — see
    # startup_fatal_errors().
    protect_media_endpoints: bool = read_bool_env("PROTECT_MEDIA_ENDPOINTS", True)
    # Baseline response headers (X-Content-Type-Options, X-Frame-Options,
    # Referrer-Policy, Content-Security-Policy) applied to every response —
    # see app/core/security_headers.py. An operator with a reason to serve a
    # custom CSP (a CDN the frontend starts using, a different frame policy)
    # can replace it wholesale without a code change.
    content_security_policy_override: str = os.getenv("CONTENT_SECURITY_POLICY", "").strip()
    # Strict-Transport-Security is opt-in, never inferred from ENVIRONMENT:
    # once a browser has seen it, that browser refuses plain HTTP for this
    # host until max-age expires, which would break the documented on-prem
    # deployment shape (a VM on a local network with no reverse proxy and no
    # TLS at all — see docs/deployment-vm.md). Turn it on once this
    # deployment is actually served over HTTPS everywhere.
    hsts_enabled: bool = read_bool_env("ENABLE_HSTS", False)
    hsts_max_age_seconds: int = read_int_env("HSTS_MAX_AGE_SECONDS", 15552000)
    # /docs, /redoc and /openapi.json map this deployment's entire API surface
    # — every admin route included — and carry no authentication of their
    # own (the middleware's open-path list never covered them; anything
    # outside /api and /media was simply let through). Off by default, like
    # PROTECT_MEDIA_ENDPOINTS; a developer who wants Swagger locally sets it.
    api_docs_enabled: bool = read_bool_env("API_DOCS_ENABLED", False)
    # Short-lived ticket used by EventSource (SSE) and <video>/<img> media tags,
    # which cannot send an Authorization header. Keeps the long-lived bearer
    # token out of URLs/access logs.
    stream_ticket_ttl_seconds: int = read_int_env("STREAM_TICKET_TTL_SECONDS", 600)
    # Per-IP fixed-window throttle for the login endpoint (brute-force defence).
    login_rate_limit_max_attempts: int = read_int_env("LOGIN_RATE_LIMIT_MAX_ATTEMPTS", 10)
    login_rate_limit_window_seconds: int = read_int_env("LOGIN_RATE_LIMIT_WINDOW_SECONDS", 60)
    rate_limit_rerun_per_hour: int = read_int_env("RATE_LIMIT_RERUN_PER_HOUR", 10)
    max_concurrent_uploads_per_user: int = read_int_env("MAX_CONCURRENT_UPLOADS_PER_USER", 3)
    # Batch upload (POST /api/uploads/batches): one hourly-budget charge buys a
    # bounded number of initiates, so an exam day's recordings are not each
    # charged. In-process like the rate limiters, hence the short TTL.
    max_upload_batch_size: int = read_int_env("MAX_UPLOAD_BATCH_SIZE", 50)
    upload_batch_ttl_seconds: int = read_int_env("UPLOAD_BATCH_TTL_SECONDS", 6 * 60 * 60)
    max_open_upload_batches_per_user: int = read_int_env("MAX_OPEN_UPLOAD_BATCHES_PER_USER", 2)
    cors_allow_origins: tuple[str, ...] = read_csv_env("CORS_ALLOW_ORIGINS", ("*",))
    # Every JSON endpoint (login, settings, session mutations, ...) carries at
    # most a few kilobytes; the one route built for megabyte-sized bodies
    # (PUT /api/uploads/{id}/parts/{n}) already enforces its own, larger cap
    # on the bytes actually received (async_uploads.py::_reject_oversized_part
    # + LocalObjectStorageService.put_part) and is exempt from this one — see
    # app/core/body_limit.py. Starlette buffers a request body in full before
    # any route or pydantic model sees it, so an uncapped JSON endpoint is an
    # unauthenticated-adjacent memory-exhaustion surface behind no proxy.
    max_request_body_mb: int = read_int_env("MAX_REQUEST_BODY_MB", 2)
    # Number of reverse proxies in front of the app. 0 (the default) means the
    # socket address is the client. Behind a proxy the socket address is the
    # *proxy's*, so every login attempt shares one rate-limit key: ten bad
    # passwords from anyone would lock out everybody, and a real attacker is
    # never throttled. Set this to the hop count and X-Forwarded-For is trusted
    # to exactly that depth — never further, because the header is client-
    # supplied and anything beyond your own proxies is forgeable.
    trusted_proxy_count: int = read_int_env("TRUSTED_PROXY_COUNT", 0)
    # Counting X-Forwarded-For hops cannot by itself tell a request that
    # actually traversed the proxy chain apart from one that reached the API
    # port directly and forged the same number of entries — both produce a
    # header of exactly `trusted_proxy_count` hops. Naming the proxy's own
    # address(es) here (literal IPs or CIDRs) closes that gap: the header is
    # honoured only when the immediate TCP peer (`request.client.host`, which
    # cannot be forged) is one of these. Empty (the default) keeps today's
    # count-only behaviour — see the CORS-style warning this produces in
    # collect_runtime_warnings() when trusted_proxy_count is set without it.
    trusted_proxy_ips: tuple[str, ...] = read_csv_env("TRUSTED_PROXY_IPS", ())
    # A single header name a trusted proxy is known to overwrite with the
    # real visitor address, rather than merely append to — Cloudflare's
    # CF-Connecting-IP is the motivating case (a Cloudflare Tunnel/cloudflared
    # process puts the TCP peer at loopback for every request, so
    # X-Forwarded-For hop-counting has nothing real to count). Stronger than
    # X-Forwarded-For because there is no chain to reason about: the proxy
    # either sets this header to the visitor's address or it does not.
    # Still gated on trusted_proxy_ips (see client_ip in api/dependencies.py):
    # naming a header here is meaningless — and dangerous — unless the
    # immediate TCP peer is first proven to be that trusted proxy, the same
    # requirement X-Forwarded-For already has. Empty (the default) leaves
    # every request on the X-Forwarded-For/socket-address logic unchanged.
    trusted_client_ip_header: str = os.getenv("TRUSTED_CLIENT_IP_HEADER", "").strip()
    session_event_history_limit: int = read_int_env("SESSION_EVENT_HISTORY_LIMIT", 500)
    session_sse_enabled: bool = read_bool_env("SESSION_SSE_ENABLED", False)
    # Max events buffered per connected SSE client before the oldest is dropped
    # (bounds memory when a consumer stalls). 0 disables the bound.
    sse_client_queue_maxsize: int = read_int_env("SSE_CLIENT_QUEUE_MAXSIZE", 1000)
    # Max number of per-session event states retained in memory; idle (no-client)
    # states are evicted once this is exceeded.
    sse_max_tracked_sessions: int = read_int_env("SSE_MAX_TRACKED_SESSIONS", 1000)
    session_name_max_length: int = SESSION_NAME_MAX_LENGTH
    storage_backend: str = os.getenv("STORAGE_BACKEND", "local").strip().lower() or "local"
    object_prefix: str = os.getenv("OBJECT_PREFIX", "").strip().strip("/")
    # --- Google Cloud Storage backend (STORAGE_BACKEND=gcs) -----------------
    # Bucket that holds every uploaded source object. Required for the GCS
    # backend; the factory refuses to build one without it rather than failing
    # later on the first upload.
    gcs_bucket: str = os.getenv("GCS_BUCKET", "").strip()
    gcs_project: str = os.getenv("GCS_PROJECT", "").strip()
    # Origin allowed to PUT directly at a resumable session URI. Browsers are
    # blocked by CORS without it, so it must match the site serving the SPA.
    gcs_upload_origin: str = os.getenv("GCS_UPLOAD_ORIGIN", "").strip()
    # Lifetime of the V4 signed URLs handed out for playback/download.
    gcs_signed_url_ttl_seconds: int = read_int_env("GCS_SIGNED_URL_TTL_SECONDS", 3600)
    # Where a worker keeps its local copy of a bucket object. ffmpeg, WhisperX
    # and the scorers are all path-based, so every remote source is materialised
    # here once and reused across jobs and retries.
    gcs_cache_root_override: str = os.getenv("GCS_CACHE_ROOT", "").strip()
    # --- Google Drive import ------------------------------------------------
    # Lets a marker fill an upload's video from Google Drive: the server
    # downloads it, so the user's own upload speed is out of the path. Off by
    # default; see docs/google-drive-import.md for the Google Cloud setup.
    google_drive_import_enabled: bool = read_bool_env("GOOGLE_DRIVE_IMPORT_ENABLED", False)
    # Browser-side: the OAuth client the sign-in popup uses, and the Picker's
    # API key and app id (the Cloud project number). Public by nature.
    google_oauth_client_id: str = os.getenv("GOOGLE_OAUTH_CLIENT_ID", "").strip()
    google_picker_api_key: str = os.getenv("GOOGLE_PICKER_API_KEY", "").strip()
    google_cloud_project_number: str = os.getenv("GOOGLE_CLOUD_PROJECT_NUMBER", "").strip()
    # The scope the browser asks for. drive.readonly lets a pasted folder link
    # list its recordings; drive.file limits the app to files picked in the
    # Picker (no folder listing) but needs no Google verification.
    google_drive_oauth_scope: str = (
        os.getenv("GOOGLE_DRIVE_OAUTH_SCOPE", "").strip() or "https://www.googleapis.com/auth/drive.readonly"
    )
    # Server-side, optional: reads files shared with "anyone with the link"
    # when the browser sends no token.
    google_drive_api_key: str = os.getenv("GOOGLE_DRIVE_API_KEY", "").strip()
    upload_part_size_mb: int = read_int_env("UPLOAD_PART_SIZE_MB", 8)
    upload_session_ttl_hours: int = read_int_env("UPLOAD_SESSION_TTL_HOURS", 24)
    job_queue_backend: str = os.getenv("JOB_QUEUE_BACKEND", "local").strip().lower() or "local"
    local_job_auto_start: bool = read_bool_env("LOCAL_JOB_AUTO_START", True)
    job_worker_concurrency: int = read_int_env("JOB_WORKER_CONCURRENCY", 2)
    # Local backend only: slots of the separate lane the prepare_media job runs
    # in, so preparing a video for the browser never waits behind a scoring run
    # (and never takes one of its slots). Below 1 is read as 1.
    media_job_concurrency: int = read_int_env("MEDIA_JOB_CONCURRENCY", 1)
    # A transcode's progress is a session write each time, and every session
    # write wakes the change feed: at most one per this many seconds.
    media_progress_write_interval_seconds: float = read_float_env("MEDIA_PROGRESS_WRITE_INTERVAL_SECONDS", 5.0)
    # Token revocation, the login/token rate limiters and the per-upload part
    # lock are all in-process state (see app/core/single_instance.py) — a
    # second API instance sharing this storage root would silently not share
    # them. Escape hatch for a deployment that has verified it does not rely
    # on any of that (a single-user demo, a read-mostly mirror).
    allow_multiple_api_instances: bool = read_bool_env("ALLOW_MULTIPLE_API_INSTANCES", False)
    # How many jobs may hold the accelerator at once. Concurrency above bounds
    # jobs, which are mostly network-bound and cheap to overlap; this bounds the
    # one step that is not. Transcription and person detection each load a
    # model into the same card, so with one GPU this stays at 1 and the second
    # job waits for the lease instead of dying of CUDA OOM. 0 = unbounded.
    gpu_slots: int = read_int_env("GPU_SLOTS", 1)
    recover_running_jobs_on_startup: bool = read_bool_env("RECOVER_RUNNING_JOBS_ON_STARTUP", True)
    app_database_url: str = os.getenv("APP_DATABASE_URL", "").strip()
    database_url: str = os.getenv("DATABASE_URL", "").strip()
    # Run "alembic upgrade head" during startup so a single command still brings
    # the app up on a fresh machine. Set false where migrations are applied
    # deliberately as a deploy step (`cd fastapi_backend && alembic upgrade
    # head`) — notably when several processes boot at once and only one of them
    # should be touching the schema.
    db_auto_migrate: bool = read_bool_env("DB_AUTO_MIGRATE", True)
    hatchet_worker_name: str = os.getenv("HATCHET_WORKER_NAME", "osce-ai-marker-worker").strip() or "osce-ai-marker-worker"
    hatchet_job_retries: int = read_int_env("HATCHET_JOB_RETRIES", 2)
    hatchet_job_schedule_timeout_minutes: int = read_int_env("HATCHET_JOB_SCHEDULE_TIMEOUT_MINUTES", 60)
    hatchet_job_execution_timeout_minutes: int = read_int_env("HATCHET_JOB_EXECUTION_TIMEOUT_MINUTES", 240)
    # How often the Hatchet worker re-scans for queued jobs that were never
    # dispatched (or whose dispatch went stale) and dispatches them. This is the
    # safety net that makes queueing continuous even if the API process fails to
    # dispatch at enqueue time. 0 disables (startup-only recovery).
    hatchet_redispatch_interval_seconds: int = read_int_env("HATCHET_REDISPATCH_INTERVAL_SECONDS", 30)
    # A job holding status='running' refreshes this often while it is
    # genuinely still executing (JobQueueService._heartbeat_loop). Keep well
    # under job_stale_running_timeout_seconds so a slow tick or two is never
    # mistaken for a dead worker.
    job_heartbeat_interval_seconds: int = read_int_env("JOB_HEARTBEAT_INTERVAL_SECONDS", 60)
    # How long a 'running' job may go without a heartbeat before the reaper
    # treats it as orphaned (the executing task died from an unhandled
    # exception, or the process holding it is gone) rather than merely slow.
    # Generous relative to the heartbeat interval on purpose: the longest
    # legitimate steps (WhisperX, an LLM call under retry/backoff) must never
    # be requeued out from under themselves.
    job_stale_running_timeout_seconds: int = read_int_env("JOB_STALE_RUNNING_TIMEOUT_SECONDS", 900)
    # How often the periodic reaper scans for stale-running jobs. 0 disables
    # it (recovery then only happens at the next startup, as before this
    # existed) — same convention as hatchet_redispatch_interval_seconds.
    job_reaper_interval_seconds: int = read_int_env("JOB_REAPER_INTERVAL_SECONDS", 300)

    # --- Session video retention -----------------------------------------
    # A session's stored video is the one artifact that both fills a disk
    # (see storage/output/ growth) and carries a student's face and voice —
    # everything else a run produces (transcript, scores, feedback) is text.
    # This deletes only that footage (the upload, its playable copy and poster, and a long recording's exported clips), past this many days since the session was
    # created; the assessment record it produced is kept indefinitely, so a
    # deployment never loses the marks over a recording it was never asked to
    # keep forever. Applies to top-level sessions; a clip-assessment
    # child's video is its parent's exported clip, so it is retired with its
    # parent's purge. 0 disables retention
    # outright, matching job_reaper_interval_seconds's convention.
    session_video_retention_days: int = read_int_env("SESSION_VIDEO_RETENTION_DAYS", 365)
    # How often the retention sweep runs. Deletion is not time-critical, so
    # this defaults to hours, not seconds, unlike the job reaper. 0 disables
    # the periodic loop even if a retention window is configured (startup
    # still runs one sweep so a long-stopped deployment catches up).
    session_retention_sweep_interval_seconds: int = read_int_env(
        "SESSION_RETENTION_SWEEP_INTERVAL_SECONDS", 6 * 60 * 60
    )

    # How often abandoned uploads (parts on disk, session pinned at
    # waiting_for_upload, TTL elapsed) are reclaimed after the sweep startup
    # always runs. Without a timer a long-running API leaks every abandoned
    # multi-GB part set until its next restart. 0 disables the periodic timer.
    upload_expiry_sweep_interval_seconds: float = read_float_env("UPLOAD_EXPIRY_SWEEP_INTERVAL_SECONDS", 60 * 60)

    # --- On-demand hosting ------------------------------------------------
    # For a VM that is switched on by the start gate (deploy/gcp/gate) and
    # should switch itself off again when nobody is using it. After this many
    # minutes with no user request and no job queued or running, the API runs
    # idle_shutdown_command. 0 (the default) disables it: an always-on
    # deployment must never power itself off because a weekend was quiet.
    idle_shutdown_minutes: int = read_int_env("IDLE_SHUTDOWN_MINUTES", 0)
    idle_shutdown_check_interval_seconds: int = read_int_env("IDLE_SHUTDOWN_CHECK_INTERVAL_SECONDS", 60)
    # Split with shlex and run without a shell. The default needs a sudoers
    # rule for the service account (see deploy/gcp/README.md); a stopped GCE
    # VM bills only its disk.
    idle_shutdown_command: str = (
        os.getenv("IDLE_SHUTDOWN_COMMAND", "").strip() or "sudo -n /usr/sbin/shutdown -h now"
    )
    # Publish each startup stage as a GCE guest attribute (osce/boot), which
    # the start gate reads to show "Preparing the database", "Loading" and so
    # on while the app cannot answer HTTP yet. Off outside GCE: the metadata
    # server does not exist there.
    boot_stage_reporting: bool = read_bool_env("BOOT_STAGE_REPORTING", False)

    # Watchdog for external commands (ffmpeg, WhisperX, the scorers). Generous
    # by design: it exists to end a *hung* child, not to bound a slow one. A CPU
    # WhisperX run on a long recording can legitimately take hours. 0 disables.
    subprocess_timeout_seconds: int = read_int_env("SUBPROCESS_TIMEOUT_SECONDS", 4 * 60 * 60)

    # --- Read-through cache ---------------------------------------------
    # Serves hot projections (the session index, the notification feed) from
    # memory, and lets a database change announcement evict them. Disable only
    # to isolate a suspected staleness bug: every read then goes to the
    # database, which is correct but materially slower under load.
    cache_enabled: bool = read_bool_env("CACHE_ENABLED", True)

    # --- Outbound notification webhooks ---------------------------------
    # Per-request timeout for one delivery attempt. Kept short: a webhook is a
    # fire-and-forget announcement, not a transaction worth waiting on.
    webhook_timeout_seconds: float = read_float_env("WEBHOOK_TIMEOUT_SECONDS", 10.0)
    # Total attempts per event per subscription (1 = no retry). Only transport
    # errors, 5xx, and 429 are retried; a 4xx is a refusal, not a hiccup.
    webhook_max_attempts: int = read_int_env("WEBHOOK_MAX_ATTEMPTS", 3)
    # Off by default so the safe behaviour needs no configuration: a webhook URL
    # resolving to loopback/private space is refused, because the server making
    # a caller-supplied request is a textbook SSRF primitive. Turn on to point a
    # webhook at a listener on your own machine during development.
    webhook_allow_private_urls: bool = read_bool_env("WEBHOOK_ALLOW_PRIVATE_URLS", False)
    webhook_user_agent: str = (
        os.getenv("WEBHOOK_USER_AGENT", "").strip() or "OSCE-AI-Marker-Webhook/1.0"
    )

    ffmpeg_bin: str = ""
    ffprobe_bin: str = ""
    scorer_python_bin: str = ""
    whisperx_bin: str = os.getenv("WHISPERX_BIN", "whisperx").strip() or "whisperx"
    whisperx_language: str = os.getenv("WHISPERX_LANGUAGE", "en")
    # The WhisperX CLI defaults to "small" when --model is omitted, so this must
    # always be passed explicitly. large-v3 is the accuracy default; use
    # distil-large-v3 if transcription latency becomes a problem.
    whisperx_model: str = os.getenv("WHISPERX_MODEL", "large-v3").strip() or "large-v3"
    whisperx_device: str = os.getenv("WHISPERX_DEVICE", "cuda").strip() or "cuda"
    # The WhisperX CLI only accepts default/float16/float32/int8. float16 matches
    # the native large-v3 weight precision (~3 GB) and is the accuracy default;
    # float32 only upcasts the same weights for ~2x the VRAM. Set int8 (~1.5 GB) on
    # <=4 GB cards where float16 plus pyannote diarisation does not fit.
    whisperx_compute_type: str = os.getenv("WHISPERX_COMPUTE_TYPE", "float16").strip() or "float16"
    # WhisperX CLI defaults to 8, which OOMs large-v3 on <=6GB cards once the
    # pyannote diarisation models share the device. Raise if you get a bigger GPU.
    whisperx_batch_size: int = read_int_env("WHISPERX_BATCH_SIZE", 1)
    # An OSCE encounter has a known cast — one student and one simulated
    # patient — so the diarisation clustering is told the count instead of
    # inferring it. Left unconstrained, pyannote routinely splits one person
    # across two labels mid-consultation, which reads to the scorer as the
    # student never having asked the question. Raise the maximum for stations
    # that also record an examiner; 0 on either bound omits that flag and
    # restores WhisperX's own speaker-count estimation.
    whisperx_min_speakers: int = read_int_env("WHISPERX_MIN_SPEAKERS", 2)
    whisperx_max_speakers: int = read_int_env("WHISPERX_MAX_SPEAKERS", 2)
    # WhisperX merges VAD segments up to this many seconds before a single
    # decode. The CLI default of 30 spans four or five speaker turns in a
    # consultation, and every word in the chunk then shares one decode context
    # and one avg_logprob. 20 keeps confidence granularity useful and the texts
    # short enough for the aligner to place. 0 keeps the WhisperX default.
    whisperx_chunk_size: int = read_int_env("WHISPERX_CHUNK_SIZE", 20)
    # --print_progress makes WhisperX emit "Progress: 42.10%..." lines that the
    # pipeline parses into real step progress for the session cards. Turn off
    # to restore quiet output (the elapsed-time heartbeat still runs).
    whisperx_print_progress: bool = read_bool_env("WHISPERX_PRINT_PROGRESS", True)
    whisperx_output_format: str = os.getenv("WHISPERX_OUTPUT_FORMAT", "all").strip() or "all"
    whisperx_log_heartbeat_ms: int = read_int_env("WHISPERX_LOG_HEARTBEAT_MS", 5000)
    # ffmpeg -af chain for the dedicated WhisperX input WAV; "" disables the
    # extra pass and WhisperX reads the extracted MP3 directly.
    whisperx_audio_filters: str = os.getenv("WHISPERX_AUDIO_FILTERS", "highpass=f=80,loudnorm").strip()
    # Optional register-priming sentence passed as --initial_prompt ("" = off).
    whisperx_initial_prompt: str = os.getenv("WHISPERX_INITIAL_PROMPT", "").strip()
    transcript_correction_min_ratio: float = read_float_env("TRANSCRIPT_CORRECTION_MIN_RATIO", 0.84)
    # Phonetic (Double Metaphone) matching channel. An ASR model does not
    # misspell a drug name by a character or two — it emits ordinary words that
    # sound like it ("para set a mole"), which no edit-distance threshold can
    # reach. The phonetic channel matches on pronunciation and across word
    # boundaries; these bounds keep it from swapping merely similar-sounding
    # vocabulary.
    transcript_correction_phonetic: bool = read_bool_env("TRANSCRIPT_CORRECTION_PHONETIC", True)
    transcript_correction_min_phonetic_ratio: float = read_float_env(
        "TRANSCRIPT_CORRECTION_MIN_PHONETIC_RATIO", 0.90
    )
    transcript_correction_min_phonetic_char_ratio: float = read_float_env(
        "TRANSCRIPT_CORRECTION_MIN_PHONETIC_CHAR_RATIO", 0.5
    )
    transcript_correction_max_extra_span_words: int = read_int_env(
        "TRANSCRIPT_CORRECTION_MAX_EXTRA_SPAN_WORDS", 3
    )

    # --- hallucination screening ----------------------------------------
    # The WhisperX CLI is invoked without --logprob_threshold /
    # --compression_ratio_threshold, and Canary-Qwen has no equivalent, so the
    # classic Whisper hallucination signature is checked after normalization
    # instead. Flagging is the default; dropping removes the segment before any
    # scorer reads it, which matters most for the communication branch, where a
    # hallucinated "I understand, that must be difficult for you" reads as
    # empathy the student never showed. Either way every hit is recorded in the
    # transcript's "hallucinations" block.
    transcript_hallucination_filter: bool = read_bool_env("TRANSCRIPT_HALLUCINATION_FILTER", True)
    transcript_hallucination_drop: bool = read_bool_env("TRANSCRIPT_HALLUCINATION_DROP", False)
    transcript_hallucination_min_avg_logprob: float = read_float_env(
        "TRANSCRIPT_HALLUCINATION_MIN_AVG_LOGPROB", -1.0
    )
    transcript_hallucination_max_compression_ratio: float = read_float_env(
        "TRANSCRIPT_HALLUCINATION_MAX_COMPRESSION_RATIO", 2.4
    )
    transcript_hallucination_max_ngram_repeats: int = read_int_env(
        "TRANSCRIPT_HALLUCINATION_MAX_NGRAM_REPEATS", 2
    )

    # --- transcription engine selection ---------------------------------
    # Deployment-wide default engine. The settings screen stores an operator
    # selection in the database that overrides this per run; this value is the
    # fallback when nothing is stored, and when a stored selection names an
    # engine this build no longer ships.
    transcription_engine: str = os.getenv("TRANSCRIPTION_ENGINE", "whisperx").strip() or "whisperx"
    # Download the selected engine's weights at startup, in the background, so
    # the first assessment of a deployment does not stall behind a multi-
    # gigabyte fetch. Turn off for an air-gapped or metered host: the engine
    # still downloads on demand when it is first run.
    transcription_prefetch_models: bool = read_bool_env("TRANSCRIPTION_PREFETCH_MODELS", True)

    # --- Canary-Qwen (NVIDIA NeMo SALM) ---------------------------------
    canary_model: str = os.getenv("CANARY_MODEL", "nvidia/canary-qwen-2.5b").strip() or "nvidia/canary-qwen-2.5b"
    # The model was trained on segments of at most 40 s; longer chunks degrade
    # accuracy, so long recordings are decoded in overlapping windows.
    canary_chunk_seconds: float = read_float_env("CANARY_CHUNK_SECONDS", 30.0)
    canary_overlap_seconds: float = read_float_env("CANARY_OVERLAP_SECONDS", 2.0)
    canary_batch_size: int = read_int_env("CANARY_BATCH_SIZE", 1)
    canary_device: str = os.getenv("CANARY_DEVICE", "auto").strip() or "auto"
    # Canary returns text only. Diarisation is on by default because the
    # scorers read speaker-tagged dialogue.
    canary_diarize: bool = read_bool_env("CANARY_DIARIZE", True)
    canary_prompt: str = os.getenv("CANARY_PROMPT", "Transcribe the following:").strip() or "Transcribe the following:"
    canary_audio_filters: str = os.getenv("CANARY_AUDIO_FILTERS", "highpass=f=80").strip()

    # --- Cohere Transcribe ------------------------------------------------
    # Interpreter of this engine's own environment. Empty means
    # engines/cohere-transcribe/.venv, where its uv project installs it.
    cohere_python_bin: str = os.getenv("COHERE_PYTHON_BIN", "").strip()

    # --- standalone diarisation (engines that cannot label speakers) -----
    diarization_model: str = (
        os.getenv("DIARIZATION_MODEL", "pyannote/speaker-diarization-community-1").strip()
        or "pyannote/speaker-diarization-community-1"
    )
    diarization_device: str = os.getenv("DIARIZATION_DEVICE", "auto").strip() or "auto"

    audio_mp3_sample_rate: str = os.getenv("AUDIO_MP3_SAMPLE_RATE", "48000").strip() or "48000"
    audio_mp3_vbr_quality: str = os.getenv("AUDIO_MP3_VBR_QUALITY", "0").strip() or "0"
    enable_scoring: bool = read_bool_env("ENABLE_SCORING", True)
    enable_audio_professionalism: bool = read_bool_env("ENABLE_AUDIO_PROFESSIONALISM", True)
    enable_communication_scoring: bool = read_bool_env("ENABLE_COMMUNICATION_SCORING", True)
    parallel_scoring: bool = read_bool_env("PARALLEL_SCORING", True)

    auto_crop_min_clip_seconds: float = read_float_env("AUTO_CROP_MIN_CLIP_SECONDS", 0.5)
    # A source video the browser cannot decode (HEVC/H.265 from a phone or
    # camera, 10-bit H.264, ProRes) processes fine — ffmpeg reads it — but
    # plays as a black box. When on, the job that first touches such a video
    # writes an H.264 copy for the player (output/playback/<session>/), and
    # clips cut from it are re-encoded instead of stream-copied.
    playback_copy_enabled: bool = read_bool_env("PLAYBACK_COPY_ENABLED", True)

    # When a deterministic rubric parser (case-study content rubric,
    # communication rubric PDF) fails, ask the configured scoring LLM to
    # extract the rubric from the PDF text instead (scripts/rubric_llm_fallback.py).
    # Forwarded to every child process by subprocess_env().
    rubric_llm_fallback: bool = read_bool_env("RUBRIC_LLM_FALLBACK", True)
    # Height of that copy; it is only for watching, so 720p keeps the
    # transcode of a long recording affordable on a CPU. 0 = source height.
    playback_copy_max_height: int = read_int_env("PLAYBACK_COPY_MAX_HEIGHT", 720)
    # Encoder for that copy: "auto" uses the GPU's NVENC block when a trial
    # encode works and libx264 otherwise (app/pipeline/video_encoders.py).
    playback_encoder: str = os.getenv("PLAYBACK_ENCODER", "auto").strip().lower() or "auto"
    bell_end_offset_seconds: float = read_float_env("BELL_END_OFFSET_SECONDS", 5.0)
    bell_start_offset_seconds: float = read_float_env("BELL_START_OFFSET_SECONDS", 0.0)
    enable_python_bell_detector: bool = read_bool_env("ENABLE_PYTHON_BELL_DETECTOR", True)
    python_bell_min_gap_seconds: float = read_float_env("PYTHON_BELL_MIN_GAP_SECONDS", 240.0)
    python_bell_min_clips: int = read_int_env("PYTHON_BELL_MIN_CLIPS", 1)
    # 0 (the default) = no upper bound: cohort size is a property of the tape,
    # not something the detector may veto. Set a positive value only to make an
    # obviously runaway detection fail loudly.
    python_bell_max_clips: int = read_int_env("PYTHON_BELL_MAX_CLIPS", 0)
    python_bell_expected_count: int = read_int_env("PYTHON_BELL_EXPECTED_COUNT", 0)
    bell_detector_sample_rate: int = read_int_env("BELL_DETECTOR_SAMPLE_RATE", 22050)
    bell_detector_chunk_seconds: float = read_float_env("BELL_DETECTOR_CHUNK_SECONDS", 60.0)
    python_expected_students: int = read_int_env("PYTHON_EXPECTED_STUDENTS", 0)
    python_min_silence_gap_seconds: float = read_float_env("PYTHON_MIN_SILENCE_GAP_SECONDS", 6.0)

    # Person-presence (RT-DETR) segmentation for the long-video auto-crop
    # workflow. The per-session choice comes from the upload form; these are
    # the server-side enable switch and clip padding. Detector tuning knobs
    # (HUMAN_SEGMENTS_SAMPLE_FPS, HUMAN_SEGMENTS_END_AFTER_SECONDS, ...) are
    # read directly by scripts/detect_human_segments.py from the inherited
    # environment.
    enable_human_detector: bool = read_bool_env("ENABLE_HUMAN_DETECTOR", True)
    human_detector_end_offset_seconds: float = read_float_env("HUMAN_SEGMENTS_END_OFFSET_SECONDS", 2.0)
    human_detector_start_offset_seconds: float = read_float_env("HUMAN_SEGMENTS_START_OFFSET_SECONDS", 0.0)
    # Parallel detector worker processes (each loads its own model copy).
    # Default 1: on a single small GPU CUDA serializes across processes, so
    # extra workers cost 2x VRAM for ~no speedup — opt-in for multi-GPU/CPU.
    human_detector_workers: int = read_int_env("HUMAN_SEGMENTS_WORKERS", 1)

    @property
    def paths(self) -> StoragePaths:
        raw = os.getenv("STORAGE_ROOT", "").strip()
        override = Path(raw).expanduser() if raw else None
        return StoragePaths(root_dir=self.root_dir, storage_root_override=override)

    @property
    def gcs_cache_root(self) -> Path:
        """Local scratch directory holding materialised copies of bucket objects."""
        if self.gcs_cache_root_override:
            return Path(self.gcs_cache_root_override).expanduser()
        return self.paths.storage_root / "cache" / "objects"

    @property
    def frontend_dist_dir(self) -> Path:
        """Directory holding the built frontend (index.html + assets/)."""
        if self.frontend_dist_dir_override:
            return Path(self.frontend_dist_dir_override).expanduser()
        return self.root_dir / "dist"

    @property
    def frontend_index_path(self) -> Path:
        return self.frontend_dist_dir / "index.html"

    @property
    def binds_loopback_only(self) -> bool:
        """True when only this machine can reach the API (the dev default)."""
        return self.api_host.strip().lower() in LOOPBACK_HOSTS

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def object_storage_staging_root(self) -> Path:
        """Where the local storage backend assembles an upload's parts while
        it is still in flight.

        Deliberately not under ``object_storage_root``: that whole tree is
        served verbatim by the ``/media/source`` mount (see
        ``app.storage.local``), and an in-progress upload's parts are not
        something a valid stream ticket should be able to fetch — a
        checksum-verified final object is; a part on its way there is not.
        """
        raw = os.getenv("OBJECT_STORAGE_STAGING_ROOT", "").strip()
        if raw:
            return Path(raw).expanduser()
        return self.paths.storage_root / "objects_staging"

    @property
    def object_storage_root(self) -> Path:
        raw = os.getenv("OBJECT_STORAGE_ROOT", "").strip()
        return Path(raw).expanduser() if raw else self.paths.storage_root / "objects"

    @property
    def upload_part_size_bytes(self) -> int:
        return max(1, self.upload_part_size_mb) * 1024 * 1024

    @property
    def max_request_body_bytes(self) -> int:
        return max(1, self.max_request_body_mb) * 1024 * 1024

    @property
    def max_video_upload_bytes(self) -> int:
        return max(1, self.max_video_upload_mb) * 1024 * 1024

    @property
    def max_pdf_upload_bytes(self) -> int:
        return max(1, self.max_pdf_upload_mb) * 1024 * 1024

    # POSTGRES_SCHEMES / SQLITE_SCHEMES / looks_like_a_url / normalize_database_url
    # all come from app.database.db_url — the one module every consumer of the
    # configured database URL shares (OrmDatabase, alembic/env.py,
    # scripts/deploy_check.py, scripts/backup_database.py,
    # scripts/check_database.py, scripts/reset_db.py). Read from there rather
    # than re-typed here, which is exactly how this drifted before:
    # DATABASE_URL=postgresql+psycopg://... (the form this codebase's own
    # migrations and tests use elsewhere) normalizes and connects fine
    # everywhere else, but used to raise ValueError from this property alone
    # because its own prefix check only recognised the bare "postgres(ql)://"
    # forms — and a bare filesystem path with no scheme at all (a Windows path
    # typed directly into APP_DATABASE_URL, exactly what OrmDatabase._normalize_url
    # itself accepts) used to raise here too, for the same reason.

    @property
    def resolved_database_path(self) -> Path:
        raw = self.resolved_app_database_url.strip()
        if not raw:
            return self.paths.database_path
        if not looks_like_a_url(raw):
            # A bare filesystem path (relative, absolute POSIX, "~", or a
            # Windows path in either slash style) — always SQLite, exactly
            # like OrmDatabase._normalize_url's own path branch.
            return Path(raw).expanduser()
        # Longest prefix first: "sqlite:///" must not be matched by the
        # "sqlite://" check first, or the extra leading "/" that distinguishes
        # a relative path from an absolute one would never be stripped.
        for prefix in ("sqlite+aiosqlite:///", "sqlite:///", "sqlite+aiosqlite://", "sqlite://"):
            if raw.startswith(prefix):
                return Path(raw.removeprefix(prefix)).expanduser()
        raise ValueError("resolved_database_path is only available for SQLite URLs; use resolved_database_source.")

    @property
    def resolved_app_database_url(self) -> str:
        return self.app_database_url or self.database_url

    @property
    def resolved_database_source(self) -> Path | str:
        raw = self.resolved_app_database_url.strip()
        if not raw:
            return self.paths.database_path
        if not looks_like_a_url(raw):
            return self.resolved_database_path
        # Scheme only, via urlparse — not a prefix check on `raw` itself, which
        # cannot tell a relative sqlite:/// path from an absolute sqlite:////
        # one apart without re-deriving the slash-counting resolved_database_path
        # already gets right below.
        scheme = urlparse(raw).scheme
        if scheme in POSTGRES_SCHEMES:
            return raw
        if scheme in SQLITE_SCHEMES:
            return self.resolved_database_path
        # An unsupported scheme is a configuration error, not a path to guess
        # at: validate through the shared normaliser so the message is the
        # same clear, redacted, scheme-naming one every other consumer of a
        # bad URL gets. normalize_database_url always raises for a scheme
        # that reaches this branch (it is not one of the two sets just
        # checked), so this call never returns.
        normalize_database_url(raw)
        raise AssertionError("unreachable: normalize_database_url must have raised")

    @property
    def python_bell_pairing_mode(self) -> str:
        raw = os.getenv("PYTHON_BELL_PAIRING_MODE", "pair").strip().lower()
        return "continuous" if raw == "continuous" else "pair"

    @property
    def python_detector_mode(self) -> str:
        raw = os.getenv("PYTHON_DETECTOR_MODE", "hybrid").strip().lower()
        return raw if raw in {"bells", "silence", "hybrid"} else "hybrid"

    @property
    def scorer_script_path(self) -> Path:
        return self.root_dir / "scripts" / "nvidia_osce_assessor.py"

    @property
    def panel_adjudicator_script_path(self) -> Path:
        return self.root_dir / "scripts" / "osce_panel_adjudicator.py"

    @property
    def llm_preprocess_script_path(self) -> Path:
        return self.root_dir / "scripts" / "nemotron_transcript_preprocessor.py"

    @property
    def audio_professionalism_script_path(self) -> Path:
        return self.root_dir / "scripts" / "audio_professionalism_extractor.py"

    @property
    def communication_scorer_script_path(self) -> Path:
        return self.root_dir / "scripts" / "nvidia_osce_communication.py"

    @property
    def rubric_parser_script_path(self) -> Path:
        return self.root_dir / "scripts" / "parse_communication_rubric.py"

    @property
    def bell_detector_script_path(self) -> Path:
        return self.root_dir / "scripts" / "detect_bell_segments.py"

    @property
    def human_detector_script_path(self) -> Path:
        return self.root_dir / "scripts" / "detect_human_segments.py"

    def transcription_script_path(self, model: str) -> Path:
        """The subprocess script of one speech model (see ``SubprocessEngine``)."""
        return self.root_dir / "scripts" / f"{model}_transcribe.py"

    def engine_python_bin(self, project: str) -> str:
        """The interpreter of a speech model that has an environment of its own,
        built by ``uv sync --frozen --project engines/<project>``."""
        venv = self.root_dir / "engines" / project / ".venv"
        return str(venv / "Scripts" / "python.exe" if os.name == "nt" else venv / "bin" / "python")

    @property
    def diarization_script_path(self) -> Path:
        return self.root_dir / "scripts" / "pyannote_diarize.py"

    @property
    def prompt_catalog_script_path(self) -> Path:
        return self.root_dir / "scripts" / "prompt_catalog.py"

    @property
    def auto_crop_segmentation_default(self) -> str:
        """Server default segmentation method when the upload did not choose one."""
        raw = os.getenv("AUTO_CROP_SEGMENTATION", "bells").strip().lower()
        return raw if raw in {"bells", "person"} else "bells"

    def media_tool_path_env(self) -> dict[str, str]:
        """PATH override putting the resolved ffmpeg/ffprobe directories first.

        ``Settings.load`` resolves those binaries to absolute paths (a winget
        package directory, a chocolatey shim) that are routinely *not* on PATH.
        Every command this backend launches itself is given the absolute path,
        but the children launched by those children are not:

        * WhisperX's ``load_audio`` spawns a bare ``ffmpeg`` and dies with
          ``FileNotFoundError: [WinError 2]`` when it is not on PATH;
        * torchcodec (loaded by pyannote) links FFmpeg's shared libraries at
          import time and degrades to "Could not load libtorchcodec";
        * librosa's audioread fallback shells out the same way.

        Handing those processes an augmented PATH keeps the resolution rule in
        one place instead of teaching each third-party tool a new setting.
        Returns an empty mapping when the binaries are bare command names, which
        means they were found on PATH already.
        """
        tool_dirs: list[str] = []
        for binary in (self.ffmpeg_bin, self.ffprobe_bin):
            value = str(binary or "").strip()
            if not value or not any(separator in value for separator in ("/", "\\")):
                continue
            parent = str(Path(value).expanduser().parent)
            if parent and parent not in tool_dirs:
                tool_dirs.append(parent)
        if not tool_dirs:
            return {}
        inherited = os.environ.get("PATH", "")
        return {"PATH": os.pathsep.join([*tool_dirs, inherited] if inherited else tool_dirs)}

    def subprocess_env(self, extra_env: dict[str, str] | None = None) -> dict[str, str]:
        """Base environment for every child process the pipeline launches.

        Unbuffered UTF-8 output (so streamed logs arrive line by line and
        non-ASCII transcript text does not raise on Windows consoles) plus the
        media-tool PATH. ``extra_env`` wins over both.
        """
        env = {
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            "RUBRIC_LLM_FALLBACK": "true" if self.rubric_llm_fallback else "false",
        }
        env.update(self.media_tool_path_env())
        env.update(extra_env or {})
        return env

    def startup_fatal_errors(self) -> list[str]:
        """Configuration combinations ``ENVIRONMENT=production`` refuses to
        boot with, rather than merely warn about.

        Everything in :meth:`collect_runtime_warnings` stays a warning even
        when insecure, on purpose: a local checkout or a demo box must never
        be surprised by a startup crash over a default it did not touch. This
        is the short list where "started anyway" is actively unsafe rather
        than just worth flagging, and it only applies once an operator has
        explicitly said this deployment is production.
        """
        if not self.is_production:
            return []
        errors: list[str] = []
        if not self.protect_media_endpoints:
            errors.append(
                "PROTECT_MEDIA_ENDPOINTS=false is not allowed when ENVIRONMENT=production: "
                "every /media artifact (videos, PDFs, scores) would be served with no "
                "authentication to anyone who finds the URL. Set PROTECT_MEDIA_ENDPOINTS=true, "
                "or ENVIRONMENT=development if this is not really a production deployment."
            )
        if self.trusted_proxy_count > 0 and not self.trusted_proxy_ips:
            errors.append(
                "TRUSTED_PROXY_COUNT is set without TRUSTED_PROXY_IPS when ENVIRONMENT=production: "
                "X-Forwarded-For would be trusted by hop count alone, and a client reaching the "
                "API port directly can send a header shaped exactly like the legitimate proxied "
                "case (see client_ip in api/dependencies.py) — forging its way into a fresh "
                "login/token rate-limit bucket per request. Set TRUSTED_PROXY_IPS to the reverse "
                "proxy's own address, or unset TRUSTED_PROXY_COUNT if this deployment has no "
                "reverse proxy in front of it."
            )
        if self.trusted_client_ip_header and not self.trusted_proxy_ips:
            errors.append(
                "TRUSTED_CLIENT_IP_HEADER is set without TRUSTED_PROXY_IPS when "
                "ENVIRONMENT=production: the header is never honoured without proving the "
                "immediate TCP peer is the trusted proxy first (see client_ip in "
                "api/dependencies.py), so as configured it is silently ignored and every "
                "request falls back to X-Forwarded-For/socket-address logic instead — the "
                "login/token rate limiters key on whatever that resolves to, not the header "
                "an operator believes is in force. Set TRUSTED_PROXY_IPS to the proxy's own "
                "address, or unset TRUSTED_CLIENT_IP_HEADER if this deployment has no such "
                "proxy in front of it."
            )
        return errors

    @property
    def playback_encoder_choice(self) -> PlaybackEncoder:
        try:
            return PlaybackEncoder(self.playback_encoder)
        except ValueError:
            return PlaybackEncoder.AUTO

    def collect_runtime_warnings(self) -> list[str]:
        """Return human-readable warnings for insecure/permissive configuration.

        Emitted (not raised) at startup so operators are alerted without breaking
        local development defaults. See :meth:`startup_fatal_errors` for the
        handful of combinations production refuses to start with instead.
        """
        warnings: list[str] = []
        for variable, chain in (
            ("WHISPERX_AUDIO_FILTERS", self.whisperx_audio_filters),
            ("CANARY_AUDIO_FILTERS", self.canary_audio_filters),
        ):
            try:
                validate_filter_chain(chain)
            except ValueError as error:
                warnings.append(
                    f"{variable} is not a safe ffmpeg filter chain and is passed to ffmpeg as "
                    f"written: {error}"
                )
        if self.playback_encoder not in {encoder.value for encoder in PlaybackEncoder}:
            warnings.append(
                f"PLAYBACK_ENCODER={self.playback_encoder!r} is not one of "
                f"{', '.join(encoder.value for encoder in PlaybackEncoder)}; treated as auto."
            )
        total_timeout = read_float_env("LLM_TOTAL_TIMEOUT_SECONDS", 0.0)
        request_timeout = read_float_env(
            "LLM_REQUEST_TIMEOUT_SECONDS", read_float_env("NVIDIA_REQUEST_TIMEOUT_SECONDS", 360.0)
        )
        if 0 < total_timeout < request_timeout:
            warnings.append(
                f"LLM_TOTAL_TIMEOUT_SECONDS ({total_timeout:g}) is below the per-request timeout "
                f"({request_timeout:g}); every call is cut at the total, so the per-request value "
                "is unreachable and a fallback gets no time. Raise the total or unset it to derive it."
            )
        if "*" in self.cors_allow_origins:
            warnings.append(
                "CORS_ALLOW_ORIGINS allows any origin ('*'); set explicit origins "
                "before any shared/production deployment."
            )
        if not self.protect_media_endpoints:
            warnings.append(
                "PROTECT_MEDIA_ENDPOINTS is disabled; /media artifacts (videos, "
                "PDFs, scores) are served without authentication."
            )
        if self.api_docs_enabled:
            warnings.append(
                "API_DOCS_ENABLED is on; /docs, /redoc and /openapi.json expose the "
                "full API surface, admin routes included, with no authentication. "
                "Set API_DOCS_ENABLED=false in production."
            )
        if self.trusted_proxy_count > 0 and not self.trusted_proxy_ips:
            warnings.append(
                "TRUSTED_PROXY_COUNT is set without TRUSTED_PROXY_IPS; X-Forwarded-For "
                "is trusted by hop count alone, so a client reaching the API port "
                "directly can forge a fresh rate-limit bucket per request. Set "
                "TRUSTED_PROXY_IPS to the reverse proxy's own address, or firewall "
                "the API port so only the proxy can reach it."
            )
        if self.trusted_client_ip_header and not self.trusted_proxy_ips:
            warnings.append(
                "TRUSTED_CLIENT_IP_HEADER is set without TRUSTED_PROXY_IPS; the header is "
                "never honoured without an established trusted proxy address (see client_ip "
                "in api/dependencies.py), so it is silently ignored and the rate limiters key "
                "on X-Forwarded-For/socket-address logic instead. Set TRUSTED_PROXY_IPS to "
                "the proxy's own address, or unset TRUSTED_CLIENT_IP_HEADER."
            )
        warnings.extend(self._account_warnings())
        warnings.extend(self._frontend_warnings())
        warnings.extend(self._human_detector_warnings())
        warnings.extend(self._database_warnings())
        return warnings

    def _database_warnings(self) -> list[str]:
        """Flag SQLite once a deployment calls itself production.

        SQLite is a legitimate choice at any scale this app runs at solo —
        WAL plus `ensure_write_locked`'s `BEGIN IMMEDIATE` (see
        `OrmDatabase`) makes it correct under concurrent access, not
        concurrent: it is still one writer, and upload parts, job events,
        session progress and notifications all serialise on that one lock.
        Not worth a startup refusal (a single-marker deployment on SQLite is
        exactly what this app is built to support), but worth a line an
        operator reads once rather than discovers as queueing latency under
        a real cohort. PostgreSQL needs no code change — only `DATABASE_URL`.
        """
        if not self.is_production:
            return []
        if isinstance(self.resolved_database_source, Path):
            return [
                "ENVIRONMENT=production with no PostgreSQL DATABASE_URL configured: "
                "this deployment is running on SQLite, which serialises every write — "
                "uploads, job events, session progress, notifications — behind one "
                "writer lock. Fine for a single marker; a real multi-user cohort should "
                "set DATABASE_URL to a PostgreSQL URL (no code change needed). Ignore "
                "this if SQLite is a deliberate choice for this deployment's size."
            ]
        return []

    def _frontend_warnings(self) -> list[str]:
        """Warn when the built frontend is asked for but is not there.

        Not a refusal: the API is complete without it (a reverse proxy may be
        serving dist/ instead). But an operator who set SERVE_FRONTEND=true and
        forgot ``npm run build`` should read why the root URL answers 404 at
        boot, not in the browser.
        """
        if not self.serve_frontend:
            return []
        if self.frontend_index_path.is_file():
            return []
        return [
            f"SERVE_FRONTEND is enabled but no build was found at {self.frontend_dist_dir} "
            "(no index.html). Run 'npm run build' or point FRONTEND_DIST_DIR at the build; "
            "until then the root URL answers 404 and only /api and /media are served."
        ]

    def _account_warnings(self) -> list[str]:
        """Warn when invitations and password resets cannot actually reach anyone.

        Neither condition breaks a boot — an admin can still copy an invitation
        link out of the screen — but a deployment that expects emails to go out
        should learn at startup, not from a colleague who never got one.
        """
        warnings: list[str] = []
        if self.email_backend == "console":
            warnings.append(
                "EMAIL_BACKEND=console: invitation and password-reset emails are written to "
                "the server log instead of being sent. Set EMAIL_BACKEND=smtp with SMTP_HOST "
                "and EMAIL_FROM before inviting markers by email."
            )
        if not self.app_public_url.lower().startswith("https://") and "localhost" not in self.app_public_url:
            warnings.append(
                f"APP_PUBLIC_URL ({self.app_public_url}) is not https; the links in invitation "
                "and password-reset emails will be sent over plaintext."
            )
        return warnings

    def _human_detector_warnings(self) -> list[str]:
        """Warn at startup when person segmentation is enabled but cannot run.

        The RT-DETR detector runs in a subprocess of the SAME venv, so missing
        pieces are detectable here without loading the model. Emitting these at
        startup means an operator learns about a broken vision stack before the
        first user selects 'Human detection' in the UI and hits a failed job.
        """
        if not self.enable_human_detector:
            return []
        warnings: list[str] = []
        if not self.human_detector_script_path.exists():
            warnings.append(
                f"Human-detection segmentation is enabled but the detector script "
                f"is missing at {self.human_detector_script_path}. Long uploads "
                "selecting 'Human detection' will fall back to bell detection."
            )
            return warnings
        import importlib.util

        missing = [name for name in ("torch", "transformers") if importlib.util.find_spec(name) is None]
        if missing:
            warnings.append(
                "Human-detection segmentation is enabled but its dependencies are "
                f"missing ({', '.join(missing)}). Install them with 'uv sync' "
                "or set ENABLE_HUMAN_DETECTOR=false; long uploads "
                "selecting 'Human detection' will fall back to bell detection."
            )
        return warnings

    @classmethod
    def load(cls) -> "Settings":
        raw_root = os.getenv("APP_ROOT", "").strip()
        root_dir = Path(raw_root).expanduser() if raw_root else Path(__file__).resolve().parents[3]
        # winget installs ffmpeg under a versioned package directory and does not
        # always create shims in WinGet\Links, so the bin folder stays off PATH.
        # Newest version first, so an upgrade is picked up without touching .env.
        winget_ffmpeg_bins = sorted(
            (
                bin_dir
                for pattern in ("Gyan.FFmpeg*", "BtbN.FFmpeg*")
                for bin_dir in winget_packages_dir().glob(f"{pattern}/*/bin")
            ),
            reverse=True,
        )
        windows_ffmpeg = [
            Path(r"C:\ffmpeg\bin\ffmpeg.exe"),
            Path(r"C:\Program Files\ffmpeg\bin\ffmpeg.exe"),
            Path(r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe"),
            Path(r"C:\ProgramData\chocolatey\bin\ffmpeg.exe"),
            *(bin_dir / "ffmpeg.exe" for bin_dir in winget_ffmpeg_bins),
        ]
        windows_ffprobe = [
            Path(r"C:\ffmpeg\bin\ffprobe.exe"),
            Path(r"C:\Program Files\ffmpeg\bin\ffprobe.exe"),
            Path(r"C:\Program Files (x86)\ffmpeg\bin\ffprobe.exe"),
            Path(r"C:\ProgramData\chocolatey\bin\ffprobe.exe"),
            *(bin_dir / "ffprobe.exe" for bin_dir in winget_ffmpeg_bins),
        ]
        python_candidates = (
            [root_dir / ".venv" / "Scripts" / "python.exe"]
            if os.name == "nt"
            else [root_dir / ".venv" / "bin" / "python"]
        )
        whisperx_candidates = (
            [root_dir / ".venv" / "Scripts" / "whisperx.exe"]
            if os.name == "nt"
            else [root_dir / ".venv" / "bin" / "whisperx"]
        )
        return cls(
            root_dir=root_dir,
            ffmpeg_bin=resolve_binary_from_candidates(
                os.getenv("FFMPEG_BIN"),
                "ffmpeg",
                windows_ffmpeg if os.name == "nt" else [],
            ),
            ffprobe_bin=resolve_binary_from_candidates(
                os.getenv("FFPROBE_BIN"),
                "ffprobe",
                windows_ffprobe if os.name == "nt" else [],
            ),
            scorer_python_bin=resolve_binary_from_candidates(
                os.getenv("SCORER_PYTHON_BIN"),
                "python",
                python_candidates,
            ),
            whisperx_bin=resolve_binary_from_candidates(
                os.getenv("WHISPERX_BIN"),
                "whisperx",
                whisperx_candidates,
            ),
        )


settings = Settings.load()
