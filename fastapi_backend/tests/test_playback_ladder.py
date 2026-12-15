"""The playback ladder: remux, audio-only and transcode, with fall-through, and
a plain reason when a file cannot be read at all."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.core.config import Settings
from app.core.process import CommandRunner
from app.core.resources import ResourceLease
from app.domain.browser_media import (
    INCOMPLETE_RECORDING_MESSAGE,
    UNREADABLE_MESSAGE,
    describe_unreadable,
    plan_playback,
)
from app.domain.enums import MediaPreparationStatus, PlaybackStep
from app.pipeline.media import MediaPipeline
from app.services.media_preparation import MediaPreparationOutcome, prepare_session_media

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg/ffprobe not installed"
)


class FakeRunner:
    def __init__(self, *, format_name: str, video: str, audio: str | None, fail_encodes: int = 0) -> None:
        self.format_name, self.video, self.audio = format_name, video, audio
        self.fail_encodes = fail_encodes
        self.encodes: list[list[str]] = []
        self.labels: list[str] = []

    async def run(self, binary: str, args: list[str], label: str, **_: Any) -> Any:
        self.labels.append(label)
        if "ffprobe" in label:
            streams = [{"codec_type": "video", "codec_name": self.video, "pix_fmt": "yuv420p"}]
            if self.audio:
                streams.append({"codec_type": "audio", "codec_name": self.audio})
            return SimpleNamespace(stdout=json.dumps({"streams": streams, "format": {"duration": "10", "format_name": self.format_name}}))
        if "playback copy" in label:
            self.encodes.append(list(args))
            if len(self.encodes) <= self.fail_encodes:
                raise RuntimeError("ffmpeg died")
        Path(args[-1]).write_bytes(b"out")
        return SimpleNamespace(stdout="")


def make(tmp_path: Path, runner: Any, suffix: str = ".mp4") -> tuple[MediaPipeline, dict[str, Any]]:
    settings = Settings(root_dir=tmp_path, backend_root=tmp_path, media_progress_write_interval_seconds=0.0, playback_encoder="libx264")
    media = MediaPipeline(settings, runner, events=None, auth=None, gpu=ResourceLease.unbounded())  # type: ignore[arg-type]
    video = tmp_path / f"source{suffix}"
    video.write_bytes(b"source")
    return media, {"id": "s1", "files": {"video": {"absolutePath": str(video), "media": {"status": "queued"}}}}


async def apply(current: dict[str, Any], mutate: Any) -> None:
    mutate(current)


def flag(args: list[str], name: str) -> str:
    return args[args.index(name) + 1]


def test_an_avi_with_browser_codecs_is_rewrapped_not_reencoded(tmp_path: Path) -> None:
    runner = FakeRunner(format_name="avi", video="h264", audio="mp3")
    media, session = make(tmp_path, runner, ".avi")
    assert asyncio.run(media.ensure_playback_copy(session, duration_seconds=10)) is not None
    (args,) = runner.encodes
    assert flag(args, "-c") == "copy" and flag(args, "-fflags") == "+genpts"
    assert flag(args, "-movflags") == "+faststart" and "libx264" not in args
    assert [label for label in runner.labels if "playback copy" in label][-1] == "Browser playback copy, remux (ffmpeg)"


def test_foreign_audio_is_converted_and_the_video_kept(tmp_path: Path) -> None:
    runner = FakeRunner(format_name="mov,mp4,m4a,3gp,3g2,mj2", video="h264", audio="pcm_mulaw")
    media, session = make(tmp_path, runner)
    asyncio.run(media.ensure_playback_copy(session, duration_seconds=10))
    (args,) = runner.encodes
    assert flag(args, "-c:v") == "copy" and flag(args, "-c:a") == "aac" and "libx264" not in args
    assert [label for label in runner.labels if "playback copy" in label][-1] == "Browser playback copy, audio only (ffmpeg)"


def test_hevc_is_still_reencoded_with_frequent_keyframes(tmp_path: Path) -> None:
    runner = FakeRunner(format_name="mov,mp4,m4a,3gp,3g2,mj2", video="hevc", audio="aac")
    media, session = make(tmp_path, runner)
    asyncio.run(media.ensure_playback_copy(session, duration_seconds=10))
    (args,) = runner.encodes
    assert flag(args, "-c:v") == "libx264" and flag(args, "-force_key_frames") == "expr:gte(t,n_forced*2)"


def test_a_failed_remux_falls_through_to_a_transcode_and_the_record_says_so(tmp_path: Path) -> None:
    runner = FakeRunner(format_name="avi", video="h264", audio="mp3", fail_encodes=1)
    media, session = make(tmp_path, runner, ".avi")
    asyncio.run(prepare_session_media(media, session, apply))
    record = session["files"]["video"]["media"]
    assert len(runner.encodes) == 2 and flag(runner.encodes[1], "-c:v") == "libx264"
    assert record["status"] == MediaPreparationStatus.READY
    assert record["attempts"] == 2 and record["plan"] == PlaybackStep.TRANSCODE


def test_the_record_names_the_planned_step_before_any_fall_through(tmp_path: Path) -> None:
    runner = FakeRunner(format_name="avi", video="h264", audio="mp3")
    media, session = make(tmp_path, runner, ".avi")
    asyncio.run(prepare_session_media(media, session, apply))
    record = session["files"]["video"]["media"]
    assert record["plan"] == PlaybackStep.REMUX and record["attempts"] == 1


def test_every_step_failing_raises_after_the_last_attempt(tmp_path: Path) -> None:
    runner = FakeRunner(format_name="avi", video="h264", audio="mp3", fail_encodes=99)
    media, session = make(tmp_path, runner, ".avi")
    with pytest.raises(RuntimeError):
        asyncio.run(media.ensure_playback_copy(session, duration_seconds=10))
    assert len(runner.encodes) == 3


@pytest.mark.parametrize(
    ("detail", "message"),
    [
        ("Video codec (ffprobe) failed with exit code 1.\nx.mp4: Invalid data; MOOV ATOM NOT FOUND", INCOMPLETE_RECORDING_MESSAGE),
        ("something else", UNREADABLE_MESSAGE),
    ],
)
def test_an_unreadable_file_fails_the_record_with_a_plain_reason(tmp_path: Path, detail: str, message: str) -> None:
    runner = FakeRunner(format_name="mp4", video="h264", audio="aac")
    media, session = make(tmp_path, runner)
    original_run = runner.run

    async def run(binary: str, args: list[str], label: str, **kw: Any) -> Any:
        if "ffprobe" in label:
            runner.labels.append(label)
            raise RuntimeError(detail)
        return await original_run(binary, args, label, **kw)

    runner.run = run  # type: ignore[method-assign]
    outcome = asyncio.run(prepare_session_media(media, session, apply))
    record = session["files"]["video"]["media"]
    assert outcome is MediaPreparationOutcome.FAILED
    assert record["status"] == MediaPreparationStatus.FAILED and record["error"] == message
    assert record["stage"] is None and record["progress"] is None
    assert not runner.encodes and not any("Poster" in label for label in runner.labels)
    assert "playback" not in session["files"]["video"] and "poster" not in session["files"]["video"]


def test_describe_unreadable_is_case_insensitive() -> None:
    assert describe_unreadable("Moov Atom Not Found") == INCOMPLETE_RECORDING_MESSAGE
    assert describe_unreadable("") == UNREADABLE_MESSAGE


# --- real ffmpeg: what the ladder writes is what a browser plays ----------------


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)


def _source(directory: Path, name: str, video_codec: str, audio_codec: str, *extra: str) -> Path:
    out = directory / name
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=3",
        "-f", "lavfi", "-i", "sine=duration=3",
        "-c:v", video_codec, "-pix_fmt", "yuv420p", "-c:a", audio_codec, *extra, str(out),
    )
    return out


def _real_media(tmp_path: Path) -> MediaPipeline:
    settings = Settings(
        root_dir=tmp_path, backend_root=tmp_path, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
        media_progress_write_interval_seconds=0.0,
    )
    return MediaPipeline(settings, CommandRunner(cwd=tmp_path), events=None, auth=None, gpu=ResourceLease.unbounded())  # type: ignore[arg-type]


def _session(source: Path) -> dict[str, Any]:
    return {"id": "s1", "files": {"video": {"absolutePath": str(source), "media": {"status": "queued"}}}}


def _prepared_copy(tmp_path: Path, source: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    media = _real_media(tmp_path)
    session = _session(source)
    asyncio.run(prepare_session_media(media, session, apply))
    copy = Path(session["files"]["video"]["playback"]["absolutePath"])
    probe = asyncio.run(media.probe_video_stream(copy))
    return session, probe, {"plan": plan_playback(probe)}


@needs_ffmpeg
def test_real_avi_becomes_a_playable_mp4_by_remux(tmp_path: Path) -> None:
    session, probe, plan = _prepared_copy(tmp_path, _source(tmp_path, "in.avi", "libx264", "libmp3lame"))
    assert session["files"]["video"]["media"]["plan"] == PlaybackStep.REMUX
    assert probe["container"] == "mp4" and probe["codec"] == "h264"
    assert plan["plan"].step is PlaybackStep.DIRECT
    assert abs(probe["durationSeconds"] - 3.0) < 0.2


@needs_ffmpeg
def test_real_g711_audio_gets_aac_and_the_video_is_kept(tmp_path: Path) -> None:
    # ffmpeg's MP4 muxer refuses G.711, so the ISO-BMFF source that holds it is a MOV.
    session, probe, plan = _prepared_copy(tmp_path, _source(tmp_path, "in.mov", "libx264", "pcm_mulaw"))
    assert session["files"]["video"]["media"]["plan"] == PlaybackStep.AUDIO
    assert probe["audioCodec"] == "aac" and probe["codec"] == "h264"
    assert plan["plan"].step is PlaybackStep.DIRECT


@needs_ffmpeg
def test_real_hevc_mp4_is_transcoded_to_h264(tmp_path: Path) -> None:
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    if "libx265" not in encoders:
        pytest.skip("libx265 not available")
    session, probe, plan = _prepared_copy(tmp_path, _source(tmp_path, "in.mp4", "libx265", "aac"))
    assert session["files"]["video"]["media"]["plan"] == PlaybackStep.TRANSCODE
    assert probe["codec"] == "h264" and plan["plan"].step is PlaybackStep.DIRECT


@needs_ffmpeg
def test_real_truncated_mp4_is_reported_as_an_incomplete_recording(tmp_path: Path) -> None:
    whole = _source(tmp_path, "whole.mp4", "libx264", "aac")
    cut = tmp_path / "cut.mp4"
    cut.write_bytes(whole.read_bytes()[:4096])
    media = _real_media(tmp_path)
    session = _session(cut)
    outcome = asyncio.run(prepare_session_media(media, session, apply))
    record = session["files"]["video"]["media"]
    assert outcome is MediaPreparationOutcome.FAILED
    assert record["status"] == MediaPreparationStatus.FAILED and record["error"] == INCOMPLETE_RECORDING_MESSAGE
