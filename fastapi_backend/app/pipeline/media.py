from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import functools
import glob
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.core.artifacts import artifact_metadata
from app.core.config import Settings
from app.core.exceptions import AppError, EmptyTranscriptError
from app.core.json_utils import extract_json_object
from app.core.locks import KeyedLocks
from app.core.process import CommandRunner, OutputCallback
from app.core.resources import ResourceLease
from app.core.utils import atomic_replace, clamp_number, format_timestamp, utc_now_iso
from app.domain.browser_media import PlaybackPlan, container_family, plan_playback
from app.domain.enums import PlaybackEncoder, PlaybackStep
from app.pipeline import person_presets
from app.pipeline.ffmpeg_progress import progress_output_handler
from app.pipeline import region_focus
from app.pipeline.progress_tracker import ProgressTracker
from app.pipeline.video_encoders import HDR_TO_SDR_FILTER, EncoderSelector, video_encoder_args
from app.pipeline.whisperx_options import WhisperxRunOptions
from app.services.auth_service import AuthService
from app.services.event_service import EventService

# Called with the WhisperX step's overall completion percentage (0-100) each
# time it advances. Awaited, so a handler may persist the value.
ProgressCallback = Callable[[float], Awaitable[None]]

# Value of the raw transcript's "engine" marker for WhisperX. WhisperX writes
# no such key, so its absence means WhisperX and any other value means the
# artifact belongs to a different engine.
ENGINE_MARKER_WHISPERX = "whisperx"

# Called as the browser-copy ladder starts an attempt (``fraction`` 0.0, or
# None when the source's duration is unknown) and again as ffmpeg advances
# within it. ``attempt`` is 1-based and ``step`` is what that attempt runs, so
# a fall-through from a remux to a transcode is visible to the listener.
TranscodeProgressCallback = Callable[[int, PlaybackStep, float | None], Awaitable[None]]


logger = logging.getLogger(__name__)


def _rotation_degrees(value: Any) -> int:
    """A rotate tag or display-matrix angle as 0-359 degrees; 0 for anything
    that is not a number (the tag is free text in some containers)."""
    try:
        return int(float(value)) % 360
    except (TypeError, ValueError, OverflowError):
        return 0


# Where the poster frame is taken from: far enough in to miss the black or
# fading first frame many cameras record, never past a tenth of the video.
POSTER_OFFSET_SECONDS = 1.0

# How far a browser copy's audio may run from the source's before the copy is
# judged broken. Generous on purpose: a copy that fails the check is re-made,
# and the failure it exists for is gross (a camera file whose audio came out
# stamped five times too fast, so every clip past the first twenty minutes was
# cut with no sound in it).
COPY_AUDIO_TOLERANCE_SECONDS = 5.0
COPY_AUDIO_TOLERANCE_RATIO = 0.05
# Re-time the audio from its sample count, anchored where its first frame sits,
# instead of trusting the source's per-packet timestamps.
SAMPLE_TIMED_AUDIO_FILTER = "asetpts=STARTPTS+N/SR/TB"
# Less audio than this in an extracted MP3 is no audio: nothing to transcribe.
MIN_EXTRACTED_AUDIO_SECONDS = 1.0
NO_AUDIO_MESSAGE = (
    "This recording has no usable audio in this part, so there is nothing to transcribe. "
    "If the original has sound here, export the clips again so they are re-cut, then re-run."
)


class CopyAudioTimelineError(RuntimeError):
    """A browser copy whose audio does not span the source's audio."""


@dataclass(frozen=True)
class _CopyAttempt:
    """One rung of the browser-copy ladder: the step it runs and, for a
    transcode, whether it uses the conservative ffmpeg settings."""

    step: PlaybackStep
    conservative: bool = False
    encoder: PlaybackEncoder = PlaybackEncoder.LIBX264
    # Audio re-timed by sample count (``SAMPLE_TIMED_AUDIO_FILTER``): the retry
    # for an attempt whose copy failed the audio-timeline check.
    sample_timed_audio: bool = False

    @property
    def label(self) -> str:
        base = self._base_label
        if not self.sample_timed_audio:
            return base
        return base.replace("Browser playback copy", "Browser playback copy with sample-timed audio", 1)

    def sample_timed(self) -> "_CopyAttempt":
        """This attempt again with its audio re-timed. A remux copies the
        audio, so it becomes the audio-only step, which re-encodes it."""
        step = PlaybackStep.AUDIO if self.step is PlaybackStep.REMUX else self.step
        return dataclasses.replace(self, step=step, sample_timed_audio=True)

    @property
    def _base_label(self) -> str:
        if self.step is PlaybackStep.REMUX:
            return "Browser playback copy, remux (ffmpeg)"
        if self.step is PlaybackStep.AUDIO:
            return "Browser playback copy, audio only (ffmpeg)"
        if self.conservative:
            return "Browser playback copy, conservative (ffmpeg)"
        if self.encoder is PlaybackEncoder.H264_NVENC:
            return "Browser playback copy (ffmpeg, h264_nvenc)"
        return "Browser playback copy (ffmpeg)"


def _seconds(value: Any) -> float | None:
    """A positive duration from ffprobe: plain seconds or "[HH:]MM:SS[.frac]"."""
    text = str(value or "").strip()
    try:
        seconds = 0.0
        for part in text.split(":"):
            seconds = seconds * 60 + float(part)
    except ValueError:
        return None
    return seconds if seconds > 0 else None


def _copy_ladder(plan: PlaybackPlan, encoder: PlaybackEncoder = PlaybackEncoder.LIBX264) -> tuple[_CopyAttempt, ...]:
    """The attempts for a plan, cheapest first. A rewrap or audio-only copy is
    only as good as the source's own streams, so each failure falls to a full
    transcode, then to its conservative settings. The conservative attempt is
    always libx264: it is the one that must work, so a driver that fails the
    GPU encode costs an attempt, never the copy."""
    transcodes = (
        _CopyAttempt(PlaybackStep.TRANSCODE, encoder=encoder),
        _CopyAttempt(PlaybackStep.TRANSCODE, conservative=True),
    )
    if plan.step in (PlaybackStep.REMUX, PlaybackStep.AUDIO):
        return (_CopyAttempt(plan.step), *transcodes)
    return transcodes


class MediaPipeline:
    def __init__(
        self,
        settings: Settings,
        runner: CommandRunner,
        events: EventService,
        auth: AuthService,
        gpu: ResourceLease,
    ) -> None:
        self.settings = settings
        self.runner = runner
        self.events = events
        self.auth = auth
        if not isinstance(gpu, ResourceLease):
            raise TypeError("gpu must be a ResourceLease")
        self.gpu = gpu
        # (path, size, mtime) -> playable; a clip export probes the same
        # source once per clip otherwise.
        self._playability_cache: dict[tuple[str, int, int], PlaybackPlan | None] = {}
        self.encoders = EncoderSelector(settings, runner)

    @staticmethod
    def count_usable_segments(payload: Any) -> int:
        """Number of WhisperX segments carrying non-empty text.

        Applies exactly the rule ``normalize_whisperx_transcript`` uses to keep
        a segment, so a payload this reports as usable cannot normalize down to
        an empty transcript. A syntactically valid JSON document is *not*
        evidence of a usable transcription: WhisperX writes
        ``{"segments": []}`` for silent or failed audio, and that artifact would
        otherwise be cached and scored as if it were a real transcript.
        """
        if not isinstance(payload, dict):
            return 0
        segments = payload.get("segments")
        if not isinstance(segments, list):
            return 0
        return sum(
            1
            for segment in segments
            if isinstance(segment, dict) and str(segment.get("text") or "").strip()
        )

    @staticmethod
    def infer_speaker(segment: dict[str, Any]) -> str:
        speaker = segment.get("speaker")
        if speaker:
            return str(speaker)
        words = segment.get("words")
        if isinstance(words, list):
            for word in words:
                if isinstance(word, dict) and word.get("speaker"):
                    return str(word["speaker"])
        return "SPEAKER_UNKNOWN"

    def normalize_whisperx_transcript(self, raw_whisperx_json: dict[str, Any]) -> dict[str, Any]:
        raw_segments = raw_whisperx_json.get("segments")
        segments: list[dict[str, Any]] = []
        if isinstance(raw_segments, list):
            for index, raw_segment in enumerate(raw_segments):
                if not isinstance(raw_segment, dict):
                    continue
                start = float(raw_segment.get("start") or 0)
                end = float(raw_segment.get("end") if raw_segment.get("end") is not None else start)
                text = str(raw_segment.get("text") or "").strip()
                if not text:
                    continue
                segment: dict[str, Any] = {
                    "id": index + 1,
                    "speaker": self.infer_speaker(raw_segment),
                    "start": start,
                    "end": end,
                    "startLabel": format_timestamp(start),
                    "endLabel": format_timestamp(end),
                    "text": text,
                }
                # Carried through so hallucination screening can use the
                # decoder's own confidence. Engines that report none (Canary-
                # Qwen) simply omit the field and are screened on text alone.
                avg_logprob = raw_segment.get("avg_logprob")
                if isinstance(avg_logprob, (int, float)) and not isinstance(avg_logprob, bool):
                    segment["avgLogprob"] = float(avg_logprob)
                segments.append(segment)

        return {
            "schema": "whisperx-segments-v1",
            "source": "whisperx-local",
            "generatedAt": utc_now_iso(),
            "language": raw_whisperx_json.get("language"),
            "segmentCount": len(segments),
            "segments": segments,
        }

    @staticmethod
    def convert_srt_text_to_vtt_text(srt_text: str) -> str:
        normalized = str(srt_text or "").replace("\r\n", "\n").replace("\r", "\n")
        converted = [
            line.replace(",", ".") if "-->" in line else line
            for line in normalized.split("\n")
        ]
        return "WEBVTT\n\n" + "\n".join(converted) + "\n"

    async def create_vtt_from_srt(self, srt_path: Path) -> Path:
        def _convert() -> Path:
            raw = srt_path.read_text(encoding="utf-8")
            vtt_path = srt_path.with_suffix(".vtt")
            vtt_path.write_text(self.convert_srt_text_to_vtt_text(raw), encoding="utf-8")
            return vtt_path

        return await asyncio.to_thread(_convert)

    async def ensure_session_subtitle_track(self, session: dict[str, Any]) -> bool:
        if not session.get("id"):
            return False
        outputs = session.get("outputs") or {}
        subtitle_track_path = (outputs.get("subtitleTrack") or {}).get("absolutePath")
        if subtitle_track_path and Path(str(subtitle_track_path)).exists():
            return False

        srt_path_raw = (outputs.get("subtitle") or {}).get("absolutePath")
        if not srt_path_raw:
            return False
        srt_path = Path(str(srt_path_raw))
        if not srt_path.exists():
            return False

        vtt_path = await self.create_vtt_from_srt(srt_path)
        session.setdefault("outputs", {})["subtitleTrack"] = artifact_metadata(
            vtt_path, f"/media/whisperx/{session['id']}",
        )
        return True

    async def find_latest_output_file(
        self,
        output_dir: Path,
        extension: str,
        preferred_base_name: str = "",
    ) -> Path | None:
        normalized_extension = extension.lower()
        if not normalized_extension.startswith("."):
            normalized_extension = f".{normalized_extension}"
        if preferred_base_name:
            preferred = output_dir / f"{preferred_base_name}{normalized_extension}"
            if preferred.exists():
                return preferred
        if not output_dir.exists():
            return None

        def _latest() -> Path | None:
            matching = [
                item
                for item in output_dir.iterdir()
                if item.is_file() and item.name.lower().endswith(normalized_extension)
            ]
            if not matching:
                return None
            return sorted(matching, key=lambda item: item.stat().st_mtime, reverse=True)[0]

        return await asyncio.to_thread(_latest)

    async def find_existing_whisperx_outputs(
        self,
        session: dict[str, Any],
        audio_info: dict[str, Any],
    ) -> dict[str, Path | None] | None:
        output_dir = self.settings.paths.output_whisperx_dir / str(session["id"])
        output_base_name = Path(str(audio_info["fileName"])).stem
        json_path = await self.find_latest_output_file(output_dir, "json", output_base_name)
        if not json_path:
            return None

        def _has_usable_transcript(path: Path) -> bool:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                return False
            # Engines share this artifact directory, so an artifact another
            # engine wrote must not be served as a WhisperX resume — switching
            # engines and re-running would silently reuse the old transcript.
            # WhisperX's own output carries no marker, hence the empty default.
            if str((payload or {}).get("engine") or ENGINE_MARKER_WHISPERX) != ENGINE_MARKER_WHISPERX:
                return False
            return MediaPipeline.count_usable_segments(payload) > 0

        if not await asyncio.to_thread(_has_usable_transcript, json_path):
            return None

        srt_path = await self.find_latest_output_file(output_dir, "srt", output_base_name)
        vtt_path = await self.find_latest_output_file(output_dir, "vtt", output_base_name)
        if not vtt_path and srt_path:
            vtt_path = await self.create_vtt_from_srt(srt_path)
            await self.events.publish(
                str(session["id"]),
                "log",
                {"source": "subtitle", "message": f"Generated browser subtitle track {vtt_path.name} from SRT."},
            )
        return {"jsonAbsolutePath": json_path, "srtAbsolutePath": srt_path, "vttAbsolutePath": vtt_path}

    async def extract_audio_to_mp3(self, session: dict[str, Any]) -> dict[str, Any]:
        audio_file_name = f"{session['id']}.mp3"
        audio_path = self.settings.paths.output_audio_dir / audio_file_name

        def build_args(output: Path) -> list[str]:
            return [
                "-y",
                "-i",
                str(session["files"]["video"]["absolutePath"]),
                "-vn",
                "-codec:a",
                "libmp3lame",
                "-q:a",
                self.settings.audio_mp3_vbr_quality,
                "-ar",
                self.settings.audio_mp3_sample_rate,
                str(output),
            ]

        await self._run_ffmpeg_atomic(audio_path, build_args, "Audio extraction (ffmpeg)", verify=self._verify_extracted_audio)
        return artifact_metadata(audio_path, "/media/audio")

    async def _verify_extracted_audio(self, mp3_path: Path) -> None:
        """Refuse an MP3 that holds no real audio.

        ffmpeg exits 0 when the video's audio stream has no samples in it (a
        clip cut from a copy whose audio timeline ended early): LAME writes a
        header and nothing else, and the step after, which cannot find one MP3
        frame in it, failed with "Could not seek to 1026" on every retry. A
        recording without sound is not going to gain one on a re-run, so this
        is a plain, non-retryable error, and the file is never published (so
        never adopted by the next run either).
        """
        try:
            result = await self.runner.run(
                self.settings.ffprobe_bin,
                ["-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(mp3_path)],
                "Extracted audio duration (ffprobe)",
            )
        except RuntimeError as error:
            if "exit code" not in str(error):
                raise  # ffprobe could not be started: a host problem, not the recording's
            # ffprobe refuses a header-only MP3 ("Could not seek to 1026").
            raise AppError(NO_AUDIO_MESSAGE, status_code=422) from error
        except Exception:
            logger.warning("Could not measure extracted audio %s; keeping it.", mp3_path, exc_info=True)
            return
        text = str(getattr(result, "stdout", "") or "").strip()
        try:
            seconds = float(text)
        except ValueError:
            return  # ffprobe read it but named no duration: not ours to judge
        if seconds < MIN_EXTRACTED_AUDIO_SECONDS:
            raise AppError(NO_AUDIO_MESSAGE, status_code=422)

    async def _run_ffmpeg_atomic(
        self,
        final_path: Path,
        build_args: Callable[[Path], list[str]],
        label: str,
        *,
        on_output: OutputCallback | None = None,
        verify: Callable[[Path], Awaitable[None]] | None = None,
    ) -> None:
        """Run ffmpeg into a sibling temp file and publish it with one rename.

        The pipeline resumes by adopting whatever sits at an artifact's final
        path, so that path must only ever hold a finished file: ffmpeg killed
        mid-write (restart, cancel, watchdog) used to leave a truncated MP3
        there, and only the first minutes of a station were then transcribed.
        The temp keeps the extension (ffmpeg picks its muxer from it) and is
        removed on failure and cancellation alike; one a hard kill left behind
        is never adopted (it is not the final name) and is swept before the next
        write. One writer per artifact is guaranteed by the job queue, so the
        sweep cannot take a live run's temp. ``verify`` judges the finished temp
        before it is published; raising there discards it like a failed run.
        """
        final_path.parent.mkdir(parents=True, exist_ok=True)
        stale_pattern = f".{glob.escape(final_path.name)}.*.partial{glob.escape(final_path.suffix)}"
        for stale in final_path.parent.glob(stale_pattern):
            stale.unlink(missing_ok=True)
        staging_path = final_path.with_name(f".{final_path.name}.{uuid4().hex[:8]}.partial{final_path.suffix}")
        published = False
        try:
            await self.runner.run(self.settings.ffmpeg_bin, build_args(staging_path), label, on_output=on_output)
            if not staging_path.is_file() or staging_path.stat().st_size <= 0:
                raise RuntimeError(f"{label} wrote no output.")
            if verify is not None:
                await verify(staging_path)
            await asyncio.to_thread(atomic_replace, staging_path, final_path)
            published = True
        finally:
            if not published:
                staging_path.unlink(missing_ok=True)

    async def create_bell_detection_wav(self, source_path: Path, sample_rate: int) -> Path:
        wav_path = source_path.with_name(f"{source_path.stem}.bell.wav")

        def build_args(output: Path) -> list[str]:
            return [
                "-y",
                "-i",
                str(source_path),
                "-vn",
                "-ac",
                "1",
                "-ar",
                str(sample_rate),
                "-sample_fmt",
                "s16",
                str(output),
            ]

        await self._run_ffmpeg_atomic(wav_path, build_args, "Bell detector WAV conversion (ffmpeg)")
        return wav_path

    async def get_video_duration_seconds(self, video_path: Path) -> float:
        args = [
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ]
        result = await self.runner.run(self.settings.ffprobe_bin, args, "Video duration (ffprobe)")
        try:
            duration = float(str(result.stdout or "").strip())
        except ValueError as error:
            raise RuntimeError(f"Could not determine video duration for {video_path}") from error
        if duration <= 0:
            raise RuntimeError(f"Could not determine video duration for {video_path}")
        return duration

    # ------------------------------------------------------------------
    # Browser playback
    # ------------------------------------------------------------------

    async def probe_video_stream(self, video_path: Path, *, timeout_seconds: float | None = None) -> dict[str, Any]:
        """What a player needs to know about a file, as ffprobe reports it.

        The first video stream's codec, pixel format and frame size, the first
        audio stream's codec ("" when there is none), how many audio streams
        there are, the container family, the codec profiles and level, the
        colour transfer and primaries (lower-case, "" when absent), the video's display rotation in degrees (0-359, from the
        rotate tag or the display matrix) and the container's duration in
        seconds (0.0 when it does not say). ``timeout_seconds`` replaces the
        runner's default watchdog for a caller that wants a quick answer.
        """
        args = [
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type,codec_name,profile,level,pix_fmt,color_transfer,color_primaries,width,height"
            ":stream_tags=rotate:stream_side_data=rotation:format=duration,format_name",
            "-of",
            "json",
            str(video_path),
        ]
        run_options = {} if timeout_seconds is None else {"timeout_seconds": timeout_seconds}
        result = await self.runner.run(self.settings.ffprobe_bin, args, "Video codec (ffprobe)", **run_options)
        try:
            document = json.loads(str(result.stdout or "{}"))
        except json.JSONDecodeError:
            document = {}
        if not isinstance(document, dict):
            document = {}
        streams = [stream for stream in document.get("streams") or [] if isinstance(stream, dict)]

        def first(kind: str) -> dict[str, Any]:
            return next((stream for stream in streams if stream.get("codec_type") == kind), {})

        def positive_number(value: Any, cast: Callable[[Any], Any]) -> Any:
            try:
                number = cast(value)
            except (TypeError, ValueError):
                return cast(0)
            return number if number > 0 else cast(0)

        video, audio = first("video"), first("audio")
        rotation_sources = [(video.get("tags") or {}).get("rotate")] + [
            side.get("rotation") for side in video.get("side_data_list") or [] if isinstance(side, dict)
        ]
        container = document.get("format") if isinstance(document.get("format"), dict) else {}
        return {
            "codec": str(video.get("codec_name") or "").lower(),
            "container": container_family(str(container.get("format_name") or ""), video_path.suffix),
            "profile": str(video.get("profile") or ""),
            "level": positive_number(video.get("level"), int),
            "pixelFormat": str(video.get("pix_fmt") or "").lower(),
            "colorTransfer": str(video.get("color_transfer") or "").lower(),
            "colorPrimaries": str(video.get("color_primaries") or "").lower(),
            "audioCodec": str(audio.get("codec_name") or "").lower(),
            "audioProfile": str(audio.get("profile") or ""),
            "audioStreams": sum(1 for stream in streams if stream.get("codec_type") == "audio"),
            "rotation": next((degrees for degrees in map(_rotation_degrees, rotation_sources) if degrees), 0),
            "width": positive_number(video.get("width"), int),
            "height": positive_number(video.get("height"), int),
            "durationSeconds": positive_number(container.get("duration"), float),
        }

    async def playback_plan(self, video_path: Path) -> PlaybackPlan | None:
        """The cheapest step that makes this file play in a browser.

        None means "unknown": the probe failed or there is no video stream.
        This only decides whether to spend a copy, and an unreadable file has
        bigger problems that the step reading it next will report properly.
        """
        cache = self.__dict__.setdefault("_playability_cache", {})
        key = self._playability_key(video_path)
        if key is not None and key in cache:
            return cache[key]
        try:
            plan = plan_playback(await self.probe_video_stream(video_path))
        except Exception:
            logger.warning("Could not probe %s for browser playability; assuming playable.", video_path, exc_info=True)
            return None
        if key is not None:
            cache[key] = plan
        return plan

    @staticmethod
    def _playability_key(video_path: Path) -> tuple[str, int, int] | None:
        try:
            stat = video_path.stat()
        except OSError:
            return None
        return (str(video_path), stat.st_size, stat.st_mtime_ns)

    async def ensure_playback_copy(
        self,
        session: dict[str, Any],
        *,
        duration_seconds: float = 0.0,
        on_progress: TranscodeProgressCallback | None = None,
    ) -> dict[str, Any] | None:
        """Make sure a browser can play this session's source video.

        Returns the metadata of an MP4 copy (written once, under
        ``output/playback/<session>/``) by the cheapest step that makes the
        source play, or None when the source plays as it is, the feature is
        off, or there is no video.
        A copy already on disk is reused, so a retried job does not transcode
        twice. Callers record the result on ``files.video.playback``; the
        workspace plays that in place of the original.

        ``duration_seconds`` (the source's, from the probe) and ``on_progress``
        let the caller watch the transcode; both are optional, and without a
        duration the callback only hears each attempt begin.
        """
        if not self.settings.playback_copy_enabled:
            return None
        video = (session.get("files") or {}).get("video")
        source = video.get("absolutePath") if isinstance(video, dict) else None
        if not source or not Path(str(source)).is_file():
            return None
        source_path = Path(str(source))
        session_id = str(session["id"])
        output_path = self.settings.paths.output_playback_dir / session_id / f"{session_id}-playback.mp4"
        # One transcode per recording: the prepare_media job and a clip export
        # both ask for this copy, and whichever arrives second must wait and
        # adopt the file the first wrote, so the existence check is made
        # inside the lock.
        locks = self.__dict__.setdefault("_playback_copy_locks", KeyedLocks())
        async with locks.hold(session_id):
            if output_path.is_file() and output_path.stat().st_size > 0:
                await self._discard_copy_with_broken_audio(source_path, output_path)
            if not output_path.is_file() or output_path.stat().st_size <= 0:
                plan = await self.playback_plan(source_path)
                if plan is None or plan.step is PlaybackStep.DIRECT:
                    return None
                await self._write_browser_copy(
                    source_path, output_path, plan, duration_seconds=duration_seconds, on_progress=on_progress
                )
        return artifact_metadata(output_path, f"/media/playback/{session_id}")

    async def _discard_copy_with_broken_audio(self, source_path: Path, output_path: Path) -> None:
        """Delete a copy on disk whose audio fails the timeline check, so it is
        made again. Copies written before the check existed are reused for
        ever otherwise, and clips keep being cut from them. Judged once per
        file version per process; a probe that fails keeps the copy."""
        checked = self.__dict__.setdefault("_copy_audio_checked", set())
        key = self._playability_key(output_path)
        if key is None or key in checked:
            return
        try:
            problem = await self.copy_audio_problem(source_path, output_path)
        except Exception:
            logger.warning("Could not check the audio of browser copy %s; keeping it.", output_path, exc_info=True)
            return
        if problem:
            logger.warning("Browser copy %s is being made again: %s.", output_path, problem)
            output_path.unlink(missing_ok=True)
            return
        checked.add(key)

    def poster_path(self, session_id: str) -> Path:
        return self.settings.paths.output_playback_dir / session_id / f"{session_id}-poster.jpg"

    async def ensure_poster(self, session: dict[str, Any], *, duration_seconds: float = 0.0) -> dict[str, Any] | None:
        """One still frame of the source, for the player to show before (or
        instead of) the video itself.

        Read by ffmpeg, so it exists for any format the pipeline can process,
        including ones no browser can decode. Taken a little way in rather
        than at 0 s, where cameras often record a black or fading frame.
        Written once; a retried job reuses it. None when there is no source.
        """
        video = (session.get("files") or {}).get("video")
        source = video.get("absolutePath") if isinstance(video, dict) else None
        if not source or not Path(str(source)).is_file():
            return None
        session_id = str(session["id"])
        output_path = self.poster_path(session_id)
        if not output_path.is_file() or output_path.stat().st_size <= 0:
            offset = min(POSTER_OFFSET_SECONDS, max(0.0, float(duration_seconds or 0)) / 10)
            await self._grab_frame(Path(str(source)), output_path, offset_seconds=offset)
        return artifact_metadata(output_path, f"/media/playback/{session_id}")

    async def _grab_frame(self, input_path: Path, output_path: Path, *, offset_seconds: float) -> None:
        max_height = max(0, int(self.settings.playback_copy_max_height or 0))
        scale = [] if max_height <= 0 else ["-vf", f"scale=-2:'min({max_height},ih)'"]

        def build_args(output: Path) -> list[str]:
            return [
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                # Before -i: seek by keyframe instead of decoding up to the offset.
                "-ss",
                f"{offset_seconds:.3f}",
                "-i",
                str(input_path),
                "-frames:v",
                "1",
                *scale,
                "-q:v",
                "4",
                str(output),
            ]

        await self._run_ffmpeg_atomic(output_path, build_args, "Poster frame (ffmpeg)")

    async def _write_browser_copy(
        self,
        input_path: Path,
        output_path: Path,
        plan: PlaybackPlan,
        *,
        duration_seconds: float = 0.0,
        on_progress: TranscodeProgressCallback | None = None,
    ) -> None:
        """Write the MP4 copy by walking the plan's attempt ladder.

        Cameras write the odd file a cheap step chokes on (broken timestamps,
        extra data streams, a muxing queue that overflows), and a failed copy
        used to stay failed until someone pressed "Try again". The conservative
        transcode trades fidelity to the source's oddities for a result:
        regenerated timestamps, one stereo audio track, a deeper muxing queue.
        Every attempt keeps ``faststart``; a transcode also keeps the 2 s
        keyframes the clip export relies on. A remux or audio-only copy keeps
        the source's own keyframes, so clips stream-copied from it start at the
        source's GOP boundaries, the precision cutting the original has.
        Cancellation is not a failure and is never retried.
        """
        encoder = await self.encoders.resolve()
        tone_map = plan.hdr and await self._tone_mapping_for(input_path)
        ladder = list(_copy_ladder(plan, encoder))
        verify = functools.partial(self._verify_copy_audio, input_path)
        number = 0
        while number < len(ladder):
            attempt = ladder[number]
            number += 1
            handler: OutputCallback | None = None
            if on_progress is not None:
                await on_progress(number, attempt.step, 0.0 if duration_seconds > 0 else None)
                handler = progress_output_handler(duration_seconds, functools.partial(on_progress, number, attempt.step))
            try:
                await self._run_ffmpeg_atomic(
                    output_path,
                    lambda output, attempt=attempt: self._browser_copy_args(input_path, output, attempt, plan, tone_map=tone_map),
                    attempt.label,
                    on_output=handler,
                    verify=verify,
                )
                return
            except CopyAudioTimelineError:
                # The same attempt with its audio re-timed by sample count is
                # what fixes this, and it goes next; a copy that still fails
                # the check falls through the ladder like any other failure.
                if not attempt.sample_timed_audio:
                    ladder.insert(number, attempt.sample_timed())
                if number == len(ladder):
                    raise
                logger.warning(
                    "Browser playback copy of %s at the %s step has an audio track that does not span the "
                    "source's; retrying with %s.",
                    input_path,
                    attempt.step.value,
                    ladder[number].label,
                    exc_info=True,
                )
            except Exception:
                if number == len(ladder):
                    raise
                logger.warning(
                    "Browser playback copy of %s failed at the %s step; falling through to %s.",
                    input_path,
                    attempt.step.value,
                    ladder[number].label,
                    exc_info=True,
                )

    async def _stream_durations(self, path: Path) -> tuple[bool, float | None]:
        """Whether a file has an audio stream, and how long its first one lasts
        in seconds (None when the container does not say)."""
        result = await self.runner.run(
            self.settings.ffprobe_bin,
            ["-v", "error", "-show_entries", "stream=codec_type,duration:stream_tags=DURATION", "-of", "json", str(path)],
            "Stream durations (ffprobe)",
        )
        try:
            document = json.loads(str(getattr(result, "stdout", "") or "{}"))
        except json.JSONDecodeError:
            return False, None
        streams = document.get("streams") if isinstance(document, dict) else None
        audio = next(
            (s for s in streams or [] if isinstance(s, dict) and s.get("codec_type") == "audio"),
            None,
        )
        if audio is None:
            return False, None
        seconds = _seconds(audio.get("duration"))
        if seconds is None:
            # Matroska states a stream's length only as a tag, "HH:MM:SS.fraction".
            seconds = _seconds(((audio.get("tags") or {}).get("DURATION")))
        return True, seconds

    async def copy_audio_problem(self, source_path: Path, copy_path: Path) -> str | None:
        """Why a browser copy's audio does not match its source's, or None.

        A camera's MPEG-PS file (HEVC with 8 kHz mu-law) came out of ffmpeg's
        AAC encode with every sample present and timestamps about five times
        too close together: the copy's audio "ended" after a fifth of the
        recording, every clip cut past that point had one audio packet, and
        the clips before it held five times their length of sound. The copy is
        what clips are cut from, so its audio must span the source's. Judged
        only when both durations are known; a file that does not say is given
        the benefit of the doubt.
        """
        source_has_audio, source_seconds = await self._stream_durations(source_path)
        if not source_has_audio or source_seconds is None or source_seconds < MIN_EXTRACTED_AUDIO_SECONDS:
            return None
        copy_has_audio, copy_seconds = await self._stream_durations(copy_path)
        if not copy_has_audio:
            return "the copy has no audio track though the recording has one"
        if copy_seconds is None:
            return None
        tolerance = max(COPY_AUDIO_TOLERANCE_SECONDS, COPY_AUDIO_TOLERANCE_RATIO * source_seconds)
        if abs(copy_seconds - source_seconds) > tolerance:
            return f"the copy's audio lasts {copy_seconds:.0f} s where the recording's lasts {source_seconds:.0f} s"
        return None

    async def _verify_copy_audio(self, source_path: Path, copy_path: Path) -> None:
        problem = await self.copy_audio_problem(source_path, copy_path)
        if problem:
            raise CopyAudioTimelineError(problem)

    async def _tone_mapping_for(self, input_path: Path) -> bool:
        if await self.encoders.tone_mapping_available():
            return True
        logger.warning(
            "%s is HDR but this ffmpeg has no zscale/tonemap filters; its browser copy will not be tone-mapped.",
            input_path,
        )
        return False

    def _browser_copy_args(
        self, input_path: Path, output: Path, attempt: _CopyAttempt, plan: PlaybackPlan, *, tone_map: bool = False
    ) -> list[str]:
        head = ["-y", "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats"]
        audio_filter = ["-af", SAMPLE_TIMED_AUDIO_FILTER] if attempt.sample_timed_audio else []
        if attempt.step in (PlaybackStep.REMUX, PlaybackStep.AUDIO):
            # genpts: AVI/MKV H.264 often lacks the timestamps the MP4 muxer needs.
            codecs = ["-c", "copy"] if attempt.step is PlaybackStep.REMUX else ["-c:v", "copy", "-c:a", "aac"]
            return [
                *head,
                "-fflags",
                "+genpts",
                "-i",
                str(input_path),
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                *codecs,
                *audio_filter,
                "-movflags",
                "+faststart",
                str(output),
            ]
        conservative = attempt.conservative
        max_height = max(0, int(self.settings.playback_copy_max_height or 0))
        # Never upscale; keep the width even, which libx264 requires.
        filters = [HDR_TO_SDR_FILTER] if tone_map else []
        if max_height > 0:
            filters.append(f"scale=-2:'min({max_height},ih)'")
        if conservative:
            filters.append("format=yuv420p")
        return [
            *head,
            *(["-fflags", "+genpts"] if conservative else []),
            "-i",
            str(input_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?" if conservative else "0:a?",
            *(["-max_muxing_queue_size", "1024", "-ac", "2"] if conservative else []),
            *(["-vf", ",".join(filters)] if filters else []),
            *self._encoder_args(attempt),
            # A keyframe every 2 s, so a clip cut from this copy by stream copy
            # starts close to where it was asked to. Copies written before this
            # flag existed have the encoder's default GOP; cuts on them are just
            # less precise, which is acceptable.
            "-force_key_frames",
            "expr:gte(t,n_forced*2)",
            *audio_filter,
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(output),
        ]

    @staticmethod
    def _encoder_args(attempt: _CopyAttempt) -> list[str]:
        args = video_encoder_args(attempt.encoder)
        if attempt.conservative:
            # The pixel format is already forced by the filter chain.
            index = args.index("-pix_fmt")
            return args[:index] + args[index + 2 :]
        return args

    async def crop_video_segment(
        self,
        *,
        input_path: Path,
        start_seconds: float,
        end_seconds: float,
        output_path: Path,
    ) -> bool:
        duration_seconds = float(end_seconds - start_seconds)
        if duration_seconds < self.settings.auto_crop_min_clip_seconds:
            raise ValueError(f"Refusing to crop too-short segment ({duration_seconds}s).")

        output_path.parent.mkdir(parents=True, exist_ok=True)
        # ffmpeg is given a temp name and the result is renamed into place, so a
        # crop killed halfway (process restart, cancelled job) cannot leave a
        # truncated MP4 at the final path. Anything that exists there is a clip
        # that finished, which is what lets a retried export skip it.
        staging_path = output_path.with_name(f".{output_path.name}.{uuid4().hex[:8]}.partial{output_path.suffix}")
        args_copy = [
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            str(float(start_seconds)),
            "-t",
            str(duration_seconds),
            "-i",
            str(input_path),
            "-c",
            "copy",
            "-map",
            "0",
            str(staging_path),
        ]
        # A stream copy keeps the source's codec, so clips of a video the
        # browser cannot decode would play black too; those are re-encoded.
        stream_copy = not self.settings.playback_copy_enabled
        if not stream_copy:
            plan = await self.playback_plan(input_path)
            stream_copy = plan is None or plan.stream_copies_to_mp4
        if stream_copy:
            try:
                await self.runner.run(self.settings.ffmpeg_bin, args_copy, "Video clip crop (stream copy)")
                await asyncio.to_thread(atomic_replace, staging_path, output_path)
                return True
            except RuntimeError:
                await asyncio.to_thread(staging_path.unlink, True)

        max_height = max(0, int(self.settings.playback_copy_max_height or 0))
        # Same rule as the playback copy: never upscale, keep the width even.
        scale = [] if max_height <= 0 else ["-vf", f"scale=-2:'min({max_height},ih)'"]
        args_reencode = [
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-ss",
            str(float(start_seconds)),
            "-t",
            str(duration_seconds),
            "-i",
            str(input_path),
            "-map",
            "0:v:0",
            "-map",
            "0:a?",
            *scale,
            # Timed by sample count for the reason the browser copy's retry is
            # (SAMPLE_TIMED_AUDIO_FILTER): this path runs when that copy could
            # not be made, i.e. on exactly the files whose clocks misbehave.
            "-af",
            SAMPLE_TIMED_AUDIO_FILTER,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            "-shortest",
            str(staging_path),
        ]
        try:
            await self.runner.run(self.settings.ffmpeg_bin, args_reencode, "Video clip crop (re-encode)")
        except Exception:
            await asyncio.to_thread(staging_path.unlink, True)
            raise
        await asyncio.to_thread(atomic_replace, staging_path, output_path)
        return True

    def normalize_clip_ranges(self, clip_ranges: list[dict[str, Any]], video_duration_seconds: float) -> list[dict[str, float]]:
        normalized: list[dict[str, float]] = []
        for clip_range in clip_ranges or []:
            start = clamp_number(clip_range.get("start"), 0, video_duration_seconds)
            end = clamp_number(clip_range.get("end"), 0, video_duration_seconds)
            if end - start >= self.settings.auto_crop_min_clip_seconds:
                normalized.append({"start": start, "end": end})
        normalized.sort(key=lambda item: item["start"])
        return normalized

    def normalize_timeline_segments(
        self, segments: list[dict[str, Any]], video_duration_seconds: float
    ) -> list[dict[str, Any]]:
        """Sanitize the detector's full-timeline partition (sessions + intermissions).

        Unknown kinds and non-positive spans are dropped; the rest are clamped
        to the video bounds and sorted. Intermissions may be shorter than the
        minimum clip duration — they are timeline markers, never cropped files.
        """
        normalized: list[dict[str, Any]] = []
        for segment in segments or []:
            kind = str(segment.get("kind") or "").strip().lower()
            if kind not in {"session", "intermission"}:
                continue
            start = clamp_number(segment.get("start"), 0, video_duration_seconds)
            end = clamp_number(segment.get("end"), 0, video_duration_seconds)
            if end - start <= 0:
                continue
            entry: dict[str, Any] = {"start": start, "end": end, "kind": kind}
            if isinstance(segment.get("person_count"), (int, float)):
                entry["personCount"] = int(segment["person_count"])
            if kind == "session" and segment.get("student_index") is not None:
                entry["studentIndex"] = int(segment["student_index"])
            normalized.append(entry)
        normalized.sort(key=lambda item: item["start"])
        return normalized

    def _enforce_clip_count_bounds(self, detector_label: str, clip_ranges: list[dict[str, float]]) -> None:
        """Reject a detection that produced an unusable number of clips.

        Both detectors share these bounds because both answer the same
        question: how many students are on this tape. The count is a property
        of the session, not of the detector, so a cohort of 30 is as valid as a
        cohort of 3 — ``PYTHON_BELL_MAX_CLIPS <= 0`` (the default) means no
        upper bound at all. An over-eager detector is recoverable: every range
        lands in the timeline editor as a draft the operator can merge or
        delete before any MP4 is cut. Failing the job instead leaves them with
        nothing to edit.

        Zero clips is the one genuinely fatal case, so the minimum stays.
        """
        minimum = self.settings.python_bell_min_clips
        maximum = self.settings.python_bell_max_clips
        if not clip_ranges:
            raise RuntimeError(f"{detector_label} did not produce any valid clip ranges.")
        if len(clip_ranges) < minimum:
            raise RuntimeError(
                f"{detector_label} produced {len(clip_ranges)} clips, fewer than the minimum {minimum}."
            )
        if maximum > 0 and len(clip_ranges) > maximum:
            raise RuntimeError(
                f"{detector_label} produced {len(clip_ranges)} clips, more than the maximum {maximum} "
                "(raise or clear PYTHON_BELL_MAX_CLIPS to allow larger cohorts)."
            )

    async def detect_bell_clip_ranges_with_python(
        self,
        source_path: Path,
        video_duration_seconds: float,
        *,
        sample_rate: int,
    ) -> dict[str, Any]:
        if not self.settings.enable_python_bell_detector:
            raise RuntimeError("Python bell detector is disabled (ENABLE_PYTHON_BELL_DETECTOR=false).")
        if not self.settings.bell_detector_script_path.exists():
            raise RuntimeError(f"Bell detector script not found at {self.settings.bell_detector_script_path}")

        bell_audio_path = await self.create_bell_detection_wav(source_path, sample_rate)
        args = [
            str(self.settings.bell_detector_script_path),
            "--audio",
            str(bell_audio_path),
            "--video-duration",
            str(video_duration_seconds),
            "--end-offset",
            str(self.settings.bell_end_offset_seconds),
            "--start-offset",
            str(self.settings.bell_start_offset_seconds),
            "--min-clip-seconds",
            str(self.settings.auto_crop_min_clip_seconds),
            "--min-bell-gap",
            str(self.settings.python_bell_min_gap_seconds),
            "--pairing-mode",
            self.settings.python_bell_pairing_mode,
            "--detector",
            self.settings.python_detector_mode,
            "--min-silence-gap-seconds",
            str(self.settings.python_min_silence_gap_seconds),
            "--sample-rate",
            str(sample_rate),
        ]
        if self.settings.bell_detector_chunk_seconds > 0:
            args.extend(["--chunk-seconds", str(self.settings.bell_detector_chunk_seconds)])
        if self.settings.python_bell_expected_count > 0:
            args.extend(["--expected-bells", str(self.settings.python_bell_expected_count)])
        if self.settings.python_expected_students > 0:
            args.extend(["--expected-students", str(self.settings.python_expected_students)])
        if self.settings.paths.bell_sample_path.exists():
            args.extend(["--bell-sample", str(self.settings.paths.bell_sample_path)])

        try:
            result = await self.runner.run(
                self.settings.scorer_python_bin,
                args,
                "Bell detection (python)",
                env=self.settings.subprocess_env(),
            )
        finally:
            with contextlib.suppress(OSError):
                bell_audio_path.unlink()

        payload = extract_json_object(result.stdout)
        clip_ranges = self.normalize_clip_ranges(payload.get("clip_ranges") or [], video_duration_seconds)
        self._enforce_clip_count_bounds("Bell detector", clip_ranges)

        bell_timestamps: list[float] = []
        for value in payload.get("bell_timestamps") or []:
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            bell_timestamps.append(clamp_number(numeric, 0, video_duration_seconds))
        silence_gaps = payload.get("silence_gaps") if isinstance(payload.get("silence_gaps"), list) else []
        return {
            "clipRanges": clip_ranges,
            "source": {
                "type": "bell_detection_python_librosa",
                "detector": str(payload.get("detector") or "python-librosa"),
                "detectorMode": str(payload.get("detector_mode") or self.settings.python_detector_mode),
                "usedTrigger": str(payload.get("used_trigger") or self.settings.python_detector_mode),
                "bellCount": len(bell_timestamps),
                "bellTimestamps": bell_timestamps,
                "silenceGapCount": int(payload.get("silence_gap_count") or len(silence_gaps)),
                "bellRepairCount": len(payload.get("bell_repairs") or []) if isinstance(payload.get("bell_repairs"), list) else 0,
                "bellEndOffsetSeconds": self.settings.bell_end_offset_seconds,
                "bellStartOffsetSeconds": self.settings.bell_start_offset_seconds,
                "pairingMode": str(payload.get("pairing_mode") or self.settings.python_bell_pairing_mode),
                "expectedStudents": self.settings.python_expected_students,
                "studentCount": int(payload.get("student_count") or len(clip_ranges)),
            },
        }

    async def detect_person_clip_ranges_with_python(
        self,
        source_path: Path,
        video_duration_seconds: float,
        *,
        session_id: str | None = None,
        on_progress: ProgressCallback | None = None,
        options: dict[str, Any] | None = None,
        region_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Detect student clip ranges from person presence (RT-DETR).

        Runs ``scripts/detect_human_segments.py`` as a subprocess (same
        contract as the bell detector: stderr = progress, stdout = one JSON
        document). The subprocess owns the model lifecycle, so its VRAM is
        fully released on exit — WhisperX never shares the GPU with it.

        ``on_progress`` receives the run's overall completion percentage as it
        advances. This is the longest step a long-workflow session has, and the
        only thing it writes for minutes at a time, so a caller that persists
        these readings is also what keeps the session's change stream alive
        while it runs.

        ``options`` is the resolved occupancy rule (see
        ``app/pipeline/person_presets.py``). It is passed as explicit numbers
        rather than as a preset name so the subprocess cannot resolve the same
        session differently from the caller that queued it; the name travels
        too, purely so the run's log and payload say which rule was picked.

        ``region_options`` is the resolved horizontal region-of-interest (see
        ``app/pipeline/region_focus.py``) — same rationale, explicit numbers
        rather than a name the subprocess would have to re-resolve.
        """
        if not self.settings.enable_human_detector:
            raise RuntimeError("Human detector is disabled (ENABLE_HUMAN_DETECTOR=false).")
        if not self.settings.human_detector_script_path.exists():
            raise RuntimeError(f"Human detector script not found at {self.settings.human_detector_script_path}")

        args = [
            str(self.settings.human_detector_script_path),
            "--video",
            str(source_path),
            "--video-duration",
            str(video_duration_seconds),
            "--min-clip-seconds",
            str(self.settings.auto_crop_min_clip_seconds),
            "--end-offset",
            str(self.settings.human_detector_end_offset_seconds),
            "--start-offset",
            str(self.settings.human_detector_start_offset_seconds),
            "--workers",
            str(max(1, self.settings.human_detector_workers)),
        ]

        resolved_options = person_presets.resolve_options(options)
        args += [
            "--preset",
            str(resolved_options["preset"]),
            "--min-people",
            str(resolved_options["minPeople"]),
            "--min-box-height-ratio",
            str(resolved_options["minBoxHeightRatio"]),
            "--min-session-seconds",
            str(resolved_options["minSessionSeconds"]),
        ]

        resolved_region = region_focus.resolve_options(region_options)
        args += [
            "--region-left-enabled" if resolved_region["leftEnabled"] else "--no-region-left-enabled",
            "--region-right-enabled" if resolved_region["rightEnabled"] else "--no-region-right-enabled",
            "--region-left-ratio",
            str(resolved_region["leftRatio"]),
            "--region-right-ratio",
            str(resolved_region["rightRatio"]),
        ]

        # The detector counts once, straight through, so a single span — unlike
        # WhisperX's two loops. It stops at 95: the segmentation maths and the
        # clip-list write that follow the last frame are not free.
        tracker = ProgressTracker(phase_spans=((0.0, 95.0),))

        async def stream_progress(stream: str, text: str) -> None:
            # Model download/load and analysis progress land in the live log so
            # the operator can see the detector starting up, not a silent stall.
            if session_id and stream == "stderr" and text.strip():
                await self.events.publish(
                    session_id,
                    "log",
                    {"source": "human-detector", "message": text.strip()},
                )
            if stream != "stderr":
                return
            percent = tracker.update(text)
            if percent is None:
                return
            if session_id:
                await self.events.publish(
                    session_id,
                    "progress",
                    {"step": "person_detection", "percent": percent},
                )
            if on_progress is not None:
                await on_progress(percent)

        # The handler is worth installing for the progress readings alone, so it
        # is no longer conditional on there being a session to log against.
        # The detector loads RT-DETR into the same card WhisperX uses, so it
        # runs under the accelerator lease: a second GPU job waits its turn
        # rather than pushing this one (or itself) into CUDA OOM.
        async with self.gpu.hold("Human detection", session_id):
            result = await self.runner.run(
                self.settings.scorer_python_bin,
                args,
                "Human detection (RT-DETR)",
                env=self.settings.subprocess_env(
                    {
                        # Pin the script to the binaries the backend already resolved
                        # (Windows PATH quirks are handled once, in Settings.load).
                        "FFMPEG_BIN": self.settings.ffmpeg_bin,
                        "FFPROBE_BIN": self.settings.ffprobe_bin,
                    }
                ),
                on_output=stream_progress,
            )

        payload = extract_json_object(result.stdout)
        clip_ranges = self.normalize_clip_ranges(payload.get("clip_ranges") or [], video_duration_seconds)
        self._enforce_clip_count_bounds("Human detector", clip_ranges)

        debug = payload.get("debug") if isinstance(payload.get("debug"), dict) else {}
        return {
            "clipRanges": clip_ranges,
            "timelineSegments": self.normalize_timeline_segments(
                payload.get("timeline_segments") or [], video_duration_seconds
            ),
            "source": {
                "type": "person_detection_rtdetr",
                "detector": str(payload.get("detector") or "osce-human-presence-rtdetr-v1"),
                "detectorMode": str(payload.get("detector_mode") or "person_presence"),
                "usedTrigger": str(payload.get("used_trigger") or "person_presence"),
                "model": str(payload.get("model") or ""),
                "device": str(payload.get("device") or ""),
                "confidence": payload.get("confidence"),
                "sampleFps": payload.get("sample_fps"),
                "sampledFrames": int(payload.get("sampled_frames") or 0),
                # The rule the detector actually ran with, read back from its
                # own payload — after a fallback or a clamp that can differ from
                # what was requested, and the clip list should record what
                # produced it.
                "preset": str(payload.get("preset") or resolved_options["preset"]),
                "minPeople": int(payload.get("min_people") or 2),
                "minBoxHeightRatio": payload.get("min_box_height_ratio"),
                "minSessionSeconds": payload.get("min_session_seconds"),
                "rejectedSmallBoxes": int(debug.get("rejected_small_boxes") or 0),
                # The region-of-interest the detector actually ran with, read
                # back from its own payload for the same reason as the
                # occupancy numbers above.
                "regionLeftEnabled": bool(payload.get("region_left_enabled", resolved_region["leftEnabled"])),
                "regionRightEnabled": bool(payload.get("region_right_enabled", resolved_region["rightEnabled"])),
                "regionLeftRatio": payload.get("region_left_ratio", resolved_region["leftRatio"]),
                "regionRightRatio": payload.get("region_right_ratio", resolved_region["rightRatio"]),
                "rejectedOutOfRegion": int(debug.get("rejected_out_of_region") or 0),
                "endAfterSeconds": payload.get("end_after_seconds"),
                "startAfterSeconds": payload.get("start_after_seconds"),
                "personCountHistogram": payload.get("person_count_histogram") or {},
                "endOffsetSeconds": self.settings.human_detector_end_offset_seconds,
                "startOffsetSeconds": self.settings.human_detector_start_offset_seconds,
                "cpuFallback": bool(debug.get("cpu_fallback")),
                "workers": int(debug.get("workers") or 1),
                "studentCount": int(payload.get("student_count") or len(clip_ranges)),
            },
        }

    def build_manual_clip_ranges(self, video_duration_seconds: float, boundaries: list[float]) -> list[dict[str, float]]:
        duration = float(video_duration_seconds or 0)
        if duration <= 0:
            return []
        boundary_set: set[float] = set()
        for value in boundaries or []:
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if 0 < numeric < duration:
                boundary_set.add(numeric)
        normalized_boundaries = sorted(boundary_set)
        points = [0.0, *normalized_boundaries, duration]
        ranges: list[dict[str, Any]] = []
        for index in range(len(points) - 1):
            start = clamp_number(points[index], 0, duration)
            end = clamp_number(points[index + 1], 0, duration)
            if end - start >= self.settings.auto_crop_min_clip_seconds:
                # segmentIndex is the PRE-filter position: labels/kinds sent by
                # the client are positional per segment, so a dropped sub-minimum
                # sliver must not shift the mapping of everything after it.
                ranges.append({"start": start, "end": end, "segmentIndex": index})
        return ranges

    @staticmethod
    def sanitize_clip_label(raw_label: Any, fallback: str) -> str:
        cleaned = str("" if raw_label is None else raw_label).strip()
        return (cleaned or fallback)[:80]

    @staticmethod
    def _clip_kind(clip_range: dict[str, Any]) -> str:
        """Segment kind for a range: "session" (assessable, gets a file) or
        "intermission" (greyed timeline marker — empty room / lone person).
        Ranges without a kind (bell detector, recrop) are sessions."""
        kind = str(clip_range.get("kind") or "").strip().lower()
        return kind if kind == "intermission" else "session"

    async def materialize_clip(
        self,
        *,
        session_id: str,
        clip: dict[str, Any],
        video_path: Path,
        plan_id: str | None = None,
    ) -> dict[str, Any]:
        """Cut one draft clip out of the source video, in place on ``clip``.

        Deliberately one clip per call: exporting ten students is ten of these,
        each one durably recorded, so a crash or a retry resumes at the clip it
        stopped on instead of re-cutting the whole recording.

        Idempotent *within a plan*. ``crop_video_segment`` publishes its output
        atomically, so an MP4 already sitting at the expected path is by
        definition a finished crop and is adopted rather than repeated. The path
        is ``clips/<session>/<planId>/clip-N.mp4``: ``exportIndex`` fixes N for
        the life of the plan (a retry finds its own clips), and ``planId``
        fixes the directory (a later plan with different boundaries can never
        find — and adopt — this plan's footage). Clips recorded before plans
        existed carry no ``planId`` and keep their flat legacy path.

        ``revision`` is the third part of that identity, and it is what makes a
        recrop safe. Adoption means "an MP4 at the expected path is a finished
        cut", so re-cutting one clip with new boundaries *must* resolve to a
        different path than the cut it replaces — otherwise the job would adopt
        the old footage and the new bounds would silently never be applied.
        Revision 0 (every clip a split produces) keeps the historical names
        untouched; a re-cut clip carries ``-r<revision>``.
        """
        raw_index = clip.get("exportIndex")
        if raw_index is None:
            # The index is half of the file's identity. Defaulting it to 0 made
            # every clip without one resolve to the same ``clip-1`` name, and
            # the adoption rule below then handed one student's footage to
            # another. A clip that has never been through an export plan has no
            # name to cut to; refuse rather than guess a shared one.
            raise AppError(
                "This clip is not part of an export plan, so it has no file name to be cut to. "
                "Export clips to plan it first.",
                status_code=400,
                retryable=False,
            )
        export_index = int(raw_index)
        revision = int(clip.get("revision") or 0)
        revision_suffix = f"-r{revision}" if revision > 0 else ""
        resolved_plan = str(plan_id or clip.get("planId") or "")
        session_dir = self.settings.paths.output_clips_dir / str(session_id)
        if resolved_plan:
            file_name = f"clip-{export_index + 1}{revision_suffix}.mp4"
            output_path = session_dir / resolved_plan / file_name
            url = f"/media/clips/{session_id}/{resolved_plan}/{file_name}"
        else:
            file_name = f"{session_id}-clip-{export_index + 1}{revision_suffix}.mp4"
            output_path = session_dir / file_name
            url = f"/media/clips/{session_id}/{file_name}"
        output_path.parent.mkdir(parents=True, exist_ok=True)

        reused = await asyncio.to_thread(self._is_finished_clip_file, output_path)
        if not reused:
            await self.crop_video_segment(
                input_path=video_path,
                start_seconds=float(clip["start"]),
                end_seconds=float(clip["end"]),
                output_path=output_path,
            )

        stats = output_path.stat()
        clip.update(
            {
                "fileName": file_name,
                "url": url,
                "absolutePath": str(output_path),
                "sizeBytes": stats.st_size,
                "isDraft": False,
            }
        )
        if resolved_plan:
            clip["planId"] = resolved_plan
        return {"clip": clip, "reused": reused}

    @staticmethod
    def _is_finished_clip_file(output_path: Path) -> bool:
        return output_path.is_file() and output_path.stat().st_size > 0

    def build_clip_drafts_from_ranges(
        self,
        clip_ranges: list[dict[str, Any]],
        video_duration_seconds: float,
        source_meta: dict[str, Any],
        label_overrides: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        overrides = label_overrides or []
        clips: list[dict[str, Any]] = []
        student_index = 0
        for index, clip_range in enumerate(clip_ranges):
            start = clamp_number(clip_range.get("start"), 0, video_duration_seconds)
            end = clamp_number(clip_range.get("end"), 0, video_duration_seconds)
            if end - start < self.settings.auto_crop_min_clip_seconds:
                continue
            kind = self._clip_kind(clip_range)
            if kind == "session":
                student_index += 1
                fallback_label = f"Student {student_index}"
            else:
                fallback_label = "Intermission"
            override = overrides[index] if index < len(overrides) else None
            clip: dict[str, Any] = {
                "id": str(uuid4()),
                "label": self.sanitize_clip_label(override, fallback_label),
                "start": start,
                "end": end,
                "kind": kind,
                "fileName": None,
                "url": None,
                "absolutePath": None,
                "sizeBytes": 0,
                "createdAt": utc_now_iso(),
                "source": source_meta,
                "isDraft": True,
            }
            if isinstance(clip_range.get("personCount"), (int, float)):
                clip["personCount"] = int(clip_range["personCount"])
            clips.append(clip)
        return clips

    async def run_whisperx_transcription(
        self,
        session: dict[str, Any],
        audio_info: dict[str, Any],
        *,
        on_progress: ProgressCallback | None = None,
        options: WhisperxRunOptions | None = None,
    ) -> dict[str, Path | None]:
        """Transcribe one session's audio with the WhisperX CLI.

        ``options`` carries the per-run configuration so two sessions can be
        transcribed concurrently with different models; omitting it uses this
        deployment's environment-variable defaults unchanged.
        """
        run_options = options or WhisperxRunOptions.from_settings(self.settings)
        output_dir = self.settings.paths.output_whisperx_dir / str(session["id"])
        output_dir.mkdir(parents=True, exist_ok=True)
        existing_outputs = await self.find_existing_whisperx_outputs(session, audio_info)
        if existing_outputs:
            await self.events.publish(
                str(session["id"]),
                "log",
                {
                    "source": "whisperx",
                    "message": "Reusing existing WhisperX JSON artifact from a previous attempt.",
                },
            )
            return existing_outputs

        output_base_name = Path(str(audio_info["fileName"])).stem
        transcription_input_path = await self.prepare_transcription_wav(audio_info, run_options.audio_filters)
        hf_token = self.auth.runtime.whisperx_hf_token
        whisperx_device = await self._resolve_whisperx_device(str(session["id"]))
        whisperx_compute_type = self._resolve_whisperx_compute_type(whisperx_device, run_options.compute_type)
        args = [
            str(transcription_input_path),
            "--model",
            run_options.model,
            "--device",
            whisperx_device,
            "--compute_type",
            whisperx_compute_type,
            "--batch_size",
            str(run_options.batch_size),
            "--diarize",
            "--hf_token",
            hf_token,
            "--language",
            run_options.language,
            "--output_dir",
            str(output_dir),
            "--output_format",
            run_options.output_format,
        ]
        args.extend(self._diarization_bounds_args(run_options.min_speakers, run_options.max_speakers))
        if run_options.chunk_size > 0:
            args.extend(["--chunk_size", str(run_options.chunk_size)])
        if run_options.print_progress:
            args.extend(["--print_progress", "True"])
        corpus_terms = (session.get("corpus") or {}).get("terms") or []
        hotwords = self.build_hotwords(corpus_terms)
        if hotwords:
            args.extend(["--hotwords", hotwords])
        if run_options.initial_prompt:
            args.extend(["--initial_prompt", run_options.initial_prompt])
        visible_args = ["***" if index > 0 and args[index - 1] == "--hf_token" else arg for index, arg in enumerate(args)]
        await self.events.publish(
            str(session["id"]),
            "log",
            {"source": "whisperx", "message": f"{self.settings.whisperx_bin} {' '.join(visible_args)}"},
        )
        await self.events.publish(
            str(session["id"]),
            "log",
            {
                "source": "whisperx",
                "message": self._whisperx_launch_message(whisperx_device),
            },
        )

        async def heartbeat() -> None:
            started = asyncio.get_running_loop().time()
            delay = max(1, self.settings.whisperx_log_heartbeat_ms / 1000)
            while True:
                await asyncio.sleep(delay)
                elapsed = int(asyncio.get_running_loop().time() - started)
                await self.events.publish(
                    str(session["id"]),
                    "log",
                    {
                        "source": "whisperx-heartbeat",
                        "message": f"WhisperX running on {whisperx_device}. Waiting for model output ({elapsed}s elapsed)...",
                    },
                )

        # The heartbeat exists so a client watching the event stream sees that a
        # silent 90-second model load is not a stall. With no stream to watch it
        # is a timer publishing into a no-op, so it is not started at all.
        task = asyncio.create_task(heartbeat()) if self.events.enabled else None
        try:
            await self.runner.run(
                self.settings.whisperx_bin,
                args,
                "WhisperX transcription",
                # WhisperX decodes its input by spawning a bare "ffmpeg", so the
                # resolved binary has to reach it as PATH, not as an argument.
                env=self.settings.subprocess_env(),
                on_output=self._build_whisperx_output_handler(str(session["id"]), on_progress),
            )
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        completed_outputs = await self.find_existing_whisperx_outputs(session, audio_info)
        if not completed_outputs:
            raise await self._describe_unusable_whisperx_output(output_dir, output_base_name)
        return completed_outputs

    def _diarization_bounds_args(self, min_speakers: int, max_speakers: int) -> list[str]:
        """``--min_speakers``/``--max_speakers`` for a station's known cast.

        Either bound at 0 (or below) is "unknown", and that flag is omitted so
        WhisperX estimates the count as before. A minimum above the maximum is
        a misconfiguration the CLI would reject after the model has already
        loaded, so it is clamped here instead.
        """
        minimum = max(int(min_speakers), 0)
        maximum = max(int(max_speakers), 0)
        if minimum and maximum:
            minimum = min(minimum, maximum)
        args: list[str] = []
        if minimum:
            args.extend(["--min_speakers", str(minimum)])
        if maximum:
            args.extend(["--max_speakers", str(maximum)])
        return args

    def _build_whisperx_output_handler(
        self,
        session_id: str,
        on_progress: ProgressCallback | None,
    ) -> Callable[[str, str], Awaitable[None]]:
        """Forward every WhisperX output line, lifting progress out of stdout.

        Every line still reaches the log stream unchanged. Lines carrying a
        ``Progress:`` reading additionally publish a ``progress`` event and
        invoke ``on_progress`` — but only when the tracker says the step has
        actually advanced, so a caller may persist each call.
        """
        tracker = ProgressTracker()

        async def handle(stream: str, text: str) -> None:
            await self.events.publish(
                session_id,
                "log",
                {"source": f"whisperx-{stream}", "message": text},
            )
            percent = tracker.update(text)
            if percent is None:
                return
            await self.events.publish(
                session_id,
                "progress",
                {"step": "whisperx", "percent": percent},
            )
            if on_progress is not None:
                await on_progress(percent)

        return handle

    async def _describe_unusable_whisperx_output(self, output_dir: Path, output_base_name: str) -> Exception:
        """Explain why a completed WhisperX run yielded nothing usable.

        The artifact lookup rejects both a missing JSON file and one holding no
        speech segments; those are different faults with different fixes, so
        report them separately instead of collapsing both into "no output file".
        """
        produced_json = await self.find_latest_output_file(output_dir, "json", output_base_name)
        if produced_json is None:
            return RuntimeError("WhisperX completed but no JSON output file was found.")
        return EmptyTranscriptError(
            f"WhisperX produced no usable speech segments in {produced_json.name}. "
            "The recording may be silent or speechless, or its audio track failed to extract."
        )

    @staticmethod
    def build_hotwords(terms: list[Any], max_chars: int = 900) -> str:
        """Comma-joined hotwords string capped to roughly Whisper's 224-token
        prompt budget (~4 chars/token); earlier corpus terms win the budget."""
        parts: list[str] = []
        total = 0
        for raw in terms:
            term = str(raw or "").strip()
            if not term:
                continue
            added = len(term) + (2 if parts else 0)
            if total + added > max_chars:
                break
            parts.append(term)
            total += added
        return ", ".join(parts)

    async def prepare_transcription_wav(self, audio_info: dict[str, Any], filters: str | None = None) -> Path:
        """Derive the dedicated ASR input WAV (16 kHz mono, filtered).

        Shared by every engine: WhisperX, Canary-Qwen and the standalone
        diarisation pass all want 16 kHz mono, and deriving it once per session
        means a second engine never re-transcodes the same audio.

        The extracted MP3 must stay untouched — the audio-professionalism scorer
        measures loudness on it, and normalizing it would corrupt that signal.
        The WAV keeps the MP3's stem so the engine's output artifacts keep the
        base name the artifact cache looks up.
        """
        source_path = Path(str(audio_info["absolutePath"]))
        filters = self.settings.whisperx_audio_filters if filters is None else filters
        if not filters:
            return source_path
        wav_path = source_path.with_suffix(".wav")

        def build_args(output: Path) -> list[str]:
            return [
                "-y",
                "-i",
                str(source_path),
                "-vn",
                "-af",
                filters,
                "-ac",
                "1",
                "-ar",
                "16000",
                "-sample_fmt",
                "s16",
                str(output),
            ]

        await self._run_ffmpeg_atomic(wav_path, build_args, "WhisperX input WAV (ffmpeg filters)")
        return wav_path

    async def _resolve_whisperx_device(self, session_id: str) -> str:
        requested = str(self.settings.whisperx_device or "cpu").strip().lower()
        if requested in {"", "auto"}:
            return "cuda" if await asyncio.to_thread(self._cuda_available) else "cpu"
        if requested == "cuda" and not await asyncio.to_thread(self._cuda_available):
            await self.events.publish(
                session_id,
                "log",
                {
                    "source": "whisperx",
                    "message": "CUDA was requested for WhisperX but is not available; falling back to CPU.",
                },
            )
            return "cpu"
        return requested

    def _resolve_whisperx_compute_type(self, device: str, compute_type: str | None = None) -> str:
        requested = str(compute_type or self.settings.whisperx_compute_type or "float16").strip().lower()
        # CTranslate2 on CPU does not support float16; downgrade to a CPU-safe type
        # so a cuda->cpu fallback never crashes the run.
        if str(device).lower() == "cpu" and requested in {"float16", "fp16", "half", "int8_float16"}:
            return "int8"
        return requested

    @staticmethod
    def _cuda_available() -> bool:
        try:
            import torch

            return bool(torch.cuda.is_available())
        except Exception:
            return False

    @staticmethod
    def _whisperx_launch_message(device: str) -> str:
        if str(device).lower() == "cuda":
            return "WhisperX launched. CUDA model warmup + diarization setup can take 30-90 seconds before first transcript lines."
        return "WhisperX launched. CPU transcription can take several minutes for long recordings."
