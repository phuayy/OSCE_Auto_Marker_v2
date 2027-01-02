# OSCE AI Marker — Project Architecture

## Overview

Final-year project (FYP) that automatically marks OSCE (Objective Structured Clinical Examination) student videos. A video of a student encounter is uploaded, transcribed with speaker diarisation (WhisperX), then scored by three AI branches (content, communication, audio professionalism) against a case-study rubric. Results stream live to the browser via SSE.

---

## Tech Stack

| Layer | Technology |
|---|---|
| Frontend | React + Vite 8 (Rolldown), Tailwind CSS, shadcn/ui, plain JS (no TypeScript) |
| Backend | FastAPI (Python 3.11+), uvicorn, SQLAlchemy async |
| Databases | One SQLAlchemy async engine (`OrmDatabase`) for everything — sessions, assessments, rubric assets, videos **and** the job queue. `app/database/models.py` is the only schema description; Alembic migrates it. SQLite or PostgreSQL |
| AI scoring | Pluggable LLM providers behind a router (NVIDIA, OpenAI, Anthropic, DeepSeek, Gemini, OpenRouter) for content + communication; librosa for audio professionalism — all run as **subprocesses** via `scripts/`. Primary and fallback model chosen in Settings, stored in `app_settings`, read live per run |
| Transcription | Pluggable engines behind a router: **WhisperX** (default, diarises) or **Cohere Transcribe 2.0** (optional, timed words, own environment, separate pyannote pass). Chosen in Settings, stored in `app_settings`, read live per run |
| Job queue | **local** asyncio (default) or **Hatchet** (optional distributed queue) |
| Auth | Accounts in the `users` table (two roles: `admin`, `marker`); HMAC-signed bearer tokens that name an account + token version, verified against the row on every request; short-lived stream tickets for SSE/media; invitation / password-reset links by email |
| Video processing | ffmpeg / ffprobe |

---

## Directory Layout

```
OSCE-AI-FYP/
├── src/                        # React frontend (Vite)
│   ├── OSCEAiMarkerMockup.jsx  # The dashboard: upload form, session index, session state (entry chunk)
│   ├── AppShell.jsx            # Root shell, hash-routing driver, role gate for admin routes
│   ├── LoginScreen.jsx         # Sign in (username or email); "Forgot your password?"
│   ├── UsersAdminPage.jsx      # #/users — invite, re-invite, disable, role, reset, delete (admins only, lazy)
│   ├── AccountPage.jsx         # #/account — who you are + change your own password (lazy)
│   ├── AcceptInviteScreen.jsx  # #/accept-invite/<token> — pre-login: set the first password (lazy)
│   ├── ForgotPasswordScreen.jsx# #/forgot-password — pre-login: ask for a reset link (lazy)
│   ├── ResetPasswordScreen.jsx # #/reset-password/<token> — pre-login: choose a new password (lazy)
│   ├── MarkingModeSettings.jsx # Settings card: single-model vs panel marking
│   ├── PanelMarkingSummary.jsx # Score tab: how a panel marked (summary + per-criterion votes)
│   ├── CommunicationRubricPanel.jsx  # #/rubric — the active communication rubric; admins upload, AI-extract, edit (lazy)
│   ├── CommunicationRubricEditor.jsx # Review/edit a rubric draft or the active rubric: criteria, indicators, points, pass mark
│   ├── RubricVersionHistory.jsx # Rubric page card: every rubric version, view one, restore a retired one (admins)
│   ├── dashboard/              # Presentational pieces of the dashboard list (entry chunk)
│   │   ├── SessionCard.jsx         # One "Saved sessions" row; leading / media / body / trailing regions
│   │   ├── SessionCardActions.jsx  # Start / Re-run / Open / in-flight button for a row
│   │   └── RunEstimateSummary.jsx  # "N tasks in progress or queued · all done within 1 h" above the list
│   ├── workspace/              # The opened-session view — its own chunk, loaded by the click that opens a session
│   │   ├── SessionWorkspace.jsx        # Chunk root: results model, player/download handlers, the whole subtree
│   │   ├── ManualTimelineEditor.jsx    # Manual crop timeline (separators, labels, Export clips)
│   │   ├── RedetectPanel.jsx           # "Re-detect" crop tab: detection settings form, inline confirm, POST /redetect
│   │   ├── CaseStudySwapDialog.jsx     # Header "Replace" dialog: pick a PDF, PUT /case-study
│   │   ├── CommunicationRubricDialog.jsx # Header "Change" dialog: pick a communication rubric version, PUT /communication-rubric
│   │   ├── CommunicationScoresTab.jsx  # Communication rubric tab
│   │   ├── StudentClipSplitterCard.jsx # Auto-split clip list + per-clip trim
│   │   ├── SheetWarningsNote.jsx       # Amber "Check these marks" box: a sheet's warnings in plain words (content, communication, panel)
│   │   ├── JoinedRecordingsNote.jsx    # "Joined from N recordings": each part's start time, and whether it was copied or re-encoded
│   │   └── primitives.jsx              # StatusRow / Metric / FeedbackBlock / ContentSheetEmptyState / IndicatorList
│   ├── components/
│   │   ├── upload/DriveImportPanel.jsx # "Or import from Google Drive": paste a file/folder link or browse the Picker; single form and batch list
│   │   ├── upload/BatchUploadPanel.jsx # "Several recordings": multi-select/drop zone, per-row name/status/progress, Start / Cancel / Retry failed
│   │   ├── upload/JoinedRecordingsPanel.jsx # "Join into one session": one card per recording, move left/right, remove; shows why the set cannot be joined yet
│   │   ├── AuthShell.jsx       # The dark pre-login frame + its fields/buttons; every pre-login screen composes it
│   │   ├── AuthNewPasswordFields.jsx # "New password" + "Confirm" on that frame (invitation and reset screens)
│   │   ├── DetectionSettingsFields.jsx # How a recording is split: method, occupancy preset, custom numbers, region focus; controlled over one detectionSettings value, shared by the upload form (and re-detection)
│   │   ├── upload/UploadFilePreview.jsx # Upload form: player + verdict chip + warnings for the chosen recording, PDF check; reports why Start must be blocked (rejected recording, unusable PDF)
│   │   ├── TargetPicker.jsx    # One provider+model choice; shared by every settings card that asks for one
│   │   ├── PageHeader.jsx      # The sticky page bar every route shares (h1, Back, actions, theme toggle) + SkipToContent
│   │   ├── ThemeToggle.jsx     # One click between light and dark, rendered by PageHeader
│   │   ├── SessionStatusBadge.jsx # A session's status as a word in its tone (reads lib/sessionStatus.js)
│   │   ├── skeletons.jsx       # First-load placeholders: route/page frames, settings card bodies, the workspace outline (entry chunk)
│   │   ├── ui/dialog.jsx       # Modal: dialog semantics, Escape, focus trap + restore, backdrop
│   │   └── ui/skeleton.jsx     # The one bone every skeleton is built from
│   ├── lib/
│   │   ├── nativePlayback.js   # Whether THIS browser decodes the original: `canPlayType(media.mimeType) === 'probably'` (pure; DOM only in the default adapter)
│   │   ├── detectionSettings.js # The detection configuration value + every transition, request builder, hydrate-from-session and summary (pure)
│   │   ├── useSegmentationCatalog.js # Fetches the occupancy-preset catalogue once per mount; non-fatal
│   │   ├── uploadPreview.js    # What the upload form says about a chosen file: verdict (plays / will-convert / unknown / rejected), warnings, limits fetch (pure)
│   │   ├── isoBmff.js          # Read-only MP4/MOV `moov` reader (duration, tracks, rotation, codecs); never throws (pure)
│   │   ├── llmProviders.js     # Routing + marking-mode form logic (pure)
│   │   ├── sheetWarnings.js    # A score sheet's `warnings` as sentences that name the criterion (pure)
│   │   ├── panelReport.js      # Reads a sheet's `panel` block for the results view (pure)
│   │   ├── resultsModel.js     # Score sheets -> what the tabs and the CSV both read (pure)
│   │   ├── scoreSheet.js       # What to show when a sheet is absent or partial (pure)
│   │   ├── sessionStatus.js    # Machine status -> label + badge tone + busy (pure)
│   │   ├── format.js           # formatRuntime / prettySpeaker / evidence-timestamp parsing (pure)
│   │   ├── download.js         # downloadBlob + the CSV encoder behind the score sheet (pure)
│   │   ├── anchors.js          # DOM ids the dashboard scrolls to and the workspace renders
│   │   ├── uploadSubmission.js # submitUpload: initiate -> per-file transfer (one resume) -> complete, all dependencies injected, no module state (pure); a Drive video is imported by the server instead
│   │   ├── googleDrive.js      # Drive link parser (twin of domain/drive_reference.py), Drive file -> upload file, resolve helper (pure)
│   │   ├── googleAuth.js       # Google sign-in token cache (pure) + GIS / Drive Picker loaders (DOM)
│   │   ├── batchUpload.js      # Batch upload queue: planBatch / runBatch / resetFailed / summarizeBatch (pure, DI; reserves one allowance, 2 recordings at a time, waits out the in-flight 429)
│   │   ├── joinedRecordings.js # Ordered parts of a joined upload: add / move / remove (ids never reused), the part cap, why Start is blocked (pure)
│   │   ├── useJoinedRecordings.js # React binding for that list, so the form keeps the order the user chose
│   │   ├── stitchSummary.js    # files.video.stitch -> the workspace note's lines (pure)
│   │   ├── useBatchUpload.js   # React binding the dashboard calls, so a running batch outlives the upload form
│   │   ├── redetectAction.js   # Re-detect: endpoint, request (= buildDetectionRequest), availability, notice (pure)
│   │   ├── caseStudySwap.js    # Case-study swap: eligibility mirroring the server's rule, multipart form, confirmation (pure)
│   │   ├── communicationRubricChoice.js # A session's communication rubric version: default (latest), option labels, change eligibility mirroring the server, wording (pure)
│   │   ├── useCommunicationRubricVersions.js # Fetches the rubric version list once per mount; non-fatal
│   │   ├── clipAssessments.js  # Clip -> its newest child session, run status, stale-cut flag (pure)
│   │   ├── coalesce.js         # Single-flight wrapper: a burst of refresh triggers = one run + one catch-up (pure)
│   │   ├── lookupTable.js      # lookupTable({...}): the null-prototype frozen table every key -> value table is built with (pure)
│   │   ├── clipExportOutcome.js # What the editor does when an export/recrop job lands (pure)
│   │   ├── processingStage.js  # Session card's stage gauge, from the projection's `steps` (pure)
│   │   ├── runEstimate.js      # Time left per in-flight run + when all of them finish, in rough words (pure)
│   │   ├── useRunEstimates.js  # Fetches /api/sessions/run-estimates after each index refresh; ticks the countdowns
│   │   ├── navigation.js       # parseRoute / buildRoute (hash-based deep links); PUBLIC_VIEWS / ADMIN_VIEWS
│   │   ├── authz.js            # canManageUsers / roleLabel — what an identity may open (pure)
│   │   ├── provenance.js       # creatorName / describeCreator — who created a session, in words (pure)
│   │   ├── userAdmin.js        # Users screen rules: status chips, row actions, password check, delivery banner (pure)
│   │   ├── lazyRoute.jsx       # Code-splitting plumbing: lazy + preload + chunk error boundary
│   │   ├── theme.js            # Theme preference: rules + the store that owns <html class="dark"> and localStorage (pure)
│   │   ├── useTheme.js         # useSyncExternalStore over that store; no provider
│   │   ├── scoreDisplay.js     # Percent vs raw score labels: formatScore / sharedMaximum + the store (pure; see Two-tier settings)
│   │   ├── useScoreDisplay.js  # useSyncExternalStore over that store; AppShell hydrates it from /api/settings
│   │   └── useHashRoute.js     # React hook for URL <-> state sync
│   └── auth.js                 # Session storage (token + identity), fetch shim, stream tickets, the account request helpers
├── index.html                  # Carries the theme boot script (applies the dark class before React loads)
├── tailwind.palette.js         # The tonal palette: light values, the dark ramp, and the rules for what re-maps
├── tailwind.config.js          # darkMode: 'selector'; spreads tailwind.palette.js into the theme
├── fastapi_backend/
│   ├── alembic.ini             # Alembic config; URL comes from Settings, not this file
│   ├── alembic/
│   │   ├── env.py              # Resolves the DB URL from Settings; ignores only schema_ownership.UNMANAGED_TABLES
│   │   ├── README.md           # Migration workflow, revision table, startup behaviour
│   │   └── versions/
│   │       ├── 0001_initial_schema.py            # Baseline: ORM tables + the (then raw-SQL) jobs tables
│   │       ├── 0002_notification_event_type.py   # notifications.event_type + backfill
│   │       ├── 0003_change_tracking_triggers.py  # table_versions triggers (+ pg_notify)
│   │       ├── 0004_provider_credentials.py      # encrypted operator-managed LLM API keys
│   │       ├── 0005_cache_invalidation_triggers.py  # change tracking on the two cached tables
│   │       ├── 0006_custom_llm_providers.py     # operator-defined scoring providers (+ tracking)
│   │       ├── 0007_jobs_tables_in_orm_metadata.py  # jobs/job_attempts/job_events become ORM models
│   │       ├── 0008_users_and_action_tokens.py  # accounts + emailed action tokens (+ tracking on users)
│   │       ├── 0009_sessions_created_by.py      # sessions.created_by mirrors the createdBy snapshot
│   │       ├── 0010_sqlite_wal_and_fk_pragmas.py # SQLite policy + complete migration-owned tracking
│   │       ├── 0011_user_settings.py            # per-account overrides of the seven user-scoped keys (see Two-tier settings)
│   │       ├── 0012_upload_records.py           # UploadRecord table (see Session storage lifecycle contracts)
│   │       ├── 0013_upload_admission_index.py   # index behind require_expensive_operation's admission query
│   │       ├── 0017_communication_rubric_versions.py # the communication rubric's version history (one active row)
│   │       ├── 0018_sessions_name_key.py        # sessions.name_key + unique index; dedupes legacy names (oldest keeps)
│   │       ├── 0019_fixed_width_job_timestamps.py # job timestamps rewritten as fixed-width text (data only)
│   │       ├── 0020_assessment_student_index.py # index behind assessment_sessions.student_id (a delete's foreign-key check)
│   │       └── 0021_video_size_bigint.py        # source_videos.size_bytes is BIGINT on PostgreSQL (a joined recording passes 2 GB)
│   └── app/
│       ├── main.py             # FastAPI app, middleware, startup/shutdown
│       ├── core/
│       │   ├── config.py       # Settings (pydantic-settings), all env vars
│       │   ├── process.py      # CommandRunner — async subprocess wrapper
│       │   ├── error_mapping.py # classify_error: exception -> (status, public message); http_error wraps it
│       │   ├── rate_limit.py   # FixedWindowRateLimiter (login, own password change, the public link endpoints)
│       │   ├── security.py     # bcrypt, HMAC tokens (TokenSubject), action-token mint/hash
│       │   ├── secret_box.py   # AES-256-GCM for operator-entered secrets at rest
│       │   ├── snapshot_cache.py # One cached value, evicted by the database's own change feed
│       │   ├── tasks.py        # BackgroundTaskRegistry (strong-ref fire-and-forget)
│       │   ├── token_revocation.py
│       │   ├── cache_policy.py # Default Cache-Control: private, no-store on /api and /media (CDN edge-cache guard)
│       │   ├── webhook_url.py   # SSRF guard: blocks private/loopback/link-local destinations unless overridden
│       │   ├── activity.py      # ActivityTracker + counts_as_activity — what keeps an on-demand VM awake
│       │   ├── boot_stage.py    # Publishes each startup stage as the GCE guest attribute osce/boot (start gate)
│       │   └── logging_utils.py # log_context() structured logging helper
│       ├── database/
│       │   ├── orm.py          # OrmDatabase — the one SQLAlchemy async engine
│       │   ├── models.py       # SQLAlchemy models (see DB Models section)
│       │   ├── schema_ownership.py  # The only tables Alembic autogenerate ignores
│       │   └── migration_runner.py  # Runs "alembic upgrade head" at startup
│       ├── domain/
│       │   ├── users.py        # UserRole / UserStatus / ActionTokenPurpose, normalisers, password policy
│       │   ├── browser_media.py # What a browser plays and which playback step a file needs (container + codecs; pure)
│       │   ├── marking_inputs.py  # ensure_marking_input_replaceable: the one rule for swapping a marking input (clip child, in flight, already marked) (pure)
│       │   ├── communication_rubric_choice.py # session.communicationRubric: the record, the clip child's copy, when it may change (pure)
│       │   ├── case_study.py   # files.caseStudy record builder (upload + swap), the copy a clip child carries, when a case study may be swapped (pure)
│       │   ├── stitching.py    # Joining recordings: part facts from ffprobe, the copy signature, plan_stitch (copy vs re-encode + target frame), length check (pure)
│       │   ├── actors.py       # Actor (who a request acts as) + the createdBy provenance snapshot
│       │   ├── access.py       # may_mutate / ensure_may_mutate — creator-or-admin gate on a provenance-bearing record
│       │   ├── settings_scope.py  # USER_SCOPED_KEYS — which settings keys are per-account vs. deployment-wide
│       │   ├── communication_rubric.py  # The communication-rubric-v1 document: scale, max, pass mark, validation of an edited rubric
│       │   ├── clip_summaries.py  # Pure cohort-summary rows for a long recording's Analytics view
│       │   ├── run_estimates.py   # Each step's usual length here, medians over recent finished runs (pure)
│       │   ├── results_export.py  # Whole-exam CSV export: filter, rows, long/wide layouts (pure)
│       │   └── mark_sheet.py      # Examiners' Excel mark sheet as data: tabs, student numbers, grades (pure)
│       ├── mail/               # Outbound email: one contract, one backend per deployment
│       │   ├── base.py             # EmailMessage, EmailSender Protocol, EmailDeliveryError
│       │   ├── smtp.py             # SmtpEmailSender (aiosmtplib)
│       │   ├── console.py          # ConsoleEmailSender — logs the message; the dev default
│       │   ├── templates.py        # invitation / password_reset / password_changed (text + HTML)
│       │   ├── links.py            # invite_link / password_reset_link — the #/ routes, spelled once
│       │   └── factory.py          # create_email_sender() — switches on EMAIL_BACKEND
│       ├── repositories/
│       │   ├── user_repository.py       # Accounts + action tokens; atomic single-use consume; to_public whitelist
│       │   ├── session_repository.py    # SessionRecord CRUD + legacy JSON migration
│       │   ├── job_repository.py        # Raw SQL jobs store
│       │   ├── provider_credential_repository.py  # Sealed LLM API keys (ciphertext only)
│       │   ├── custom_provider_repository.py     # Operator-defined LLM providers
│       │   ├── assessment_repository.py
│       │   ├── rubric_asset_repository.py
│       │   ├── upload_repository.py     # JSON files on disk (uploads_dir)
│       │   ├── video_repository.py
│       │   ├── user_settings_repository.py  # Per-account overrides of the user-scoped keys (see Two-tier settings)
│       │   ├── corpus_repository.py     # Named term lists for WhisperX hotwords + transcript correction
│       │   └── webhook_repository.py    # Subscriptions + the bounded per-subscription delivery log
│       ├── services/
│       │   ├── container.py             # AppContainer + create_container() — DI root
│       │   ├── transcription_router.py  # Picks + runs the selected engine per run
│       │   ├── llm_settings_service.py  # Resolves the primary/fallback model choice; subprocess env
│       │   ├── provider_credential_service.py  # Set/rotate/revoke provider API keys, encrypted
│       │   ├── custom_provider_service.py      # CRUD + cached catalogue for operator-defined providers
│       │   ├── preferences_service.py   # Merges deployment defaults with an account's overrides (see Two-tier settings)
│       │   ├── webhook_dispatcher.py    # Signed HMAC delivery to registered endpoints, retried with the job queue's backoff
│       │   ├── session_service.py
│       │   ├── session_bulk_service.py  # POST /api/sessions/bulk: action registry, per-item ownership + results
│       │   ├── recording_stitching.py   # RecordingStitcher: the stitch_recording job — join, publish, delete the parts, hand on to the workflow
│       │   ├── ingest_followon.py       # queue_follow_on_jobs: the jobs an ingested video starts (prepare_media + the workflow's), shared by upload and stitch
│       │   ├── pipeline_service.py      # Orchestrates full assessment pipeline
│       │   ├── communication_rubric_choice_service.py # Pin a session's communication rubric version before it is marked (PUT /api/sessions/{id}/communication-rubric)
│       │   ├── mark_sheet_workbook.py   # Draws that mark sheet as .xlsx (XlsxWriter): formulas, dropdowns, Summary
│       │   ├── case_study_service.py    # Swap a session's case-study PDF before it is marked (PUT /api/sessions/{id}/case-study)
│       │   ├── clip_service.py          # Auto-crop, clip export planning/execution, clip assessment
│       │   ├── async_upload_service.py  # Chunked multipart upload + assembly; server-side Google Drive import
│       │   ├── google_drive.py          # Drive API v3 client: one fixed host, the user's token, typed errors
│       │   ├── upload_batches.py        # Per-account batch-upload allowances (one hourly-budget charge for N initiates)
│       │   ├── job_queue_service.py     # Local asyncio + Hatchet dispatch
│       │   ├── job_tasks.py             # Job task-type registry (handler + status ownership)
│       │   ├── event_service.py         # In-process SSE pub/sub
│       │   ├── auth_service.py          # Token issue/verify/revoke; verify = signature + account row
│       │   ├── user_directory.py        # Cached per-request view of `users` (SnapshotCache, change-feed evicted)
│       │   ├── user_admin_service.py    # Invite / resend / role / disable / delete / reset / accept / change password
│       │   ├── rubric_service.py        # Communication rubric parse/upload
│       │   ├── rubric_asset_service.py
│       │   ├── assessment_service.py
│       │   └── artifact_service.py      # Storage layout init, PDF validation
│       ├── storage/            # Object storage: one contract, one backend per deployment
│       │   ├── base.py             # ObjectStorage Protocol, PreparedUploadFile, storage-ref helpers
│       │   ├── local.py            # LocalObjectStorageService (parts relayed through this API)
│       │   ├── gcs.py              # GcsObjectStorageService (resumable session URIs + object cache)
│       │   └── factory.py          # create_storage_service() — switches on STORAGE_BACKEND
│       ├── llm/                # Pluggable scoring LLMs: one contract, many vendors
│       │   ├── base.py             # Provider contract, ChatRequest/Response, error taxonomy
│       │   ├── registry.py         # Providers this build ships (add one line per provider)
│       │   ├── custom.py           # CustomProviderSpec — the union of connection fields
│       │   ├── catalog.py          # ProviderCatalog: shipped ∪ custom, per run (+ env codec)
│       │   ├── routing.py          # LLMTarget / RetryPolicy / RoutingConfig (+ env codec)
│       │   ├── panel.py            # MarkingMode / TieBreak / PanelConfig — multi-model marking config value
│       │   ├── retry.py            # Jittered backoff + per-provider circuit breaker
│       │   ├── router.py           # LLMRouter: targets x modes x attempts
│       │   ├── credentials.py      # Per-provider key/base-URL resolution from env
│       │   ├── runtime.py          # build_router_from_env() — the subprocess entry point
│       │   └── providers/          # openai_compatible.py + one module per vendor + custom.py
│       ├── pipeline/
│       │   ├── transcription/  # Pluggable ASR engines
│       │   │   ├── base.py             # Engine contract: descriptor, ParameterSpec, request/result
│       │   │   ├── registry.py         # Engines this build ships (add one line per engine)
│       │   │   ├── whisperx_engine.py  # Default engine (adapter over MediaPipeline)
│       │   │   ├── subprocess_engine.py   # SubprocessEngine: everything around a model that runs as a script (see "Speech models as subprocesses")
│       │   │   ├── cohere_transcribe_engine.py  # Cohere Transcribe 2.0 via scripts/cohere_transcribe.py, in engines/cohere-transcribe
│       │   │   ├── diarization.py      # pyannote pass + overlap-based speaker assignment
│       │   │   └── subtitles.py        # SRT/VTT rendering for engines that write none
│       │   ├── marking/        # Content-marking strategies
│       │   │   ├── base.py         # MarkingPlan (resolved once per run) + ContentMarkerRunner (one assessor spawn)
│       │   │   ├── single.py       # SingleModelMarking — the default: one marker to scores/<id>.json
│       │   │   ├── panel.py        # PanelMarking — markers in parallel, adjudicator subprocess, degraded sheet
│       │   │   ├── reconciliation.py  # Pure: align sheets, settle the unanimous, κ, tie-break, transcript windows
│       │   │   └── sheets.py       # Reuse predicates: is a sheet well-formed, and is it the one this run would write
│       │   ├── media.py        # MediaPipeline — ffmpeg, WhisperX, bell detection, clip crop
│       │   └── scoring.py      # ScoringPipeline — facade over the scorer subprocesses; picks the marking strategy
│       ├── api/
│       │   ├── dependencies.py          # get_container, authorize_request
│       │   ├── frontend.py              # SERVE_FRONTEND: dist/ mounted last, SPA fallback, cache policy
│       │   └── routes/
│       │       ├── sessions.py          # /api/sessions/** (list, get, events SSE, process, clips)
│       │       ├── async_uploads.py     # /api/uploads/** (initiate, part, complete, abort) — the ONLY ingest path
│       │       ├── auth.py              # /api/auth/login|me|logout|stream-ticket|password + the public link endpoints
│       │       ├── users.py             # /api/admin/users/** — router-level require_admin
│       │       ├── health.py            # /api/health (liveness) + /api/health/ready (readiness, minimal) + /api/admin/health/diagnostics (binaries/caches/leases/media encoder, admin-only)
│       │       ├── jobs.py              # /api/jobs/**
│       │       ├── rubrics.py           # /api/communication-rubric/** (read, every marker) + /api/admin/communication-rubric/** (write)
│       │       ├── media.py             # /media/** static file serving (auth-gated)
│       │       ├── notifications.py     # /api/notifications (list, mark one read, mark all read)
│       │       ├── corpora.py           # /api/corpora (read, every marker) + /api/admin/corpora (write)
│       │       └── webhooks.py          # /api/admin/webhooks/** — admin-only, reads included (see Webhooks)
│       ├── schemas/             # Pydantic request/response models, incl. corpora.py + webhooks.py
│       └── queue/
│           ├── hatchet_worker.py    # Hatchet worker lifespan + redispatch loop
│           └── hatchet_tasks.py     # @hatchet.task definitions
├── deploy/
│   ├── nginx/osce-marker.conf.example     # Optional reverse proxy: part-size body limit, SSE unbuffered
│   ├── systemd/osce-marker.service.example
│   ├── windows/                           # Self-hosted Windows PC: WinSW services, boot order, deploy/rollback/backup (docs/deployment-self-hosted-pc.md)
│   └── cloudflared/                       # Cloudflare Tunnel config example + the dashboard settings this app needs
│   └── portable/                          # Install.cmd / Start.cmd / README.txt for the no-admin Windows bundle (scripts/build_portable.py)
│   └── gcp/                               # On-demand GPU VM: README + gate/ (Cloud Run start page: Google sign-in, start with L4 -> T4 fallback, live boot stages; osce_gate.cli does the same start from a terminal); setup.sh / teardown.sh build or remove the whole deployment from Cloud Shell, including a daily snapshot schedule on the VM's disk (kept `OSCE_SNAPSHOT_DAYS`, then 3 more days in Google's recycle bin, so a purged video lives on for about 17 days; teardown deletes only backups of a disk that went with the VM and that Google, asked by name, says is gone (a list is not proof: gcloud can leave out a zone that does not answer and exit 0), matched by disk id, in this run or an earlier one that stopped half way, never deletes any other disk or backup, and ends by listing every disk still in the project) (setup/vm-startup.sh installs the app on the VM at every boot when the bundle changed; an update keeps the old code and takes a pre-update database backup until the new app is ready, rolls both back if it never is, and a boot watchdog plus a delayed power-off stop a failed start billing the GPU; `setup.sh --cohere` saves `ENGINES=cohere-transcribe` and the VM syncs that engine's environment at every boot, after the app is serving, so a failure there never touches the app), QUICKSTART.md is the non-technical walkthrough
├── e2e/                             # Browser smoke tests: serve.py (real API + dist/ on an empty SQLite, one seeded session), smoke.test.mjs
├── engines/                         # One uv project per speech model that needs its own environment (README.md: install, add a model)
├── scripts/
│   ├── run_api.py                   # Entry point: uvicorn launcher (API_HOST/API_PORT from config)
│   ├── build_portable.py            # Portable no-admin Windows bundle: uv + Python + wheels + ffmpeg + built frontend, one folder
│   ├── deploy_check.py              # Read-only deploy report: DB revision vs heads, in-flight sessions/jobs (drain gate); exit 0/2/3/4
│   ├── backup_database.py           # Consistent DB backup (SQLite online backup / pg_dump) + --restore --confirm (PostgreSQL: pg_restore to a script, then psql in one transaction, all or nothing; a dump that leaves no `alembic_version` row is rolled back). `--prune-days` deletes nothing after backing up a database with no revision
│   ├── check_database.py            # npm run db:check: reachable, at head, change tracking intact; never migrates or creates a file; exit 0/2/4
│   ├── dev-hosts.mjs                # Pure: Vite bind + proxy target from the same .env the API reads
│   ├── llm_bootstrap.py             # Puts fastapi_backend on sys.path; re-exports the LLM router
│   ├── nvidia_osce_assessor.py      # Content scoring subprocess: model call + checkpoint + repair loop
│   ├── content_marking.py           # Content prompt, rubric extraction, sheet validator, adjudication prompts (shared)
│   ├── osce_panel_adjudicator.py    # Panel: reconcile marker sheets, adjudicate disputes, merge feedback
│   ├── transcript_guard.py          # TRANSCRIPT_GUARD + transcript_block: the transcript is data, in every prompt that carries it
│   ├── scorer_checkpoint.py         # Crash-checkpoint helpers shared by the scoring scripts
│   ├── nvidia_osce_communication.py           # Communication scoring subprocess
│   ├── audio_professionalism_extractor.py     # Audio professionalism subprocess
│   ├── scorer_inputs.py                       # Shared input contract: required flags, exit 2, no guessing
│   ├── transcription_script.py      # What every speech-model script shares: --check / --download, exit codes, memory classification
│   ├── cohere_transcribe.py         # Cohere Transcribe subprocess; timed words
│   ├── detect_bell_segments.py      # Bell-sound clip segmentation
│   ├── detect_human_segments.py     # RT-DETR person-occupancy segmentation
│   ├── rubric_section.py            # PDF rubric section extractor
│   ├── case_study_rubric.py         # Extract a case study's rubric once; content-addressed cache
│   ├── rubric_llm_fallback.py       # LLM rubric extraction when the deterministic parsers fail (grounded, cached, provenance-stamped)
│   └── parse_communication_rubric.py  # Communication rubric PDF -> JSON
├── storage/                         # Runtime artefact store (gitignored)
│   ├── input/                       # Uploaded videos, case studies
│   └── output/                      # audio/, whisperx/, transcripts/, scores/, clips/, ...
│       ├── case_study_rubrics/      # one extracted rubric per distinct case-study PDF
│       └── scores/panel/<id>/       # a panel run's per-marker sheets + adjudication.json
└── .env                             # Local secrets/config (not committed)
```

---

## Dependency Injection — AppContainer

`create_container()` in [container.py](fastapi_backend/app/services/container.py) wires every service at startup. Container stored on `app.state.container`, injected into routes via `get_container(request)`.

```
AppContainer
 ├── orm_database      OrmDatabase (SQLAlchemy async — every table, jobs included)
 ├── runner            CommandRunner
 ├── auth              AuthService
 ├── events            EventService (in-process SSE)
 ├── sessions          SessionService -> SessionRepository(orm_database)
 ├── storage           LocalObjectStorageService
 ├── jobs              JobQueueService -> JobRepository(database)
 ├── rubric_assets     RubricAssetService -> RubricAssetRepository(orm_database)
 ├── assessments       AssessmentService -> AssessmentRepository(orm_database)
 ├── rubrics           RubricService
 ├── media             MediaPipeline(settings, runner, events, auth)
 ├── provider_credentials ProviderCredentialService(repo, master_key_source=auth secret, changes)
 ├── custom_providers  CustomProviderService(repo, changes)
 ├── llm_settings      LLMSettingsService(app_settings, key_overrides, credential_store, custom_providers)
 ├── scoring           ScoringPipeline(settings, runner, events, auth, rubrics, llm_settings)
 ├── pipeline          PipelineService(sessions, events, media, scoring, assessments)
 ├── clips             ClipService(sessions, events, media, pipeline, jobs)
 ├── case_study        CaseStudyService(settings, sessions, jobs, storage, rubric_assets)
 ├── communication_rubric_choice CommunicationRubricChoiceService(sessions, jobs, rubrics)
 ├── async_uploads     AsyncUploadService(settings, repo, sessions, storage, jobs, media, events, rubric_assets, videos)
 ├── users             UserRepository(orm_database)
 ├── user_directory    UserDirectory(users, changes) — what AuthService verifies every token against
 ├── user_admin        UserAdminService(settings, users, user_directory, auth, mailer)
 ├── mailer            EmailSender — create_email_sender(settings), or the double a test injects
 ├── login_rate_limiter FixedWindowRateLimiter
 ├── token_rate_limiter FixedWindowRateLimiter (accept-invite / password-reset endpoints)
 └── password_change_rate_limiter FixedWindowRateLimiter (own password change; login limits, per bearer token)
```

`startup(role=ContainerRole.API)` runs: config warnings -> storage layout -> **alembic upgrade head** -> revision validation -> change-tracking validation -> auth init -> **bootstrap admin** (`user_admin.startup()`: seed the first account when the table is empty, sweep spent tokens) -> legacy session migration -> rubric parse -> stale upload recovery -> job queue startup (recover + dispatch) -> background transcription-model prefetch.

The same container boots in two processes with different duties, so
`startup` takes a `ContainerRole`. **API** does everything above. **WORKER**
(the Hatchet process) skips the schema migration (one process migrates), the
seed data, the rubric parse and — the part that matters — both upload
recovery sweeps: `recover_stale_assembling_uploads` reads "still assembling at
boot ⇒ the restart killed it", which is true for the process that assembles
and false for a worker booting beside a live API. The worker starts the job
queue without recovering or dispatching (Hatchet drives its jobs) and binds
its container once per process (`hatchet_tasks.bind_worker_container`);
`process_job` reuses it rather than building one per job. The weight prefetch
runs in whichever role executes jobs: the worker, or the API on the local
backend.

The prefetch is the one startup step that is spawned rather than awaited: it downloads the selected engine's weights (several GB) so the first assessment does not pay for the fetch, and the API must serve requests while it runs. It is cancelled, not drained, on shutdown — the HuggingFace cache resumes a partial download on the next boot.

Alembic is the only schema writer. `OrmDatabase.initialize()` migrates through Alembic; `apply_additive_migrations()` is only its legacy-adoption wrapper. `DB_AUTO_MIGRATE=false` and worker startup validate head without DDL; Alembic is required and there is no `create_all` fallback. A pre-Alembic database is stamped at `0001` and then upgraded, never stamped straight at head. Runtime validates migration-owned change tracking and fails startup on missing counters/triggers; readiness repeats that check (`checks.changeTracking`). Revision `0010` repairs triggers lost to the jobs rebuild in `0007`. SQLite connections use WAL/NORMAL/FK enforcement; migrations temporarily disable FK enforcement around transactional batch rebuilds and check integrity before/after. Every connection's `stop()` acts once (`stop_sqlite_worker_once` in `orm.py`): a query cancelled again while its connection closes otherwise left that close waiting for ever. See [alembic/README.md](fastapi_backend/alembic/README.md).

Database verification: `cd fastapi_backend && uv run --no-sync pytest tests/test_alembic_migrations.py tests/test_migrations.py tests/test_change_tracking.py tests/test_health_and_config.py tests/test_container_roles.py`. Account and queue races, webhook deliveries and clip names have PostgreSQL cases too; the list CI runs is the `postgres` job in `.github/workflows/ci.yml`. Set `OSCE_TEST_POSTGRES_URL` only to a disposable PostgreSQL database to include the `pg_catalog` schema-parity and disabled-trigger checks; the test creates unique schemas without touching existing ones.

---

## Processing Pipeline

Steps tracked in `session.pipeline.steps`. Resumable — cached artifacts reused if on disk.

```
Step 1: audio_extraction
  ffmpeg: video -> <session_id>.mp3
  Published atomically (MediaPipeline._run_ffmpeg_atomic: ffmpeg writes
  .<name>.<id>.partial<ext>, then atomic_replace), as are the 16 kHz WAV, the bell
  WAV, the poster and the playback copy. A file at the final path is therefore
  finished, which is what lets resume adopt it by existence; a temp a hard kill
  left is never adopted and is swept before that artifact is next written.

Step 2: transcription  (engine selected in Settings; step key "transcription",
                        legacy sessions carry "whisperx")
  WhisperX CLI: mp3 -> raw JSON + SRT + VTT (speaker-diarised)
  SSE heartbeat every ~1s (GPU warmup = 30-90s on RTX 3050)

Step 3: transcript_normalization
  normalize_whisperx_transcript() -> schema "whisperx-segments-v1"
  hallucination screening (app/pipeline/hallucination_filter.py) -> transcript["hallucinations"]
  corpus term correction (app/pipeline/transcript_correction.py) -> transcript["corrections"]
    two channels: orthographic (difflib) + phonetic (Double Metaphone, app/pipeline/phonetics.py)
    the phonetic channel spans word boundaries: "para set a mole" -> "paracetamol"
    a correctly spelled medicine or clinical term (app/pipeline/medicine_names.py) is never rewritten: "quinine" stays "quinine" under a "quinidine" corpus
    nor is any form of one ("hypoglycaemic", "quinine's"), nor an ordinary word a term only resembles ("ever" is not "fever")
  -> storage/output/transcripts/<session_id>.json
  SSE milestone: transcription_complete

Then asyncio.gather over TWO branches (PARALLEL_SCORING env var, default true):

  communication_branch — steps run SEQUENTIALLY inside:
    Step 4: audio_professionalism
      scripts/audio_professionalism_extractor.py
      reads: MP3 + transcript
      -> storage/output/audio_professionalism/<session_id>.json

    Step 5: communication_scoring  ** depends on step 4 output **
      scripts/nvidia_osce_communication.py
      reads: transcript + parsed rubric JSON + audio_professionalism JSON
      -> storage/output/communication_scores/<session_id>.json

  content_branch — runs in parallel with ENTIRE communication_branch:
    Step 6: content_scoring  (strategy chosen in Settings -> Marking mode; see "Marking modes")
      single (default):
        scripts/nvidia_osce_assessor.py
        reads: transcript + case-study PDF rubric
        calls: the primary LLM provider, falling back per app/llm/router.py
        checkpoint/repair: saves after each LLM call, up to 2 repair passes
        -> storage/output/scores/<session_id>.json
      panel:
        scripts/nvidia_osce_assessor.py x N, in parallel, one model each, same prompt
        -> storage/output/scores/panel/<session_id>/<markerKey>.json
        scripts/osce_panel_adjudicator.py
        reads: every marker sheet + transcript + case-study PDF
        settles unanimous criteria in code; ONE call to the adjudicator for the disputes;
        ONE call to merge Keep/Start/Stop; tie-break policy when it cannot answer
        -> storage/output/scores/<session_id>.json (same schema + "panel" block)
        stepProgress: 80% shared by the markers, 100% after adjudication

  If PARALLEL_SCORING=false: fully sequential (audio_prof -> communication -> content).
  When a branch fails, the branch's own exception is raised (never a wrapper):
  the queue judges retryability from its type (`is_retryable_failure`, in
  `core/exceptions.py`). If both fail, a non-retryable one decides and the other
  is logged.

  SSE milestone: scored

Step 7: assessment_persistence
  AssessmentService.record_session_results() -> ORM DB
  writes: assessment_sessions, assessment_results, assessment_criteria rows
  SSE status: completed
```

Key files:
- [pipeline_service.py](fastapi_backend/app/services/pipeline_service.py) — orchestration; `_run_cached_scoring_branches_parallel` at line 508
- [pipeline/media.py](fastapi_backend/app/pipeline/media.py) — ffmpeg, WhisperX, bell detection, clip operations
- [pipeline/scoring.py](fastapi_backend/app/pipeline/scoring.py) — scorer subprocess wrappers
- [scripts/nvidia_osce_assessor.py](scripts/nvidia_osce_assessor.py) — content scorer with checkpoint/repair logic

**Step 3's CPU work never runs on the event loop.** Hallucination screening
(`screen_segments`) and corpus correction (`correct_segments`: difflib plus
Double Metaphone per window per term, tens of seconds for a large corpus) are
pure functions called through `asyncio.to_thread` at the `_screen_hallucinations`
/ `_apply_corpus_corrections` boundary; the session commits stay on the loop.
Run inline they froze HTTP, the change feed and job heartbeats for the whole
process (long enough, and the reaper treats other jobs as stale). The matcher
itself is cheaper without changing a result: each term pre-indexes its strings
for difflib once, a window whose `quick_ratio` bound is under every threshold
that could accept it skips the exact ratio, and the protected-term check is
remembered per window. `tests/data/transcript_correction_golden.json` is output
captured from the pre-optimisation code; `test_transcript_postprocessing_offloop.py`
pins byte-identical results and that the loop keeps ticking meanwhile.

**The corpus step 3 corrects against is DB-backed, not a fixed word list.**
`corpora` (`CorpusRecord`) holds named term lists an admin manages via
`POST/PUT/DELETE /api/admin/corpora`; every marker reads `GET /api/corpora` to
choose one at upload time (`payload.corpusId`), and
`AsyncUploadService._resolve_corpus_snapshot` copies that corpus's terms into
the session payload at upload — not a live reference — so editing or deleting
a corpus later never changes what an already-uploaded session corrects
against. The same term list also biases WhisperX's own decoding
(`--hotwords`) before `transcript_correction.py`'s orthographic/phonetic
passes run over the result.

**A word that already names a medicine or a clinical term was said, not misheard.** The corrector assumes anything close to a corpus term is a misrecognition of it, which is false when the speaker named a different real medicine: "quinine" is not a misheard "quinidine", and rewriting it hands the scorers a drug the student never said. So no window that spells a name in [medicine_names.py](fastapi_backend/app/pipeline/medicine_names.py) (generic names, one token each) is rewritten unless the term names that medicine too, which keeps "insulin glar jean" -> "insulin glargine". Ordinary English words are not in this list: they are what a transcriber breaks a term into ("nasal blog", "para set a mole"), and the next paragraph says when they are kept. The same module's `CLINICAL_TERMS` covers the non-medicine words a corpus cannot list the look-alikes of (both sides of each confusable pair, UK and US spelling: hypo-/hyperglycaemia, dysphasia/dysphagia), so a student's correct "hypoglycaemia" cannot become a corpus "hyperglycaemia" at 0.889 similarity. The seeded corpora's own look-alikes are in it too ("palpitations" is not the seeded "palpation", "antipyretics" not its "antibiotics", "earache" not its "headache"), so a term added to `SEED_CORPORA` brings the clinical words it could swallow with it; `PROTECTED_WORDS` is the one set protected in every window, and raising the threshold is not the fix because it would drop legitimate corrections. Real terms only, never misspellings. Extending either list is a data change.

**A protected word is protected in every form, and the closest term wins.** The guard reads words through `protected_stem` (same module): casefolded, a possessive dropped, hyphens removed, one inflectional ending folded, so "hypoglycaemic", "hypoglycaemia's", "hypo-glycaemia" and "quinine's" say the protected word (and "hypo glycaemia", across two words, too); a term names one only when its own stems include it. Exact tokens only used to be compared, and the adjective "hypoglycaemic" became a corpus's "hyperglycaemia". Candidates from every term are ranked together (`_rank_candidates`) and words locked best-first, with a tie going to the longer term: tried term by term, longest first, a corpus listing both "hyperthyroid" and "hypothyroid" gave "hypothyroyd" to the longer one.

**An ordinary word is not a misheard term.** Three shape rules (`_another_word`, `_repeats_neighbour`) refuse a rewrite however well it scores: a window that carries the whole term and more ("influenzae" is not "influenza"); a short word the term merely extends at its edges ("ever" is not "fever", "follow" not "follow-up"; a long fragment like "paracetamo" is still a clipped term); one word that is a part of a multi-part term, inflected ("follows"); and a rewrite that would repeat the word beside it ("follow-up up"). What no shape rule can tell from a misrecognition is listed in `COMMON_WORDS`: ordinary words a seeded term would swallow whole ("constant" / "decongestant", "perfusion" / "percussion"). An administrator's corpus can hold any term, so [ordinary_words.py](fastapi_backend/app/pipeline/ordinary_words.py) lists plain English: a listed word (or a regular form of one) that matches a term by itself is kept, alone or beside others ("an injection" is not "infection"), and so is a window made of nothing but listed words ("my gran had" is not "migraine"). A window that says a word of a phrase term is rewritten only when the other words read close to the rest of it ("side affects" is "side effects", "her attack" is not "heart attack"). The cost is deliberate, a missed correction over a finding nobody mentioned: a term transcribed as real words only stays wrong ("real" for "renal", "met for men" for "metformin", "hard attack" for "heart attack"), while a word missing from the list can still be rewritten, alone or with ordinary speech beside it: that is the known limit, no list is complete, and names of people and rare words are not in it. A word found rewritten is added there. `tests/test_transcript_correction_common_words.py` runs every seeded corpus over `tests/data/common_english_words.txt` (the words this repository's own prose uses), one at a time and between function words, so a term added to `SEED_CORPORA` that swallows ordinary English fails there.

Four further rules close what review found. A term saying "hypo" or "hyper" replaces only a window that says the same one itself, and not the other: "hyper thyroidism" and a bare "thyroidism" never become a corpus's "hypothyroidism", and "hi per tension" becomes "hypertension" or, when only "hypotension" is listed, stays. `stated_prefixes` in `medicine_names.py` is the one reader of the two prefixes, split and respelled forms included, for the corrector and for `judge_correction`; a prefix it cannot read ("hypa tension") is left as transcribed by the corrector. Quotes and dashes around a word, and a `/` or dash joining two, do not hide a protected word. A window of several words may not take in a neighbour (`_takes_a_neighbour`): "side effect is" is "side effect" followed by "is", and "referral to your" is not "referral letter". And a long one-word term with a doubled last letter or a silent "e" ("salbutamoll", "paracetamole") is still that term, not a longer word.

**The subtitle file is patched as cue text, whole words only.** `apply_replacements_to_file` replays the correction log (and the LLM preprocessor's) onto the SRT/VTT the player shows, skipping cue numbers, timing lines and the header, and matching an original only between non-word characters. A raw `str.replace` turned "investigations" into "investigationss", "never" into "nfever" and an SRT timing "00:00:01,000" into "00:00:01000".

**The optional LLM preprocess may fix how a segment was transcribed, never what was said.** With `llmTranscriptPreprocess` on, `scripts/nemotron_transcript_preprocessor.py` asks a model to correct obvious ASR errors, and its reply replaces the transcript every scorer reads. The prompt is not a guarantee, so the API-side merge holds the rule: `judge_correction` in [llm_preprocess.py](fastapi_backend/app/pipeline/llm_preprocess.py) compares the two texts as casefolded words with punctuation dropped (case and punctuation changes always pass, except a decimal point, which is part of its number; "1,000" reads as "1000" and "10mg" as "10 mg") and refuses a segment whose text falls under `MIN_SEGMENT_SIMILARITY`, that adds or drops more than a couple of words which are not a respelling of the words beside them (a clause appended to a long segment stays above any similarity floor), that adds or removes a negation ("nope", "nah" and "without" included; polarity decides a yes/no criterion, so keeping the original is the safe side; a negative contraction reads as its two words, so "don't" -> "do not" passes), that changes which numbers it says (a dose, a duration, a count: "fifteen" -> "fifty" is one respelled word and clears every other floor; "twenty five" -> "25" is refused too), that says the same words in another order, articles aside ("I don't drink, I smoke" -> "I drink, I don't smoke"; a harmless fix of word order, "how you are" -> "how are you", is refused with it), that puts a word's opposite in its place ("left" -> "right", "started" -> "stopped", "hypo" -> "hyper"), or that no longer says a medicine or clinical term the original spelled correctly ("amlodipine" -> "amitriptyline"). Opposites are the rows of `OPPOSITES` in [opposites.py](fastapi_backend/app/pipeline/opposites.py), one question per row, read in order of occurrence by `stated_sides`: one side may be gained or dropped (a filler "right", "write" -> "right"), a swap may not, and a prefix the transcriber split off still counts ("un well", "hy per tension"). A new pair is a new row. Terms are `MEDICINE_NAMES` and `CLINICAL_TERMS` through `stated_terms`, so UK and US spellings are one term; `COMMON_WORDS` is not included, because "inflation" may well be a misheard "inflammation". What no list can tell stays possible ("pain" -> "rain", "jaw" -> "arm"), and a misheard "un" ("an able" -> "unable") is refused, like an added negation. A refused segment keeps its original text and is recorded in `transcript.llmPreprocess.rejected` (`{segmentId, original, proposed, reason}`, `reason` a `PreprocessRejection`) beside `changes`; the step's metadata counts `rejectedSegments`. The step is recorded `running` in the write that records the transcript, so a retry that reuses the transcript finds a clean-up a crash or cancel cut short and finishes it before scoring (`_finish_interrupted_preprocess`); a transcript that already carries its `llmPreprocess` report is not sent to the model again, and a subtitle file whose digest no longer matches `llmPreprocess.subtitleDigests` is not patched again.

---

## Long-Video Workflow (Auto-Crop)

When `workflow == "long"` the job type is `auto_crop` instead of `process_session`.

**Segmentation is planning; export is execution.** Neither `auto_crop` nor the
manual timeline split cuts MP4s in the request. Both produce *draft* clips —
ranges with `isDraft: true` and no file — which the timeline renders immediately.

**Occupancy presets (person detection).** How many people are on screen during a
station is a property of the camera angle, so the upload form picks a rule and
the session carries it. The table lives in
[person_presets.py](fastapi_backend/app/pipeline/person_presets.py) — one source
read by the upload schema, `ClipService`, `GET /api/settings/segmentation-presets`
and `scripts/detect_human_segments.py` alike.

| Preset | min people | min box height | min session | For |
|---|---|---|---|---|
| `pair` (default) | 2 | 0 (off) | 0 (off) | wide shot, both subjects fully in frame; the pre-preset behaviour |
| `pair_strict` | 2 | 0.40 | 120 s | wide shot where limbs / passers-by clip the frame edge |
| `solo` | 1 | 0.40 | 120 s | tight shot on one student |
| `custom` | operator | operator | operator | anything else |

The height gate is the load-bearing part: RT-DETR scores a forearm at the frame
edge above any usable confidence threshold, so *confidence cannot separate a
limb from a person* — box height can (measured on two OSCE tapes: real people
0.56-1.05 of frame height, intruding limbs 0.16-0.35). `min_people=1` without
the gate is useless on its own, because the breaks between stations contain
people too; the preset therefore carries both halves together.

The upload resolves the preset into **concrete numbers** and stores both those
and the name on `session.segmentationOptions`. The job passes the numbers to the
subprocess as explicit flags, so a retuned table can never silently re-cut a
session that was queued under the old one.

**Region focus (horizontal region-of-interest).** Orthogonal to the preset
table above and stored separately on `session.regionFocusOptions` — the
preset says how many people must be on screen, region focus says WHERE on
screen the detector is allowed to look for them. Two independently
switchable zones, `[0, leftRatio * width]` and `[(1 - rightRatio) * width,
width]`; a detection counts if its box centre falls in an enabled zone. Fixes
the camera angle the height gate cannot: a third party (a second examiner, a
doorway) standing full-height at one edge of the shot clears the height gate
and would otherwise be counted as an occupant — unchecking that side and
narrowing the other (e.g. left only, 60%) excludes it by position instead.
Defaults to both zones at 100% (the whole frame, i.e. no filtering — the
pre-feature behaviour). At least one zone must stay enabled: the API
(`region_focus.resolve(..., strict=True)`) rejects a request with both
disabled, while a session replayed from before this existed or one carrying
an unparseable value degrades leniently to the full frame, the same rule
`person_presets` uses for an unknown preset id. See
[region_focus.py](fastapi_backend/app/pipeline/region_focus.py); the same
resolved numbers travel to `scripts/detect_human_segments.py` as explicit
`--region-*` flags, never as a name the subprocess would have to re-resolve.

**The upload form narrows this further than the backend requires.** The
backend accepts region focus under any preset, but a predefined preset can
name a people count the enabled zone(s) can never satisfy — "pair" needs 2
people while one side alone only ever shows one on a wide two-person shot —
and that failure is silent: zero clips found trips `_enforce_clip_count_bounds`
and degrades straight to bell detection with only a note in the timeline editor
(`bellFallback` on each clip `public_session` sends, read from the stored
`clip.source.fallbackFrom`, so it lives as long as that clip list and not as the
steps of the last run), so the
operator sees a plausible-looking clip list from the wrong method. The panel
(`isRegionFocusLocked` in [regionFocus.js](src/lib/regionFocus.js), including
its live frame preview and the per-preset scenario diagrams in the picker
above it) is therefore only rendered at all under the `custom` preset, not
merely disabled — offering a control for a combination that cannot work is
worse than not offering it. Picking any other preset also snaps the region
back to the full frame (a `useEffect` keyed on the same lock, not duplicated
at every place the preset can change — the radio click and the catalogue's
own fallback when a stored preset id no longer exists), so the state stays
correct underneath even while the panel is unmounted. That rule now lives in
`selectDetectionPreset` ([detectionSettings.js](src/lib/detectionSettings.js)),
not in an effect, so every path that changes the preset applies it.

**Re-detection is Re-run segmentation with new settings.** `POST
/api/sessions/{id}/redetect` (202, owner-gated, one expensive-operation unit)
takes `{segmentation, segmentationOptions?, regionFocusOptions?}` — the same
`DetectionSettingsFields` model the upload's `initiate` inherits
(`schemas/uploads.py`), so the "human" synonym, the JSON-string coercion and
the resolved preset numbers are one rule; `session_fields()` is the single
spelling of the three keys both doors write, and `bells` clears the option
blocks. `SessionMaintenanceService.redetect_session` shares `rerun_session`'s
body (`_rerun`) and writes those keys in the same `_admit` mutator that queues
the run, so a refused request (409: not a long recording or a clip child, in
flight, occupied by an export, video purged; 422: bad options) changes
nothing, and the job's `segmentation` is the new value. Exported clips and clip
children stay, exactly as with Re-run; the new split replaces the clip list
when the job succeeds.

1. Segmentation (`auto_crop` job): bell detector (`scripts/detect_bell_segments.py`) or
   person detector (RT-DETR) proposes ranges. `build_clip_drafts_from_ranges`
   records them; no ffmpeg runs. Session status -> `cropped`. The notification
   is `split.ready` ("Split ready for review") — the boundaries are a proposal
   to check, not clips; `clips.ready` is reserved for the end of an export,
   when MP4s exist.
2. The user adjusts boundaries in the timeline editor and hits **Export clips**:
   `POST /sessions/{id}/clips/manual` -> `ClipService.request_clip_export`.
   Persists the plan — a fresh `clipExport.planId`, and on each clip a stable
   `exportIndex` plus that `planId` — with a `session.clipExport` progress
   record, enqueues an **`export_clips` job**, and returns **202** immediately.
   Labels and kinds are positional per segment, so every separator counts: one
   at or past an end of the recording, or repeated, makes an empty segment that
   is dropped with its own name and never moves the next name along.
3. The `export_clips` job runs `ClipService.export_clips_by_id`, cutting one MP4
   per clip (`ffmpeg stream-copy` -> re-encode fallback) into
   `clips/<session>/<planId>/clip-N.mp4` and **checkpointing the session after
   every clip**. Resumable twice over: a killed run loses at most the clip in
   flight, and `materialize_clip` adopts any MP4 already at the expected path
   instead of re-cutting it. Crops publish atomically (temp name + rename), so an
   existing file is by definition a finished one.

   **The plan directory is what makes that adoption safe.** File names used to
   be `<session>-clip-N.mp4` with N restarting at 0 for every plan, so a
   re-split with different boundaries found the previous split's `clip-1.mp4`
   at "its" path and adopted it — a child session then scored the wrong
   student, with no error anywhere. Scoping the path to the plan means two
   plans can never resolve to one file. Superseded plan directories are pruned
   after a successful export, except any a child session's video still lives
   in (`_prune_stale_plan_dirs`). Clips recorded before plans existed carry no
   `planId` and keep their flat legacy path.
4. Each clip individually assessed via `POST /sessions/{id}/clips/{clipId}/assess` (202; always queued).
   "Run selected" sends one `POST /sessions/{id}/clips/assess` with `{clipIds}` instead
   (`ClipService.assess_clips`): the same per-clip path for each, answered per clip in
   `results[]`, and charged **once** against `RATE_LIMIT_RERUN_PER_HOUR` — one call per
   clip used to spend one unit each, so a 15-student recording queued 10 and got 429 for 5.
   A batch whose every clip was refused queued nothing and is not charged.
5. Each clip assessment creates a **child** session (`parentSessionId` set), runs full pipeline.

**The case study can be swapped until something is marked against it.**
`PUT /api/sessions/{id}/case-study` (multipart field `caseStudy`, owner-gated, no
expensive-operation charge — no compute) replaces `files.caseStudy` without
uploading the recording again ([case_study_service.py](fastapi_backend/app/services/case_study_service.py)).
One rule, `ensure_case_study_replaceable` in
[domain/case_study.py](fastapi_backend/app/domain/case_study.py), refuses with 409 a
clip child (its case study is its recording's), a session in flight, and one whose
`outputs.scores` exists (those marks were made against the current PDF); the service
asks it first, then `ensure_session_unoccupied` (an export job occupies the
session), and the `sessions.update` mutator asks again on the fresh row. The PDF is
streamed to a temp file in the staging area under `MAX_PDF_UPLOAD_MB` (413),
judged by name and by bytes (`ensure_case_study_declaration` / `ensure_pdf_file`,
shared with the upload), then stored by `ObjectStorage.store_object` under a
**new** key (a random segment before the file name) and never over the old
object, which may be a deduplicated rubric asset other sessions point at. It is
registered through `RubricAssetService`; if the same PDF is already an asset the
session points at that one and the redundant new object is deleted. The record
is built by the same `case_study_file_meta` the upload uses, plus `replacedAt`.
A clip child copies its recording's case study (`case_study_for_child`) when
it is created, when a finished child is re-assessed (`_resume_clip_child`), and
when its content is re-scored or it is re-run, so a
swap reaches every clip marked afterwards; a child already marked keeps its marks
until then.

**A draft clip cannot be assessed.** `existing_file(meta)` in
[domain/sessions.py](fastapi_backend/app/domain/sessions.py) is the one answer
to "does this file-meta dict name a real file": empty path, `isDraft`, or a
non-regular file is `None` (`Path("")` is `Path(".")`, which *exists*, so the old
`Path(str(x or "")).exists()` guard accepted a draft and a finished child was
then repointed at `.` and re-run, deleting its scores). `assess` checks the clip
and the case study with it *before* any mutation and refuses a draft with 409; in
`POST /clips/assess` that is that clip's own `results[]` entry. The browser mirrors
it: `selectableClipIds` excludes drafts and the row buttons are disabled
(`lib/clipSelection.js`).

**One clip has one child session, and `assess` maintains that.** The request is
idempotent: a clip whose child is *in flight* gets that child back
(`reused: true`) rather than a second one, and a clip whose child has *finished*
has that child re-run in place — after its `files.video` and `clipSource` are
repointed at the clip's current MP4, so a clip re-cut since the last run is
scored as it is now. Only a clip with no child creates one. The find-or-create
is serialised per clip by `KeyedLocks`, so a double click, a second tab, or
"Run selected" racing a single run cannot each create a child; the query behind
it is `SessionRepository.find_clip_children` (indexed parent column plus the
clip id extracted from `clip_source`, newest first). The child records
`clipSource.fileName` / `.revision` — *which cut* it assessed — and the browser
compares that with the clip's current `fileName` to mark a row
"Clip re-cut since this assessment" (`src/lib/clipAssessments.js`).

**Re-cropping a clip that was never exported is not an export.** A range
auto-crop proposed has no file, `planId` or `exportIndex` — nothing to re-cut —
so `POST /clips/{clipId}/recrop` only moves its `start`/`end` (it stays a
draft, no `revision` bump), queues no job, answers **200** with `job: null`,
and the next "Export clips" cuts it under its own plan and index
(`ClipService._never_planned`). `MediaPipeline.materialize_clip` backs that up
by refusing a clip with no `exportIndex` outright: the index used to default to
0, so every such clip resolved to the same `clip-1` name and one clip adopted
another's finished MP4. A pre-plan clip (an `exportIndex`, no `planId`) is not
"never planned" and keeps its flat legacy name. A cut clip with no `exportIndex` at all has no name
the job could resolve, so its recrop is refused with 409 before anything
changes (rather than turning its cut into a draft the job then cannot re-cut).

**Re-cropping one clip that has been exported is an export scoped to that clip.** `POST
/clips/{clipId}/recrop` answers **202**: it moves the clip's boundaries, bumps
its `revision`, turns it back into a draft (range, no file) and queues the same
`export_clips` job with `clipExport.scope = "clip"` and `clipIds`. It used to
run ffmpeg inside the request — minutes on the re-encode fallback, nothing to
resume, and the superseded MP4 left on disk. The `revision` is what makes the
job's "an MP4 at the expected path is a finished cut" rule safe for a re-cut:
the new crop resolves to `clip-N-r<revision>.mp4`, so it can never adopt the
footage it is replacing. Once the new cut is durable the old file is deleted —
unless a child session's video still is that file, the same rule
`_prune_stale_plan_dirs` applies to whole plan directories.

**A failed start never leaves an export record behind.** Export and recrop
each write their `clipExport` plan before the job exists, one request at a time
per session (`ClipService._export_locks`, from the occupancy check to the job id
being attached). If the enqueue then fails — the queue is down, or it refused
under its own lock — `_enqueue_export` marks that record `failed` with the
reason (guarded on it still being the record this request wrote) and answers a
retryable 503, so the editor never watches an export no job will run. Whether an
export is live is decided by the job rows alone (`ensure_session_unoccupied`);
a `clipExport` record is progress, not a claim.

The export job deliberately does **not** own `session.status` (see
`app/services/job_tasks.py`). The user sits inside the timeline editor while
clips are cut, and flipping the session to `processing` would eject them — the
frontend refuses to open in-flight sessions. Progress lives on
`session.clipExport` (`planId`, `status`, `phase`, `scope`, `clipIds`, `completed`,
`total`, `error`, `jobId`), which the session-list projection exposes as
`clipExportStatus` / `clipExportCompleted` / `clipExportTotal`.

**One conversion per recording; clips are cut from it.** A source no browser
can play (HEVC, 10-bit H.264, G.711 audio, an AVI/MKV wrapper ...) used to be transcoded twice:
once whole to 720p by `prepare_media`, and again clip by clip from the
full-size original by the export. Now `export_clips_by_id` resolves the crop
source once per run (`ClipService._resolve_export_source`): the original when
it plays as it is (or `PLAYBACK_COPY_ENABLED=false`), else the playback copy
via `MediaPipeline.ensure_playback_copy` — serialised per session by a
`KeyedLocks`, so an export racing `prepare_media` waits and adopts the file the
other wrote — recorded on `files.video.playback` if not yet there. A transcoded
copy carries a keyframe every 2 s (`-force_key_frames`), so the clips are
**stream-copied** from it, accurately enough; a remuxed or audio-only copy keeps
the source's own keyframes, so its clips start at the source's GOP boundaries
(the precision cutting the original always had), and a copy written before the
flag has the default GOP and just cuts less precisely. If the copy cannot be made
the export cuts from the original (re-encode, now capped at
`PLAYBACK_COPY_MAX_HEIGHT` too) rather than failing. Person detection and
auto-crop keep reading the original. While that resolves, `clipExport.phase`
(`ClipExportPhase`) is `preparing_source` and then `cutting` (null once
finished or failed); the timeline editor shows "Preparing video…" with an
explanation instead of `Exporting 0/13…`
([lib/clipExportLabel.js](src/lib/clipExportLabel.js)).

For the same reason every write the job makes is a **patch, not a document**:
the checkpoint after each clip copies that clip's file fields and bumps
`completed` on whatever the row holds *now*, so a label the user changed in the
editor while ffmpeg ran is kept. See **Session write contract** below.

While an export is in flight the open workspace watches it two ways: the change
stream (every cut clip is a session write) and a 3s poll as a fallback. The
watch starts when the export is *requested*, not when the response happens to
carry a `clipExport` record, and it survives the last tick: when it ends the
editor re-reads the session once — the final clip and the `completed` record
are two separate writes — then acts on what the job actually cut
(`src/lib/clipExportOutcome.js`): a split hands over the first exported clip and
scrolls to the Clip Assessments card, while a recrop names the re-cut clip and
leaves the user's selection and scroll position where they were. Both watchers
are gated on that
in-flight window: refreshing the session at any other time would re-seed the
timeline from the server and throw away separators the user is dragging.

---

## Upload Flow (Chunked)

**This is the only way sources enter the system.** A second route —
`POST /api/upload`, a single-shot multipart form — used to exist beside it with
its own validation schema (`LegacyUploadForm`), its own session-creation code
and its own `ObjectStorage.save_uploaded_source` implementation in each backend.
No client called it, and the session it created sat at `uploaded` with nothing
in the browser able to start it. It is removed; `UploadMetadataMixin` is now the
single place an upload's invariants are enforced, and
`tests/test_routes.py::test_single_shot_upload_route_is_gone` keeps it that way.
A session that still legitimately reaches `uploaded` (completed with
`autoProcess: false`) is started from its card — see **Frontend Architecture**.

`STORAGE_BACKEND` decides where the bytes go. The API contract is identical
either way; `initiate` tells the client which transport to use via `strategy`.

**`local` (default) — parts relayed through this API:**

```
POST /api/uploads/initiate          -> reserve session + job, get partUrlTemplate
PUT  /api/uploads/{id}/parts/{n}    -> upload each chunk
POST /api/uploads/{id}/complete     -> fire-and-forget _assemble_and_dispatch()
                                       (concatenate parts, SHA-256, ffprobe duration check)
                                       -> enqueue job -> start job
```

**`gcs` — direct to bucket:**

```
POST /api/uploads/initiate          -> server mints the object key and a GCS
                                       resumable upload session URI (uploadUrl)
PUT  <uploadUrl>                    -> browser sends chunks straight to GCS with
                                       Content-Range; 308 responses carry the
                                       committed offset, so a broken transfer
                                       resumes instead of restarting
POST /api/uploads/{id}/complete     -> server re-reads the object BY ITS OWN KEY,
                                       verifies size + SHA-256, caches it locally
                                       -> enqueue job -> start job
```

The client never supplies a URL or path for the server to fetch — it only says
"I finished", and the server resolves the key it minted itself. Accepting a
caller-supplied `source_url` here would be a server-side request forgery
primitive; the key round-trip gives the same workflow without one.

Because ffmpeg, WhisperX and the scorers are path-based, every job execution
calls `storage.prepare_session_sources(session)` before the handler runs. That
is a no-op path fixup on `local` and a checksum-verified, cached download on
`gcs`, so a job retried on a worker that has never seen the session fetches what
it needs, and a retry on the same worker reuses the cache. Only the resolved
paths are written back (`adopt_source_paths`: `absolutePath` and the ref's
`localPath`, for a source that still names the same object and is not purged),
because a download can take minutes: writing the whole `files` subtree back
undid a finished `prepare_media` and a case-study swap already answered 200.

Assembly runs as background asyncio task tracked by `BackgroundTaskRegistry` so HTTP handler returns in < 1s.

**What differs per backend is behind the storage protocol, never an `if` on the
strategy in the service.** `verify_received` is the pre-commit check `complete`
runs (local: the part ledger is exactly the part plan, see below; GCS: the
object exists at the declared size — a direct upload has no parts). `relays_parts` tells startup
recovery whether an interrupted assembly can be judged from its part ledger or
must simply be resumed (`complete_file` re-verifies the bucket object).
`release_staging` is what a *successful* commit — or the expiry sweep of a
committed record — cleans up; `abort_upload` is only for uploads that never
committed, because on GCS it deletes the objects by key, which after a commit
are the session's source files. `cancel_transfers(files)` goes before it: on GCS it
cancels each file's resumable session (`DELETE` on the URI kept as `files[].uploadUrl`
on the upload record), or a browser still sending would finish the video after its
session was deleted. It waits on Google, so it never runs under a database lock (abort
and expiry record the end first, then cancel, then delete) and is bounded to
`_CANCEL_BUDGET_SECONDS` per call, one call for a whole expiry sweep. A URI is dropped
from the record once its session is closed; one that could not be closed at an abort or a
commit stays for the expiry sweep to try once more, and the sweep deletes the record
whether or not that works. The URI is a bearer capability: only `initiate`'s own answer
may carry it, never `public_upload`, a log or an error text.
`delete_committed_object(storageRef)` removes
one committed source (GCS: generation-scoped; `NotFound` counts as done), and
is what retention and session deletion call. A *retryable* assembly failure keeps a direct upload's committed objects (on GCS the object is the only copy, and `POST /complete` again is the documented retry); they are discarded only when the failure is final, or the failed upload is aborted or expires. A relayed upload's objects are rebuilt from the kept parts, so they are discarded on any failure. None of those cleanups deletes a case study that is already a rubric asset: assembly registers the PDF before it commits, and from then on later uploads of the same PDF are deduplicated onto that object, so an upload that fails after the registration (and is then retried, aborted or expired) must leave it. Every upload cleanup goes through `AsyncUploadService._abort_upload_objects` / `_discard_committed_objects`, which skip any key a `rubric_assets` row stores its file under (`RubricAssetRepository.registered_storage_keys`; a lookup that fails keeps the object). Deleting a session while it is `assembling` takes its upload row with it, so nothing could retry or abort that upload any more: the assembly sees the row gone, discards what it committed and the rest of the upload's objects (staging; the direct-upload objects on GCS), keeps a registered case study, and ends without an error. When the commit wins instead, the delete still finds the video: `SessionRepository.delete` locks the row and answers the document it removed, and `_delete_one` cleans up from that copy, not from the one it read before the commit landed. Cleanup is judged by each file's own `key` (the one `abort_upload` deletes): a deduplicated case study's own redundant copy is still the upload's to discard, and assembly deletes it once the commit points the session at the shared one (best effort: a process that stops between the commit and that delete leaves the copy behind). A delete of a session whose upload has not committed discards that upload's objects itself (`AsyncUploadService.uncommitted_uploads`, read before the row and the record with it go; `discard_deleted_upload` after): on GCS a direct upload's finished objects, and those a retryable failure kept, are named by nothing else. A Drive import whose session is deleted under it discards what it wrote after the delete the same way. Session state: `waiting_for_upload -> assembling -> uploaded -> queued -> processing -> completed`.

**Importing from Google Drive.** With `GOOGLE_DRIVE_IMPORT_ENABLED`, the
form and the batch list offer "Or import from Google Drive" (paste a file or
folder link, or browse Google's Picker; the user signs in to Google in a
popup). The upload is reserved as usual with the video declared at Drive's own
size and SHA-256, the browser sends only the PDF, and `POST
/api/uploads/{id}/files/{fileId}/import {driveFileId, accessToken, complete}`
(202, owner-gated) has the server stream the file from the Drive API through
`ObjectStorage.ingest_file` — the part ledger on `local` (resuming after the
parts already stored), the object key on `gcs` — and complete the upload
itself. Everything after that is an ordinary upload. `files[].import` on the
upload record says `running` / `succeeded` / `failed` (`DriveImportStatus`);
startup marks a `running` one failed (`recover_interrupted_imports`). `complete`
answers 409 while one is running (it would replace the video being committed), and
assembly first closes the browser's own, unused GCS session for an imported file. A
stopped import on GCS must end through `_abandon_writer`: google's `BlobWriter`
finalises a truncated object when it is garbage collected. The
server never fetches the pasted link: `domain/drive_reference.py` reads the id
out of it (twin: `lib/googleDrive.js`, both pinned to
`test/fixtures/drive_references.json`) and `services/google_drive.py` calls only
`www.googleapis.com/drive/v3` (redirects only to `*.googleusercontent.com`).
The user's token is never stored, and a Drive refusal is never a 401 (that
signs the user out here). The browser holds it in one per-tab cache
(`lib/googleAuth.js`), which an app sign-out or an expired session
(`osce:auth:expired` / `osce:auth:required`) drops: `forgetDriveAccess` forgets
the token and the consent, discards an ask still in flight, closes the old cache
for good (a batch still running cannot ask Google again through it), and revokes the
token with Google (best effort; the feature's CSP admits
`oauth2.googleapis.com` in `connect-src` for that call), so the next marker at a shared PC gets
Google's consent screen rather than the previous one's Drive. `POST /api/uploads/drive/resolve` describes a link's
file(s) before import. Setup and scopes: [docs/google-drive-import.md](docs/google-drive-import.md).

**Joining recordings into one session.** A camera that splits one station
into several files (a GoPro's `GX01…`, `GX02…`) is uploaded as one session:
the "Several recordings" toggle has a second choice, "Join into one session",
which shows one card per file (`JoinedRecordingsPanel`, ordered with move
left / right; [lib/joinedRecordings.js](src/lib/joinedRecordings.js)) and sends
them in that order as `files` of one `initiate` — one case study plus 1 to
`MAX_STITCH_PARTS` videos (published as `maxStitchParts` on
`/api/uploads/limits`), the order of the list being the join order. Parts may
share a file name: a part's object key starts with its position (`01-GX01.mp4`,
`build_object_key(position=...)`), and users see the original names. The session's
`files.video` stays `null` and `files.videoParts` holds the parts; assembly
commits them and queues one **`stitch_recording`** job instead of
`prepare_media` + the workflow's job, so nothing reads a video that does not
exist yet. Drive import stays single-video.

The job ([recording_stitching.py](fastapi_backend/app/services/recording_stitching.py))
probes every part and asks [domain/stitching.py](fastapi_backend/app/domain/stitching.py)
for a plan. **A copy join is taken only when every part has the same copy
signature** — container family (one of `COPY_JOIN_CONTAINERS`), and per first
video / audio stream the codec, profile, frame size, pixel format, frame rate,
rotation, transfer characteristic and the SHA-256 of the codec's extradata
(`ffprobe -show_data_hash`). The extradata is the load-bearing part: two files
encoded separately can agree on every visible parameter and still carry
different parameter sets, and the concat demuxer then "succeeds" and writes a
file that does not decode past the first part. **An MPEG program stream
(`REWRAP_JOIN_CONTAINERS`), or any part with sound on a second clock
(`PartFacts.two_clocks`), is copied through a MOV of each part**
(`StitchPlan.rewrap`, `_join_by_rewrap`): picture copied, sound kept as samples timed by their count
and checked with `copy_audio_problem`. Cameras write this format into files
named `.mp4`, with the sound stamped on a second clock 46 s late, and the concat
demuxer on the files as they are freezes the picture for 46 s at every join. The
sound is encoded once, over the whole join, with silence written where a part
has none (`GAPLESS_AUDIO_FILTER`): a copied join keeps each part's encoder
padding, which the MP3 and the bell WAV add up, moving the sound of every
later part. Such parts with B-frames are re-encoded, because they need not
time every frame and a copy stutters. Where a part's streams start more than
`CLOCK_SKEW_SECONDS` apart (ffmpeg's own limit for moving the sound back) its
length is the longer stream's, not the file's: the file's spans both clocks,
which put every later part's recorded start 46 s late and made the length check
refuse short recordings. A smaller offset stays in the output, so there the
file's length is right. The joined file keeps the camera's codec, so an HEVC one still
gets its browser copy from `prepare_media`, beside the split instead of before
it. Otherwise the plan is a
**re-encode** through the concat filter onto one target: the largest display
frame (rotation-aware, even dimensions; smaller parts scaled and padded), the
highest frame rate (capped), `yuv420p`, 48 kHz stereo AAC, silence for a part
without audio, the HDR tone-map and the sample-timed audio filter where
`browser_media` already applies them, and the playback encoder
(`EncoderSelector`) with 2 s keyframes and `faststart` — so the result is
browser-playable and `prepare_media` reports it `direct` rather than making a
second copy. The frame is bounded by `PLAYBACK_COPY_MAX_HEIGHT` (scaled down,
never up), and a re-encode on a GPU encoder that fails is made again with
libx264, the browser-copy ladder's rule. `plan_stitch` records *why* it
re-encodes (`reasons`), shown in the workspace. Either way the joined length
must match the sum of the parts (`joined_duration_problem`); a copy that fails
it falls through to the re-encode, and a libx264 re-encode that fails it is a
non-retryable 422. A part with no readable length is refused before anything
runs.

**The hand-off is two writes, and each is safe to repeat.** (a) is one
transaction: the `source_videos` row, the successors queued through
`queue_follow_on_jobs` ([ingest_followon.py](fastapi_backend/app/services/ingest_followon.py),
the same helper upload assembly uses), and the session write that sets
`files.video` with its `stitch` record (`method`, `reasons`, `parts[]` with
each part's original name, offset and length; exposed by `public_session`, read
by `lib/stitchSummary.js`) and moves `session.job` to the workflow's job. So no
successor ever waits in the queue for a video the session does not have, and a
joined object that (a) did not record (the session deleted during the join, a
cancel) is deleted at once rather than left with nothing pointing at it. The
part objects are deleted next, then (b) removes `files.videoParts`, and only
then are the successors started. A retry that finds the video already joined
only finishes what is left — deletes the remaining parts and starts the
successors still `queued` in the job rows — and never queues again, because a
successor the queue's own recovery already ran would be requeued and run twice.

**Once handed on, the join no longer speaks for the session.**
`JobTaskSpec.handed_on` (`join_recorded`: `files.video.stitch` is set) makes
the queue mirror nothing of a `stitch_recording` job onto `session.status`
after the hand-off, refresh `session.job` only while it is still the session's
job (with `autoProcess` off it is), and never fail the session for it. Without
that, a retry of the clean-up, or a manual rerun of the finished job, flipped
the session back to `processing` with nothing left to move it. Two more queue
rules make a job able to enqueue its own successor: `enqueue(...,
handoff_from=TaskType.STITCH_RECORDING)` excuses the running stitch job from
`ensure_session_unoccupied`, and nothing else is excused.

A session whose join failed is re-run as the join (`awaiting_join` in
[domain/sessions.py](fastapi_backend/app/domain/sessions.py): parts, no video;
`_task_type_for` and `_ready_to_start` read it), with `autoProcess` on.
Deleting it deletes the parts. The video-retention sweep purges them too
(`_purge_unjoined_parts`): it checks the job rows, claims the parts with
`files.videoPartsPurgedAt` in a write that refuses a session in use (from then
on `awaiting_join` is false, so no join can be queued), deletes the objects and
drops the records. `STITCHING` is the first entry of `PIPELINE_STEP_ORDER`, and
the card's gauge reads "Joining recordings" on its own span between `queued`
and the workflow's first step.

**Many recordings: limits and batches.** `GET /api/uploads/limits` (any signed-in
user) publishes what the server will accept — `maxVideoBytes`, `maxPdfBytes`,
`videoExtensions` (read from `VIDEO_EXTENSIONS`, never copied), `maxConcurrentUploads`,
`maxBatchSize` — so the browser vets files before sending any. An exam day is 10-60
recordings, and a loop of initiates dies on the hourly expensive-operation budget
(`RATE_LIMIT_RERUN_PER_HOUR`) after ten. `POST /api/uploads/batches {count}` charges
that budget **once** and returns `{batchId, count, remaining, expiresAt}`
([upload_batches.py](fastapi_backend/app/services/upload_batches.py)); each initiate then
carries `X-Upload-Batch: <batchId>` and `require_upload_admission` spends one unit of
the caller's batch instead of the hourly budget. A batch that cannot be spent (unknown,
another account's, expired, used up) is a 409 — never silently charged to the hourly
budget — and the unit is handed back when the initiate fails (the
`MAX_CONCURRENT_UPLOADS_PER_USER` 429, a rejected file), so waiting out "uploads in
flight" costs nothing. The concurrent-uploads cap applies to batched initiates too. The
store is in process and keyed by account id, the same single-process scope as the rate
limiters; ids are 128-bit random and compared in constant time among the account's own
batches; expired batches are pruned on access, and a spent one is kept until it expires (it no longer counts toward the open cap) so the unit of an initiate still in flight can be handed back if that initiate fails.

The browser side is `lib/batchUpload.js` (see its header): the dashboard's
"Several recordings" toggle shows one shared case-study picker and a
`BatchUploadPanel`; the workflow / segmentation / corpus options are the form's own
(`buildUploadRequest`), and each recording goes through `submitUpload` with
`initiateHeaders: {X-Upload-Batch}`, at most two at a time. A recording refused
with "uploads in flight" waits and retries with bounded backoff; any other failure
marks that row failed and aborts its upload (a failed upload otherwise keeps
holding a concurrent-upload slot) without stopping the rest. **Retry reuses the open
allowance**: `runBatch` returns the `batch` it used (`{batchId, remaining,
expiresAt}`, `remaining` decremented per session created, since a refused
initiate hands its unit back and a created session does not), and the next
run over `resetFailed(items)` is given it back (`useBatchUpload` holds it in a
ref, cleared with the list). It is reused while it covers the queue and has not
expired; a fresh one is reserved only otherwise, because every retry that
reserved anew left the earlier batch open server-side and the third hit
`MAX_OPEN_UPLOAD_BATCHES_PER_USER`. Row ids are numbered past the highest in
the list, so removing a row never repeats one. Cancel stops
*starting* recordings; a transfer already under way finishes. A lone recording
takes no allowance (the server refuses a batch of one). Each rubric asset is
deduplicated by content hash server-side, so one PDF per session costs one asset.

**An upload ends with the sign-in that started it.** The fetch shim attaches
whatever token is stored when a request leaves, so an upload that outlived a
sign-out went on as the next account. Every `submitUpload` takes
`signInSignal()` (`auth.js`), aborted on a sign-out and on an expired session,
and sends nothing after it fires. A sign-out clears the tab at once and then
tries to discard the unfinished upload (`DELETE /api/uploads/{id}`) with the old
token, held in memory only: an `initiate` still unanswered is let finish, since
only its answer names the upload, and `POST /api/auth/logout` waits for the
discard, at most 5 s and no longer than the page. An answer later than that, and
an expired session, leave the upload to the expiry sweep; a Drive import whose
acceptance (the 202) has reached the browser finishes on its own, and one still
unanswered is discarded; a batch allowance reserved but unspent
stays open until it expires, as there is no route to hand it back.
A password change is not the end of a sign-in, and leaving the dashboard page
does not stop an upload.

**An early look at the video while it uploads.** `GET /api/uploads/{id}/probe`
(owner-gated like its siblings, not an expensive operation) runs ffprobe over
the first `HEAD_MAX_BYTES` (16 MiB) of the video as the local backend already
holds it: `ObjectStorage.read_received_head` returns the contiguous parts from
part 1 and stops at the first gap (`None` before part 1; always `None` on GCS,
whose resumable object is unreadable until finalised). The answer is
`{status, receivedBytes, facts, warnings}` with `status` one of
`UploadProbeStatus` (`pending`, `ready`, `inconclusive` — ffprobe could not read
the head, typically an MP4 index at the end —, `unavailable` — GCS —, `complete`
— committed; read `files.video.media`) and `warnings` from `UploadProbeWarning`
(`no_video_stream`, `no_audio_stream`, `multiple_audio_streams`, `will_convert`,
`rotated`). It is advisory: the full check at assembly is unchanged. It never
takes the part lock, so a probe cannot slow a transfer; `UploadHeadProber`
([services/upload_probe.py](fastapi_backend/app/services/upload_probe.py))
serialises probes per upload and caches verdicts per (upload, file, head
length), LRU-bounded. It reuses `MediaPipeline.probe_video_stream`, which now
also reports `audioStreams` and `rotation`. The browser side is
[lib/uploadProbe.js](src/lib/uploadProbe.js) (describe + poll schedule) and
`components/upload/UploadProbeNotice.jsx` in the upload overlay.

**Parts are serialised per upload, so the client may send them in parallel.**
The upload record is a JSON file rewritten on every part; without a lock, two
parts in flight for the same upload each read the record, each appended
themselves, and the last writer won — the other part's bytes sat on disk
unrecorded until `complete` rejected the upload as incomplete. `put_part` and
`complete` now run under a per-upload `KeyedLocks` entry
([core/locks.py](fastapi_backend/app/core/locks.py)); different uploads stay
independent. On that guarantee the browser sends `DEFAULT_PART_CONCURRENCY`
parts at once ([lib/partUpload.js](src/lib/partUpload.js)) through `apiFetch`
with `idempotent: true` — storing part N twice replaces it, so a part whose
response was lost is simply sent again — and if a file's transfer still
breaks, it resumes once from the server's own ledger (`GET /uploads/{id}`
lists the parts that arrived) instead of starting the file over.

**Part N has one place in the file, and the server holds the client to it.**
`initiate` records `partSizeBytes` on each file and hands it to the browser, so
part N is bytes `[(N-1)·partSize, N·partSize)` and only the last part is
shorter — the split `planParts` makes. `PartPlan`
([storage/local.py](fastapi_backend/app/storage/local.py)) is that rule:
`put_part` refuses a part number past the declared size (413) or a body that is
not its slot's length (400), and `verify_received` and `complete_file` accept
only a ledger that is exactly the plan. Completeness used to be the sum of the
part sizes, so parts 1, 3 and 4 of a file whose part 2 never arrived added up
to the declared size and were committed as the student's video. The plan also
bounds the disk: the ledger can never hold more than the declared size.

There is no client checksum, deliberately. A `sha256` declared at initiate is
still verified at assembly on both backends, but the browser sends none:
WebCrypto (`crypto.subtle`) exists only in secure contexts, so it is missing on
the plain-HTTP deployment `docs/deployment-vm.md` documents and redundant over
HTTPS, where TLS already refuses altered bytes. GCS has no gap to close: a
resumable session is offset-addressed and finalises only once every byte up to
the declared size has arrived.

The session row is *not* written per part. The browser renders transfer
progress from its own tracker; the server copy is mirrored at most every
`SESSION_UPLOAD_MIRROR_INTERVAL_SECONDS` and whenever a file completes, so a
2 GB upload no longer costs 256 whole-document session writes (each of which
evicted the session-index cache).

**A restart during assembly resumes it.** The parts are on disk (they are only
deleted after a commit) and `_assemble_and_dispatch` is idempotent, so startup
recovery re-spawns it for every upload still in `assembling` whose ledger
passes `complete`'s own `verify_received`; only an upload with a missing part is
failed, and only then is the user asked to send the file again. The resolved `autoProcess` is stored
on the upload record at `complete` so the resumed run answers the same way.

---

## Database Models (ORM)

Defined in [models.py](fastapi_backend/app/database/models.py):

| Table | Model | Purpose |
|---|---|---|
| `sessions` | `SessionRecord` | Session state + full payload JSON. `created_by` mirrors `payload.createdBy.userId` (indexed, nullable) the way `parent_session_id` mirrors the parent — see **Who created a session** |
| `rubric_assets` | `RubricAsset` | Deduped case-study PDFs and communication rubrics |
| `source_videos` | `VideoRecord` | Video file provenance per session |
| `students` | `StudentRecord` | One row per scored session, named after the student; keeps its id across a re-run, goes with the session on delete (see **A deleted session takes the student's name with it**) |
| `examiners` | `ExaminerRecord` | Examiner entities (AI or human) |
| `assessment_sessions` | `AssessmentSessionRecord` | Per-student assessment link |
| `assessment_results` | `AssessmentResultRecord` | Per-scorer result + scores |
| `assessment_criteria` | `AssessmentCriterionRecord` | Per-rubric-criterion evidence |
| `notifications` | `NotificationRecord` | Task-completion notification history; `read_at` null = unread |
| `provider_credentials` | `ProviderCredentialRecord` | Per-provider LLM API key as AES-256-GCM ciphertext; never serialised to a client |
| `llm_providers` | `CustomProviderRecord` | Scoring providers an operator defined at runtime — endpoint, auth placement, versions, extra headers/query/body. No key column: the credential lives in `provider_credentials` like every other provider's |
| `users` | `UserRecord` | Accounts: `username` / `email` (lowercased, unique), `display_name`, `role` (`admin` \| `marker`), `status` (`invited` \| `active` \| `disabled`), bcrypt `password_hash` (null while invited), `token_version` — bumped by activation, a password change/reset and suspension, so every bearer token the account holds dies on its next request |
| `user_action_tokens` | `UserActionTokenRecord` | The emailed capabilities: `purpose` (`invite` \| `password_reset`), SHA-256 `token_hash` (the token itself is never stored), `expires_at`, `used_at` (set by an atomic conditional update — single use, and a resend voids the earlier link) |
| `app_settings` | `AppSettingRecord` | Global key/value settings — model routing, marking mode + panel, transcription engine, preprocess toggle — written by `PUT /api/admin/settings` (replace) or `PATCH /api/admin/settings` (merge only the keys sent; what the settings cards use, so no card can revert another's save) |
| `user_settings` | `UserSettingRecord` | One row per account: its overrides of the user-scoped keys, as one JSON document — see **Two-tier settings** |
| `corpora` | `CorpusRecord` | Named term lists (`terms: list[str]`) that bias WhisperX `--hotwords` and drive deterministic transcript correction; picked per session at upload time and snapshotted into the session payload, so editing or deleting a corpus never affects a session that already used it |
| `webhook_subscriptions` | `WebhookSubscriptionRecord` | Outbound HTTP endpoints registered for notification events — URL, HMAC secret (plaintext; it is the shared signing key, not a credential *for* this system), subscribed event types, and a denormalised summary of the most recent delivery for the management UI |
| `communication_rubric_versions` | `CommunicationRubricVersionRecord` | Append-only history of the communication rubric: `version_number`, `status` (`active` \| `retired`; one active row, partial unique index), `change_kind`, the whole rubric document, creator snapshot, optional `rubric_asset_id` — see **Communication rubric versions** |
| `webhook_deliveries` | `WebhookDeliveryRecord` | One row per delivery attempt, pruned to a bounded number per subscription — a debugging log, not an audit trail — see **Webhooks** |

The queue's tables (`jobs`, `job_attempts`, `job_events`) are models like the
rest, reached through `JobRepository` on the same engine. They used to be a
second layer — hand-written `CREATE TABLE` strings in `app/database/schema.py`
over a separate connection pool — which meant one database with two pools and
two schema descriptions, Alembic told to ignore half of it, and `alembic check`
blind to drift there. There *was* drift: SQLite implies `NOT NULL` only for an
`INTEGER PRIMARY KEY`, so `jobs.id` (TEXT) could hold a null. Revision `0007`
folded them in and fixed it. What survived the move unchanged, because the queue
depends on it:

* **A claim is a conditional update, not a read-then-write.** Whoever's
  `UPDATE … WHERE status = 'queued'` matches the row owns the job; a second
  worker's matches nothing. That is what makes `claim_queued` atomic on both
  backends without a lock table or `SELECT … FOR UPDATE`.
* **Job timestamps are fixed-width ISO-8601 UTC text**
  (`YYYY-MM-DDTHH:MM:SS.ffffffZ`), not `DateTime` like every other model.
  They are the job document the browser reads and `session.job` stores, they
  sort as strings, and the rows on disk already hold text. String order is
  time order only at one width: `isoformat()` drops the fraction on a whole
  second, and `…05Z` sorts after `…05.750000Z`. So `utc_now_iso` and the
  reaper's cutoff both format through `core.utils.fixed_utc_iso`,
  `JobRepository` normalises any timestamp a caller hands it (a legacy job
  file included), and revision `0019` rewrote the rows written before.

**Every read-then-write transaction takes SQLite's write lock before it reads.**
`claim_queued`, `_finish` (`mark_succeeded` / `mark_failed` / `mark_cancelled`),
`recover_interrupted_jobs`, `requeue_interrupted_job`, `requeue_failed_run`, `prepare_retry_attempt`, `rerun`, `record_dispatch`,
`clear_dispatch_if_queued`, `write` and `delete_for_session` all call
`OrmDatabase.ensure_write_locked` — `BEGIN
IMMEDIATE` on SQLite, idempotent, a no-op on PostgreSQL — as their first
statement. Without it, `transaction()`'s default deferred `BEGIN` takes only a
read snapshot on the first statement; if another connection commits before
this one's later write, that write used to fail with `SQLITE_BUSY_SNAPSHOT`
instead of waiting its turn (`busy_timeout` only retries lock contention, not
a stale snapshot) — a real, if rare, spurious job failure under
`JOB_WORKER_CONCURRENCY > 1`. This is deliberately `transaction()` plus an
explicit lock rather than switching these methods to `unit_of_work()`: unlike
`transaction()`, a *nested* `unit_of_work()` call does not flush before
returning, and callers such as `JobQueueService.create_waiting_job` rely on
one repository call's write being flushed and visible to the very next
statement on that session before the next repository call runs — this schema
has no ORM `relationship()` wiring between `jobs` and `job_events` to let
SQLAlchemy infer that insert order on its own, so skipping the flush silently
reordered two pending inserts within one combined flush and tripped the
`job_events` foreign key.

**A row two requests may both be the first to write goes through `ON CONFLICT`**
(`insert_for`, [repositories/upsert.py](fastapi_backend/app/repositories/upsert.py)):
app settings, a personal settings row, provider keys and definitions, the
student and examiner of an assessment, notification read markers. Read first,
two at once both insert and the second is a 500. A personal settings save also
merges into the document that upsert returns, never one it read earlier: the
upsert holds the row until the merge commits, so two cards saved at once both
stay.

**A deleted session takes the student's name with it.** The session row, its
assessment rows and its `students` row (unless another assessment names it) go
in one transaction, session row first. Storing marks locks that same row
(`AssessmentRepository._claim_session`) and refuses a document whose row is gone
with `SessionDeletedError`, so a worker still scoring cannot bring the name
back. A re-run or re-score drops only the assessment rows. Rows left by older
builds are removed at API startup (`delete_orphaned_students`: no assessment and
no session). `assessment_sessions.student_id` is indexed (revision `0020`)
because the database looks it up for every student it deletes; without the index
each deleted session read the whole table. On a delete the foreign key itself is
the "unless another assessment names it" check: marks another process stores at
that moment count too, which a condition in the `DELETE` would miss on
PostgreSQL.

**`JobRepository.write` is for rows nobody else can be writing.** It is a
whole-row `merge()` of the caller's snapshot, so it is only used to create a
job or to (re)queue one inside the enqueue critical section, where
`find_active` has just proven no worker holds it. Once a job is handed out,
every edit is column-scoped and predicated: `record_dispatch` sets
`payload_json` only (no `status` predicate — a claimed job still wants its
run id on record so `cancel` can abort the engine run), and
`clear_dispatch_if_queued` strips the dispatch metadata `WHERE status =
'queued'` and returns `None` when the row is no longer queued, which the
caller reads as "not mine to redispatch". `rerun` strips the metadata inside
its own requeue transaction. This closed F1: `_dispatch_hatchet` learns the
run id only after the engine has accepted the run, by which point a worker's
`claim_queued` may already have set `running` + `locked_by`; writing the
pre-dispatch snapshot back whole put the row back to `queued` with no lock,
the live worker's heartbeat stopped matching, and the reaper redispatched a
job that was already executing — the whole pipeline ran twice. The stale
branch of `redispatch_stale_hatchet_jobs` and `reap_stale_jobs` had the same
read-then-`merge()` shape and now go through `clear_dispatch_if_queued`,
skipping dispatch when it returns `None`. `tests/test_job_queue_hatchet_dispatch.py`
forces a claim into each window.

**A terminal job status is first-writer-wins.** `_finish`'s `UPDATE` carries
`WHERE status NOT IN (terminal statuses)`; a job already `succeeded`,
`failed` or `cancelled` ignores a later call to any of the three rather than
being overwritten. This closes the race where a user cancels a job whose
Hatchet-side run could not be fully aborted (`_cancel_hatchet_run` is
best-effort) and that run reports success afterwards — without the
predicate, the late `succeeded` silently replaced `cancelled` and the session
showed a result the user had asked to abort.

**A duplicate engine run cannot take a job off the worker executing it.** Two
Hatchet runs can exist for one job id (an overlapping redispatch, two reapers,
a rerun of a queued row). Three rules keep the second one harmless.
`claim_queued` answers `held` — not `not_queued` — when the row is `running`
under another worker, and `_execute_job` returns quietly on it: raising would
make Hatchet retry, and that retry is what used to requeue the live row.
The row is held by a *run*, not a process: `claim_queued` mints a lease
for that one claim (`<worker_id>/<hex>`, stored in `locked_by` and
returned as `JobClaim.lease`), and every later owner write presents it —
one worker process can execute several runs of a job (a Hatchet worker with
more than one slot, or a reaper requeue it re-claims), so the process id
proved nothing. A failure that will be retried is never recorded as
`failed`: `_execute_job` decides the retry first and `requeue_failed_run`
moves the row `running` → `queued` in one fenced write, so `failed` means no
retry follows and nobody revives it. `prepare_retry_attempt` (Hatchet's next
attempt) therefore requeues only a `running` row whose `locked_at` heartbeat is
older than `JOB_STALE_RUNNING_TIMEOUT_SECONDS` — in the `UPDATE`'s predicate,
so a fresh row is left alone whoever asks, the retrying run's own process
included. `touch_heartbeat`, `mark_succeeded` / `mark_failed`,
`requeue_failed_run` and `requeue_interrupted_job` take the lease and only
touch a `running` row it still holds (the reaper passes the lease it saw in its
scan, and its staleness rule, re-judged in the `UPDATE`, so a heartbeat landing
after the scan keeps the row), returning
`None` / leaving the row when they did not (`mark_cancelled` stays unfenced: cancel
comes from the API); `_execute_job` announces nothing and syncs no session for
a finish that returned `None`, which is also why a late success on a cancelled
row is no longer reported as `succeeded`. `JobRepository.rerun` closes the
trigger: only a terminal row may be rerun, and not while another active job
exists for the same session and task type (409 `AppError` either way).
The reaper never requeues a run its own process is executing (`_live_leases`):
after a host sleep that run's heartbeat is late, not dead.

**A `queued` row on the local backend does not wait for a restart to get its
runner back.** The runner of a job tries again, for as long as it takes unless
it was cancelled, when the claim, or announcing a retry, hits a database error,
instead of ending with the row still queued. A cancelled runner always ends and
never claims again, whatever error its ending raises (`_being_cancelled`), so a
shutdown spends at most the attempt already running. What loses its runner any
other way (an enqueue that failed before its dispatch, a join that failed after
queueing its successors) is started by `JobQueueService.start_stranded_jobs`, which the reaper loop runs
after each reap: rows untouched for `JOB_STALE_RUNNING_TIMEOUT_SECONDS` with no
task here, except the successors of a join still in progress and anything under
`LOCAL_JOB_AUTO_START=false`. With `JOB_REAPER_INTERVAL_SECONDS=0` that sweep
never runs, and such a row waits for the next restart.

**Reading an artefact: the file on disk is the document.** Every producer writes
its JSON to disk and records only metadata (`fileName`, `absolutePath`,
`sizeBytes`, `url`) on the session, so `read_artifact_payload` reads the file
and falls back to an embedded `payload` key only when there is no file. It used
to take a `prefer_legacy` flag, and the single caller that passed it was
`AssessmentService` — the writer of the rows analytics and the results view are
built from. That one reader preferred an inline copy over the file, so a session
carrying a stale embedded payload persisted the stale marks while the workspace
rendered the current sheet, with nothing saying they disagreed.

### Session write contract

`SessionPayload` in `app/domain/sessions.py` validates whole session documents at the service boundary and again in the repository for direct callers. Unknown top-level keys and wrong field types are rejected before persistence; nested workflow documents remain flexible. New writes persist `schemaVersion: 1`. Unversioned documents remain readable and gain the version on their next successful whole-document write; unsupported explicit versions are rejected, not downgraded. Validation does not inject absent optional fields. Schema validation failures are non-retryable internal errors with a safe public message.

Keep the JSON payload rather than denormalizing each workflow. Promote a key only when a concrete filtering/indexing query needs a column; `workflow` and `error` remain JSON projections today. A mirrored column such as `created_by` is derived exclusively from the document in the shared insert/update values in `SessionRepository.write`, never mutated independently. Remove redundant storage when the query no longer needs it. `_record_to_dict` overlays column-owned fields; it does not treat the creator mirror as an independent source of truth.

The update retry cap remains eight. Exhaustion raises a retryable HTTP 409 with `Session is being updated; try again.` and preserves the last concurrency error as its cause. No failed mutation is persisted. The browser displays this conflict without automatically replaying a mutation.

`MediaPipeline` requires an explicit `ResourceLease` at construction, including in tests (`ResourceLease.unbounded()`); `None` is rejected. Production receives the shared container lease, with no class-level fallback.

A session is one JSON document, and while a run is in progress it has several
writers: the pipeline (in this process or a Hatchet worker), the job queue
mirroring job state, the export job, and the user renaming things in the
browser. The store therefore enforces a contract rather than trusting callers:

| Write | Outcome |
|---|---|
| Row does not exist, dict carries **no stamp** | Created from a validated session document — how uploads and clip children are born |
| Row does not exist, dict carries a stamp | `SessionDeletedError` (404, non-retryable) — it was read from a row since deleted; a pipeline step landing after Delete must not resurrect the session. `SessionService.update` does not retry it, and the job queue treats it as a permanent failure |
| Row exists, dict carries the `_loadedUpdatedAt` it was `read` with, row unchanged since | Replaced |
| Row exists, dict carries a stamp, row **changed** since | `StaleSessionError` (409) — the other writer's change is not overwritten |
| Row exists, dict carries **no stamp** | `SessionWriteContractError` — a projection or hand-built dict can never replace a payload |

`SessionRepository.write` used to detect the third case and then overwrite
anyway ("last writer wins, logged"). The fourth had no guard at all: startup
recovery once wrote the 15-field list projection back through `write` and the
row's payload became `{hasVideoClips, clipExportCompleted, …}` — `files`,
`upload`, `job`, `corpus` gone.

**The stamp is the row's `updated_at`, and every write moves it forward.** A
write stamps `max(now, previous + 1 µs)` (`_next_updated_at`), never the
clock alone: CPython 3.12 on Windows — the interpreter the portable and
self-hosted builds pin — reads a clock that ticks every 15.6 ms, so two
writes inside one tick used to stamp one instant, a writer holding the stamp
from before the first still matched, and its stale document replaced the
other's step, cancel or rename with no `StaleSessionError`. The rename paths
(`rename`, `rename_clip_children`, the startup name backfill) read the row's
stamp under the write lock (row-locked on PostgreSQL) and step it the same
way. `tests/test_session_version_clock.py` freezes the clock to prove it.
`UploadRecord.updated_at` is the upload row's concurrency token the same way,
and `UploadRepository.write` steps it past the loaded stamp
(`tests/test_upload_record_version_clock.py`).

**`SessionService.update(session_id, mutate)` is the one way to change a
session anyone else might also be changing.** It reads the current row, applies
the mutator, writes, and on `StaleSessionError` re-reads and re-applies (up to
`UPDATE_MAX_ATTEMPTS`). A mutator is a synchronous function of the document —
`lambda s: s["outputs"]["scores"] = value` — that returns `False` to say
"nothing to write". Because the change is expressed as a function rather than
as a copy of the document, it can be replayed on top of whatever landed first:
a rename during transcription keeps the rename *and* the step.

`PipelineService` and `ClipService` keep one working dict per run for the paths
they read constantly, but never write it back. Every change goes through
`_commit(session, mutate)`, which calls `update` and refreshes the working dict
in place (same object — the progress callbacks hold a reference to it). The
step-state, output and status mutators are small factories
(`_assign_output`, `_merge_outputs`, `_set_pipeline_step_state`,
`_complete_mutator`) so the same change is applied identically whether the row
moved or not. Plain `write` remains for the two legitimate cases: creating a
row, and a caller that just `read` the row and is the only writer (the tests'
read-once-write-many contract). The domain vocabulary — `SessionStatus`,
`IN_FLIGHT_STATUSES`, `JOB_DRIVEN_STATUSES`, `empty_outputs`, `find_clip`,
`session_video_path` — lives in
[domain/sessions.py](fastapi_backend/app/domain/sessions.py) and is imported,
never re-spelled at a call site. That rule is enforced rather than trusted:
`tests/test_status_vocabulary.py` walks the AST of every module under `app/`
(except `app/domain/`, which defines the vocabulary) and fails on a bare status
string used as a `status` value, a `status` comparison or a `status in {...}`
membership test. It is what caught the job queue writing `"processing"` onto a
session, the since-removed single-shot upload route's `"uploaded"`, and the
upload-file records in `app/storage/` that predate `UploadStatus`.

**A session's name: one rule, one transaction, every copy.** What a name
is lives in [domain/session_names.py](fastapi_backend/app/domain/session_names.py)
(NFC, whitespace runs collapsed, trimmed, `SESSION_NAME_MAX_LENGTH` = 80,
control/format characters refused; the comparison key is the casefold) and is
mirrored in [lib/sessionName.js](src/lib/sessionName.js); both are pinned to
`test/fixtures/session_names.json`. Uniqueness is the database's job: a unique
index on `sessions.name_key` (revision `0018`), not a scan of every name under a
lock. `PATCH /api/sessions/{id}/name` runs `SessionRepository.rename` in one
`unit_of_work` that updates the row, every clip child with an automatic name
(a child renamed by hand is left alone),
`assessment_sessions.session_name` and a `students.display_name` that was
derived from the old name; any collision rolls all of it back as
`SessionNameConflictError` (409, naming the colliding name). A clip-label
rename follows into that clip's child the same way, in the transaction that
stores the label, except that a taken name is numbered (`` 2``, `` 3``) instead
of refused: a child left under its old label would carry one student's marks
under another's name. The recording's own children never refuse it a name: they
let go of the old names first. A child's name is `clip_child_name` everywhere:
at the length limit the recording's part is shortened, never the label or the
number, and a number is never one that spells another clip's label. Whether a
name is automatic is recorded, not guessed: `clipSource.autoLabel` is the label
it was built from, null once a person names the child (typing an
automatic name, plain or numbered, hands it back). A relabel, the same label saved again, a rename
of the recording and an assessment of the clip each put every automatic name of
the recording right. A child from before that record has no such key; its name
counts as automatic when it spells the label it was assessed under or any label
the recording's clips have now, whole or cut at the end as those versions did.
Two of those stay as they are, because they cannot be told from a name given by
hand: a child under a label no clip has any more, and one whose cut name an
earlier version carried through a rename of the recording. `locked_family` is
the one door to all of this: it locks the recording's row, then its children's,
before the first UPDATE takes the change counter, which is what keeps a rename
from deadlocking with a run storing a child's state. Analytics prefers the live
`sessions.name` over the snapshot.
Reads never write: unnamed legacy rows are named once at API startup
(`SessionService.backfill_missing_names`) and get a read-time fallback
otherwise. In the browser, [lib/sessionRename.js](src/lib/sessionRename.js)
makes the server name win whenever a row is not being edited, sends nothing when
the text is still the name the edit began with (it may have been renamed
elsewhere since), reverts a refused
rename with an inline error, and the field is read-only for non-owners.

**Who created a session.** Every session records its creator as a
**snapshot** — `payload.createdBy = {userId, username, displayName}` as the
account was at that moment — because an account can be renamed, disabled or
deleted later and the record must still say who. The value type is
[domain/actors.py](fastapi_backend/app/domain/actors.py): a route reads the
`Actor` off the verified request once (`current_actor(request)` in
`api/dependencies.py`) and hands it to the service as an `actor=` keyword, so
no service ever sees a request. `AsyncUploadService.initiate` stamps the
uploader; `ClipService.assess_clip` stamps whoever queued the clip's
assessment, falling back to the recording's own uploader so a child is never
less attributed than its parent. `SessionRepository` mirrors the user id into
the indexed `sessions.created_by` column on every write (revision `0009`; the
additive fallback adds the column, not the index), the list projection carries
`createdBy`, `public_session` exposes it, and the browser turns it into words
in one place — [lib/provenance.js](src/lib/provenance.js): the card says
"· by Dr M", the workspace strip "Uploaded by" / "Queued by". A session from
before this has `createdBy: null` and shows nothing rather than a guess. This
is attribution, not ownership: every marker still sees every session.

---

## Job Queue

`JOB_QUEUE_BACKEND` env var:

- **`local`** (default): asyncio tasks in API process, bounded by `JOB_WORKER_CONCURRENCY` semaphore.
- **`hatchet`**: gRPC dispatch to separate `hatchet_worker.py` process. Worker runs `_redispatch_loop` every `HATCHET_REDISPATCH_INTERVAL_SECONDS` (default 30s) to recover jobs API failed to dispatch.

**`local` means exactly one API process, and that is enforced, not just
documented.** The queue is `_tasks` in that one process's memory — a second
API instance pointed at the same storage root would each dispatch and run the
same queued job, and would each hold their own copy of the login/token rate
limiters and the per-upload part lock ("Parts are serialised per upload"
above), silently doubling both. `AppContainer.startup()` takes an OS-level
advisory lock ([core/single_instance.py](fastapi_backend/app/core/single_instance.py),
`SingleInstanceLock`, acquired for the `API` role only, before migrations run)
that refuses a second API boot against the same storage root outright — a
crashed process's lock releases itself (the OS drops it when the file
descriptor closes), so there is nothing to clean up by hand after a kill.
Scaling past one API process is `JOB_QUEUE_BACKEND=hatchet` (any number of
`hatchet_worker.py` processes, on any number of machines, sharing one queue
through the database) — not more `local` instances.
`ALLOW_MULTIPLE_API_INSTANCES=true` opts out of the lock for a deployment
that has verified it does not depend on any of that (a single-user demo, a
read-mostly mirror); it does not make `local` safe to scale.

Task types are declared once in [job_tasks.py](fastapi_backend/app/services/job_tasks.py) —
the executor has no per-type branches. Each entry names its handler and answers
one policy question: does the queue drive `session.status`?

| Task type | Handler | Queue owns session status |
|---|---|---|
| `process_session` | `PipelineService.process_session_by_id` | yes |
| `auto_crop` | `ClipService.auto_crop_session_by_id` | yes |
| `export_clips` | `ClipService.export_clips_by_id` | **no** — the handler reports on `session.clipExport` |
| `stitch_recording` | `PipelineService.stitch_recording_by_id` | yes — it hands the session on to `auto_crop` / `process_session` (see **Joining recordings into one session**) |
| `prepare_media` | `PipelineService.prepare_media_by_id` | **no**, and it does not take over `session.job` either (`mirrors_session_job=False`) — a side task beside the main job |

**`prepare_media` is what the player needs, whatever the camera wrote.** Every
upload queues it at assembly, beside `auto_crop` / `process_session` (and even
when `autoProcess` is off). It probes the source (duration, frame size,
container, codecs), grabs one poster JPEG, and — when no browser can play the
original (HEVC, 10-bit H.264, ProRes, G.711 audio, or an AVI/MKV whose codecs
are fine but whose container no browser opens) — writes an MP4 copy by the
cheapest step of a ladder: **remux** (`-c copy`, seconds, for browser codecs in a
foreign container), **audio** (`-c:v copy -c:a aac`, for foreign audio only) or a
full **transcode** (NVENC when `PLAYBACK_ENCODER` finds a working GPU encoder,
libx264 otherwise; an HDR source — PQ or HLG — is tone-mapped to BT.709 SDR
first, `video_encoders.HDR_TO_SDR_FILTER`, so a 10-bit phone clip is not flat
and grey). A failed step falls through to the next, ending in
a conservative transcode (always libx264), and `media.plan` names the step the current attempt
runs. A file ffprobe cannot read at all (a phone that died before writing its
index) fails the record at once with a plain reason
(`describe_unreadable`: "This recording is incomplete…" for a missing `moov`),
with no poster or copy attempted. The rule lives in [domain/browser_media.py](fastapi_backend/app/domain/browser_media.py)
(`plan_playback`: container + codecs -> a `PlaybackStep`; pure), which the probe,
the clip cutter and the upload probe all read; each result is
recorded on `files.video` (`media`, `poster`, `playback`) by its own
mutator as it lands ([services/media_preparation.py](fastapi_backend/app/services/media_preparation.py)).
The split and scoring never wait for the copy. The browser plays the
copy when there is one, else the original — and when the server says other
browsers cannot decode it but `canPlayType(media.mimeType)` answers "probably"
here (`lib/nativePlayback.js`; Safari plays HEVC, Chrome/Edge with a hardware
decoder), the card says "Ready to watch in this browser" (`plays-here`, watchable
at once, no conversion note) while the copy is still made for everyone else.
Wording follows `media.plan`: a rewrap or audio fix reads "Rewrapping for
playback" / "Converting the audio for playback" and "usually takes a few
seconds"; the upload form says an MKV or AVI "will be rewrapped as MP4 after
upload" (`REWRAP_FAMILIES`, pinned to `browser_containers.json`). It shows the
poster instead of a black box meanwhile, and
sizes the timeline from `media.durationSeconds` when the player cannot report
a duration ([lib/videoMedia.js](src/lib/videoMedia.js)) — which is what keeps
**Export clips** usable for a recording that will not play. A session from
before this, or one whose copy failed, is (re)queued by
`POST /api/sessions/{id}/prepare-media` (owner-gated, shares the expensive-
operation budget), offered as "Make a playable copy" under the player. Re-requesting while the job runs reuses it and leaves the record `running`; if the enqueue fails after the record was marked `queued`, the record is released as `failed` (guarded on still being `queued`) and the error is answered. Failures
never fail the job: they land on `media.status = failed` / `media.error`.
`prepare_session_media` returns a `MediaPreparationOutcome`, and
`PipelineService.prepare_media_by_id` announces only two of them: `media.ready`
("Video ready to watch") when this run ends `ready` with a playback copy and the
record had not already been `ready` with one (an export may have recorded the
copy while the job was still queued — that still announces), and `media.failed`
("Video could not be converted") when the copy could not be made. A recording
that plays as it is, a re-run over a copy already `ready`, a purged source, a
cancelled run and the restart/exhausted abandon paths raise nothing — an exam
day of playable uploads must not be a notification each.

**A copy's audio must span the source's, or it is not published.** Clips are stream-copied from the copy, so a copy whose audio timeline is wrong breaks every clip cut from it. A camera's MPEG-PS file (HEVC + 8 kHz mu-law) stores each audio packet beside the video frame it was heard with but stamps it ~46 s later. PS and TS are formats whose clock may jump, so ffmpeg reads every switch between the two streams as a jump and shifts the whole file's offset, audio included; the AAC encoder got overlapping times ("Queue input is backward in time") and wrote all the samples stamped ~5x too fast. Every clip past the first fifth had one audio packet, its MP3 was a bare header, and transcription failed with "Could not seek to 1026". The rules live in [domain/browser_media.py](fastapi_backend/app/domain/browser_media.py). `plan_playback` sets `sample_timed_audio` for a source with audio in a `DISCONTINUOUS_CLOCK_CONTAINERS` family, and every ladder rung for it adds `SAMPLE_TIMED_AUDIO_FILTER` (`asetpts=STARTPTS+N/SR/TB`: audio timed by its sample count from where its first frame sits; a remux becomes the audio-only step), as does the clip crop's re-encode fallback. Every attempt, any container, is then verified before publish (`_run_ffmpeg_atomic(verify=...)` → `MediaPipeline.copy_audio_problem` → `copy_audio_mismatch`): the copy's first audio stream must last as long as the source's span *or* its summed sample length (a microphone dropout makes the two differ, and a sample-timed copy is the shorter), within 5 s or 5%, judged only when the lengths are known (Matroska's `DURATION` tag included). An attempt that fails is re-made sample-timed, and one that still fails falls through the ladder. A copy already on disk is checked once per file version per process when reused and re-made if it fails, so a pre-fix copy heals on the next export. `extract_audio_to_mp3` probes its input first (`has_usable_audio`): no audio stream, or under 1 s of it, is `NO_AUDIO_MESSAGE` (422, not retried) before ffmpeg runs. The MP3 and the bell WAV read the same clock as the player. ffmpeg writes decoded sound end to end, so a stretch with none used to bring everything after it early in the transcript, the evidence seeks and the bell boundaries. `MediaPipeline._extract_sound` therefore lists the decoded frames first, and `audio_holes` finds where the timestamps move ahead of the sound, by 0.1 s to an hour, and stay there to its end (a hole with less than about a second of sound after it is not seen). Only a recording with such a hole is decoded to a temporary W64 and encoded with silence written there; every other one gets the plain command, so a change of sound format or packets stamped ahead of a clock that comes back move nothing. Sound is never trimmed. If a step of the longer way fails, the plain command runs and the hole is closed up, with a warning in the log. The two temporary files are named after the output (`<id>.mp3.decoded.w64`), so what a kill leaves goes with the next extraction or with the session. A dropout in a PS or TS source is left out on purpose, as its copy and its clips leave it out (`sample_timed_audio`). `tests/test_copy_audio_timeline.py` builds that camera's PS shape with a chirp for sound, reproduces the squash with real ffmpeg, and checks the copy, a late clip and a clip cut straight from the original carry the audio of their own moment.

**The open workspace watches its own video's conversion, push plus floor.** While `describeVideoMedia(session).preparing`, the dashboard reads the session once at once, again on every change-feed `sessions` event and on a `MEDIA_POLL_INTERVAL_MS` (10 s) floor, through one coalesced, files-only read (`mergeSessionFiles`; never `refreshOpenSession`, which replaces the document the timeline editor and the clip-export watch own). A read issued before `refreshOpenSession` adopted a fresher document is dropped. The workspace turns the transition into a cue with `describeMediaArrival` ([lib/mediaWatch.js](src/lib/mediaWatch.js)): a dismissible `role="status"` "The playable copy is ready…" beside the player (a failure is worded by the preparation panel), and a new player source always clears the old "cannot play" alert. The dashboard's heartbeat floor also counts a card whose projection says `hasPendingMedia`, though its status is terminal.

**`prepare_media` has its own lane, progress and a retry.** Task types belong to
a `JobLane` (`JobTaskSpec.lane`): `main` (`JOB_WORKER_CONCURRENCY` slots) or
`media` (`MEDIA_JOB_CONCURRENCY`), one semaphore each in the local backend, so a
transcode starts at once beside a full set of scoring jobs. Lanes are a
local-backend concept; Hatchet bounds the machine through worker slots. The
transcode runs ffmpeg with `-progress pipe:1` (`pipeline/ffmpeg_progress.py`
reads `out_time_us` through `CommandRunner`'s observer callback) and writes
`files.video.media.progress` (fraction 0..1, capped at 0.99 until published),
`.stage` (`MediaPreparationStage`), `.attempts` and `.plan` (`PlaybackStep`) through
`TranscodeProgressReporter`, throttled by `MEDIA_PROGRESS_WRITE_INTERVAL_SECONDS`;
progress and stage are cleared on `ready`/`failed`. The ladder's last rung is a
conservative ffmpeg profile (regenerated timestamps, first audio stream, stereo,
a deeper muxing queue; the 2 s keyframes and `faststart` stay); cancellation is never retried, and is recorded: a cancelled run writes
`failed` / "Conversion was cancelled." (shielded) before re-raising. Because
`prepare_media` does not own `session.status`, the session reconciliation never
sees it, so `JobQueueService.reconcile_orphaned_media()` (part of
`reconcile_orphans`, at startup and in the reaper loop) fails any `queued`/`running` media record
with no queued or running `prepare_media` job row, with that job's outcome
("Conversion was cancelled.", or its error) or, without one, "Interrupted by a
server restart." ("Stopped before it finished." in the loop), and a job whose claim comes back `exhausted`, or one cancelled
through `JobQueueService.cancel` before it ever ran, ends its record the same
way — all through `JobTaskSpec.abandon` (`abandon_media`), which only acts while the
record is still pending. The session-list projection carries
`media {status, stage, progress, durationSeconds, browserPlayable, plan, mimeType}`,
`posterUrl` and `hasPlayback`, all null/false for a purged video.

`export_clips` carries a **scope**: a whole split (`plan`, queued by "Export
clips") or a re-cut of named clips (`clip`, queued by a recrop). The payload's
`clipIds` decide what one run cuts, so a retry cuts exactly what the request
asked for even if the user has dragged another separator since; the progress
record counts only those clips, and only a `plan` run prunes superseded plan
directories.

"Queue owns session status" also governs failure: for an owned task, exhausted
retries mark the session terminally failed. `export_clips` opts out because a
failed export must not bury a session whose clip list is still perfectly good. It also decides what keeps a session in flight (see the orphan sweep below).

**A value the database refuses is not retried.** `is_retryable_failure` counts
SQLAlchemy's `DataError` (a number too large for its column) as permanent: the
next attempt sends the same value, after repeating all the work before it. A
3.7 GB join was made three times to fail on one 32-bit size column.

**A failure is announced once, by the queue, when no retry follows.** A
handler never writes `failed` or emits `session.failed` itself: it raises, and
`_execute_job` decides the retry first. `auto_crop` only retires its running
step and leaves the session and its one notification to `_fail_session`.
`export_clips` reports on its own record, so its final failure (a
non-retryable error, the last attempt, or attempts exhausted at claim) runs
`JobTaskSpec.on_final_failure` — `ClipService.fail_export`, which ends a
still-live `clipExport` as `failed` (`fail_clip_export` in
[domain/session_lifecycle.py](fastapi_backend/app/domain/session_lifecycle.py))
and emits "Clip export failed" once. Both handlers used to fail and notify on
every attempt before re-raising, so an attempt the next one recovered went out
to the feed and every webhook as `session.failed`, and one real failure went
out once per attempt. A cancelled export ends its record through `abandon`
with the task's own `cancelled_message` ("Export was cancelled."), and nothing
is announced; it used to stay `running`, leaving "Exporting 1/3…" up and the
video unpurgeable. Both are handed the ending job's id and leave alone a record
attached to another job: once the old job is terminal the session is
unoccupied, so a newer export may already have written its plan before the old
job's cancel or final failure is recorded.
`reconcile_orphaned_exports()` (beside the media one) ends a live record whose
session has no queued or running `export_clips` row, as the job it names ended:
a failure is announced there if it never was, a cancel is not.

**`GET /api/jobs` with no `sessionId` is keyset-paginated**, the same
`limit`/`cursor` in, `nextCursor` back contract as `GET /api/sessions`
(`JobQueueService.list_jobs_page`, `JobRepository.read_page`) — the codec is
shared with the session index (`app/core/pagination_cursor.py`), but the sort
key is compared as the TEXT it is stored as rather than parsed into a
`datetime`, matching this table's own string-ordered timestamps. A single
session's jobs (`?sessionId=`) stay unbounded through `list_for_session` — a
handful of retries, never worth paging.

Jobs carry a `payload_json` and get retries with equal-jitter exponential
backoff, interrupted-job requeue on restart, and Hatchet-side retry accounting.
Any long multi-step operation belongs here rather than in a request handler —
and none runs anywhere else. `POST /sessions/{id}/process`, `/auto-crop` and
`/clips/{clipId}/assess` all answer **202** with the session already `queued`
and the job; `SessionMaintenanceService.start_processing` / `start_auto_crop`
/ `rerun_session` share one `_queue_job` (status → queued, enqueue, attach the
job record through `update`). A handler that awaited the pipeline held the
connection for as long as transcription took, and a restart mid-way left the
session `processing` with no job row for recovery to find.

**A run that ends closes its attempt row, a restart included.** `job_attempts`
holds one row per claim, closed by whatever ends that run: a finish, a retried
failure, a fenced requeue, Hatchet's retry preparation and the startup requeue
(`recover_interrupted_jobs`). Recovery runs only where no run can be alive (API
role, `local` backend, before dispatch), so it closes *every* open attempt as
`interrupted` in the transaction that requeues the jobs — including any an
older build's restart left open. It used to requeue the job and leave the
killed run's attempt `running` for ever, beside the next claim's.

**Re-score is the cheap redo; Re-run is the expensive one.** A rubric edit or a
different scoring model changes what the scorers say about a transcript that is
still good, so `POST /sessions/{id}/rescore` `{branches: ["content",
"communication"]}` (`SessionMaintenanceService.rescore_session`, `ScoringBranch`)
removes just those branches' sheets (content: `scores` + `scores/panel/<id>/`;
communication: `communicationScores`; each with its checkpoint sidecar, at the
recorded *and* the conventional path, since the pipeline adopts an unrecorded
sheet), drops the assessment rows, pops the branches' and the persistence step
from `pipeline.steps`, and queues `process_session` with `{rescore: true,
branches}`. The pipeline's cached-transcript path then reuses the transcript, the
audio, the audio-professionalism sheet (not a branch: it depends only on audio +
transcript) and any branch not chosen, regenerating only what is missing. It is
admitted like a re-run, through the same `_ready_to_start` / `_admit` (a purged source video does not refuse it: `needs_video=False`, the transcript is what counts) — eligibility (409: in flight, a long recording, no
transcript on disk; 422: no branch) is re-checked inside the admission mutator on
the fresh row, so racing requests admit one — except that the assessment rows go
*before* the files, and the file deletion is verified: a sheet (or checkpoint, or panel directory) that survives it would be adopted by output discovery and quietly re-record the old marks, so the session is released as `failed` with a retryable 500 instead of being queued.
`POST /sessions/{id}/clips/rescore` `{branches, clipIds?}` does the same for each
clip child of a long recording as one budget charge (given back when every clip was refused, like `/clips/assess`), answering per clip in
`results[]` (`{clipId, sessionId, ok, code, error?, statusCode?, job?}`, `code` a `RescoreCode`: the browser summarises by it, never by the message); a child in
flight or without a transcript is reported, not failed. The browser side is
[lib/rescoreAction.js](src/lib/rescoreAction.js) + `components/RescoreDialog.jsx`,
offered on the session card (beside Open), in the workspace header and on the
Clip Assessments card.

**A re-score marks against the inputs as they are now, for the branches it
redoes.** The admission write that queues it also refreshes what those
branches are marked against. A clip child takes its recording's current case
study (content) and communication rubric choice (communication) —
`case_study_for_child` / `communication_rubric_for_child`, the copy
`_resume_clip_child` takes when a clip is re-assessed — whichever door re-scored
it: `/clips/rescore`, its own `/rescore`, or a bulk re-score; a Re-run of a
clip child refreshes both. A branch that was not selected but has no sheet (its
run failed) is marked by the same run, so its input is refreshed too. A kept
sheet keeps the input it was marked against, and a recording deleted meanwhile leaves the child's copy alone. The
communication pin cannot be changed once communication marks exist (see
**Communication rubric versions**), so the request takes an optional
`communicationRubricVersionId`, only with the communication branch (otherwise
400 at the schema, 422 at the service): the session — or every clip child of a
`/clips/rescore`, or every session of a bulk re-score — is re-pinned to it in
the same write, with `changedAt`; an unknown version is a 404 before anything
is admitted (a clip batch resolves it once). Without it a standalone session
keeps its pin. The dialog offers the version as a dropdown (the shared
`CommunicationRubricVersionSelect`, whose first option, `rescoreRubricKeepLabel`,
sends none) while Communication is ticked, and its note says what the marks
are redone against rather than promising "the current rubric".

**A session in flight must always have a job row that can move it.** Two
guarantees keep that true across restarts:

* `JobRepository.claim_queued` returns a `JobClaim` verdict —
  `claimed` / `not_queued` / `exhausted` — instead of `job | None`. A row
  recovered at boot with its attempts already at `maxAttempts` is `exhausted`:
  the repository marks the job failed **and** the executor fails the session
  (`_fail_session`, when the task type owns status). Returning `None` there
  used to read as "someone else has it", and the session stayed `processing`
  forever — un-openable, `/rerun` refused it as in-flight, only Delete worked.
* `JobQueueService.reconcile_orphans()` settles what no job will move any
  more. A job's end is two writes, its row and then the session, so a database
  error between them used to leave the session `processing` until a restart.
  It runs at startup, after `recover_interrupted_jobs` (so requeued rows count)
  and before dispatch, and from the reaper loop after every reap:
  any session in `JOB_DRIVEN_STATUSES` (`queued`, `processing`) with no
  queued or running job of a task type that owns session status takes the
  outcome of the job `session.job` names (cancelled with its reason and
  unannounced, or failed with its error and announced once). With no such job
  it is failed with "interrupted by a server restart" at startup and "stopped
  before it finished" in the loop. A side task (`prepare_media`, `export_clips`) never moves
  `status`, and a job still `waiting_for_upload` is never dispatched, so
  neither keeps a session in flight.
  It reads the sessions before the job rows: upload recovery resumes an
  interrupted assembly beside it, and the assembly's commit queues the run's
  job in the same transaction that moves the session to `queued`, so a session
  the sweep sees in flight has its job in the read that follows.
  The startup sweep runs only in the process that owns recovery (API, local
  backend), because it has no age limit. The loop's sweep runs wherever jobs
  do, Hatchet workers included: it judges only a session that neither the
  session row nor its jobs' rows were written for
  `JOB_STALE_RUNNING_TIMEOUT_SECONDS` (an admission writes `queued` before its
  job exists), and writes only over the exact version it judged, so a run
  admitted meanwhile is never failed and two workers settle and announce once.
  `mark_session_failed` announces only a failure it could write; the sweep
  announces the rest. The list projection carries `error` so the card shows the
  reason, and a failed session's card offers **Re-run**
  (`POST /sessions/{id}/rerun`) right there.
* A cancel ends the run it cancels. `JobQueueService.cancel` marks the row
  `cancelled`, and for a task that owns session status `_sync_session_job`
  moves a session still `queued`/`processing` to `cancelled` with the cancel
  reason as its `error` (`cancel_session` in
  [domain/session_lifecycle.py](fastapi_backend/app/domain/session_lifecycle.py)).
  A session another actor already settled — an aborted upload's `cancelled`,
  an expired upload's `failed`, a run that completed first — keeps its
  outcome. A cancelled job the session no longer points at (a newer run was
  admitted since) is not mirrored at all: it neither displaces the newer
  job's record nor ends that run. A cancel is not a failure: no `session.failed` notification, and
  the session is re-runnable at once. It used to mirror only `running` and
  `queued`, so a cancelled job left its session in flight until a restart.
* Admission is one `SessionService.update` mutator (`SessionMaintenanceService
  ._admit`): it refuses with 409 if the *freshly read* status is in flight,
  else sets `queued` (plus a re-run's reset) in the same write, so two
  concurrent starts admit exactly one. A re-run is admitted *before* its
  destructive cleanup, so a losing request cannot delete the winner's
  outputs. Anything that fails after admission and before a job exists — the
  enqueue itself, a re-run's assessment-row delete — releases the admission
  (`_release_admission`: `queued` → `failed`, guarded on it still being
  `queued`), so the session is re-runnable at once instead of waiting for the
  orphan sweep. Admission also clears `session.job` until the new job is
  attached, so the sweep never settles a run by the outcome of the one before.

**A job that rewrites a session occupies it, whatever `status` says.**
`process_session`, `auto_crop` and `export_clips` each rewrite the session
(outputs, clip list, `clipExport`), and `export_clips` never moves
`session.status`, so admission also asks the job rows:
`JobQueueService.ensure_session_unoccupied` answers 409 while one of them is
queued or running (`JobTaskSpec.occupies_session`). `prepare_media` occupies
nothing and runs beside all three, and a Re-run keeps
`output/playback/<id>/` with the source video it was made from. Every door
asks: start, auto-crop, Re-run, Export clips, recrop, and
`POST /api/jobs/{id}/rerun` (inside the repository's requeue transaction);
`enqueue` asks again under its lock. The writes that start each kind re-check
the other kind's claim, so a race admits one: `_admit` refuses when
`clipExport` moved since the check (an export writes its plan before its job
exists) and an export's plan write refuses an in-flight `status`. A Re-run
used to be admitted under a running export; it reset `clipExport` to null
and the export crashed on its next checkpoint.

**The GPU is leased, the queue is not enough.** `JOB_WORKER_CONCURRENCY` bounds
jobs, which are mostly network-bound and cheap to overlap. The one step that is
not is the accelerator: transcription (any engine, fallback included) and
person detection each load a model into the same card. `ResourceLease`
([core/resources.py](fastapi_backend/app/core/resources.py)) is an
`asyncio.Semaphore(GPU_SLOTS)` held only around those steps —
`TranscriptionRouter.transcribe` and
`MediaPipeline.detect_person_clip_ranges_with_python` — so a second job waits
its turn instead of dying of CUDA OOM, which the pipeline would otherwise read
as a permanent `TranscriptionResourceError`. Scoring keeps overlapping. The
lease is per process; a Hatchet deployment bounds the machine through the
worker's `slots`.

---

## Per-session SSE

`EventService` fans a run's own events — log lines, step progress, milestones —
out to clients connected to `GET /api/sessions/{id}/events`. It is **off by
default** (`SESSION_SSE_ENABLED=false`): the browser drives live state from the
change feed instead, and the per-session stream can only carry what the process
holding the connection published, so a Hatchet worker's output never reaches it.

Off must therefore cost nothing, and that is not the same as `publish`
returning early. `CommandRunner` drains a subprocess's stdout and stderr on
their own threads, so every line handed to an `on_output` callback pays an
`asyncio.run_coroutine_threadsafe` hop into the event loop — thousands of them
per WhisperX or scorer run — just to reach that early return. Producers ask
`EventService.log_sink(session_id, source)` for the callback and it answers
`None` when the stream is disabled, which `CommandRunner` reads as "no
callback" and skips the hand-off entirely. The WhisperX log heartbeat is not
started for the same reason.

`log_sink` is only for handlers that *just* log. A handler that also parses
progress — `MediaPipeline._build_whisperx_output_handler`, `SubprocessEngine`'s,
the person detector's `stream_progress` — stays installed whatever SSE is
doing, because `on_progress` drives the session card's gauge; those guard their
own publish calls, which `publish` no-ops anyway.

**Callbacks are observers.** `CommandRunner` catches an `Exception` raised by an
`on_output` callback (a 409 from a session write, say), logs the first few and a
suppressed-count summary, and carries on: the subprocess's exit status alone
decides the result, so a finished multi-hour run is never failed by its
progress reporting. Cancellation still propagates.

---

## Webhooks

The per-session SSE stream and the change feed are for *this deployment's own*
browser tabs. A third party that wants to know when a session finishes —
a departmental system, a script — cannot poll `/api/sessions` forever or hold
a stream open, so `POST /api/admin/webhooks` registers an outbound HTTP
endpoint instead: [webhook_dispatcher.py](fastapi_backend/app/services/webhook_dispatcher.py)
POSTs a signed JSON body to it whenever `NotificationService` records one of
`SUBSCRIBABLE_EVENT_TYPES` (`scoring.completed`, `split.ready`, `clips.ready`,
`session.failed`, `media.ready`, `media.failed` — [domain/notifications.py](fastapi_backend/app/domain/notifications.py)).
The whole `/api/admin/webhooks` router is admin-only, reads included — unlike
corpora or the rubric, nothing here is a marker's input to a run, and a
subscription's URL and secret are only the operator's to see.

**The signature is over the timestamp and the body, not the body alone.**
`build_signature` / `verify_signature` in
[webhook_dispatcher.py](fastapi_backend/app/services/webhook_dispatcher.py)
sign `"{timestamp}.{body}"` with HMAC-SHA256 (`X-OSCE-Signature: t=...,v1=...`), so
a receiver can reject anything older than its tolerance and a captured
delivery cannot be replayed forever the way signing the body alone would allow.
`verify_signature` is shipped so the documented algorithm and the one that
actually runs cannot drift apart — the unit tests exercise real deliveries
with it. Retries reuse `job_queue_service.compute_retry_backoff_seconds`
rather than a fourth backoff implementation (see **Three backoff
implementations** in the LLM Provider Layer section) — one equal-jitter curve,
one place a redeployed schedule is tuned. Each retry re-reads the
subscription first: a rotated secret or a moved URL applies to it, and a
subscription deleted, switched off or no longer listening for that event ends
the delivery (the Test button is retried whatever event types are ticked).

**The secret is stored in plaintext, deliberately.** It is not a credential
*for* this system — it is the shared key the subscriber uses to verify our
signature, and every delivery must be re-signed with it, so it cannot be a
one-way hash the way a password is. It is never returned by the API after
creation; only a masked preview is.

**A registered URL is a request-forgery surface, guarded once.**
[core/webhook_url.py](fastapi_backend/app/core/webhook_url.py) resolves the
host and refuses anything outside the public unicast range (loopback,
link-local, the cloud metadata address, carrier-grade NAT) before a subscription is accepted
and again before *every* delivery attempt, not just once before a delivery's
retry loop (DNS can change between the two, and a retry's backoff is real
wall-clock time for a hostname to rebind — `WebhookDispatcher.deliver`),
because the server making that POST holds this deployment's own trust. This
narrows the DNS-rebinding gap the module's own docstring names — resolution
here and the one httpx does to actually connect are still two separate
lookups, and fully closing that means pinning the resolved address into the
connection, judged out of proportion for a single-operator deployment — from
"one validation, many deliveries" to "one validation per delivery". An
operator who needs to reach an internal endpoint on purpose sets
`WEBHOOK_ALLOW_PRIVATE_URLS=true`.

**The lookup never runs on the event loop.** `getaddrinfo` blocks for as long
as the system resolver takes, so [core/network_guard.py](fastapi_backend/app/core/network_guard.py)'s
`resolve_hostname` is a coroutine that runs it on a worker thread, and
`validate_webhook_url` and `validate_provider_endpoint` are awaited by every
caller: the webhook routes, each delivery attempt, `CustomProviderService.save`.
Inline, one slow DNS server froze HTTP, the change feed and job heartbeats for
the whole process, the failure Step 3's post-processing was moved off the loop
for. `GuardedTransport` alone resolves synchronously: it runs inside a
synchronous LLM request, in a scorer subprocess or under the settings Test
probe's `asyncio.to_thread`.

**Deliveries are logged, not audited.** `webhook_deliveries` is pruned to a
bounded number of rows per subscription — the log exists so an operator can
answer "did my endpoint get it, and what did it say", not to be a permanent
record. `webhook_subscriptions` keeps a denormalised summary of the latest
delivery (`last_delivery_at`, `last_status_code`, `last_error`,
`consecutive_failures`) so the management screen shows endpoint health without
joining the log.

---

## HTTP middleware stack

Four layers in [main.py](fastapi_backend/app/main.py), in registration order
(Starlette nests them so the one added *last* wraps the one added earlier,
running first on the way in and last on the way out):

1. `require_auth` — decides *who* may reach a route (`authorize_request`, see
   **Authentication and accounts** below).
2. `CORSMiddleware` — added after `require_auth` so it wraps it and answers a
   cross-origin preflight before `require_auth` ever sees it (see
   **One API client** / `test_cors_preflight.py`). `allow_credentials=False`
   is explicit: auth here is a bearer token the caller must already hold,
   never an ambient cookie, so `CORS_ALLOW_ORIGINS="*"` has nothing for a
   cross-origin page to ride.
3. `MaxBodySizeMiddleware` — added after CORS so it runs before both CORS and
   `require_auth`. Two checks: a declared `Content-Length` over the limit is
   refused before a byte is read, and `receive` is wrapped so the bytes
   actually arriving are counted — a chunked body (no `Content-Length` at
   all) or one that understates itself is refused with 413 the moment it
   passes the limit, instead of being buffered without bound. The limit is
   `MAX_REQUEST_BODY_MB` everywhere except the routes `main.py` names in the
   middleware's per-route table (`RouteBodyLimit`: method + path pattern +
   limit; a route missing from it gets the generic cap): `PUT
   /api/uploads/{id}/parts/{n}`, capped at `UPLOAD_PART_SIZE_MB` (and
   `put_part` still checks the bytes it stored), and `PUT
   /api/sessions/{id}/case-study` and the two rubric uploads, `POST
   /api/admin/communication-rubric` and its `/drafts`, capped at
   `MAX_PDF_UPLOAD_MB` plus a named multipart-envelope allowance (the service
   checks the file's own bytes). The overrun is raised as `RequestBodyTooLarge`, a
   `fastapi.HTTPException` subclass, because FastAPI turns any other
   exception raised while parsing a body into a 400; for the same reason
   `http_error` passes an `HTTPException` through unchanged rather than
   converting it to a 500. A pure ASGI middleware, not `BaseHTTPMiddleware`
   (see [core/body_limit.py](fastapi_backend/app/core/body_limit.py)), which
   would buffer the body itself.
4. `add_security_headers` — added last so it wraps everything above,
   applying [core/security_headers.py](fastapi_backend/app/core/security_headers.py)'s
   baseline headers (`X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`,
   `Referrer-Policy: strict-origin-when-cross-origin`, a same-origin
   `Content-Security-Policy`) to *every* response — a 401 from `require_auth`,
   a 413 from the body cap, a CORS preflight, all included, not only a route
   handler's own response. None of this replaces authentication or input
   validation; it is defense in depth against the class of bug that gets
   through anyway. The CSP opens only for a feature that is on: Google's
   sign-in and Picker origins with `GOOGLE_DRIVE_IMPORT_ENABLED`, and
   `https://storage.googleapis.com` in `connect-src` / `media-src` / `img-src`
   with `STORAGE_BACKEND=gcs` (the browser's resumable PUT, and the signed URLs
   it plays and shows posters from). `CONTENT_SECURITY_POLICY` overrides the
   default CSP wholesale; `Strict-Transport-Security` is separately opt-in (`ENABLE_HSTS`)
   because, unlike the other headers, it can brick a deployment that turns it
   on carelessly — see the `ENABLE_HSTS` row in **Key Environment Variables**.

`require_auth` trusts `request.client.host` — via `client_ip()` in
[api/dependencies.py](fastapi_backend/app/api/dependencies.py) — as the
*immediate TCP peer*, which a client cannot forge. That is only true because
`scripts/run_api.py` starts uvicorn with `proxy_headers=False`: uvicorn's own
`ProxyHeadersMiddleware` defaults to trusting loopback and rewriting the ASGI
scope's client address from `X-Forwarded-For` for any connection from
`127.0.0.1` — which, since `API_HOST` defaults to loopback and the documented
nginx-on-the-same-VM shape proxies through it too, is nearly every real
deployment. Left on, that rewrite happens *underneath and before* this app's
own `TRUSTED_PROXY_COUNT` / `TRUSTED_PROXY_IPS` model ever runs, silently
handing an unauthenticated caller on the loopback interface (an SSH local
port-forward, another process on the box) a fresh rate-limit identity on
every request by sending its own `X-Forwarded-For`. Disabled outright rather
than tuned via `forwarded_allow_ips`, so `client_ip()` stays the one place
that ever decides what a proxy is allowed to claim.

---

## Authentication and accounts

Design and the reasoning behind it: [docs/user-administration.md](docs/user-administration.md).

**Accounts are rows** (`users`), with two roles — `admin` is `marker` plus
everything under `/api/admin` (accounts, deployment settings and provider keys,
corpora, the communication rubric, webhooks, prompt versions, diagnostics) and
the right to change other people's sessions — and three statuses
(`invited`, `active`, `disabled`). The vocabulary is
[domain/users.py](fastapi_backend/app/domain/users.py) and is guarded by
`test_status_vocabulary.py` like every other status word. There is no
per-session **read** ownership: every marker still sees every session — but a
session, and the job or upload row a run of it produces, may only be
**changed** by whoever created it or by an admin. That one gate
([domain/access.py](fastapi_backend/app/domain/access.py):
`may_mutate` / `ensure_may_mutate`) is generic over anything carrying a
`createdBy` provenance snapshot rather than written once for sessions and
again for uploads, and is applied as a route dependency —
`require_session_owner`, `require_job_owner`, `require_upload_owner` in
[api/dependencies.py](fastapi_backend/app/api/dependencies.py) — on every
mutating route under `/api/sessions`, `/api/jobs` and `/api/uploads`, which
`tests/test_session_routes_are_guarded.py` enforces by walking the real
app's routes the way `test_admin_routes_are_guarded.py` does for
`require_admin`. A record with no provenance snapshot (written before
accounts existed, or by the job queue's own internal writes) has no owner to
defer to and stays mutable by anyone, deliberately — a migrated deployment's
old data must never lock everyone out.

**An orphaned job — one whose session is gone — is not treated the same as a
legacy record with no provenance.** `require_job_owner` looks up the job's
session to defer to `ensure_may_mutate`; if that session has been deleted out
from under it (a race with deletion, or a row a caller left behind with no
session ever created), there is no provenance left to check, but this is not
the "nothing to defer to, so leave it mutable" case above — the session, had
it survived, may well have had an owner. Only an admin may act on an orphaned
job in that case, rather than falling open to any signed-in marker.

**`GET /api/uploads/{id}` is owner-gated like its siblings**, unlike
`GET /api/sessions/{id}` — there is no "every marker sees every upload"
policy the way there is for sessions, so its transfer progress, file names
and sizes follow the same rule as every other route under `/api/uploads`
rather than the session-read exception.

**The first administrator is seeded at startup, API role only**
(`UserAdminService.ensure_bootstrap_admin`). An empty table is filled from the
legacy `storage/auth/credentials.json` when one exists — same username, same
bcrypt hash, so an upgraded deployment keeps its password — else from
`DEFAULT_ADMIN_USERNAME` / `DEFAULT_ADMIN_PASSWORD` (`DEFAULT_ADMIN_EMAIL`
optional). Once any account exists it does nothing; a deleted bootstrap account
does not come back.

**A bearer token names an account and a version.** `POST /api/auth/login`
(username *or* email; rate-limited 10 req/60 s per IP; every refusal costs one
bcrypt verify and reads the same, so the endpoint cannot enumerate accounts)
answers with `{token, expiresAt, userId, username, role, displayName, email}`.
The signed payload carries `sub`, `role` and `tokenVersion`. Verification
(`AuthService.verify_token`, now async) checks the signature and expiry, then
the account row — present, `active`, and on that `token_version` — through
`UserDirectory`, a `SnapshotCache` over `users` evicted by the change feed
(`users` is in `TRACKED_TABLES`; revision `0008` installs the trigger). The
role handed to the request is the *row's*. Consequences:

* disabling an account, deleting it, resetting or changing its password bumps
  `token_version`, so every token it holds is refused on the next request in
  every API process — no waiting for the 8-hour expiry, no shared revocation store;
* a role change applies on the next request without a new sign-in (the browser
  re-reads `/api/auth/me` on load to catch up its header);
* warm on PostgreSQL, the row check costs no query; on SQLite one
  `table_versions` read. `GET /api/health/ready` reports it as `caches.userDirectory`;
* a token from before this change carries no `sub` and is refused — everyone
  signs in once after the upgrade.

Short-lived **stream tickets** (`GET /api/auth/stream-ticket`) for SSE and
`<video>` URLs carry the same claims and die with the account — and with the
bearer token that minted them: a ticket records that token's id as
`parentTokenId`, and verification refuses it once that id is revoked, so a
copied `?ticket=` URL stops working at logout rather than at its own expiry
(a ticket minted before this carries no parent and lives out its TTL). A stream
already open is re-checked the same way before every frame it sends, the
keepalives of `/api/events` included (`AuthService.guard_stream`), and ends on a logout, a suspension, a delete, a
password change, or when the bearer token behind it expires. The ticket carries
that expiry too (`parentExpiresAt`), because a revocation is kept only until
then; the ticket's own expiry does not end a stream. The browser shows the
sign-in screen when its stream ended that way. During a database outage the
caches answer with what they last read, so events are still sent; only when a
cache must be rebuilt and cannot be are they held back, in the stream's bounded
queue (256 on `/api/events`, `SSE_CLIENT_QUEUE_MAXSIZE` on the per-session
stream). The per-session stream has no keepalive of its own, so a quiet one
ends at its next event. A ticket is minted only on the token version its bearer
was verified on, so a change landing in between leaves no ticket behind. `POST
/api/auth/logout` revokes one token by writing its id to `revoked_tokens`
(`token_revocation_repository.py`) — durable and cross-process, the same
`SnapshotCache`-over-a-change-tracked-table shape `UserDirectory` uses over
`users`, so a restart or a second API process honours the logout immediately
rather than only the process that handled the request remembering it; `POST
/api/auth/password` changes the caller's own password, ends every *other*
session, and answers with a fresh token so the tab stays in. Its current
password is a guess like any at the sign-in form, so it is throttled at the
login limits, but counted per **bearer token** (account + `tokenId`) in a
budget of its own (`password_change_rate_limiter`): a stolen token works from
any address, so a per-IP count would give its holder one budget per address
and spend the sign-in budget of everyone behind it; and a per-account count
would let that holder keep the owner's own session throttled, when changing
the password is how the owner ends the stolen token. Another token takes the
password to mint.

**Authorization is a router-level dependency.** `require_admin`
([api/dependencies.py](fastapi_backend/app/api/dependencies.py)) is declared on
every router under `/api/admin` (users, settings, corpora, the communication
rubric, webhooks, prompt versions, health diagnostics) as
`APIRouter(prefix="/admin/…", dependencies=[Depends(require_admin)])`, so a route
added there is protected by construction; `tests/test_admin_routes_are_guarded.py`
walks the real app and fails if any `/api/admin/*` path lacks it. 401 with no
session, 403 for a marker. Outside `/api/admin` the role decides three things: an
admin passes the owner gate on sessions, jobs and uploads, may act on an orphaned
job, and is the only one to whom `GET /api/settings/llm-providers` returns a
custom provider's extra headers, query and body.

**Invitations and password resets are emailed capabilities.**

```
admin   POST /api/admin/users {email, role, displayName}
        -> users row (invited, no password) + user_action_tokens row (purpose=invite, 72 h)
        -> email with  {APP_PUBLIC_URL}/#/accept-invite/<token>
        -> 201 {user, mailSent, mailError, inviteLink?}
invitee POST /api/auth/invitations/describe {token}   -> {valid, reason, email, displayName, expiresAt}
        POST /api/auth/invitations/accept   {token, password, displayName?}  -> account active; sign in next
anyone  POST /api/auth/password-reset/request {identifier}   -> always {ok: true}
        POST /api/auth/password-reset/describe {token} / POST …/confirm {token, password}
```

The token is 256 bits from a CSPRNG, stored as a **SHA-256** (never the token),
**single-use by an atomic conditional update** (`UserRepository.consume_token`),
**voided by a resend**, expired after `INVITE_TOKEN_TTL_HOURS` /
`PASSWORD_RESET_TOKEN_TTL_MINUTES`, and judged against the account's state too
(an invitation cannot activate an account disabled meanwhile). It rides in the
URL fragment, which browsers never send to the server, and the screen posts it
in the JSON body — never the path, which uvicorn's access log and any reverse
proxy's write verbatim. `RedactStreamTicketFilter`
([core/logging_utils.py](fastapi_backend/app/core/logging_utils.py),
`redact_credentials`) still redacts a segment after `/invitations/` or
`/password-reset/`, doubled slashes included (an old bundle, a hand-written request), as it does a
`?ticket=`. **A change to the account's access voids its links**: every write
that bumps `token_version` (activation, a password change or reset, a
suspension) also marks the account's unused action tokens used, in the same
transaction (`UserRepository.update`), so a reset link in a mailbox an attacker
reads cannot undo the remedy that ended their sessions. The password policy
(≥ 10 chars, ≤ 72 bytes — bcrypt's limit — not the account's own identifier) is
checked *before* the token is consumed, so a weak first attempt does not burn
the link. The public endpoints are open path by path (`OPEN_ACTION_TOKEN_PATHS` in
`api/dependencies.py`; never a prefix, which would open any route added under
it) and throttled per IP by `token_rate_limiter`. Every rule — last active admin cannot be demoted,
disabled or deleted (checked first, so a sole admin hears "promote someone
first"); nobody disables, deletes or demotes *themselves*; an invited account
is re-invited, not enabled — lives in
[user_admin_service.py](fastapi_backend/app/services/user_admin_service.py) and
the routes only translate. The last-admin rule is about the whole set, so it is
judged on a count taken inside the write's own transaction, with the active
admins locked (`UserRepository.active_admins_locked`: `FOR NO KEY UPDATE` in id
order on PostgreSQL, the `BEGIN IMMEDIATE` write lock on SQLite). Two admins
removing each other at once queue there, and the second is refused. Accepting an
invitation, a reset and an own password change hash first, then judge the link
and the account again and write inside that same lock, so an account disabled or
deleted while bcrypt ran stays that way. An invitation or reset link is judged
and recorded inside it too (`_record_link`; the email goes out after), so none
is recorded just after the suspension that should have voided it.

**Account mail never holds a response up.** The reset email and the "password
changed" notice go out from tracked background tasks
(`UserAdminService.drain()` on shutdown), so a slow relay neither stalls the
fresh token a password change returns nor lets a reset request's timing reveal
whether an account exists. `POST /api/auth/password-reset/request` goes further:
it answers first and looks the identifier up in a Starlette background task, so
no work that depends on the identifier (lookup, token, email) runs before the
answer is sent. A reset request for an invited account does nothing
(it must not void the invitation). `DEFAULT_ADMIN_PASSWORD` is held to the
password policy plus a placeholder check (`bootstrap_password_problems`) when a
bootstrap actually happens: `ENVIRONMENT=production` refuses to start,
otherwise a warning.

**Mail is a backend behind a Protocol** ([app/mail/](fastapi_backend/app/mail/)):
`smtp` (aiosmtplib; `SMTP_HOST`, `EMAIL_FROM` required — the factory refuses to
boot without them, like GCS without a bucket) or `console` (the default: the
message goes to the server log). A failed delivery never rolls the account
back: the response says `mailSent: false` with the relay's wording and the
screen offers Resend. With the console backend the response also carries the
raw link (`inviteLink` / `resetLink`) for the admin to copy — nothing can
deliver it otherwise; `INVITE_LINK_VISIBLE_TO_ADMIN` overrides. `create_container`
takes a `mailer=` override, which is how `tests/fixtures/mail.py`'s
`RecordingEmailSender` lets a test follow the link an email carried.

---

## Two-tier settings

`app_settings` (`AppSettingRecord`) stays the one deployment-wide document —
the provider catalogue and its keys, the corpus, the rubric, and the admin's
own defaults for everything else. Eight of its keys may additionally be
personalised per account: which transcription engine a marker's own runs use,
how they mark content (single model or panel, and which), whether the
transcript preprocessing pass runs before scoring, and how the screens show a
score — `scoreDisplay`, `percent` (default) or `raw`
(`app.domain.enums.ScoreDisplay`; see **Score display** below)
(`app.domain.settings_scope.USER_SCOPED_KEYS`). `user_settings`
(`UserSettingRecord`) holds each account's overrides of exactly those eight,
one JSON document per user, mirroring how `app_settings` itself is stored.

[services/preferences_service.py](fastapi_backend/app/services/preferences_service.py)
is where the two meet. Every accessor the pipeline reads
(`transcription_selection`, `llm_routing_selection`, `marking_selection`,
`llm_preprocess_enabled`) takes the *session owner's* user id — `None` for the
deployment default alone, the prefetch task's and any other system caller's
case — and answers with the deployment document, that account's user-scoped
overrides layered on top. A stray deployment-scoped key in the overrides
table (the write path rejects one before it can be stored) is ignored again
here, so a bug on the write side still cannot let a marker's row reach past
what they are allowed to change. `is_user_scoped` is fail-safe the other
direction too: a setting added later and not named in `USER_SCOPED_KEYS` is
deployment-scoped by default, an admin's to set, rather than silently
becoming everyone's to personalise.

Reading is live, the same contract `AppSettingsRepository` already holds for
the deployment document: a preference saved in the settings screen applies to
that account's next run in every process, with no restart, because both
repositories are cached `SnapshotCache` snapshots kept fresh by the change
feed (see **Caching the scoring hot path**) — the merge itself costs nothing
beyond what resolving the deployment document already cost.

### Engine options a marker may not set

`transcriptionEngineOptions` is user-scoped as a key, but not every parameter
inside it is. `ParameterSpec.deployment_scoped` (published as `deploymentScoped`
on `GET /api/settings/transcription-engines`) marks the ones that decide what
the *server* loads or runs: WhisperX `model` and `audioFilters`, Cohere `model`
(a HuggingFace repo or local path), and the ffmpeg filter chain. One rule, in
`app/pipeline/transcription/registry.py` (`deployment_scoped_options`,
`strip_deployment_scoped`), is applied twice: `_reject_deployment_scoped` 403s a
personal PUT/PATCH that names one (same error shape as a whole deployment key),
and `PreferencesService.effective_for` drops them from a stored row when
layering — so a row written before the rule keeps nothing. Engine options are
layered per engine and per parameter, so a marker tuning `batchSize` no longer
discards the administrator's `model`. An administrator sets them through
`PATCH /api/admin/settings`; the settings card renders them read-only ("Set by
an administrator") for everyone else.

Separately, for everyone, `audioFilters` must be a plain comma-separated chain of
allow-listed audio filters ([pipeline/audio_filters.py](fastapi_backend/app/pipeline/audio_filters.py):
no `;`, `[ ]`, quotes, or `movie` / `amovie` / `ladspa`), checked by
`ParameterSpec.check` at the `validate_options` boundary — a stored invalid
value degrades to the defaults like any other invalid option. `WHISPERX_AUDIO_FILTERS`
is checked at startup and warned about.

### Score display

`scoreDisplay` is the one user-scoped key the pipeline never reads: it only
decides whether a score label shows `82%` or `9 / 11`. Nothing stored about a
session changes with it — a score is always `total / max`, and every
percentage in the app is derived at read time, so the two readings can never
disagree. [lib/scoreDisplay.js](src/lib/scoreDisplay.js) holds the rules
(`formatScore`, `formatAggregate`, `sharedMaximum`) and a
`useSyncExternalStore`-shaped store; [lib/useScoreDisplay.js](src/lib/useScoreDisplay.js)
is the module singleton every score view subscribes to (Analytics, the
workspace's Content and Communication tabs, the cohort chart). `AppShell`
hydrates it from `GET /api/settings` once per token and resets it on sign-out;
the Settings card (`SettingsPage.jsx`, "Score display") PATCHes the key and
writes the saved value into the same store, so an open Analytics tab follows
the toggle at once.

Two places keep a percentage under the raw preference, and say so: a
distribution histogram (bucketed by share of the maximum by construction),
and a mean/median over rows whose maxima differ (`sharedMaximum` answers
`null`; scaling a mean of percentages back to points needs one maximum).
The CSV score sheet is unaffected — it writes raw numbers regardless.

---

## Frontend Architecture

Two components, split along what a first paint needs.
[OSCEAiMarkerMockup.jsx](src/OSCEAiMarkerMockup.jsx) is the dashboard — upload
form, session index, and the session state everything else reads — rendered by
[AppShell.jsx](src/AppShell.jsx).
[workspace/SessionWorkspace.jsx](src/workspace/SessionWorkspace.jsx) is the
opened-session view, and loads as its own chunk.

**Hash routing** — no react-router:
- Routes: `#/` (dashboard), `#/session/<id>` (workspace), `#/rubric`, `#/analytics`,
  `#/settings`, `#/users` (administrators — `ADMIN_VIEWS`; `AppShell` bounces anyone
  else to the dashboard and the API 403s regardless), `#/account`; and three
  **pre-login** routes an emailed link opens (`PUBLIC_VIEWS`, rendered for everyone,
  signed in or not): `#/accept-invite/<token>`, `#/forgot-password`,
  `#/reset-password/<token>`. `parseRoute` returns `{view, sessionId, token}`.
- `useHashRoute` hook syncs React state <-> URL. Back/forward and deep-links work.
- The identity (`userId, username, role, displayName, email`) is stored beside
  the token by `auth.js`; `AppShell` re-reads `/api/auth/me` once per token so a
  role changed by an administrator reaches the header on the next load. The
  dashboard's only role logic is `lib/authz.js`: a marker's corpora dialog is
  read-only (`CorporaManager readOnly`), and `AppShell` passes `onOpenUsers` only for an admin.
- Every pre-login screen composes `components/AuthShell.jsx` — the dark frame
  the login screen always had, extracted so four screens share one.

**Code splitting.** The login screen and the dashboard are what a first paint
has to contain; Settings, Analytics, the Communication Rubric, Users and Account
are whole pages reached by a deliberate click — and the three pre-login screens
by a link in an email — so `AppShell` loads each as its own chunk through
[lib/lazyRoute.jsx](src/lib/lazyRoute.jsx). Three things that module adds over a
bare `React.lazy`, because a deployed app needs all three:

- **Preloading.** The loader is memoised and exposed as `.preload()`; the
  dashboard's nav buttons call it on hover and focus (`onPreloadRoute`), so the
  chunk is normally parsed before the click lands and the split is invisible.
- **A fallback in the page's own shape.** Each split point passes a skeleton
  from [components/skeletons.jsx](src/components/skeletons.jsx) — the page's
  header for real, its content as placeholders in the outline the data will
  take — and the page renders the *same* skeleton until its first response, so
  chunk-load and data-load read as one wait rather than a spinner followed by
  a second "Loading…". `RouteFallback` survives only as `LazyBoundary`'s last
  resort. See **Skeletons** below.
- **A chunk error boundary.** A lazy import *rejects* when a browser holding an
  old `index.html` asks for a chunk this deploy no longer has. Without a
  boundary that unmounts the tree and the user sees white. `LazyBoundary`
  pairs the Suspense with it and offers the reload that actually fixes it.

Vendor code is split from application code in
[vite.config.js](vite.config.js) (Rolldown's `codeSplitting.groups`; Vite 8): React, framer-motion and the
icon set are their own chunks, so shipping a UI fix does not invalidate the
dependencies a returning browser already holds. `npm run build` lists every
chunk with its size.

**The session workspace is the fourth lazy route, and it is the one that pays.**
The same criterion applies to it as to the other three, only more strongly: a
session *in flight is not enterable at all*, so reaching the workspace is always
a deliberate second click on a terminal session. Everything only it can show —
the player, the crop timeline, the four result tabs, the clip-assessment list,
`LongVideoSummaryCharts`, `PanelMarkingSummary` — now lives under
[src/workspace/](src/workspace/) and loads with it, out of the entry chunk.
**That split is a load-time win, not a maintainability one** — line count and
cyclomatic complexity are different axes, and only one moved:
`OSCEAiMarkerMockup` and `SessionWorkspace` are still the two most complex
functions in `src/` by a wide margin, as
`npx eslint --rule '{"complexity": ["warn", 50]}' src` shows. Splitting either
further is a real, separately-scoped refactor (extracting hooks and
sub-components without changing the upload/session-state behaviour they
share), not something to fold into an unrelated change — flagged here so it
is a deliberate choice, not a forgotten one.

Sizes, line counts and complexities are not written down in this file: each is
owned by the code, and every one once recorded here went stale.
`npm run build`, `wc -l` and the eslint `complexity` rule measure them on
demand; `test/docMetrics.test.mjs` refuses a measured number in CLAUDE.md or
`docs/`.

**The extraction plan, scoped but not yet started** (2026-09-19 architecture
audit). Most of `OSCEAiMarkerMockup.jsx`'s state — its `useState` and
`useRef` cells and the effects over them — sorts into six mostly-independent
clusters by what they're read/written for — a custom-hooks pass (state +
effects move to `src/hooks/*.js`, JSX and render structure untouched) can
pull each out without the render-structure risk a full component split would
carry:

| Hook | Owns |
|---|---|
| `useUploadForm` | The new-session form before a file is sent: the chosen files, the workflow and segmentation options (preset, custom occupancy, region focus), the corpus, the session name, single vs. batch mode, the confirm-start dialog and why Start is blocked |
| `useSessionIndex` | The dashboard list: fetch, paging, filter, coalesced refresh, row selection, and each row's own action in flight (rename, delete, re-run, re-score, start, watch) |
| `useUploadTransfer` | An in-flight upload's own phase/overlay, independent of `uploadTracker` itself: whether one is running, the overlay's dismissal, its session id, elapsed time |
| `useOpenSession` | Loading/closing the workspace payload for one session: the document, its transcript and score sheets, the workspace placeholder, a clip child's parent snapshot, error and notice |
| `useManualTimelineEditor` | The crop timeline's own draft/drag state (stays owned by the dashboard per the rule below, just moved): separators, labels, kinds, the drag, the context menu, the player's position and duration, recrop and playable-copy requests, and the timeline/video refs |
| `useClipAssessments` | Clip list derivations + per-clip run/export state: run rows, the selection, cohort summaries, the export watch, and the `videoClips` / `clipAssessmentIndex` / `selectedClip` memos |

Two rules carry over unchanged from the workspace split, because the same
reasons apply: **the dashboard still owns session state** — nothing above
moves ownership to a child component, only out of the component function and
into a hook the component calls, so the write-then-refetch contract in
"Session write contract" is untouched — and each hook is a plain function of
its inputs/outputs (return a bundle, the way `manualTimeline` and
`clipSplitterSharedProps` already travel as bundles today), so
`test/bundleSplit.test.mjs`-style structural tests can pin what each hook is
and is not allowed to import. Expect the component's complexity to fall by
roughly what each table row's effects/handlers account for, not to zero — the
JSX itself, and the handlers only JSX calls, stay in the
component. Do this as its own branch with its own manual browser pass (the
form, the dashboard list, opening/closing a session, the timeline editor, a
clip run) before merging, the same bar "For UI or frontend changes" already
sets project-wide.

Three things make the seam honest rather than cosmetic:

- **The dashboard still owns the session state.** The upload flow, the
  change-stream refresh and the clip handlers all write the same document;
  splitting *that* is a different and riskier change. What moved is everything
  only the view uses — the results model, the player and download handlers, and
  the three effects that are meaningless with no player mounted (they no longer
  run while the dashboard is open at all). State and setters are passed in, so
  every other flow is untouched. `manualTimeline` and `clipSplitterSharedProps`
  travel as bundles, the pattern the file already used.
- **Preload on intent, twice over.** `beginWorkspaceLoad()` warms the chunk at
  the same moment it starts fetching the session, so the two arrive together;
  `OpenSessionButton` warms it on hover and focus as well. The split is
  invisible unless the fetch beats the chunk, and when it does the Suspense
  fallback is the same `WorkspaceSkeleton` the fetch was already showing, so
  the placeholder simply stays.
- **The derivations became a pure module.** `aiCriteria`, the communication
  criteria and both scoring summaries were `useMemo` bodies inside the
  component: untestable, and in the entry chunk. They are
  [lib/resultsModel.js](src/lib/resultsModel.js) now, and `test/resultsModel.test.mjs`
  pins down the rules an examiner depends on — a critical No fails, fewer than
  half Yes fails, an unrecognised communication label scores zero rather than
  silently the maximum. The tabs and `downloadScoreSheet` read the same values,
  so the CSV cannot disagree with the tab it came from.

`test/bundleSplit.test.mjs` is what keeps it split. It walks the *static* import
graph from `src/main.jsx` and fails if any lazy-only module is reachable,
because the regression is silent: one `import { X } from '@/workspace/...'` for
a single constant pulls the whole module back into the entry chunk and nothing
breaks — the bundle just grows again. That is also why
[lib/anchors.js](src/lib/anchors.js) exists: the dashboard scrolls to a DOM id
the workspace renders, and importing it from the workspace would have done
exactly that.

**Non-blocking processing UX (no progress overlay, no SSE consumption):**

- Starting an assessment uploads (overlay only for the upload itself), then
  returns the user to the main page — they can browse other sessions freely.
- In-flight sessions (`assembling`/`queued`/`processing`) are **not enterable**:
  the session-list card shows a live stage gauge instead
  (`describeProcessingStage`: status + the list projection's per-step `steps`
  map → label + progress bar). The card's button unlocks on a terminal status.
  The gauge reads `steps` rather than the scalar `currentStep`/`stepProgress`
  because `PARALLEL_SCORING` runs two branches at once: the bar is the sum of
  completed steps plus each running step's own fraction, so it is monotonic and
  one branch finishing can never drop it back to a bare "Processing". A
  running step with no reading yet counts as zero, not as done: its first
  reading starts at 0, and crediting it in advance is what used to pull the
  bar back when that reading arrived. Every state sits on one bar:
  `assembling` 0.05, `queued` 0.1, and a processing run (either workflow) on a
  span that starts at 0.15. A claimed job that has recorded no step yet stays at
  0.1, because it may be a join, whose span is 0.1 to 0.15; once the join is
  completed the row stays at 0.15 while the next job is queued. The
  scalars remain — they are now a *projection* of `steps`, derived in one place
  (`sync_current_step` in [domain/session_lifecycle.py](fastapi_backend/app/domain/session_lifecycle.py)),
  which is what stops the card ever pairing one step's name with another step's
  percentage. A row with no `steps` (a session recorded before this) falls back
  to the scalar path unchanged.
- **Each in-flight card says how long is left, and the list says when all of
  it is done.** `GET /api/sessions/run-estimates` (any signed-in user, cached
  on the `sessions` counter) answers each step's usual length on this
  deployment (`typical_step_durations` in
  [domain/run_estimates.py](fastapi_backend/app/domain/run_estimates.py):
  medians of `runtimeSeconds` over the last finished runs, and per minute of
  recording for the steps that scale with it), every session in flight (clip
  runs included, oldest first) and `workerSlots` / `gpuSlots`. The list
  projection's `steps` carry each step's `startedAt` for it.
  [lib/runEstimate.js](src/lib/runEstimate.js) adds up the steps a run has
  left (a running step blends its own pace with its usual length, by how far
  it is; the two scoring branches count side by side), places every run on
  the worker slots (running first, then the queue in order, so a queued
  card's time includes its wait) and never finishes sooner than the GPU can
  get through the transcription and detection left. With no history yet it
  extrapolates the gauge from the run's elapsed time, else says nothing. The
  words are rough on purpose (`formatEstimate`): "about 45 s", "within
  7 min", then half hours ("within 1 h 30 min").
- Live state is **pushed, not polled**. The backend announces a write on the
  change feed (`/api/events`, `useChangeStream`) and the app refetches the
  session index, which drives both the cards and the per-clip run rows inside a
  long-session workspace. A 12-second heartbeat
  (`IN_FLIGHT_HEARTBEAT_MS`) runs *only while a session is in flight*, as a
  floor under that: a long step can go minutes without writing anything
  (auto-crop's person detection), and a refresh that failed during that silence
  would otherwise have nothing to trigger its retry. Both signals go through
  one single-flight wrapper (`lib/coalesce.js`): a run writes the session many
  times a minute and on PostgreSQL each write is its own event, so refetching
  per event cost a `GET /api/sessions` per write and let a slow, older
  response land after a newer one. Coalesced, a burst is one request plus one
  catch-up, and `refreshSessionIndex` drops any response that is not for the
  most recently issued request. The per-session SSE
  endpoint (`/api/sessions/{id}/events`) is a different stream and the frontend
  does not consume it — see **Per-session SSE** below.
- The upload overlay shows **only** the upload. It used to also render a
  milestone checklist (started → mp3 → transcript → scored) and a live console
  line fed by the per-session SSE stream this app does not consume, so neither
  ever moved; and the flag that opened it was also set while any workspace
  loaded, so opening a finished session popped a modal titled "Starting Job".
  That flag is now `isLoadingWorkspace`, and a workspace fetch has no overlay
  at all — see **Skeletons** below; the overlay is gated on the transfer alone
  and reads `uploadTracker.describeActive()`.
- The upload overlay's **Dismiss** hides the card and nothing else. The transfer
  is never cancelled by it, so the phase cannot live in the overlay's state:
  `lib/uploadTracking.js` keeps a session-keyed track (`preparing` →
  `uploading` → `finalizing` → `done`/`failed`) with the byte count and the
  start timestamp, and the session card renders it through the same gauge as
  `describeProcessingStage`. While the transfer runs the server only knows
  `waiting_for_upload`, so the client track answers; on `done` it is dropped and
  the server-derived stage takes the card back over. Elapsed time is derived
  from timestamps, not counted by an interval the overlay owns — which is why it
  survives being dismissed. Both files are gauged as one transfer (combined
  bytes), and a session uploading in this tab is un-enterable like any other
  in-flight one.

**Skeletons.** A first load shows the shape of what is coming, not a spinner.
[components/skeletons.jsx](src/components/skeletons.jsx) holds every
placeholder, built from the one bone in `components/ui/skeleton.jsx`; the
rules it is built on, and what `test/skeletons.test.mjs` pins:

- **One placeholder per wait.** A route's Suspense fallback
  (`SettingsSkeleton`, `AnalyticsSkeleton`, `RubricSkeleton`, passed by
  `AppShell`) renders the page's real header over the same body skeletons the
  page shows until its first response — `SettingsSkeleton` composes the eight
  settings cards' bodies in the order `SettingsPage` renders them — so the
  chunk mounting on top of the fallback changes text, not layout. Titles
  inside the route skeletons are bone because the text lives in the chunk;
  the header is static, so it is real, and its Back button works mid-load.
- **Opening a session replaces the screen, not dims it.** `workspaceLoad`
  (`{ label, layout }`, null when no navigation is pending) renders a
  `WorkspaceSkeleton` in the main slot while `loadSessionWorkspace` runs; the
  dashboard stands down for it, and `showWorkspace` still flips only once the
  payload is in, so the URL sync effects see the sequence they always did.
  The `layout` (`standard` | `long` | `clip`) comes from
  `workspaceLayoutFor(entry)` in `lib/sessionWorkspace.js` — the list
  projection's `workflow` / `hasVideoClips` / `parentSessionId` — so the
  outline does not change when the payload lands; a deep link on a cold start
  gets `standard`. `isLoadingWorkspace` is kept apart from it on purpose: it
  is the busy state the controls read, while `workspaceLoad` alone decides
  whether the view is swapped for a placeholder. The `LazyBoundary` fallback for the workspace
  chunk is the same skeleton in the loaded session's layout.
- **First load only.** Gate on `data === null` (or `isLoading && !data`),
  never on `isLoading` alone: a refresh keeps what is on screen and dims it
  (the Analytics pattern; the Saved Sessions list dims to `opacity-60` and
  stays clickable). The dashboard's coalesced background refreshes are silent
  and never flash bone. A state that starts empty needs a "has loaded" flag
  before it may show an empty state — `CorporaManager.hasLoaded`, the
  dashboard's `hasLoadedSessionIndex`, `useNotifications().hasLoaded` (set in
  the poll's `finally` once no other poll or mark-read is out, reset on logout. A
  poll's answer is dropped only when a newer one was applied, or a dismiss or a
  logout came after it was sent, and the last mark-read out re-reads the feed;
  `NotificationBell` / `NotificationFeed`
  default it to `true` for a caller that does not track it), the rubric
  panel's `isLoading` starting `true` — because "No corpora yet" before the
  first response is a false answer, not a wait.
- **In-page fetches after the view is up.** `SessionWorkspace` keeps
  `isLoadingAudioProf` for the audio-professionalism fetch its effect makes when
  the artefact was not in the workspace payload (`AudioProfessionalismSkeleton`,
  the same card `WorkspaceSkeleton` draws), and shows `CohortSummarySkeleton`
  in `LongVideoSummaryCharts`' own slot while `/clip-summaries` is first
  computed — a recomputation keeps the charts that are up. Both are local
  state: the dashboard's `isLoadingWorkspace` means a whole view is on its way,
  which neither of these is.
- **Announced once, hidden in detail.** Every body skeleton sits inside a
  `LoadingRegion` (`role="status"`, `aria-busy`, an sr-only label); the bones
  themselves are `aria-hidden` and `motion-reduce:animate-none`.
- **Entry-chunk safe.** `skeletons.jsx` ships in the first paint, so it may
  import nothing from `src/workspace/` or the lazy pages;
  `test/bundleSplit.test.mjs` asserts it is reachable from the entry and would
  fail the moment it dragged a lazy module in with it.

**Filtering and bulk actions on the Saved sessions list.** The list is paged, so
a search box and a status chip (`lib/sessionFilters.js`: all, mine, in progress,
failed, completed, long) are sent to `GET /api/sessions` on every page
(`fetchSessionPages`' `filterParams`), never applied to the rows already loaded.
Changing the filter resets paging and the selection and retires every request in
flight (`createRequestSequence`), so a slow unfiltered answer cannot overwrite a
newer filtered one; the chip (not the text) is remembered in localStorage. A
filter that can hide a running session keeps the in-flight heartbeat on
(`couldHideInFlight`), since the screen no longer says whether anything runs.
Selection (`lib/sessionSelection.js`) is a Set of ids pruned on every refresh;
`bulkAvailability` mirrors the server's owner/status rules per action, and
`BulkActionBar` runs re-run/delete through `POST /api/sessions/bulk` (per-item
results; successes leave the selection).

**Key state flows:**

- `openExistingSession(id)` — open a session; bounces in-flight sessions back
  to the list with a notice (also guards deep links/reloads).
- `runClipAssessment(clip)` — `POST /assess` (202, always queued), stays on the clip list;
  the clip row shows the child session's stage and unlocks when completed.
- `renderSessionAction(entry)` — session-list row button: disabled
  "Processing…" while in flight, a start button for an `uploaded` session
  (`lib/sessionStartAction.js` — "Start assessment" or "Split into clips",
  matching the server's own `_task_type_for` split), "Re-run" + "Open" for a
  failed one, "Open" when terminal.
- Re-detect (`workspace/RedetectPanel.jsx`, third tab of a long recording's crop workflow) — the upload
  form's `DetectionSettingsFields` seeded from `detectionSettingsFromSession`, `POST /sessions/{id}/redetect`
  with `buildDetectionRequest`'s body. The queued run puts the session in flight, so the panel only calls
  `onRedetectQueued`; the dashboard (`finishRedetect`) goes home, words the notice and refreshes the index,
  the `finishRescore` pattern. Disabled for a non-owner or while any clip export runs.
- Case-study swap (`workspace/CaseStudySwapDialog.jsx`, "Replace" in the header strip) —
  `lib/caseStudySwap.js` mirrors the server's `ensure_case_study_replaceable` (clip child, in flight, already
  marked) so the button is offered only when the `PUT /sessions/{id}/case-study` would be accepted; the
  answer's session replaces the open one through the dashboard's `setSession` (no workspace refetch).
- Communication rubric version (`components/CommunicationRubricVersionSelect.jsx`, the one dropdown): in the
  upload confirmation and above the batch panel, defaulted to the active version (`defaultVersionId`), sent as
  `communicationRubricVersionId`; in the workspace header, "Change" opens `workspace/CommunicationRubricDialog.jsx`
  (`PUT /sessions/{id}/communication-rubric`, the same `setSession` hand-back as the case-study swap).
- `describeProcessingStage(entry)` — maps list-projection fields to the card's
  human-readable stage + completion fraction.

`isLongWorkflow` derived from `session.workflow === 'long' || videoClips.length > 0` — NOT from the ephemeral upload-form tab.

**Design system.** One palette, one vocabulary, decided in `components/ui/` and
read everywhere else. The app is slate on white with the primary as a
cyan-600→blue-700 gradient; violet is reserved for the long-recording
workflow; emerald / amber / rose are outcomes. The login screen is the one
deliberately loud surface (dark, purple→cyan) and paints its own button
(`variant="plain"`). What each primitive decides:

- `Button` — `default` *is* the primary gradient, so a screen's main action
  never spells out its colours at the call site; `destructive` is outlined
  rose for anything that loses data; `type="button"` by default so a stray
  button inside a form cannot submit it.
- `Badge` — tones by meaning (`neutral | info | accent | success | warning |
  danger`), never by hue at the call site. A session's status goes through
  `SessionStatusBadge` → `lib/sessionStatus.js`, the one table that names a
  machine status (`waiting_for_upload` → "Waiting for upload") and gives it a
  tone; `test/sessionStatus.test.mjs` requires every `SessionStatus` to be
  named there.
- `Tabs` — the WAI-ARIA tabs pattern: `tablist` / `tab` / `tabpanel`,
  `aria-selected`, roving focus with the arrow keys. Only for switching
  between views of one thing; a choice that changes what happens next (upload
  mode, auto-split method, occupancy rule) is a radio-card `radiogroup`, one
  pattern for every "choose one" in the upload form.
- `Modal` (`components/ui/dialog.jsx`) — `role="dialog"`, `aria-modal`,
  Escape, focus moved to `initialFocus` on open and handed back on close, Tab
  kept inside. Every dashboard overlay (confirm-start, corpora, upload) is
  one; nothing hand-rolls a backdrop.
- `PageHeader` — the sticky bar every page shares: the app mark, the page's
  `<h1>`, an optional Back button and a slot for that page's actions. The
  route skeletons render the same component with the same title, which is
  what keeps a chunk mounting from moving anything. `SkipToContent` targets
  each page's `<main id="main">`. `CardTitle` is an `<h2>`, so the heading
  outline is page → card.
- Floor for text is `text-slate-500` (4.6:1 on white) at 11 px; `slate-400`
  is for decorative icons and separators only. `MotionConfig
  reducedMotion="user"` in `AppShell` makes every framer-motion transition
  honour the OS setting; CSS animations carry their own `motion-reduce` /
  `prefers-reduced-motion` guards.

**Themes.** The app has a light and a dark theme, and the palette above is
written once for both. Every palette name is used as a *role* — `text-slate-500`
is muted text, `border-slate-200` a border, `bg-white` the surface, `bg-rose-50
text-rose-700` a warning box — so the palette is **tonal**: each step is a CSS
variable, `:root` holds Tailwind's values and `.dark` re-maps them
([tailwind.palette.js](tailwind.palette.js), the model Radix Colors uses). No
call site changed for dark mode and none carries a `dark:` variant;
`test/theme.test.mjs` fails if one appears, because a second mechanism for the
same job is exactly what the palette exists to make unnecessary. The rules, as
the palette file states them: the neutral scale (slate) re-maps at every step in
every utility, so a tonal fill takes a tonal text (`bg-slate-800 text-slate-50`,
never `text-white`); an accent hue re-maps in its tints (50–200) and as text
(600+) and stays literal as a solid, so `bg-rose-600 text-white` and the primary
gradient are the same in both themes; `white` is the surface where it fills
(`bg-`, gradient stops) and white where it draws (`text-`, `border-`); a thing
that is dark in both themes says `bg-black` (a scrim, a video frame); and a
subtree that keeps the base palette under any theme — the pre-login hero, dark
by design — carries `theme-fixed`. The dark ramp is chosen so every text/ground
pair the app uses clears 4.5:1, and the test computes that from the palette
itself rather than trusting the table.

The preference is the **browser's, not the account's** ([lib/theme.js](src/lib/theme.js)):
the pre-login screens need it before any account is known, one person marks on a
projector and in a dim office, and `app_settings` is the operator's table — one
value for everyone. Three values — `system` (default; follows
`prefers-color-scheme` and keeps following it), `light`, `dark` — in
localStorage under `osce-ai-marker:theme`; a garbage value means `system`. The
inline script in `index.html` applies the class before React loads (no white
flash for a dark user) with its own three-line copy of the rule, and the test
evaluates that script against the module for every combination so the copy
cannot drift. One store (`createThemeStore`, environment injected, so the tests
run it against fakes) owns `<html class="dark">`, localStorage, the media-query
listener and the cross-tab `storage` event; `useTheme()` is
`useSyncExternalStore` over it, no provider. The header's `ThemeToggle` — part
of `PageHeader`, so no page can forget it and the route skeletons offer it too —
sets the explicit opposite of what is on screen; the three-way choice is a
radio-card group on the Account page.

**One API client.** Every request goes through `apiFetch` / `apiJson`
([lib/apiFetch.js](src/lib/apiFetch.js)), which classifies the failure (no
response vs. a refusal), retries the safe ones with jittered backoff, reports
reachability to `connectionStatus`, and reads an error message from `error`,
`detail` *or* a FastAPI validation list. Half the app used to call `fetch`
directly with its own `body.error ||` fallback — so those screens had no retry,
never reported reachability, and showed a generic message for every FastAPI
refusal, which answers with `detail`. `test/apiClientCoverage.test.mjs` is a
structural test that fails if a bare `fetch(` comes back.

**A table answers only for its own keys.** Every key -> value table the browser reads with an outside string (a hash segment, a server status or code, a file's MIME type, a prop) is built by `lookupTable({...})` ([lib/lookupTable.js](src/lib/lookupTable.js)): frozen, no prototype. A plain object literal also answers for `Object.prototype`, so `#/constructor` used to open the `Object` function as a view and a re-score skipped with code `toString` was explained as native code. `test/lookupTables.test.mjs` fails if a module-scope object table is read with a computed key, or an object literal is indexed in place, without it. Function-scope records keyed by server-minted ids are not tables and are not covered.

Credentials are attached in exactly one place: `installFetchAuthShim` patches
`window.fetch` for `/api/*` and clears the session on a 401, so `apiFetch` and
anything else inherit it; a 401 for a token the same account has since replaced
(a password change) is sent again on the new one instead, but never after a
sign-out, so nothing asked for in one sign-in is replayed in the next. A 401
that overtakes the password answer waits for it (at most 5 s) and is judged
then. A token answered too late, to a password change whose sign-in has ended or
to a login a later one replaced, is never stored: it is revoked, and the caller
gets an aborted `ApiError`. (`authFetch` was a second, caller-less implementation
of the same thing; it is gone.)

**Analytics filters are over recordings, students, and the cascade between
them.** `GET /api/analytics/assessments` returns one flat row per scored
result, and two different things are called a "session" on it: the *scored*
session (`sessionId` — a clip child of a long recording, the upload itself
otherwise; one per `studentId`) and the *recording* it belongs to
(`rootSessionId` / `rootSessionName` / `rootSessionCreatedAt` — the parent of a
clip child, the session itself otherwise). Every timestamp on a row, as in every repository's answer, is UTC ISO-8601 with `Z`
(`core.utils.utc_iso`: SQLite's naive stored values are UTC), because a browser reads an
offset-less string as local time and the page's date window would then disagree with the
export's UTC comparison. The recording of a long workflow is
never scored, so it has no `assessment_sessions` row and its name exists only
in `sessions`; `AssessmentRepository.list_result_rows` resolves it with a LEFT
OUTER JOIN on `coalesce(parent_session_id, id)`, which is why the page can list
"Constipation run 1" once rather than once per clip. The filter model is
[lib/analyticsFilters.js](src/lib/analyticsFilters.js), pure and pinned by
`test/analyticsFilters.test.mjs`: `buildFilterCatalog` derives the session
control (one recording per line, the students under each) and the student
control once per load; `studentOptions` narrows the students to the chosen
recordings; and `reconcileFilter` is the one rule — a session id the catalog no
longer has, or a student the narrowed selection does not offer, is dropped.
That rule runs on every write (`patchFilter` / `toggleSession`, so choosing a
recording clears a student it does not contain in the same change) *and* during
render against the freshly loaded catalog (a refresh can delete what a stored
filter names), never in an effect — so no frame is drawn from a selection the
controls could not show. The results table's Session column names the
recording; its Student column the scored subject.

**A clip child counts only while its clip is in its recording's clip list.**
Splitting a recording again gives it new clips and keeps the sessions of the
old ones, so counting both counted a student twice. `is_superseded_clip` in
[domain/sessions.py](fastapi_backend/app/domain/sessions.py) is the rule (the
clip cohort summary reads it) and `AssessmentRepository._is_counted` is the
same rule in SQL, for the analytics rows, both CSV layouts with their row
limit, and the mark sheet; it reads the clip lists once per query. A child of a
deleted recording, a child that names no clip, a re-cropped clip (same id) and
a standalone session count. So does every child of a recording with no clip
list: nothing has replaced it. Re-run and Re-detect keep the old list until the
new split succeeds, so a running or failed one hides nobody; once a new split
is stored, the recording has no counted marks until its new clips are assessed.
The old sessions themselves are untouched. `tests/test_superseded_clips.py`
runs every reader on SQLite and PostgreSQL.

**The marks leave the page three ways: one CSV built in the browser, and a CSV
and an Excel mark sheet from the server.** "Download
results (CSV)" is built in the browser from the rows the primary filter keeps
([lib/analyticsExport.js](src/lib/analyticsExport.js) `resultRowsToCsv`: BOM,
raw numbers whatever the score-display preference, formula-escaped by the
existing `csvCell`). "Download per-criterion marks" calls `GET
/api/analytics/export` (`format=long|wide`, `resultType`, repeatable
`rootSessionIds` ≤ 500 / `sessionIds` ≤ 2000 / `studentIds` ≤ 2000, `from`/`to` on the assessment's `created_at`, each a date (a whole UTC day) or
an ISO-8601 instant with an offset such as `2026-11-20T00:00:00+08:00`; both
ends are inclusive, an instant to the microsecond; any bad value is a 422, open
to every marker) because `assessment_criteria` is not in the rows the page
loaded; `criteriaExportParams` maps the page's filter onto those parameters,
sending `filterWindow` (the window `applyFilter` itself uses) as exact instants,
so a preset or a custom range in any browser time zone yields exactly the rows
the page shows. Both CSVs and the file names carry the reader's local day:
`criteriaExportParams` also sends the browser's zone as `timeZone`: an IANA name,
or a UTC offset (`+00:00` is how Chrome names GMT). The server resolves it
(`parse_time_zone`; anything else is a 422, an absent one means UTC) and it never moves `from` / `to`. A custom range is whole days of the browser's own calendar,
local midnight of the first to the millisecond before the local midnight that
ends the last (so a zone falling back at midnight loses no hour; the zone is
shown beside the inputs); both ends are parsed as local date-times, because a
bare `new Date('YYYY-MM-DD')` is UTC midnight and once put the start of a range
in another zone from its end. The response is a streamed attachment (BOM once, CRLF,
`osce-criteria-<day>.csv`): `AssessmentRepository.stream_criterion_export_rows`
selects columns only (never `payload_json`) with `yield_per`, and
`AssessmentService.open_results_export` counts first — over `MAX_EXPORT_ROWS`
(250,000, `app/domain/results_export.py`) is a 422 "Narrow the filter" before a
byte is sent, since a truncated CSV looks finished. A scored result with no
criterion rows still appears (blank criterion cells). **Wide** columns are keyed
by (result type, criterion number, label), never by position, in order of first
appearance, so a reworded or renumbered rubric gets its own column; the layout
is learnt by a first pass and written by a second (only the column map is held),
both inside one `OrmDatabase.read_snapshot()` (SQLite WAL snapshot, PostgreSQL
REPEATABLE READ; no write lock) so a re-score between them cannot add a row
under a column the header lacks,
and a `Rubric` column numbers the criteria sets (`Content 2`) when any result
type has more than one. Cells are escaped by `app/core/csv_export.py`, the
server twin of `csvCell`. Only content and communication results are exported
(`ScoredResultType`). `apiBlob` in `lib/apiFetch.js` is `apiJson` for a file.

**"Download mark sheet (Excel)" is the same route with `format=xlsx`**: the
examiners' own sheet, students as columns and criteria as rows, one tab per
session, and a `Summary` tab first when more than one session (or tab) is in
the export. [domain/mark_sheet.py](fastapi_backend/app/domain/mark_sheet.py)
decides who goes where and is pure;
[services/mark_sheet_workbook.py](fastapi_backend/app/services/mark_sheet_workbook.py)
draws it with XlsxWriter, off the event loop. A recording with clips is one
tab; single-student uploads are grouped by topic (`topic_of`, from the
case-study file name). Students marked against different criteria, points or
pass mark get a tab per set and still share one line of statistics. The sheet
carries no names or ids: a student is "5 of 24", their place among the
recording's student clips (`outputs.videoClips`, not the order they were
assessed in). Rows only an examiner can fill (reviews, verbatim answer, Part 4)
are there and blank. The rules the code does not make obvious:

* **Every score, verdict and statistic is a formula and is stored with its
  value.** `grade` is the Python twin of the formulas; Excel's Protected View
  shows the stored value, so the two must agree. `tests/test_mark_sheet.py`
  recalculates whole workbooks with the `formulas` package and compares.
* **PASS is both parts at their pass mark and no critical criterion missed.** A
  part with an unmarked criterion has no score (never 0) and the student reads
  `INCOMPLETE`. A lone `(cell="No")` is a boolean, and Excel's `FALSE` is not
  equal to 0, so the missed count starts from `0+`.
* **The points table under each tab is what the communication dropdown and
  score read**, so another scale needs no other formula. The dropdown has to be
  a range: Excel caps a literal list at 255 characters.
* **The overall statistics are computed from the student rows**, never from the
  session lines. An incomplete student is in none of them except the critical
  count.
* **Each part has a result and statistics of its own** (`StudentMarks.analytical_result`,
  `communication_result`), drawn on the Summary: which part a cohort fails on is
  invisible in the final score. A missed critical criterion fails the analytical
  part whatever its score. A part counts every student who has its score,
  so a student with only one result is in that part's `n` and not in the final
  one's. The communication result compares with the student's own tab's pass-mark
  cell, because one Summary can hold rubrics with different pass marks.
* It is built whole in memory, so it has a lower cap, `MAX_MARK_SHEET_ROWS`; an
  empty selection is a 422, not an empty workbook.

`tests/data/mark_sheet_reference.json` is the answers and scores of a real
examiners' sheet with names, ids, comments and criterion wording removed. Never
commit a filled-in sheet.


---

## Key Environment Variables

| Variable | Default | Purpose |
|---|---|---|
| `API_HOST` / `API_PORT` | `127.0.0.1` / `8787` | Where uvicorn listens. Loopback by default; `0.0.0.0` for a VM other devices upload to. Read by `scripts/run_api.py` through `server_bind_from_env()` so `.env` applies without `dev.mjs` |
| `SERVE_FRONTEND` / `FRONTEND_DIST_DIR` | `false` / `<root>/dist` | Serve the built frontend from the API at `/` (same origin as `/api`, so no CORS). `app/api/frontend.py`; a missing build is a startup warning and 404s, not a crash |
| `DEV_SERVER_HOST` / `DEV_SERVER_PORT` / `PREVIEW_PORT` | `127.0.0.1` / `5173` / `4173` | Vite's own bind. The proxy target follows `API_HOST` / `API_PORT` (`scripts/dev-hosts.mjs` maps `0.0.0.0` to loopback) |
| `CORS_ALLOW_ORIGINS` | `*` | Browser origins allowed to call `/api`. Moot when the frontend is served from the same origin; set it to that origin to clear the warning. `allow_credentials=False` is explicit alongside it — auth here is a bearer token the caller must already hold, never an ambient cookie, so a wildcard origin has nothing to ride |
| `MAX_REQUEST_BODY_MB` | `2` | Body cap for every route except the ones with a limit of their own: `PUT /api/uploads/{id}/parts/{n}` (`UPLOAD_PART_SIZE_MB`), and the case-study swap and communication-rubric uploads (`MAX_PDF_UPLOAD_MB`). Enforced on the declared `Content-Length` and on the bytes actually received, so a chunked body cannot bypass it — see `app/core/body_limit.py` |
| `TRUSTED_PROXY_COUNT` | `0` | Reverse proxies in front. Must match the hop count or the login rate limit keys on the proxy's address. `scripts/run_api.py` starts uvicorn with `proxy_headers=False` so this app's own resolution (`client_ip()` in `api/dependencies.py`) is the only thing that ever honours `X-Forwarded-For` — uvicorn's own equivalent trusts loopback by default and would otherwise rewrite the client address *before* this setting is even consulted |
| `TRUSTED_PROXY_IPS` | — (count-only) | The proxy's own address(es)/CIDRs, verified against the immediate TCP peer before `X-Forwarded-For` is trusted at all — hop-counting alone cannot tell a header the proxy added from one forged by a client reaching the API port directly, since both are the same length. Unset with `TRUSTED_PROXY_COUNT > 0`: a startup warning outside production; `ENVIRONMENT=production` refuses to start |
| `TRUSTED_CLIENT_IP_HEADER` | — (off) | A header a trusted proxy *overwrites* with the real visitor address — `CF-Connecting-IP` behind a Cloudflare Tunnel, where the TCP peer is always loopback. Honoured only when the immediate peer is in `TRUSTED_PROXY_IPS` and the value parses as an IP; otherwise `client_ip()` falls through to the `X-Forwarded-For` logic. Set without `TRUSTED_PROXY_IPS`: a startup warning; `ENVIRONMENT=production` refuses to start. See [docs/deployment-self-hosted-pc.md](docs/deployment-self-hosted-pc.md) |
| `TRANSCRIPTION_ENGINE` | `whisperx` | Fallback engine when Settings has no stored selection (`whisperx` \| `cohere-transcribe`) |
| `TRANSCRIPTION_PREFETCH_MODELS` | `true` | Download the selected engine's weights in the background at startup; false = fetch on first run |
| `TRANSCRIPT_CORRECTION_MIN_RATIO` | `0.84` | Orthographic (difflib) threshold for corpus-term correction |
| `TRANSCRIPT_CORRECTION_PHONETIC` | `true` | Double Metaphone matching channel — corrects ASR renderings that sound right but are spelled as other words |
| `TRANSCRIPT_CORRECTION_MIN_PHONETIC_RATIO` | `0.90` | Minimum phonetic-key similarity; identical keys always match |
| `TRANSCRIPT_CORRECTION_MIN_PHONETIC_CHAR_RATIO` | `0.5` | Written-form floor a phonetic hit must still clear |
| `TRANSCRIPT_CORRECTION_MAX_EXTRA_SPAN_WORDS` | `3` | Extra words a match may span beyond the term's own word count |
| `TRANSCRIPT_HALLUCINATION_FILTER` | `true` | Screen normalized segments for the classic Whisper hallucination signature (low `avg_logprob`, high gzip ratio, repeated n-gram, known filler phrase) |
| `TRANSCRIPT_HALLUCINATION_DROP` | `false` | Also remove flagged segments before scoring (all are kept when every segment is flagged); `false` records them and keeps them. A segment flagged only for a phrase or a repeat people do say ("Thank you.", "No, no, no") is kept even then: dropping it takes low confidence, a high gzip ratio, eight repeats in a row, a subtitle phrase or a bracketed sound label ("[Music]") |
| `TRANSCRIPT_HALLUCINATION_MIN_AVG_LOGPROB` | `-1.0` | Segments below this decoder confidence are flagged (only engines that report one) |
| `TRANSCRIPT_HALLUCINATION_MAX_COMPRESSION_RATIO` | `2.4` | gzip ratio above this = verbatim repetition |
| `TRANSCRIPT_HALLUCINATION_MAX_NGRAM_REPEATS` | `2` | Consecutive repeats of one n-gram tolerated before flagging |
| `COHERE_PYTHON_BIN` | — | Interpreter for the Cohere Transcribe engine. Empty = `engines/cohere-transcribe/.venv` (`uv sync --frozen --project engines/cohere-transcribe`) |
| `DIARIZATION_MODEL` | `pyannote/speaker-diarization-community-1` | Standalone diarisation for engines that cannot label speakers |
| `WHISPERX_MIN_SPEAKERS` / `WHISPERX_MAX_SPEAKERS` | `2` / `2` | Known cast of an OSCE station; 0 lets clustering estimate |
| `WHISPERX_CHUNK_SIZE` | `20` | Seconds of VAD audio merged into one decode |
| `WHISPERX_DEVICE` | `cuda` | `cuda` or `cpu` |
| `WHISPERX_MODEL` | `large-v3` | Whisper checkpoint; `distil-large-v3` for lower latency |
| `WHISPERX_COMPUTE_TYPE` | `float16` | Native large-v3 precision; set `int8` on <=4 GB cards; auto-downgrades to `int8` on CPU |
| `WHISPERX_BATCH_SIZE` | `1` | Raise on GPUs with more than 6 GB VRAM |
| `HUMAN_SEGMENTS_PRESET` | `pair` | Occupancy preset when an upload chose none (`pair` \| `pair_strict` \| `solo` \| `custom`) |
| `HUMAN_SEGMENTS_MIN_BOX_HEIGHT_RATIO` | preset | Smallest detection height (fraction of frame height) counted as a person; 0 = off. Overrides the preset |
| `HUMAN_SEGMENTS_MIN_SESSION_SECONDS` | preset | Discard confirmed sessions shorter than this; 0 = off. Overrides the preset |
| `HUMAN_SEGMENTS_MIN_PEOPLE` | preset | People required on screen for a station to be active. Overrides the preset |
| `HUMAN_SEGMENTS_CONFIDENCE` | `0.7` | RT-DETR score threshold. Not the knob for edge limbs — use the height ratio |
| `HUMAN_SEGMENTS_REGION_LEFT_ENABLED` / `HUMAN_SEGMENTS_REGION_RIGHT_ENABLED` | `true` / `true` | Which horizontal zone(s) of the frame count at all — independent of the occupancy preset above. Standalone-CLI default only; the pipeline always passes an explicit resolved value (see `app/pipeline/region_focus.py`) |
| `HUMAN_SEGMENTS_REGION_LEFT_RATIO` / `HUMAN_SEGMENTS_REGION_RIGHT_RATIO` | `1.0` / `1.0` | Fraction of frame width, measured from that edge inward, that counts as the enabled zone |
| `PLAYBACK_ENCODER` | `auto` | Encoder for a transcoded browser copy: `auto` \| `libx264` \| `h264_nvenc`. `auto` (and `h264_nvenc`) runs one tiny trial NVENC encode per process (`EncoderSelector`, `app/pipeline/video_encoders.py`) and uses the GPU's encoder block if it works, libx264 if not; the conservative retry is always libx264, so a bad driver costs an attempt, not the copy. NVENC is separate from the CUDA cores, so it takes no GPU lease. An unknown value is a startup warning and means `auto`. `GET /api/admin/health/diagnostics` reports the answer under `media` |
| `PLAYBACK_COPY_ENABLED` / `PLAYBACK_COPY_MAX_HEIGHT` | `true` / `720` | A source the browser cannot play (HEVC, 10-bit H.264, ProRes, G.711 audio, an AVI/MKV wrapper) gets an MP4 copy at `output/playback/<session>/` by the cheapest ladder step (remux, audio-only, transcode; falling through on failure), written by the `prepare_media` job, recorded on `files.video.playback` with the step on `media.plan`, and played by the workspace in place of the original (`app/services/media_preparation.py`); clips of such a source are stream-copied from that copy (one conversion per recording; a transcoded copy has a keyframe every 2 s), and the re-encode fallback is capped at the same height. The max height also bounds the poster frame. Processing always reads the original |
| `RUBRIC_LLM_FALLBACK` | `true` | When deterministic rubric extraction fails on a new/changed PDF, let an LLM extract it instead (`scripts/rubric_llm_fallback.py`). `false` = fail as before. See **Rubric extraction LLM fallback** |
| `PARALLEL_SCORING` | `true` | Run content branch parallel to communication branch |
| `MAX_UPLOAD_BATCH_SIZE` / `UPLOAD_BATCH_TTL_SECONDS` / `MAX_OPEN_UPLOAD_BATCHES_PER_USER` | `50` / `21600` / `2` | Batch upload allowances: most recordings one `POST /api/uploads/batches` may reserve, how long it stays spendable, and unspent batches an account may hold at once. See **Upload Flow** |
| `GPU_SLOTS` | `1` | Jobs that may hold the accelerator at once (transcription, person detection). 0 = unbounded. Per process |
| `JOB_QUEUE_BACKEND` | `local` | `local` or `hatchet` |
| `MEDIA_JOB_CONCURRENCY` | `1` | Local backend: slots of the separate lane `prepare_media` runs in, so a transcode never waits behind scoring runs or takes their `JOB_WORKER_CONCURRENCY` slots. Below 1 reads as 1 |
| `MEDIA_PROGRESS_WRITE_INTERVAL_SECONDS` | `5` | At most one `media.progress` session write per this many seconds during a transcode (and only when it moved by 0.01), since each write wakes the change feed |
| `JOB_HEARTBEAT_INTERVAL_SECONDS` | `60` | How often a genuinely-running job refreshes `jobs.locked_at`, proving the worker executing it is still alive |
| `JOB_STALE_RUNNING_TIMEOUT_SECONDS` | `900` | How long `running` with no heartbeat before the periodic reaper treats a job as orphaned and requeues it, and, on the local backend, how long `queued` with no write and no task here before it is started as stranded. Also how long a session in flight with no job left stays untouched before the reaper loop settles it |
| `JOB_REAPER_INTERVAL_SECONDS` | `300` | How often the reaper scans for stale-running jobs, for sessions, conversions and exports whose job is over and, on the local backend, for queued jobs nothing is running; `0` disables all of it (startup-only recovery, as before) |
| `SESSION_VIDEO_RETENTION_DAYS` | `365` | Delete a top-level session's stored video (not its transcript/scores) this many days after it was created. `0` disables the policy outright |
| `SESSION_RETENTION_SWEEP_INTERVAL_SECONDS` | `21600` (6h) | How often the video-retention sweep runs after the one it always does at startup; `0` disables the periodic timer (startup-only sweep, as before) |
| `IDLE_SHUTDOWN_MINUTES` | `0` | On-demand hosting ([deploy/gcp/README.md](deploy/gcp/README.md)): after this many minutes with no signed-in user acting and no job queued/running, upload assembling or upload still inside its transfer window (a direct-to-GCS transfer never touches the API), the API runs `IDLE_SHUTDOWN_COMMAND`. Work in flight restarts the window. `0` = always on. API role only (`services/idle_shutdown_service.py`) |
| `UPLOAD_EXPIRY_SWEEP_INTERVAL_SECONDS` | `3600` (1h) | How often the API reclaims uploads abandoned mid-transfer (`AsyncUploadService.recover_expired_uploads`) after the one it always runs at startup; `0` disables the timer. API role only; shares `core.tasks.periodic_loop` with the video-retention sweep |
| `IDLE_SHUTDOWN_CHECK_INTERVAL_SECONDS` / `IDLE_SHUTDOWN_COMMAND` | `60` / `sudo -n /usr/sbin/shutdown -h now` | How often the idle check runs, and what it runs (shlex-split, no shell; a failure is retried next tick) |
| `BOOT_STAGE_REPORTING` | `false` | Write `"<stage> <unix seconds>"` to the GCE guest attribute `osce/boot` at each startup step (`app-starting`, `database`, `loading`, `ready`, and `stopping` before an idle shutdown, put back to `ready`, with its original time, if its command fails), so the Cloud Run start gate can show the boot while HTTP is not up. Best effort; GCE only. The VM's install script and boot watchdog also write `failed <unix seconds>` there when the app will not come up; the gate shows it as `boot-failed` |
| `STORAGE_BACKEND` | `local` | `local` (parts through the API) or `gcs` (direct-to-bucket resumable uploads) |
| `OBJECT_STORAGE_ROOT` | `storage/objects` | Local backend only: where committed objects live. Served verbatim by the `/media/source` mount |
| `OBJECT_STORAGE_STAGING_ROOT` | `storage/objects_staging` | Local backend only: where an upload's parts are assembled while still in flight. Deliberately **not** under `OBJECT_STORAGE_ROOT` — that whole tree is public via `/media/source`, and a part on its way there is not something a stream ticket should be able to fetch |
| `GOOGLE_DRIVE_IMPORT_ENABLED` / `GOOGLE_OAUTH_CLIENT_ID` / `GOOGLE_PICKER_API_KEY` / `GOOGLE_CLOUD_PROJECT_NUMBER` | `false` / — / — / — | Server-side import of a recording from Google Drive (see **Upload Flow**). The three ids are public by design and reach the browser through `GET /api/uploads/limits` (`googleDrive`); turning it on also adds Google's sign-in and Picker origins to the CSP |
| `GOOGLE_DRIVE_OAUTH_SCOPE` / `GOOGLE_DRIVE_API_KEY` | `drive.readonly` / — | The scope the browser asks for (`drive.readonly` lists a pasted folder but is a Google *restricted* scope; `drive.file` reaches picked files only), and an optional server key for "anyone with the link" files |
| `GCS_BUCKET` | — | Required when `STORAGE_BACKEND=gcs`; the factory refuses to start without it. That backend also adds `https://storage.googleapis.com` to the CSP's `connect-src`, `media-src` and `img-src` |
| `GCS_UPLOAD_ORIGIN` | — | Origin allowed to PUT at the resumable session URI (browser CORS) |
| `GCS_CACHE_ROOT` | `storage/cache/objects` | Worker-local cache of materialised bucket objects |
| `GCS_SIGNED_URL_TTL_SECONDS` | `3600` | Lifetime of V4 signed playback URLs |
| `DATABASE_URL` | SQLite in storage/ | `APP_DATABASE_URL` is primary; this is the legacy fallback read when it is empty. Accepted: `postgres://`, `postgresql://`, `postgresql+psycopg://` (this repo installs psycopg, not asyncpg/psycopg2/pg8000), `sqlite://`, `sqlite+aiosqlite://`, or no scheme at all (a plain filesystem path — relative, absolute, `~`, or Windows, either slash style). One shared validator (`app/database/db_url.py`) backs `OrmDatabase`, `Settings.resolved_database_source`, alembic, and every `scripts/*.py` that touches the database. Anything else — a typo, an unsupported driver — refuses to start with a redacted error naming the scheme it got, in every environment; there is no silent SQLite fallback |
| `DB_AUTO_MIGRATE` | `true` | Run `alembic upgrade head` at startup; false = migrate as a deploy step |
| `DEFAULT_ADMIN_USERNAME` / `DEFAULT_ADMIN_PASSWORD` / `DEFAULT_ADMIN_EMAIL` | `admin` / — / — | The first administrator, seeded on the first boot of an empty `users` table (a legacy `credentials.json` wins). Never read again once any account exists |
| `APP_PUBLIC_URL` | `http://localhost:5173` | Origin every emailed link starts with; must be the deployment's public https address |
| `INVITE_TOKEN_TTL_HOURS` / `PASSWORD_RESET_TOKEN_TTL_MINUTES` | `72` / `30` | Lifetime of an invitation link and of a reset link; both single-use |
| `INVITE_LINK_VISIBLE_TO_ADMIN` | follows `EMAIL_BACKEND` | Whether the Users screen is handed the raw link to copy; unset = only when nothing can email it |
| `TOKEN_RATE_LIMIT_MAX_ATTEMPTS` / `TOKEN_RATE_LIMIT_WINDOW_SECONDS` | `20` / `600` | Per-IP throttle on the public accept-invite / password-reset endpoints |
| `EMAIL_BACKEND` | `console` | `console` logs each message; `smtp` delivers via aiosmtplib (`SMTP_HOST`, `SMTP_PORT`=587, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_STARTTLS`=true, `SMTP_USE_TLS`=false, `SMTP_TIMEOUT_SECONDS`=15, `EMAIL_FROM` required) |
| `CREDENTIAL_ENCRYPTION_KEY` | derived from `AUTH_SECRET` | Master key (32 bytes, base64 or hex) for the provider API keys saved in Settings. Changing it makes stored keys unreadable and the screen asks for them again |
| `NVIDIA_API_KEY` | — | Credentials for the NVIDIA scoring provider (also the default when nothing is selected). Overridden by a key saved in Settings for the same provider |
| `OPENAI_API_KEY` / `ANTHROPIC_API_KEY` / `DEEPSEEK_API_KEY` / `GEMINI_API_KEY` / `OPENROUTER_API_KEY` | — | Credentials for the other scoring providers. A provider with no key is shown as unavailable in Settings and dropped from routing |
| `<PROVIDER>_BASE_URL` | vendor default | Endpoint override per provider (proxy, gateway, regional endpoint) |
| `LLM_MAX_ATTEMPTS_PER_MODE` | `3` | Attempts per request shape before the router degrades the shape |
| `LLM_INITIAL_BACKOFF_SECONDS` / `LLM_MAX_BACKOFF_SECONDS` / `LLM_BACKOFF_JITTER_RATIO` | `1.5` / `8` / `0.25` | Retry backoff. Jitter keeps the parallel content and communication branches from retrying in lockstep |
| `LLM_TOTAL_TIMEOUT_SECONDS` | derived | Deadline for one whole router call (every target, mode, retry). Unset = `max(900, 2 x per-request timeout)` (`ChatRequest.deadline_seconds`), raised by the router to at least one per-request timeout per target (`LLMRouter._deadline_seconds`; only three or more targets change it), so the communication scorer's longer `timeout_seconds` is never cut by it and a fallback keeps time; set explicitly it is respected, and a value below the per-request timeout is a startup warning |
| `LLM_CIRCUIT_FAILURE_THRESHOLD` / `LLM_CIRCUIT_COOLDOWN_SECONDS` | `6` / `60` | Consecutive failures before a provider is skipped, and for how long |
| `LLM_TEMPERATURE` / `LLM_TOP_P` / `LLM_MAX_TOKENS` / `LLM_REQUEST_TIMEOUT_SECONDS` | `0.2` / `0.9` / `24576` / `360` | Sampling, shared by all providers — except that `max_tokens` is the *requested* budget: each target clamps it to its model's declared `ModelSpec.max_output_tokens` (`LLMProvider.output_budget`). The communication scorer waits 1800 s per request when no timeout is set, because it reasons before it answers; a timeout that is set applies to every script. A timeout of zero, a negative one, `nan` or `inf` counts as not set (`read_seconds_env`). The `NVIDIA_*` spellings still work. All of these reach a scoring subprocess through `inherited_env()`, so they work from the platform's environment as well as from `.env` |
| `WHISPERX_HF_TOKEN` | — | HuggingFace token for the gated weights: handed to WhisperX (`--hf_token`), the pyannote diarisation pass and any engine whose class sets `needs_hf_token`, and to no other subprocess. An `HF_TOKEN` in the API's own environment is not inherited by any child (`inherited_env()` withholds credential-named variables) |
| `ENVIRONMENT` | `development` | Declares the deployment shape rather than any one behaviour. Most insecure config here stays a startup *warning* either way (`collect_runtime_warnings`) so a local checkout is never surprised by a hard crash over a default it did not touch; `production` additionally refuses to **start** with the handful of combinations in `Settings.startup_fatal_errors()` — currently just `PROTECT_MEDIA_ENDPOINTS=false` — where starting anyway would be actively unsafe. Never set this in local development |
| `PROTECT_MEDIA_ENDPOINTS` | `true` | Auth-gate `/media/*`. `ENVIRONMENT=production` refuses to start with this off |
| `API_DOCS_ENABLED` | `false` | Serve `/docs`, `/redoc`, `/openapi.json` — the whole API surface, admin routes included, with no auth of their own. Local-dev convenience only |
| `CONTENT_SECURITY_POLICY` | built-in default | Overrides the CSP `app/core/security_headers.py` sends on every response wholesale — an escape hatch for the day the frontend needs a third-party origin. The baseline headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`, this CSP) are always on, applied by a middleware added after `require_auth` so it wraps every response, a 401 included |
| `ENABLE_HSTS` / `HSTS_MAX_AGE_SECONDS` | `false` / `15552000` | `Strict-Transport-Security`, opt-in only — never inferred from `ENVIRONMENT`. Once a browser has seen it, that browser refuses plain HTTP for this host until `max-age` expires, which would break the documented on-prem, TLS-less deployment shape (`docs/deployment-vm.md`) if defaulted on. Turn on once this deployment is actually served over HTTPS everywhere; the header itself is inert (per RFC 6797) when a response happens to go out over plain HTTP |
| `SESSION_SSE_ENABLED` | `false` | Per-session event stream (`GET /api/sessions/{id}/events`). Off: the browser drives live state from the change feed, and the per-session stream only carries what the *API process* published — a Hatchet worker's output never reaches it. When off, producers install no per-line log callback at all (`EventService.log_sink` returns `None`) and the WhisperX heartbeat is not started |
| `SSE_CLIENT_QUEUE_MAXSIZE` / `SSE_MAX_TRACKED_SESSIONS` / `SESSION_EVENT_HISTORY_LIMIT` | `1000` / `1000` / `500` | Bounds for that stream when it is on |
| `LOG_LEVEL` | `INFO` | App logger level |

---

## Development

```bash
# Python environment (uv owns it; pip is not used anywhere)
uv sync                          # base + dev, exactly as pinned in uv.lock
uv sync --frozen --project engines/cohere-transcribe   # Cohere Transcribe's own environment
uv sync --group debug            # ...plus what debug_scripts/ need (openpyxl)
uv sync --no-dev                 # deployment install, no test tooling
uv lock                          # re-resolve after editing pyproject.toml
uv add <pkg> / uv remove <pkg>   # edit pyproject.toml and the lock together

# Frontend (port 5173)
npm run dev

# Backend (port 8787, no auto-reload)
npm run dev:api

# Backend with reload (watchfiles restarts the server on .py changes under
# fastapi_backend/app and scripts/; one instance only)
uv run python scripts/run_api.py --reload

# Tests
cd fastapi_backend && uv run pytest    # or: npm run test:api
npm run test:ui                        # node --test over test/*.test.mjs
npm run build && npm run test:e2e      # five flows in real Chrome (needs Chrome and ffmpeg)

# Migrations (the app also applies these at startup unless DB_AUTO_MIGRATE=false)
cd fastapi_backend && uv run alembic upgrade head
cd fastapi_backend && uv run alembic current    # what this database is stamped at
cd fastapi_backend && uv run alembic revision --autogenerate -m "add x"
cd fastapi_backend && uv run alembic check      # models vs. migrations are in sync

# Hatchet worker (only when JOB_QUEUE_BACKEND=hatchet)
uv run python -m app.queue.hatchet_worker
```

**Deploying on one VM, uploads from other devices.** Supported with local
storage as-is: parts go through `/api/uploads`, the server owns the disk, and
every frontend URL is relative to the page's origin. What the defaults
withhold is *reach*: `API_HOST=127.0.0.1` and nothing serving `dist/`. The
deployment sets `API_HOST=0.0.0.0` and `SERVE_FRONTEND=true`, and the API
mounts the build itself — `app/api/frontend.py`, mounted **after** every
router so the catch-all only sees what `/api` and `/media` did not claim.
The mount knows Vite's output: `assets/*` is content-hashed and cached
immutable for a year; `index.html` is `no-cache` (revalidated, so a new
deploy's chunk names reach a returning browser); a path with no extension
answers `index.html` so a pasted link boots the app; a missing asset still
404s so a stale chunk request fails loudly for `lazyRoute.jsx`'s boundary
rather than executing HTML. A reverse proxy is optional and
[deploy/nginx/](deploy/nginx/osce-marker.conf.example) shows the three
settings that break this app at their defaults (body limit below the 8 MB
part, buffered SSE, untrusted `X-Forwarded-For`). Full recipe:
[docs/deployment-vm.md](docs/deployment-vm.md). Local storage remains one
filesystem — a worker on a second machine needs `STORAGE_BACKEND=gcs`.

**Dependencies:** `pyproject.toml` + `uv.lock` (both committed) are the single
source of truth; the old `requirements.txt` files are gone. `.python-version` pins 3.12,
which uv downloads if the machine lacks it. `[tool.uv.sources]` routes
`torch`/`torchaudio`/`torchvision` to PyTorch's cu128 index, so `uv sync`
installs the CUDA builds directly — the pip-era "reinstall torch from the CUDA
index afterwards" step is gone, and no later group install can swap them for
CPU wheels. uv creates `.venv` in the project root, so the `SCORER_PYTHON_BIN`
and `WHISPERX_BIN` auto-detection in `config.py` is unchanged.

**A `uv sync` is exact, not additive — the one behavioural change from pip
that bites.** `pip install -r` only ever added; `uv sync` makes `.venv` match
the lock *for the groups named on that command line* and uninstalls everything
else. That once removed an optional speech engine installed as a dependency
group while Settings still named it, which is one reason each optional engine
now has a project of its own under [engines/](engines/README.md) that no
backend sync touches. A bare `uv run` is *inexact* — it installs what is missing
and removes nothing — but every npm script and `scripts/dev.mjs` still invoke `uv run --no-sync`: an
environment step should be explicit, not a side effect of starting the dev
server. `PYTHON_BIN` still overrides the interpreter in `dev.mjs` for a
hand-managed environment.

A missing environment does not cost a session. `TranscriptionRouter`
asks the selected engine's own `availability()` — the probe the settings screen
reads — *before* running it, and an engine that is not installed here is
handled like one the host cannot hold in memory: the run goes to the configured
default engine, then to WhisperX (`TRANSCRIPTION_ENGINE` may itself name an
optional engine that cannot run here), loudly, with `fallbackFrom` /
`fallbackReason` on the step metadata. Both are `HOST_CANNOT_RUN_ENGINE_ERRORS`
(`TranscriptionResourceError`, `TranscriptionEngineUnavailableError`) — typed,
non-retryable, so the queue does not spend its attempts spawning an interpreter
that exits at once. `SubprocessEngine` also classifies the script's exit code 3
(not installed: the minute the availability answer is cached, or a half-built
environment that fails on an import) and 4 (weights neither cached nor
downloadable).

**Speech models as subprocesses.** Every engine but WhisperX is a script plus a
[`SubprocessEngine`](fastapi_backend/app/pipeline/transcription/subprocess_engine.py)
subclass. The base owns the availability probe, the weight download, the
classification of a run that died of memory, progress, the pyannote pass, the
subtitles and the artefact; a subclass supplies its settings form, its script's
flags and its interpreter. The script side of the contract is
`scripts/transcription_script.py` (standard library only, because interpreters
that import it share no packages). A model whose packages cannot live beside
WhisperX's gets a uv project of its own under [engines/](engines/README.md),
which also lists the steps for adding one. A missing environment makes the
engine unavailable, and the run goes to WhisperX like any engine that is not
installed. So does a `WHISPERX_LANGUAGE` outside the engine's `languages` (the
model would refuse it on every attempt), and a package that is installed but
whose native library does not load: a script imports its packages inside
`importing_packages()`, because the `OSError` that raises means the recording
anywhere else. The token in `WHISPERX_HF_TOKEN` reaches a model only when its class
sets `needs_hf_token`. Cohere Transcribe is the only such engine shipped; the
halves of the base it does not use (text `segments`, gated weights, the backend's
interpreter) are tested through `tests/fixtures/plain_text_engine.py`. Every
deployment installs an engine by its folder name: `setup.sh --cohere`,
`build_portable.py --cohere`, or `engines` in `host.config.json`. None of them
fails when the engine cannot be installed.

A script that returns `words` instead of `segments` is labelled **word by
word** (`segments_from_words` in
[diarization.py](fastapi_backend/app/pipeline/transcription/diarization.py)): a
line ends where the speaker changes, so a short reply inside a decoded window
keeps its own speaker. Every word the model said must reach the transcript with
a time: `timed_words` in `scripts/cohere_transcribe.py` puts back what the
aligner leaves out (a lone symbol, a stretch too fast to align). It pairs each
timed word with the next word that reads like it, never by a diff, which can
move a repeated word to another time and so to another speaker. Labelling is
words x turns, so the base runs it off the event loop. The Cohere
processor must be loaded from the checkpoint's folder, never by repo id:
offline, transformers silently substitutes the text tokenizer for the alignment
tokenizer and every word time is wrong. The script refuses to run when that
happened.

The `debug` group (`uv sync --group debug`) carries what only the hand-run
`debug_scripts/` need — `openpyxl` for the RT-DETR tuning sheets. It was a
manual pip install before and vanished with the rebuild, for the same reason.

**Schema:** Alembic owns it; there is no `create_all` script. `scripts/init_db.py`
used to offer one, which would have built the tables *without stamping a
revision* — the next `alembic upgrade head` then finds an unstamped database and
either fails or replays migrations over live tables. `npm run db:reset` clears
the data and tells you to migrate; the API migrates at startup unless
`DB_AUTO_MIGRATE=false`.

**Smoke tests and Windows:** `e2e/` drives the built page and the real API
through Chrome: sign-in, a finished session's marks and a rename, an upload up
to `queued`, an invitation, and every lazily loaded page. `serve.py` never
starts a queued job, so no model runs. CI runs it on every pull request. The
backend suite also runs on Windows, the production platform, on pushes to main
and on a manual run (`gh workflow run ci.yml --ref <branch>`); pull requests
skip that job because it is slow. A release needs both.

**Tests:** `test/` is the browser suite (`*.test.mjs`, run by `node --test`) and
`fastapi_backend/tests/` the Python one. Anything that makes a live, billable
call is neither — those live in `debug_scripts/` and are run by hand
(`debug_scripts/check_nvidia_api.py`). Shared Python doubles live in
`fastapi_backend/tests/fixtures/`: `events.py` (`RecordingEvents` — one double
for `EventService`, replacing thirteen bespoke copies that each knew only
`publish`), `scoring_doubles.py` (`ContentMarkingSeam`, which gives a
`run_content_scoring`-shaped double the prepared-run seam the pipeline actually
calls) and `mail.py` (`RecordingEmailSender` — the mail backend
`build_test_client` injects, which keeps every message and hands back the link
an email carried so a test can follow an invitation the way a person would;
`configured=False` imitates the console backend, `fail_with=` a dead relay).
`test_routes.build_test_client` seeds the bootstrap admin (`admin` / `admin`)
the way `startup()` does.

**Windows:** `run_api.py` always sets `loop="none"` so uvicorn keeps the `WindowsSelectorEventLoopPolicy` that async psycopg needs. `--reload` is driven by `watchfiles.run_process`, not uvicorn's own reloader: uvicorn restarts its worker with `os.kill(pid, CTRL_C_EVENT)`, and Windows delivers a console control event to *every* process on the console — under `npm run dev` that killed node, vite and npm too, which looked like the server shutting itself down on save. Never run two API instances on same port.

---

## Scoring Scripts (Subprocess Architecture)

All three scorers are independent Python subprocesses. Read from disk, write JSON to disk.

| Script | Input | Output |
|---|---|---|
| `nvidia_osce_assessor.py` | `--transcript` normalised JSON + `--case-study` PDF (+ `--rubric-cache` dir) | `scores/<id>.json` (single) or `scores/panel/<id>/<markerKey>.json` (one panel marker) |
| `osce_panel_adjudicator.py` | `--marker` sheet ×N + `--transcript` + `--case-study` (+ `--rubric-cache`, `--tie-break`, `--without-adjudicator`, `--warning`) | `scores/<id>.json` + `scores/panel/<id>/adjudication.json` |
| `audio_professionalism_extractor.py` | `--audio` MP3 + `--transcript` normalised JSON | `audio_professionalism/<id>.json` |
| `nvidia_osce_communication.py` | `--transcript` normalised JSON + parsed rubric JSON + optional `--audio-professionalism` JSON | `communication_scores/<id>.json` |

The audio-professionalism script has no role mapping to read (the transcript carries diarisation labels only), so it picks "the student" as the speaker who asks the most questions (at least two, strictly more than anyone else), else the speaker who opened the station, at a confidence below its low-confidence warning line. Talk time is not used: in a history-taking station the actor-patient often talks most. `student_speaker` in its output records `selection`, a plain-words `reason` and per-speaker evidence (`speakers[]`).

Communication scorer takes audio professionalism as optional input — must run after it. Content scorer is independent, runs parallel to the whole communication branch.

**Every input is handed over; none is guessed.** `ScoringPipeline` passes the
normalised transcript (`transcripts/<id>.json`) to all three scorers and the
session's own case-study PDF to the content scorer, and fails the step with a
non-retryable 422 naming the missing path when one is absent. The scripts
used to resolve inputs themselves when a flag was omitted — the raw WhisperX
`.srt` over the normalised JSON (so hallucination drops and speaker labels
never reached the content scorer, and the two branches scored different
transcripts), and the *newest PDF in the upload folder* when the case study
was missing (another session's rubric, silently). Those fallbacks are gone:
`scripts/scorer_inputs.py` is the shared contract — required flags, an
optional input that is named but missing is still an error, exit code 2 on
usage errors, which the job queue does not retry.

Content scorer has checkpoint/repair: saves after each LLM call, up to 2 repair passes on bad JSON output, resumes from checkpoint on crash. A checkpoint resumes *interrupted* work only: a run whose sheet is still unusable after its repairs clears it before failing (`scorer_checkpoint.clear_checkpoint`), and a resume that finds one already at the repair limit with a fatal issue outstanding starts fresh, so the queue's retry never replays the failure without calling the model. A resume re-judges the saved reply rather than reading the verdict back, so one left with only warnings is written.

**A leftover issue is a warning unless the sheet is not the model's marks.** Each validator (`check_output` in [content_marking.py](scripts/content_marking.py) and [nvidia_osce_communication.py](scripts/nvidia_osce_communication.py)) answers a `SheetCheck`: the sheet, every issue the repair prompt lists, and the `fatal` subset that forbids writing it once the repairs are spent. Fatal is no criteria (an unparseable reply included), more than half the criteria left to the validator, no criterion carrying the model's own evidence (`unusable_sheet_reasons` in [core/scorer_utils.py](fastapi_backend/app/core/scorer_utils.py), shared by both), and, for content, a **critical** criterion with no answer or no Yes/No verdict, because the placeholder "No" there would fail the student by itself. A placeholder ("No" / "None") also may not decide the verdict: the workspace shows it as the model's mark, so when the same sheet with every placeholder answered favourably (Yes / All) would reach a different pass/fail, the sheet is refused too. Everything else is written with its placeholder and the issue in `warnings`: an unanswered non-critical criterion, a missing reason, an invalid or out-of-range timestamp, feedback the quote heuristic dislikes. Both scorers used to refuse the whole sheet over any leftover (one Keep/Start/Stop line saying "since 10:30" failed the session, and every retry paid three model calls), with an error that blamed a truncated response; the error now names the fatal issues, and mentions truncation only for a reply that was not JSON. A content "No" the validator filled in carries `placeholder: true` on its criterion (a model's own answer never has the key), which is how a panel knows that marker has no vote there. The panel adjudicator re-validates a marker sheet by the same rule, refusing only a fatal one, and holds its own reply's timestamps to the same range check (a moment past the recording is repaired, then blanked).

**The examiner reads those warnings.** [lib/sheetWarnings.js](src/lib/sheetWarnings.js) turns each validator issue into a sentence that names the criterion ("The AI gave no usable answer for criterion 4 ("..."), so it was recorded as No."), shown in one amber "Check these marks" box on the Content and Communication tabs. A panel's box is inside `PanelMarkingSummary`: `panel.warnings`, then `panelReport().markerNotes`, the markers' own warnings that those do not already give. A warning with no sentence of its own is shown as it stands, so a new validator issue is never hidden; give it a sentence there.

**A printed cut score is reported, not applied.** Content passes at half of the criteria whatever the case study says. `cut_score_warning` in [rubric_section.py](scripts/rubric_section.py) reads the pass rule in the rubric section ("Cut Score: 6/8", "60%", "MUST SCORE >=6 (OUT OF 8 POINTS)") and, when it asks for another number, the assessor and the adjudicator add "The case study prints a cut score of 6 of 8; this result uses 4 of 8 ..." to the sheet's `warnings`. Anything it cannot read for certain (another scale than the criteria count, the communication part's rule, "more than", two rules that differ) says nothing. It reads the cached section text, so the extraction's shape and `EXTRACTOR_VERSION` are unchanged.

**The transcript is evidence, never instructions.** The content, adjudication, feedback-merge, communication and preprocessor prompts all carry `TRANSCRIPT_GUARD` in the system prompt and put what was said (a marker's reasons and feedback notes included) through `transcript_block`, both in [transcript_guard.py](scripts/transcript_guard.py). The block cuts any run of three or more angle brackets inside it, so speech cannot write the closing delimiter. A new prompt that shows a transcript uses both; a change to the guard's wording bumps all four prompt versions.

**An answer names the criterion it scores; its position does not.** Both prompts hand each criterion an `id` (content: its 1-based rubric position, added at prompt time, so the cached rubric is unchanged; communication: the rubric's own id), and each answer echoes it. `match_criteria_answers` in [core/scorer_utils.py](fastapi_backend/app/core/scorer_utils.py) is the one place either scorer pairs an answer with a criterion. It matches by `id`, and the answer's `label` must agree with that criterion (case and whitespace folded). An answer with no id is matched by an exact label, which is how a sheet written before `content-marking-v3` still re-validates. Position is never used. An answer that names no criterion, contradicts its own label, or repeats a criterion is a validation issue, so the repair loop runs. A criterion still unmatched after the repairs is written as "No" / "None" with the issue in `warnings`. The validator used to pair the i-th answer with the i-th criterion and overwrite its label, so a reordered reply moved a critical "No" onto another criterion and the student passed with no issue raised. The adjudicator's resolutions were always keyed by index; a disputed index answered twice is now an issue too, not "the last one wins".

**An evidence timestamp names one second, in every reader.** The scorers write a model's cited moment onto the sheet (`normalize_timestamp`), the panel adjudicator centres its transcript window on it, and the workspace seeks the player to it. All of them read it through one rule, `evidence_timestamp_seconds` in [core/scorer_utils.py](fastapi_backend/app/core/scorer_utils.py) and its twin `parseEvidenceTimestamp` in [lib/format.js](src/lib/format.js): `[H:]MM:SS[.fraction]`, a leading field of one to three digits (`120:05` is 120 minutes), later fields 00-59, the fraction a decimal fraction of a second, and nothing read out of a longer digit or colon run. Anything else is no timestamp, which the validators send back for repair. Both are pinned to `test/fixtures/evidence_timestamps.json`. The leading field used to stop at two digits, so `120:05` was written as `00:20:05`, and the browser read `.9` as nine milliseconds. A well-formed timestamp must also name a moment the recording reached: each scorer reads the transcript's end (`transcript_end_seconds`, its latest segment time), and `evidence_timestamp_range_issue` sends back for repair a timestamp more than `EVIDENCE_TIMESTAMP_TOLERANCE_SECONDS` (5 s) past it; one still out of range after the repairs is written as the 00:00:00 placeholder with a warning. Evidence cited at 01:15:00 of a 30 s clip used to be taken at its word.

**The rubric is extracted from the case-study PDF once, not once per marker.**
Pulling the clinical context, the rubric section and the criteria out of a PDF
is a pure function of that file's bytes, so `scripts/case_study_rubric.py`
caches the result under `storage/output/case_study_rubrics/`, keyed by a SHA-256
of the file plus an `EXTRACTOR_VERSION` covering the parsing itself. A
deterministic entry cannot go stale: different bytes are a different key (a parser change bumps `EXTRACTOR_VERSION`, so older entries are never looked up). Criterion numbering counts only as list structure: a number-and-dot must open a line *and* be the next number in sequence from 1, so "aged 65. " in a criterion's prose, or a figure a line wrap left at a line start, never splits it. A combined marking guide (station script, examiner notes, PART 1 checklist, PART 2 communication rubric, PART 3 feedback samples in one PDF) is read part by part: the checklist starts at its own heading line, never at the examiner notes that name it, and ends at the next `PART N.` heading or the communication rubric's title; the last criterion stops at the pass rule (`Cut Score` or `TO PASS, STUDENT MUST SCORE`). `parse_communication_rubric.py` likewise reads only from its title / `OSCE RUBRICS` heading to the mark-scheme notes (`Notes:` or `*For each criterion`), takes criterion numbers in sequence from 1, and treats a section name as a header only right before a criterion number, so the same words inside an indicator stay in it. An
LLM-produced entry has more inputs than the bytes, so it is judged on read
(see **Rubric extraction LLM fallback**). A panel of N markers used to pay
N+1 identical pypdf passes (the adjudicator repeats the extraction so its
criteria align with the markers'), and every clip child of a long recording
repeated them again against the *same* case study — the cache collapses all of
that to one.

The markers of a panel start simultaneously, so a cold cache would be missed by
all of them at once; one process takes an operating-system file lock and the others
adopt its result. The lock lasts exactly as long as its holder's process (no
heartbeat, no clock compared), so a killed holder is replaced at once. A waiter
gives up after `extraction_budget_seconds()`, every model call one extraction can
make (45 minutes by default); a holder that is suspended rather than dead therefore
blocks the others that long, the price of never extracting beside a slow one. An
extraction made without the lock still publishes through `_publish`, where the
first entry wins and later extractors return that one. Two markers can still get
different lists when the entry cannot be stored (an unwritable folder, or a file
another program keeps open for more than about 13 s; both are logged). Every failure path — no `--rubric-cache`, an unwritable
directory, a corrupt entry, a lock holder that died — falls back to extracting
in-process, so the cache can make a run faster and never makes one fail. The
adjudicator reads the same entry the markers wrote, which is also why it cannot
disagree with them about the criteria list.

`PipelineService` reaches the content scorer through
`ScoringPipeline.prepare_content_marking` — required, not probed. It used to be
fetched with `getattr` and fall back to a plain `run_content_scoring`, a
production branch that existed solely so test doubles could skip the seam, which
meant those doubles exercised a path the real pipeline never takes. The plan is
resolved only once the step is known to be enabled: resolving it reads settings
and the credential store, and a disabled step has no run to describe.

---

## LLM Provider Layer

The vendor is a **runtime** choice, not a build-time one. `app/llm/` holds one
provider contract and six implementations (NVIDIA, OpenAI, Anthropic, DeepSeek,
Gemini, OpenRouter); the operator picks a primary and a fallback in
Settings → Scoring model. Adding a provider to the *build* is a module plus one
line in `app/llm/registry.py`. Adding one to a *deployment* needs no code at all
— see **Operator-defined providers** below.

Five providers speak the OpenAI wire format and share
`providers/openai_compatible.py`; only Anthropic has a native adapter (httpx, no
extra dependency). Vendor-specific request switches — Nemotron's
`chat_template_kwargs`, OpenRouter's `reasoning` object — are isolated in each
provider's `extra_body()`, because plain OpenAI 400s on both.

**`LLMRouter.complete()` is three nested loops, each recovering from a
different failure:**

| Loop | Recovers from | Behaviour |
|---|---|---|
| targets | vendor outage, revoked key, deprecated checkpoint | primary, then each fallback |
| modes | a provider that rejects `response_format` or a reasoning switch | `structured` → `json_only` → `plain` |
| attempts | rate limits, 5xx, socket resets, truncated bodies | equal-jitter exponential backoff, honouring `Retry-After` |

Anything terminal short-circuits: a 401 skips straight to the next target
instead of burning nine attempts proving the key is still bad. A provider that
fails `LLM_CIRCUIT_FAILURE_THRESHOLD` times in a row is skipped for a cooldown —
but never when it is the only target left, so a stale breaker cannot be the
reason an assessment dies.

**The deadline is shared, and a slow primary cannot starve the fallback.**
`LLM_TOTAL_TIMEOUT_SECONDS` covers the whole call, so a primary that hangs for
its full per-request timeout on every attempt, or answers 429 with a long
`Retry-After`, used to spend it all (or raise `LLMDeadlineError` on the retry
delay) and the configured fallback was never called. Now each target still to
come keeps `min(per-request timeout, an equal share of what is left)` in
reserve (`LLMRouter._target_budget_end`): a target's requests are capped to
its own share, and when the share runs out, or a retry delay does not fit in
it, the router moves to the next target instead of failing. The last target
may use everything left, so a single-target routing behaves as before and its
exhaustion is still `LLMDeadlineError`. A target whose circuit is open is owed
no reserve; it stays the last resort. When the deadline is derived rather than set,
the router raises it to one full per-request timeout per target, so with three
or more targets no share is shorter than a request and a primary that answers
slowly but inside its timeout is never cut off; an explicit
`LLM_TOTAL_TIMEOUT_SECONDS` is the operator's and is split as it is.

**Three backoff implementations exist; know all three before writing a
fourth.** `llm/retry.py::backoff_delay` is this router's own equal-jitter
curve. `job_queue_service.compute_retry_backoff_seconds` is a second,
separately-tuned equal-jitter curve for job retries — the webhook dispatcher
(see **Webhooks**) deliberately calls that one rather than adding its own,
since both are "retry a network call a bounded number of times" with the same
jitter reasoning. `core/utils.py`'s Windows file-rename retry is different in
kind, not just a third copy: a synchronous `time.sleep` loop with no jitter,
retrying an OS-level sharing violation on an atomic rename rather than
backing off a remote call, so it is not a candidate to merge with the other
two.

**A request is shaped for the model it goes to.** `LLMProvider.output_budget`
is the one place the deployment-wide `LLM_MAX_TOKENS` meets a model's own
`ModelSpec.max_output_tokens`: the budget is clamped per target (a fallback gets
*its* limit, not the primary's), an id outside the shortlist or a spec with no
declared limit keeps the configured value, and a clamp is logged once at INFO.
Every adapter — OpenAI-compatible, Anthropic, custom — calls it, so a vendor is
never sent a budget it answers 400 to (terminal for the target; it used to make
DeepSeek and gpt-4o panel markers always degrade). `ModelSpec.token_parameter`
and `supports_sampling` carry the o-series' differences (`max_completion_tokens`,
no `temperature`/`top_p`) as data rather than model-id string matching. The
Settings **Test** builds its request from `request_defaults_from_env` — the same
sampling, budget and ladder a scoring run starts from, with only the prompt
swapped — so a provider that rejects the real shape fails the test; the budget is
a ceiling, not a spend. The picker shows each model's output limit: a content
sheet is long, and a low ceiling (8K) can truncate it.

**Selection applies to the next run everywhere, with no restart.**
`LLMSettingsService.routing()` resolves `llmPrimary` / `llmFallbacks` before
every scoring call, the same contract the transcription engine uses, so a model
changed mid-queue applies to the next run in every process. It also filters: a
provider this build dropped, or one with no API key on this machine, is removed
and the first usable fallback is promoted. If filtering would empty the list the
raw selection is kept, so the failure names the missing credential instead of
saying "no target".

That contract used to be kept by querying on every run. It is now kept by the
database announcing the change instead — see **Caching the scoring hot path**
below. The guarantee is unchanged; only the mechanism moved, from asking every
time to being told when it matters.

**Keys are operator-managed, encrypted, and write-only.** Settings → Provider
API keys sets one key per *platform* (an OpenRouter key covers every model
OpenRouter offers), so rotating a leaked credential is a thirty-second action in
the browser rather than an ssh session plus a restart. What makes that safe:

| Concern | How it is handled |
|---|---|
| Database dump | Row is AES-256-GCM ciphertext (`app/core/secret_box.py`); the master key comes from `CREDENTIAL_ENCRYPTION_KEY`, or is HKDF-derived from the deployment's auth secret |
| Row swapped between providers | Provider id is the AEAD's additional authenticated data, so a moved ciphertext fails to open |
| Settings screen leaking it | Nothing reads a key back. `GET /api/settings/llm-providers` carries `last4`, source and the last test verdict only, and there is no GET counterpart to the write endpoint |
| `app_settings` disclosure | Keys are never stored there — that table is returned verbatim to every settings reader |
| Vendor echoing the key in a 401 | Every provider message passes through `redact_secrets` before it reaches a response or a log |
| Vendor echoing the key in an error a script writes to a file | `LLMProvider.redact_error`, called by the router for every failed attempt, masks the key and the extra header, query and body values of the provider it called, in the error and in everything it was raised from. An adapter that shortens a vendor's text calls `redact` before it cuts. So a sheet's `warnings` and a rubric's `extraction.warnings` can quote an LLM error as it is |
| Subprocess printing its key | `CommandRunner` masks each line it reads, before it reaches the job's error, the session, the log or the event stream: variables named like a credential, `--hf_token` and the extra header, query and body values, raw, JSON-escaped or URL-encoded (`credentials_given`). This is for tracebacks and libraries' own messages; a key split over lines, cut, or changed in case is not recognised. The stdout it returns may be a script's JSON, so the extra values are not masked in that |
| Subprocess blast radius | `credential_env_for` forwards only the providers the routing actually names. The deployment's NVIDIA key is added in one place, `with_default_key`, and only for a script that calls a model when no routing could be resolved; an adjudicator started `--without-adjudicator` gets no key |
| Master key rotated or lost | `key_fingerprint` on the row makes it read as *unreadable*; the screen asks for a re-entry instead of decrypting to garbage |

Precedence is **saved key > platform secrets file > environment**, because a
rotation performed in the UI has to win over a stale `.env`; the screen labels
which source is in force. Keys are read live per run like the model selection,
so a rotation applies to the next assessment in every process — clip children
and the Hatchet worker included — with no restart. The serialised routing blob
stays credential-free and safe to log.

**Subprocesses get the same answer.** `ScoringPipeline.scoring_env()` and
`TranscriptPreprocessor.preprocess_env()` serialise the resolved routing into
`OSCE_LLM_ROUTING` and forward only the credentials that routing needs.
`scripts/llm_bootstrap.py` puts `fastapi_backend` on `sys.path` and re-exports
the router, so the scorers and the API can never disagree about which model ran.
Running a scorer by hand with no `OSCE_LLM_ROUTING` falls back to the legacy
`NVIDIA_MODEL_NAME` / `NVIDIA_FALLBACK_MODELS` behaviour unchanged. That
by-hand case is also the only reason `scripts/env_loader.py` reads `.env` at
all — a real run already receives everything it needs, explicitly, from the
process that spawned it. `load_env_file` therefore takes an `allowed_keys`
allowlist (`scripts/scorer_env_allowlist.py`, least-privilege per script) so
a `.env` load cannot readmit `AUTH_SECRET`, `DATABASE_URL` or every provider
key this deployment holds into a scorer's environment — nearly all of them
would otherwise be unset in the curated environment a real run starts with,
so an unrestricted load re-admitted the very secrets `inherited_env()`
(`app/core/subprocess_env.py`) exists to withhold. A script `CommandRunner` started
(`OSCE_SUBPROCESS` is set) takes no `*_API_KEY` from `.env` at all: it was handed the
keys its routing names. So a key added to `.env` while the API is running needs a
restart of the API (and the Hatchet worker); one saved in Settings does not.
`inherited_env()` admits configuration namespaces by prefix (`HF_`, `CUDA_`, `TORCH_`, …) but never a name with a credential word in it (`TOKEN`, `KEY`, `SECRET`, `PASSWORD`, `CREDENTIAL`, `AUTH`), whichever list would admit it: `HF_HOME` reaches a model subprocess, `HF_TOKEN` does not. A credential reaches a subprocess only from the caller that resolved it.

Each score file records the model **that actually produced it** (`model`,
`model_provider`) rather than the configured primary — after a fallback those
differ, and the content scorer's crash checkpoint carries the same provenance so
a resumed run does not relabel a half-finished sheet.

### Marking modes

Content is marked by one model or by a **panel**; the operator chooses in
Settings → Marking mode, stored as `llmMarkingMode` / `llmPanel` in
`app_settings`. Design and the literature it rests on:
[docs/multi-model-marking-plan.md](docs/multi-model-marking-plan.md).

| Mode | What runs |
|---|---|
| `single` (default) | One assessor subprocess against the routing above, with its fallbacks. Unchanged behaviour. |
| `panel` | ≥ 2 **markers** — the *same* assessor script, one model each, the same prompt, in parallel — then the **adjudicator** script, which settles every unanimous criterion in code, asks a third model about the disputed ones in one batched call, merges the coaching feedback in another, and writes the final sheet. |

**Why disputes-only, not "compile two sheets".** The judge-panel literature is
consistent: free-form synthesis of whole answers loses to a single strong model,
debate rounds converge on a shared *biased* answer, and majority voting is near
chance on exactly the hard items. What holds up — and matches human OSCE
double-marking — is independent first passes with escalation only where they
disagree. So the adjudicator never re-marks a sheet: it sees each disputed
criterion, every marker's position with the transcript around the moment it
cited (±45 s, `reconciliation.transcript_window`), marker order **shuffled per
criterion** (seeded by session + index, so a re-run reproduces the prompt), and
the markers' leniency policy **verbatim** — `content_marking.LENIENCY_POLICY`
is one constant, used by both prompts, because a stricter third voice is the
documented way to drag a panel's marks down.

**The pieces and who owns what.**

| Concern | Where |
|---|---|
| Config value (`MarkingMode`, `TieBreak`, `PanelConfig.validate`) | [llm/panel.py](fastapi_backend/app/llm/panel.py) |
| Plan for one run — mode, per-target environments from **one** credential snapshot, effective-vs-selected reasons | `LLMSettingsService.marking_plan()` → `MarkingPlan` in [marking/base.py](fastapi_backend/app/pipeline/marking/base.py) |
| Strategy dispatch, mode-aware cache predicate, step metadata | `ScoringPipeline.prepare_content_marking()` → `ContentMarkingRun` in [pipeline/scoring.py](fastapi_backend/app/pipeline/scoring.py) |
| Parallel markers, reuse, degradation, adjudicator spawn, progress | [marking/panel.py](fastapi_backend/app/pipeline/marking/panel.py) |
| Model-free reconciliation (align, settle, κ, tie-break, windows, panel block) | [marking/reconciliation.py](fastapi_backend/app/pipeline/marking/reconciliation.py) — imported by the API **and** the script via `llm_bootstrap` |
| Reuse predicates for marker sheets and the final sheet | [marking/sheets.py](fastapi_backend/app/pipeline/marking/sheets.py) |
| Prompts + validators for adjudication and feedback merge | [scripts/content_marking.py](scripts/content_marking.py) beside the marker prompt |
| The third call, checkpointed | [scripts/osce_panel_adjudicator.py](scripts/osce_panel_adjudicator.py) |
| Settings card / results view / form logic | [src/MarkingModeSettings.jsx](src/MarkingModeSettings.jsx), [src/PanelMarkingSummary.jsx](src/PanelMarkingSummary.jsx), [src/lib/llmProviders.js](src/lib/llmProviders.js), [src/lib/panelReport.js](src/lib/panelReport.js) |

**The plan is read once, at the start of `content_scoring`.** The pipeline
service calls `prepare_content_marking` *before* the cache check, so the same
plan decides whether the sheet on disk still counts and what runs if it does
not; a toggle flipped mid-run applies to the next run. `MarkingMode` and
`TieBreak` are in the generated browser enums (`scripts/generate_enums.py`).

**A marker's sheet is named by `marker_key`, which is readable, not
injective.** `scores/panel/<id>/<markerKey>.json` lowercases provider and model
and collapses punctuation (`vendor/model.v2` and `vendor-model-v2` are both
`openrouter__vendor-model-v2`), and that spelling is the layout of every sheet
already on disk, so it stays. Two markers sharing a key would share a file — one
model reconciled against itself, reported as full agreement — so
`PanelConfig.validate` compares markers by `marker_key`, not `target.key`: the
settings route refuses such a panel (422), a row stored before the check runs
single mode with the reason as a warning, and the settings form refuses it first
(`markerKey` in `src/lib/llmProviders.js`). The same rule as the
`OSCE_LLM_KEY_<ID>` collision in **Operator-defined providers**.

**Every subprocess gets an environment that names only its own target and
carries only its own key** — `subprocess_env_for(config, resolved)`, cut from
the one `resolve()` snapshot. Markers have **no fallback chain**: a fallback
landing on the other marker's model turns the panel into two samples of one
model, which measures nothing. The adjudicator runs alone for the same reason —
falling back to a marker's model would let a marker judge its own dispute. When
no adjudicator can run here the script is started `--without-adjudicator` and
disputes fall to the tie-break; `OSCE_LLM_ROUTING` is deliberately not set, so
the legacy `NVIDIA_MODEL_NAME` path cannot quietly make a marker the judge.

**Failure semantics — a panel never fails an assessment single mode would have
passed:**

| Event | Outcome |
|---|---|
| One marker fails after its own retries | Final sheet = the survivor's, verbatim, with `panel.degraded = {reason, effective_mode: "single", marker}`; the step completes; the results view shows a "Single marker only" banner; the next run refreshes it, reusing the good sheet and re-marking only the failed marker |
| Every marker fails | The step fails, as single mode would |
| Adjudicator dead / bad JSON after 2 repairs | Each unsettled dispute goes to a strict majority of the markers that answered when there is one (`majority`; only a panel of three or more can have one), and only a tie falls to `tieBreak` (`lenient` = Yes, the rubric's own borderline rule; `strict`; `first_marker`, the first marker that answered), labelled `tie_break:<policy>` per criterion; feedback falls back to the marker whose verdicts sit closest to the final ones, and the sheet says whose |
| A marker gave no usable Yes/No for a non-critical criterion | It has no vote there (`MarkerVote.answered`): not in unanimity, majority, tie-break, agreement or κ, and the adjudicator is not shown it as a position. `panel.criteria[].votes` says `No answer`, one remaining vote is `sole_marker`, and `warnings` names the criterion and the marker. When no marker answered it, the final sheet carries the flagged placeholder "No" (`unanswered`) |
| A criterion no marker answered would decide the pass/fail | Final sheet = one marker's own, verbatim: only sheets that match every critical verdict the panel settled are considered (all of them when none does), then the one whose shown marks differ from the panel's verdicts on the fewest criteria (`contradicted_verdicts`, which the notes below list too, so the choice and the text agree), then panel order, so a critical "No" the panel overruled never fails the student while another marker's sheet was right. Its feedback is that marker's too, and `panel.degraded` names the criterion and the marker; the step completes and the marker sheets stay. The adjudicator's checkpoint stays too, so refreshing the degraded sheet over the same marker sheets does not pay again for a reply it already has (an adjudicator that never answered is asked again). `panel.warnings`, on screen and in the CSV, says what the sheet contradicts (`one_marker_sheet_notes`: each other marker's own pass/fail, and every criterion where it differs from the panel's settled verdict) and keeps the panel's own notes (a dead or dropped marker, an adjudicator that did not settle every dispute); a refresh rebuilds them from the marker sheets |
| A marker sheet from another rubric | `SheetAlignmentError`: the run fails rather than reconcile unrelated criteria item-by-item |
| Prompt wording changed (an upgrade) between two markers' runs | The sheet with the older `prompt_version` is marked again, so a panel never mixes wordings; when every marker sheet has the same version, old or not, all are adopted. A finished final sheet is never re-marked for its version |
| Restart mid-panel | Marker sheets on disk are adopted when they were marked against the criteria a marker started now would use, and marked again otherwise (except when only one marker's sheet is left: nothing is aligned then, so it becomes the degraded sheet as it is, and the next run redoes it), because the adjudicator never aligns such a sheet (`PanelMarking._criteria_labels` asks `scripts/case_study_rubric.py`, whose loading rules alone decide which cached list counts; it runs after the markers that have no sheet, and extracts the list, once, if it is gone), and they pass `marker_sheet_needs_refresh` (well-formed **and** written by the model the marker names — the sheet records the *requested* model id, so the check is exact); a half-finished marker resumes from the assessor's own checkpoint; the adjudicator checkpoints every reply under `.<id>.json.checkpoint.json` and resumes without re-asking. A repair replaces only what it answers usably (`_completion_with_repairs`), so a verdict an earlier reply gave is never lost to a bad repair, resumed or not |
| Mode / marker / adjudicator / tie-break changed | `final_sheet_needs_refresh` is mode-aware: a single sheet under panel (and vice versa), a swapped marker key or adjudicator, a degraded sheet, or a tie-break change that actually decided something all refresh; marker sheets are still reused |

**The final sheet is today's schema plus provenance.** `scores/<id>.json` keeps
`criteria[]`, `scoring_summary`, `keep_start_stop`, `overall_summary`, so the
frontend, `AssessmentService` and analytics need no change; it adds
`marking_mode: "panel"`, `model: "panel(A + B -> C)"`, `model_provider: "panel"`
and a `panel` block (`schema content-panel-v1`): `markers[]` (key, provider,
model, own pass/fail), `adjudicator` (who, whether called, whether it settled
everything, `feedback_source`), `agreement` (`total`, `agreed`, `disputed`,
`percent`, `cohen_kappa` — `null` when undefined, two-rater only — all counted
over the criteria at least two markers answered, and `pass_fail_agreed`, which
compares the markers' own pass/fail), `criteria[]` (every vote, every reason, `resolution` ∈
`agreed | adjudicated | majority | tie_break:<policy> | sole_marker | unanswered`,
`sided_with` — `null` when the marker the adjudicator named did not give that
verdict; provenance, so never worth a repair call — `confidence`), `tie_break`, `degraded`, `warnings`. The API adds
`outputs.scores.panelArtifacts` (URLs of each marker's sheet and the
adjudication record) so links stay a deployment concern, not the sheet's. The
`content_scoring` step records `metadata.markingMode`, the marker list and the
`panel` summary; `stepProgress` moves 80 % across the markers and to 100 %
after adjudication, so the session card's gauge moves inside the step.

**Adding a marking strategy** = a module beside `single.py` / `panel.py`
exposing `run(session_id, *, transcript_path, case_study_path, plan,
on_progress)`, a `MarkingMode` value, a branch in
`ScoringPipeline.run_content_marking`, and a case in
`sheets.final_sheet_needs_refresh`. Adding a marker to a *deployment* is a
dropdown: any provider in the catalogue, custom ones included.

`POST /api/admin/settings/llm-providers/test` makes one small live call to a single
target (no fallback — the operator is asking about *that* provider) so a bad key
surfaces in the settings screen rather than forty minutes into a run. It always
returns 200: a failed probe is a result the screen renders, not an API error.
An optional `apiKey` in the body probes a key that has **not** been saved — held
for that one call, never written — so a mistyped credential is caught before it
replaces a working one. Without it the test uses the key the server would
actually use, and the verdict is recorded on the row so the screen still shows
it after a reload.

`PUT` / `DELETE /api/admin/settings/llm-providers/{providerId}/key` store and revoke.
Both answer with the same provider description every other settings read gets,
so the screen refreshes in one round trip without the key travelling back.

### Operator-defined providers

Six vendors ship in the build. A seventh — a lab an institution just signed
with, a departmental gateway, an Azure deployment, a vLLM box in the server room
— is added in **Settings → Custom scoring providers** and is routable by the next
assessment, with no release and no restart.

**What the form asks for is a union of what the market needs to open a
connection, and everything in it is optional except the id, the endpoint and the
key.** Bearer tokens cover most vendors; Azure wants the key in an `api-key`
header plus an `api-version` query parameter; Anthropic-shaped relays want
`x-api-key` and `anthropic-version`; Google's REST surface wants it in the query
string; OpenAI accepts organisation and project headers; Cloudflare and Azure
put an account id or region *in the URL*; OpenRouter wants `HTTP-Referer`. No
single vendor needs more than a handful, which is exactly why the schema is a
union of optional fields rather than a profile. `{region}`, `{accountId}`,
`{organizationId}`, `{projectId}` and `{apiVersion}` are substituted into the
base URL, so changing region is a field edit rather than a URL rewrite.

**The model id is deliberately not part of it.** A platform and a checkpoint are
different decisions with different lifetimes — one key authorises a whole
catalogue — so the model stays in Settings → Scoring model. A custom provider
ships an empty model shortlist and `allowsCustomModel: true`, which is what makes
that card ask for a typed id.

**The endpoint is guarded against request forgery, but with a different
policy than a webhook's.** [llm/custom.py](fastapi_backend/app/llm/custom.py)'s
`validate_provider_endpoint` and [core/webhook_url.py](fastapi_backend/app/core/webhook_url.py)'s
`validate_webhook_url` share one resolve-and-classify core
([core/network_guard.py](fastapi_backend/app/core/network_guard.py)'s
`AddressPolicy` / `resolve_hostname`, and `GuardedTransport` at connect time), but a webhook always points *outside*
this deployment while a custom provider routinely points at this
deployment's own network on purpose — a self-hosted vLLM box, a departmental
gateway, both explicitly documented use cases above. So private (RFC1918)
space stays reachable; only loopback, link-local (the cloud metadata address
included), multicast, reserved and unspecified addresses — which have no
legitimate inference-endpoint use — are refused. The check runs against
`resolved_base_url()` (placeholders filled in), not the stored template,
which would only ever fail to resolve; and it runs once, at the write
boundary (`CustomProviderService.save`), not from `from_raw` — that function
also rehydrates every already-stored row on each catalogue rebuild, the
scoring hot path, where a DNS lookup has no business running and a transient
resolution failure must never make a previously-accepted provider unreadable. That check judges a URL once; the request is judged again where it matters, at the connection. Every LLM HTTP client is built by `LLMProvider.http_client`: it never follows a redirect (a 3xx is `LLMConfigError`, a base URL to correct, for shipped vendors too), and a custom provider's carries `GuardedTransport` ([core/network_guard.py](fastapi_backend/app/core/network_guard.py)), which resolves the host, refuses any blocked address, and connects to the address it checked (`Host` and TLS SNI keep the name), so a DNS answer that changes after the save cannot reach loopback or the metadata address and no second lookup is added. Behind `HTTP(S)_PROXY` the proxy connects and resolves, so only the name is checked, the gap the webhook guard documents. Shipped vendors get no address policy: their endpoint is the operator's environment, and a NIM on localhost is legitimate. `test_llm_outbound_destination_guard.py` walks `app/llm` and fails if a provider builds its own SDK or httpx client.

| Piece | Where |
|---|---|
| The definition, validated at one boundary | [llm/custom.py](fastapi_backend/app/llm/custom.py) — `CustomProviderSpec` |
| Shipped ∪ custom, as an immutable per-run value | [llm/catalog.py](fastapi_backend/app/llm/catalog.py) — `ProviderCatalog` |
| The two adapters a definition binds to | [llm/providers/custom.py](fastapi_backend/app/llm/providers/custom.py) |
| Storage, cache, CRUD | [services/custom_provider_service.py](fastapi_backend/app/services/custom_provider_service.py) |
| The screen | [src/CustomProvidersSettings.jsx](src/CustomProvidersSettings.jsx) + [src/lib/customProviders.js](src/lib/customProviders.js) |

Five properties the design rests on:

* **`ProviderCatalog` is a value, not a mutated registry.** `registry.py` still
  answers "what did this build ship"; the catalogue answers "what can *this
  deployment* route to right now", is built from the database (API, worker) or
  from an environment variable (scoring subprocess), threaded through a request,
  and discarded. Two concurrent runs may hold different catalogues without either
  being wrong — which is what "a provider was added mid-queue" means.
* **A stored row can never redefine a shipped provider.** An id colliding with a
  built-in one is refused at the API and ignored again when the catalogue is
  built. Otherwise a database row would be a way to repoint `openai` at an
  endpoint of the row author's choosing and hand it this deployment's key.
* **The credential is not in this table.** It goes to `provider_credentials` like
  every other provider's, so a custom vendor inherits the AES-256-GCM sealing,
  the write-only API, the `credential_env_for` narrowing and the
  rotation-evicts-every-cache behaviour with no second implementation. The key
  reaches a subprocess as `OSCE_LLM_KEY_<ID>`, a name generated from the id.
  The encoding is readable, not injective — `clinic-a`, `clinic_a` and
  `clinic.a` all spell `OSCE_LLM_KEY_CLINIC_A`, and two such providers routed
  together would each be sent the other's key. `CustomProviderService.save`
  refuses an id whose variable another stored row (disabled ones included)
  already spells; `ProviderCatalog.with_custom` drops the later of two
  colliding definitions (lowest id wins) for rows stored before that check.
* **Definitions travel with the routing.** `subprocess_env()` serialises them
  into `OSCE_LLM_CUSTOM_PROVIDERS` alongside `OSCE_LLM_ROUTING`, from the same
  resolved snapshot, so a scorer told to call `campus-gateway` can find out what
  that means and cannot disagree with the settings screen about it. Only the
  providers the routing *names* travel (`ProviderCatalog.to_env(provider_ids)`),
  and the blob is credential-free and safe to log: the extra headers/query/body
  are stripped from it and sent in a variable of their own per routed provider
  (`OSCE_LLM_EXTRAS_<ID>`, `extras_env_name` — same slug and so same collision
  rule as the key variable), rehydrated by `catalog_from_env`. Unset, a scorer
  sees exactly the six shipped providers, as before.
* **A connection can carry a second credential, and only an admin reads it
  back.** `extraHeaders` / `extraQuery` / `extraBody` are the escape hatch a
  corporate gateway's own auth token, a repeated Azure key, or a signed
  vendor switch lives in — the API key store handles the *platform* key, not
  these. `GET /api/settings/llm-providers` is open to every marker so they
  can pick a routing target, so `LLMSettingsService.describe()` takes
  `include_provider_secrets` and the route passes it only for an admin actor
  (`app.llm.custom.redact_connection_secrets` strips those three fields
  otherwise). The admin-only write routes, and the settings screen's own edit
  form re-reading through the same GET as an admin, still get the connection
  verbatim — that form has to pre-fill itself from it. The base URL is not one of those
  places: it is public shape, shown to every marker as `baseUrl` / `resolvedBaseUrl`, so `from_raw` refuses a user
  name, password, query string or fragment in it, judged with the
  placeholders filled in (a query never worked there anyway: both adapters
  append their path to it). A login goes in `extraHeaders` as an
  `Authorization` header, a parameter in `extraQuery`. A row stored before
  the rule is skipped by the catalogue with a warning that names the
  provider, not the URL.

Deleting a custom provider removes its stored key with it — an orphaned
ciphertext row is a credential nothing can use and nothing will ever rotate.
Routing still naming it is not an error: the router already drops targets it
cannot build and promotes the first usable fallback.

### Caching the scoring hot path

Three values are resolved before every assessment, in the API process and in the
Hatchet worker alike: the model selection (`app_settings`), the provider API keys
(`provider_credentials`) and the provider catalogue (`llm_providers`). All three
are read constantly and written a handful of times a year, so all three are
cached — `AppSettingsRepository`, `ProviderCredentialService` and
`CustomProviderService` each hold one `SnapshotCache`
([core/snapshot_cache.py](fastapi_backend/app/core/snapshot_cache.py)).

Caching a credential is only defensible if a rotation reaches every process, so
freshness reuses the change-tracking machinery already behind the session-index
cache. All three tables are in `TRACKED_TABLES`: a write fires a trigger that bumps
`table_versions` and, on PostgreSQL, issues a `pg_notify`; `ChangeFeedService`
turns that into an observer call that drops the cached copy in every listening
process. A second mechanism backs it up — the entry records the counter it was
built from, and a hit requires that counter to still match — which covers the
window while a listener reconnects, a SQLite deployment with no `NOTIFY`, and
events dropped under back-pressure.

Three rules the implementation depends on:

* **A local write evicts directly**, rather than waiting for its own
  announcement to come back round. With the listener connected the token is
  answered from memory, so this process's counter does not move until the
  notification arrives — and the response to a rotation is built from the very
  snapshot the rotation changed.
* **A token that cannot be established disables the cache.** No change feed, or
  an unreadable counter, means every read goes to the database. Slower; the
  alternative is a revoked key staying in use.
* **The token is read before the value, never after.** The other order caches
  data older than its token, which is exactly the stale read being prevented.

Per-request work collapsed alongside it. `LLMSettingsService.resolve()` is the
single place a credential read happens; `describe()` used to reach for the store
four times and `subprocess_env()` twice, each rebuilding the same projections.
Resolving once is also a *consistency* fix — a rotation landing mid-request could
previously produce a routing decision made against one snapshot and a forwarded
key taken from another.

| Regime | Queries to resolve a scoring run's model + credentials |
|---|---|
| PostgreSQL, listener connected (warm) | **0** |
| PostgreSQL reconnecting, or SQLite | 2 small `table_versions` reads |
| Cold cache / after any change | 1 read per table, shared by every concurrent caller |

`GET /api/admin/health/diagnostics` (admin-only; see **HTTP middleware stack**)
reports `caches.providerCredentials`, `caches.appSettings`,
`caches.customProviders`, `caches.userDirectory` (the account row every
request is verified against — see **Authentication and accounts**),
`caches.readCache` (the session-index / notification-feed read cache — see
**Two-tier settings**' sibling, `VersionedCache`; this used to be echoed on
`GET /api/events/versions`, a route every signed-in marker polls, until that
was judged more operator detail than a marker needs) and
`caches.changeFeedPushActive`; its `media` block (`playbackEncoder`, `hardwareEncoder`, `toneMapping`, `configured`) says which encoder browser copies get. Counters only — a cache holding API keys must
not become the way they leak. `pushActive: false` with a
high hit rate is the shape worth alerting on: rotations are still arriving, but
by counter comparison rather than by announcement.

### Rubric extraction LLM fallback

Deterministic (regex) extraction always runs first; the LLM is a fallback for
a new or reformatted PDF, never the default path (`RUBRIC_LLM_FALLBACK=false`
turns it off). [scripts/rubric_llm_fallback.py](scripts/rubric_llm_fallback.py)
owns it for both rubric kinds.

* **Triggers.** Content (`case_study_rubric.py`): no rubric section found, or
  fewer than 2 criteria. Communication (`parse_communication_rubric.py`): the
  parser raised, or the quality gate failed — fewer than 2 criteria, empty
  labels, non-contiguous ids, or no indicators recognised.
* **The editor's limits never refuse an extraction.** A rubric whose only fault is
  a limit of `validate_edited_rubric` (a label or indicator over 1000 characters,
  more than 30 indicators, long notes or title) is kept whole, with no repair
  call: asking again costs a call and invites the model to drop rubric text. An
  LLM extraction names each one in its `warnings`, and the editor lists them under
  "Fix before saving". Text past `MAX_DOCUMENT_CHARS` is not read, which is a
  warning too. The browser's copy of the limits is pinned by
  `test_communication_rubric_domain.py`.
* **Scanned PDFs are never sent.** A PDF with no extractable text layer is
  refused rather than shipped to a model.
* **Grounding check.** Every extracted criterion/indicator must be found in
  the document as a contiguous, near-verbatim passage (difflib ratio ≥ 0.85
  over case/whitespace/punctuation-normalised text, so OCR slips and reflowed
  lines pass but a label stitched from scattered words does not; candidate
  passages are found from the label's rarest words and capped per label, so the
  check stays fast and fails closed on adversarial text). A `critical` flag is
  accepted only when the document carries a critical marker (`critical`,
  `essential`, `mandatory`, `must-pass`) on the same item, from its own number
  to the next item (a number or a bullet glyph; a dash inside an item, as in
  "CRITICAL - Washes hands", sets the marker off and does not end it) or the end
  of its line, and does not negate it ("non-critical",
  "not essential": `rubric_section.affirmed_flags`, the rule the deterministic
  `[CRITICAL CRITERIA]` reader shares); otherwise it is
  downgraded to non-critical and a warning is recorded in the provenance
  `warnings` — a critical "No" fails the whole sheet, so the model cannot
  assert it alone. Ungrounded criteria trigger a repair re-prompt (at most 2), then are
  dropped with a warning; fewer than 2 surviving criteria fail the fallback,
  and the error then names both the parser's reason and the fallback's.
* **Which model.** Content extraction runs inside the content marker, on that
  marker's routing (the session owner's choice). The communication rubric is
  deployment-wide, so its parser gets the deployment-default routing. With no
  usable model, or the switch off, behaviour is exactly as before the
  fallback existed (a communication parse that only failed the quality gate
  is then kept, with a warning on stderr). The fallback only augments: when the
  parser produced a rubric that merely failed the gate and the LLM call then
  *fails*, the deterministic rubric is kept with the failure recorded in
  `extraction.warnings`; the upload errors only when there is nothing usable.
* **Prompt-injection guard.** The PDF text is delimited as untrusted data in
  the user message, and the system prompt tells the model to ignore any
  instruction inside it; the output is schema-validated, never executed.
* **One extraction per PDF.** The result is cached by the same SHA-256 digest
  (+ `EXTRACTOR_VERSION`) as the deterministic one, so every panel marker and
  every clip child of a recording shares a single extraction. An LLM entry is
  valid only while it was produced by the current `RUBRIC_EXTRACTION_PROMPT_VERSION`
  (which stands for the prompt *and* the validation below) **and**
  `RUBRIC_LLM_FALLBACK` is not off; otherwise `_read_entry` ignores it, the
  next marker re-extracts under the same lock and overwrites it atomically, or
  — fallback off — fails as with no fallback (the entry stays on disk, so
  switching the fallback back on reuses it). A deterministic entry is always
  valid. The **model is deliberately not part of validity**: keying by model
  would make two sessions of one case study use different criteria; it is
  recorded in the provenance only. The adjudicator's `allow_llm_fallback=False`
  means "never extract", not "never read an LLM entry" — it still adopts the
  markers' current entry. The lock is held for as long as the LLM call runs, so
  concurrent markers adopt its result instead of extracting again. The panel adjudicator never runs its own extraction: it reads the
  entry the markers wrote, which also keeps it from disagreeing with them.
* **Communication upload is atomic.** The new PDF is parsed (fallback
  included) before anything is replaced; a failed parse leaves the previous
  rubric active.
* **Provenance.** The communication rubric JSON carries `extraction`
  (`{"method": "deterministic"}` or `{"method": "llm", model, provider,
  prompt_version, deterministic_error, warnings}`; absent on older rubrics =
  deterministic). Content and communication score sheets carry the same shape
  as `rubric_extraction`. The browser reads them through
  [lib/rubricExtraction.js](src/lib/rubricExtraction.js) and shows an amber
  "Rubric extracted by AI" notice on the Communication Rubric page and on the
  content / communication score tabs, asking the examiner to check the
  criteria against the PDF. The two extraction prompts are in the prompt-version
  ledger (`rubric_extraction.{content,communication}.{system,user}`,
  `RUBRIC_EXTRACTION_PROMPT_VERSION`).

### Reviewing and editing the communication rubric

An administrator can read the communication rubric back, correct it, and
choose what scoring runs against — not only replace the PDF. Three routes on
the admin-only `/api/admin/communication-rubric` router
([routes/rubrics.py](fastapi_backend/app/api/routes/rubrics.py)):

| Route | What it does |
|---|---|
| `POST /drafts?mode=llm\|auto` (multipart `rubric`) | Parses the PDF into a **draft** under `auth/communication_rubric_drafts/<32-hex id>/` and answers 201 `{draft, rubric}`. `llm` (the screen's **Upload for AI extraction**) runs the parser with `--force-llm`: the deterministic parser is skipped and the model reads the PDF; a refusal (`RUBRIC_LLM_FALLBACK=false`, no usable model, an ungrounded reply) is a 422 with the reason. The active rubric is never touched. Drafts expire after 24 h and are swept on the next extraction |
| `PUT ""` `{rubric, baseVersionId, draftId?}` | Saves an edited rubric. `baseVersionId` (required; the editor sends the active version it opened on) is compared with the active version under the service lock, so a save made after another administrator's save, upload, reset or restore is a 409 `{error, currentVersion}` and writes nothing; the editor offers "Reload the latest rubric". A request without it is a validation error. With `draftId` it also activates the draft's PDF (registered as a rubric asset, like an upload); without, it edits the active rubric in place and keeps its PDF/asset. 422 `{error, issues[]}` lists every problem at once; 404 for an expired/discarded draft |
| `DELETE /drafts/{id}` | Discards a draft (204) |

**One module owns the document.**
[domain/communication_rubric.py](fastapi_backend/app/domain/communication_rubric.py)
is the only place a `communication-rubric-v1` payload is assembled
(`build_rubric_payload`) or judged (`rubric_quality_issues`,
`validate_edited_rubric`); the deterministic parser, the LLM fallback and the
editor all build through it, and `scripts/parse_communication_rubric.py`
imports it through `llm_bootstrap` rather than keeping a copy
(`test_parser_uses_domain_functions` pins that). A section keeps the author's
spelling ("OSCE Skills"); names differing only in case are one section, under the
first spelling. The browser mirrors the
rules in [lib/rubricEditor.js](src/lib/rubricEditor.js) so the form can say
what is wrong before the round trip; the server stays the gate.

**The points per label are part of the rubric.** The labels stay All / Most /
Some / None — the scorer's prompt is written around them and the model never
sees a point value, so editing points needs no prompt-version bump. The
`scoring_scale` (whole numbers 0–100, non-increasing, All > None),
`max_score` (= criteria × All) and `pass_threshold` are stored on the rubric.
A pass mark has to be one a student can miss: above criteria × None, the
lowest total a sheet can score, and at most `max_score` (`score_bounds`). At
the floor every student passes, the same reason a scale with All = None is
refused. Left automatic it is halfway up from the floor, rounded up (11 for
the canonical 7 × 3/2/1/0). The scorer awards `points` from that scale
(`rubric_scoring_scale`, falling back to 3/2/1/0 with a warning for an
unreadable one), and the results view reads the sheet as the scorer wrote it:
its own `scoring_scale`, its stored `pass_threshold` with 0 a value and not a
gap, and labels matched case-insensitively (`storedNumber` / `storedLabel` in
`resultsModel.js`).

**Scoring uses what was saved, from the next run.** The communication scorer
reads `auth/communication_rubric.json` per run, so a save applies to the next
assessment in every process with no restart; a session already scored keeps
its sheet until it is re-run. Every write of that file stamps
`rubric_revision` (`rubric_fingerprint`: SHA-256 over criteria, scale and pass
mark), which changes on an in-place edit even though the PDF asset does not.

**Criterion ids are positions, not identities.** Every save renumbers them, so
the cohort chart (`lib/cohortCriteria.js`) never merges criteria across rubric
revisions: `summarize_communication_scores` carries `rubricRevision` /
`rubricVersionNumber`, and rows merge by id only inside one revision (one block
per revision when a recording's clips span an edit; sheets with no revision form
one earlier block). `assessment_criteria.criterion_key` is stored per result and
never aggregated across results.

**Provenance.** A saved rubric's `extraction` becomes
`{method: "edited", edited_by, edited_at, source}` where `source` is how the
text was first read (`llm` with its model, or `deterministic`) — never a
nested chain. A human-reviewed rubric no longer shows the amber "extracted by
AI" notice; the rubric page shows "Reviewed and saved by …" instead
(`describeRubricEdit`). Saves, uploads, resets and draft activation are
serialised by one lock on `RubricService`; the (slow) AI extraction itself is
not, because a draft touches nothing shared.

Verify: `cd fastapi_backend && uv run --no-sync pytest tests/test_communication_rubric_domain.py tests/test_communication_rubric_editing.py tests/test_communication_rubric_flow.py tests/test_communication_scoring_scale.py tests/test_communication_rubric_llm_fallback.py tests/test_communication_rubric_versions.py tests/test_communication_rubric_provenance.py` and `node --test test/rubricEditor.test.mjs test/rubricApi.test.mjs test/communicationRubricEditor.test.mjs test/resultsModel.test.mjs test/rubricVersions.test.mjs`.

### Communication rubric versions

Every change to the active communication rubric is a row in
`communication_rubric_versions` (revision `0017`,
[communication_rubric_version_repository.py](fastapi_backend/app/repositories/communication_rubric_version_repository.py)):
an upload (`upload`), a reset (`reset`), a saved AI draft (`draft`), an
in-place edit (`edit`), a restore (`restore`), the shipped PDF parsed on a
fresh install (`default`), and a pre-history rubric file adopted unchanged on
an upgraded deployment (`adopted`) — `RubricChangeKind` in
[domain/communication_rubric.py](fastapi_backend/app/domain/communication_rubric.py).
`activate` retires the active row and inserts the next number in one
`unit_of_work`, so there is always exactly one `active` version once there is
any; a partial unique index is the backstop.

**The database is the authority; the JSON file is its copy.**
`RubricService._commit_version` is the only write path: it records the
version, then materialises it to `auth/communication_rubric.json` with a
`rubric_version: {id, number}` marker (never stored in the row —
`stored_document`). `ensure_parsed`, which every communication scoring run
calls, compares that marker with the active row (one small query) and rewrites
a missing or stale file from the database — so a crash between the commit and
the file write repairs itself on the next run, and is not a new version. A
history that cannot be read falls back to the file rather than failing scoring.

**Restoring never rewrites history.** `POST
/api/admin/communication-rubric/versions/{id}/restore` retires the active
version and records a new one carrying the old document (`restoredFromVersion`),
switching the PDF beside it back to that version's asset (or to the shipped
default). 409 for the active version, 404 for an unknown id. `GET
/api/communication-rubric/versions` (newest first, no documents, `limit` ≤ 200)
and `GET …/versions/{id}` (with the document) are open to every marker;
`GET /api/communication-rubric` adds the active `version` summary. A
communication sheet records `rubric_version` / `rubric_revision`, and the
output record `rubricVersionId` / `rubricVersionNumber`, so a score can be
traced to the version it was marked against; the communication tab says which
(`sheetRubricVersionLabel` in [lib/rubricVersions.js](src/lib/rubricVersions.js)).
A session already scored keeps its marks until it is re-run.

**Every version stays usable: a session pins the one it is marked against.**
`session.communicationRubric = {versionId, versionNumber, changedAt?}`
([domain/communication_rubric_choice.py](fastapi_backend/app/domain/communication_rubric_choice.py)).
The upload's `initiate` takes `communicationRubricVersionId` (null = the version
active at upload; unknown = 400) and records it; `PUT
/api/sessions/{id}/communication-rubric` `{versionId}` (owner-gated, no budget,
404 unknown version) repoints it until the session's communication is marked:
the refusals are the case study's (`ensure_marking_input_replaceable` in
[domain/marking_inputs.py](fastapi_backend/app/domain/marking_inputs.py): clip
child, in flight, `communicationScores` present), plus an export job occupying
the session. A clip child copies its recording's choice when it is created,
when a finished child is re-assessed, and when its communication is re-scored
or it is re-run. A re-score with `communicationRubricVersionId` is the one way
to re-pin a session whose communication is already marked (see **Re-score is
the cheap redo**). `RubricService.scoring_rubric(choice)` is
what the communication scorer is handed: a pinned version is written once to
`auth/communication_rubric_versions/<id>.json` (version rows never change, so
an existing file is already right), and a session with no choice (from before
this) gets the active file as before. A pinned version that no longer exists is
a non-retryable 422. Activating a new version changes no session that already
pinned another.

### Prompt-version audit ledger

Every `PROMPT_VERSION`-style constant (`scripts/content_marking.py`'s
`PROMPT_VERSION` / `ADJUDICATION_PROMPT_VERSION`, and the same convention now
on `nvidia_osce_communication.py`'s `COMMUNICATION_PROMPT_VERSION` and
`nemotron_transcript_preprocessor.py`'s `PREPROCESSOR_PROMPT_VERSION`) has
always meant "sheets stamped with different versions are not comparable — the
wording behind them differs." Until now that wording only lived in git
history. The `prompt_versions` table (migration `0016`) makes it a queryable,
immutable ledger: one row per `(prompt_key, version)` ever seen, holding the
full template text and a SHA-256 of it.

**The prompt wording in `scripts/*.py` stays the sole source of truth for what
actually runs.** Nothing on the scoring hot path reads this table back — it is
audit tooling, not configuration, matching the project's deliberate
decoupling of the API process from the scoring subprocesses ("every input is
handed over, none is guessed"). This was a deliberate choice over a
live-editable prompt store (the operator-defined-provider pattern): grading
prompts are not a deployment-tuning knob like an LLM endpoint, and giving an
admin the power to silently reword scoring criteria at runtime is a different
risk profile than rotating an API key.

**`scripts/prompt_catalog.py`** is the one place that knows how to extract
every prompt's static wording. It imports `content_marking`,
`nvidia_osce_communication` and `nemotron_transcript_preprocessor` and calls
each builder function with small placeholders (empty rubric lists, placeholder
session ids) — capturing the wording a version constant has always stood for,
not one run's rendered output — and prints `{"entries": [...]}` as one line of
JSON to stdout. It runs as its own subprocess only, same as every scorer;
importing the comms/preprocessor modules runs their module-level
`load_env_file` call, which is meant for a standalone script, not the API
process.

`PromptRegistryService.sync_from_scripts()` runs that script via the shared
`CommandRunner` and hands the entries to `PromptVersionRepository.record_if_new`,
called once at API startup (`AppContainer.startup`, API role only, alongside
`corpora.seed_defaults()` / `rubrics.ensure_parsed()`) and wrapped in a bare
`try/except` — this is best-effort: the prompts run fine from code whether or
not the sync succeeds, so a failure here must never block boot. **The one
invariant it enforces:** a `(prompt_key, version)` pair, once recorded, must
always map to the same text. A later sync computing a different hash for an
already-stored version means the wording changed without the version constant
being bumped — logged loudly (`logger.warning`, naming the key, version and
both hashes) and left unrecorded rather than silently overwriting the stored
snapshot, because an immutable ledger's whole value is that a recorded
version's text never moves under it.

`GET /api/admin/prompt-versions` (optional `prompt_key` filter, metadata only)
and `GET /api/admin/prompt-versions/{id}` (full stored text) are the read
surface — admin-only, no marker-facing counterpart, since nothing here is a
marker's input to a run.

### Session storage lifecycle contracts

- `SessionArtifacts` owns convention-based cleanup: new per-session output types belong under `output/<category>/<session-id>/`. Shared case-study rubric caches are excluded; clips and source videos retain their separate ownership rules. Flat legacy outputs and scorer checkpoint sidecars remain supported.
- Upload metadata lives in `UploadRecord` (`uploads`, migration `0012`, following user preferences in `0011`). API startup imports valid legacy JSON after session migration and archives it as `.json.migrated`; malformed and orphaned records are retained with warnings for operator review.
- `OrmDatabase.unit_of_work()` joins repository operations in the current task into one transaction. Participating repositories must use `transaction()` and flush rather than calling `commit()` themselves. Child tasks do not inherit the transaction. Upload initiation, assembly transitions, final upload/session/job/video persistence, and expiry state changes use this boundary; heavy file assembly stays outside it.
- Lock order is database transaction before the queue's enqueue lock. Upload mutations lock the session before its upload row on PostgreSQL; SQLite uses `BEGIN IMMEDIATE`. Dispatch assembly/processing only after commit.
- `GET /api/sessions` defaults to 200 rows, with bounded `limit` and opaque `cursor`, ordered by `(created_at DESC, id DESC)`. `rootsOnly` serves dashboard pages; `parentSessionId` independently pages the open recording's child assessments. Internal recovery still uses the unbounded service projection. Page cache keys include filters and cursor and retain session change-feed invalidation.
- **List filters and bulk actions.** `GET /api/sessions` also takes `q` (case-insensitive name substring, trimmed, at most 100 chars, LIKE wildcards escaped; a scan of `sessions.name_key`, so the term is folded by Python like a name and accented or non-Latin text matches on every database), repeatable `status` (any of), `createdBy` (`me` or a user id, on the indexed `created_by`) and `workflow` (`standard` also matches a session with none recorded). They are parsed once into `SessionListFilter` ([domain/session_filters.py](fastapi_backend/app/domain/session_filters.py)); bad values are 422, and the page-cache key includes the whole normalised filter. `POST /api/sessions/bulk` `{action, sessionIds (1-100, unique), options?}` answers 200 `{results: [{sessionId, ok, status, error?, code?}], summary}`: items run sequentially in request order, each behind `ensure_may_mutate` (the route has no `{session_id}`, so `test_session_routes_are_guarded.py` allowlists it) and the same service call as the single route; one failure never stops the rest (a clip ticked beside its recording that the recording's delete already removed reports `ok` with `note: "Deleted with its recording."`). Per-item status/message come from `core/error_mapping.classify_error`, which `api/errors.http_error` also wraps. Actions are the `BULK_SESSION_ACTIONS` registry in [session_bulk_service.py](fastapi_backend/app/services/session_bulk_service.py) (`BulkAction(handler, charges_budget, options_model)`); `rerun` spends the expensive-operation budget once per request, after validation (`charge_expensive_operation`, the same helper `require_expensive_operation` uses), and gives the unit back when no item was admitted; `delete` spends none. `rescore` (options `{branches}`, the single route's body; `RescoreRequest`) is charged the same way and reports a refused item with its `RescoreCode` in `code` (`in_flight`, `no_transcript`, `not_rescorable`) instead of the generic status code; the bar's **Re-score** opens `RescoreDialog` in bulk mode. A bulk **Export** (any marker, up to `MAX_EXPORT_SESSIONS` finished sessions) is the Analytics export request (`requestCriteriaExport`), and `test/dashboardServerContract.test.mjs` pins the list-filter, bulk-answer and export parameters against the server's limits.
- Targeted verification: `cd fastapi_backend && uv run --no-sync pytest tests/test_upload_records.py tests/test_session_pagination.py tests/test_session_maintenance.py tests/test_routes.py tests/test_alembic_migrations.py`; frontend pagination: `node --test test/sessionPages.test.mjs`.
- Resource admission: `require_expensive_operation` shares one per-account hourly budget across upload initiation and session/clip/job compute entry points. **The budget is spent by admitted work, not by attempts.** The dependency takes the unit before the handler runs (so concurrent requests cannot overspend it) and refunds it when the handler raises — a 409 for a session already in flight, an upload over the concurrent cap, an invalid body, a 500 — because a refused request did no work. Two answers succeed without queuing anything and refund it themselves: a "Run selected" batch whose every clip was refused, and a recrop of a clip never cut (`job: null`). An assessment answered with the clip's child already in flight still spends its unit; the browser never sends one (a running clip is not selectable). Every route declares it as `EXPENSIVE_OPERATION` (function scope: the refund lands before the client reads the refusal). `POST /api/uploads/initiate` declares `UPLOAD_ADMISSION` instead: the same charge and refund, or one unit of the caller's batch allowance when `X-Upload-Batch` is sent (see **Many recordings**). It used to be charged at the door, so ten clicks on a busy session's Re-run locked the account out of every expensive action for an hour. Upload service admission locks the account and counts persisted active uploads in the creation transaction; retryable failed uploads retain a slot until abort/expiry, and assembly consumes capacity even after transfer expiry. Migration `0013` indexes the admission query. Verify with `uv run --no-sync pytest fastapi_backend/tests/test_resource_admission.py fastapi_backend/tests/test_expensive_budget_refunds.py fastapi_backend/tests/test_auth_security.py` and `node --test test/streamTicket.test.mjs`.
- Bearer credentials belong only in Authorization headers. Media/SSE use short-lived tickets; failed minting must never add a bearer query parameter. Query strings can still contain ticket credentials, so logs are not credential-free. A `<video>` on a `/media/` URL keeps the ticket it was given, so the workspace resolves its source once per source, never per render ([lib/useTicketedMediaSource.js](src/lib/useTicketedMediaSource.js)): re-resolving on render used to drop the ticket from the URL once the cached one lapsed (`STREAM_TICKET_TTL_SECONDS`), and a workspace left open for ten minutes lost its video. A range request the server refuses after the ticket lapses reloads the player once with a new ticket and resumes where it was ([lib/mediaReload.js](src/lib/mediaReload.js)); a format failure is never retried.
- **Video retention**: `SessionMaintenanceService.run_video_retention_sweep()` deletes a top-level session's stored footage, meaning its video (`files.video.absolutePath`) with the playable copy and poster and, for a long recording, every clip cut from it (`clips/<id>/`), once it is older than `SESSION_VIDEO_RETENTION_DAYS` (default 365; `0` disables), leaving transcript/scores/feedback untouched — see `session_video_retention_days` in `core/config.py` and **Backup and data retention** in [docs/deployment-vm.md](docs/deployment-vm.md). A backup is out of its reach: the Windows nightly backup (`Backup-Osce.ps1`) moves a file that is gone from `storageRoot` into `storage-removed\<date>\` and keeps it, student videos included, up to `backupRetentionDays` longer. It prunes those folders after every mirror run, also one that failed to copy some file; a night that stops before the mirror prunes none. `storageRoot`'s top-level `run/` (the API's lock) is left out. The mirror also holds a copy of a SQLite database inside `storageRoot`, so a restore puts files back first, without `database/`, and the database last (`deploy/windows/README.md`, **Restoring a backup**). Runs once at API startup — after job recovery and orphan reconciliation, so a session recovery just requeued or failed is judged by the state boot leaves it in — and then on a timer (`SESSION_RETENTION_SWEEP_INTERVAL_SECONDS`, default 6h; `AppContainer.startup`, API role only). Candidates come from `SessionRepository.list_video_retention_candidates` (parent-less sessions only — a clip child's `files.video` is its parent's exported clip, never its own to delete); `SessionMaintenanceService.purge_expired_video` is admitted the way a run is: one `SessionService.update` mutator claims the video by writing `files.video.purgedAt`, only when `source_video_in_use` is false (a run in flight, an upload still arriving (`waiting_for_upload`, `uploading`), a live `clipExport`, a pending `files.video.media`) and in that same write. A clip child's video is one of those clips, so the purge claims each child's `files.video` the same way, and a child in use blocks the whole recording until the next sweep. No child record is left naming a deleted clip, and the child's re-run, media preparation and a re-assessment of its clip are refused like the recording's. `ClipService.assess_clip` re-reads the recording after creating a child, so a purge that lands meanwhile fails that child instead of queuing it. It then checks the session's queued/running job rows of any task type (`JobQueueService.has_job_in_progress`, built on H3's `find_in_progress`), which are the authority on a side task the record no longer shows. Only after that does it delete the committed object through `storage.delete_committed_object` (the bucket object on GCS) and the local copy. From the claim on, `_admit`, a clip export's plan, a recrop, `mark_media_queued` and `POST /api/jobs/{id}/rerun` (`JobRepository.rerun`, with the session row locked in its requeue transaction) all refuse the video with 409 (`ensure_source_video_kept`, checked inside their own admission writes), and so does `session_video_path`. A run can therefore never be admitted between the decision and the delete. A claim this call cannot act on (a job is active, the bucket delete failed) is released and retried by the next sweep. A purge is complete when `files.video.purgeCompletedAt` is set (children first, the recording last). A claim without it is a candidate again and is finished, never undone. That includes a recording an older build purged without its clips. The clip list keeps its labels and ranges with no file fields. `prepare_session_sources` skips a purged video on both backends (`storage.base.source_is_purged`), so a re-score job neither materialises the deleted object nor writes a path back onto it. The browser reads `purgedAt` to explain an empty player (`SessionWorkspace.jsx`). Verify with `uv run --no-sync pytest fastapi_backend/tests/test_session_maintenance.py -k retention fastapi_backend/tests/test_video_retention_in_use.py fastapi_backend/tests/test_video_retention_clips.py`.
