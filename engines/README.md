# Engine environments

Each folder here is the Python environment of one speech model, as a small uv
project: `pyproject.toml` and a committed `uv.lock`. The backend starts the
model's script with that environment's interpreter and reads the JSON it
writes, so a model can need package versions that would break the backend or
another model.

| Folder | Engine in Settings | Why it is separate |
|---|---|---|
| `cohere-transcribe` | Cohere Transcribe 2.0 | Its `transformers` needs a `huggingface-hub` release that WhisperX excludes |

WhisperX, the default engine, uses the backend's own environment.

## Install one

From the repository root:

```
uv sync --frozen --project engines/cohere-transcribe
```

Nothing has to be restarted. Within a minute the engine shows as available in
Settings → Transcription. Until then a run that selects it goes to WhisperX and
says so on the session.

Run the same command after an update that changes `uv.lock`. A plain `uv sync`
for the backend never touches these environments. The deployments do it for
you once the engine is named: `setup.sh --cohere` (Google Cloud),
`build_portable.py --cohere` (portable bundle), `engines` in `host.config.json`
(Windows server). To use an interpreter from
somewhere else, set `COHERE_PYTHON_BIN`.

## Add a model

1. `engines/<name>/pyproject.toml`, then `uv lock --project engines/<name>`.
   Skip this if the model runs in the backend's environment.
2. `scripts/<model>_transcribe.py`, built on `scripts/transcription_script.py`
   (`--check`, `--download`, `cached_model`, `importing_packages`, exit codes,
   memory failures). It writes
   `{"schema": ..., "words": [{"text", "start", "end"}]}` if the model times its
   words, or `segments` of the same shape if it does not.
3. A `SubprocessEngine` subclass in
   `fastapi_backend/app/pipeline/transcription/`: the settings form, the script's
   flags, `python_bin` if it has its own environment, and `languages` if it
   does not know every one.
4. Add the class to `SUBPROCESS_ENGINES` in `registry.py`.

Availability, the weight download, speaker labels, subtitles, progress, the
settings form and the fallback to WhisperX come from the shared code.

Dependabot does not watch these folders. A version change has to be tried on a
GPU with a real recording first, and no CI job does that.
