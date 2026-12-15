"""A browser copy's audio must span the source's, and an MP3 with no audio in
it is refused rather than handed to transcription.

A camera's MPEG-PS file (HEVC with 8 kHz mu-law) came out of the copy's AAC
encode with every sample present and timestamps about five times too close
together. Clips are stream-copied from that copy, so every clip past the first
fifth of the recording had one audio packet, its MP3 was a bare header, and the
transcription step failed with "Could not seek to 1026" on every retry.
"""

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
from app.core.exceptions import AppError, is_retryable_failure
from app.core.process import CommandRunner
from app.core.resources import ResourceLease
from app.pipeline.media import NO_AUDIO_MESSAGE, SAMPLE_TIMED_AUDIO_FILTER, CopyAudioTimelineError, MediaPipeline

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg/ffprobe not installed"
)

SOURCE_AUDIO = 6088.52
SQUASHED = 1218.0


class TimelineRunner:
    """ffprobe answers for a source and its copy; each copy attempt's audio
    lasts the next duration in ``copy_audio`` (the last one repeats)."""

    def __init__(self, *, video: str = "hevc", audio: str = "pcm_mulaw", format_name: str = "mpeg",
                 copy_audio: list[float | None]) -> None:
        self.video, self.audio, self.format_name = video, audio, format_name
        self.copy_audio = list(copy_audio)
        self.encodes: list[list[str]] = []
        self.labels: list[str] = []
        self.audio_of: dict[str, float | None] = {}

    async def run(self, binary: str, args: list[str], label: str, **_: Any) -> Any:
        self.labels.append(label)
        target = args[-1]
        if label == "Stream durations (ffprobe)":
            if target.endswith("-playback.mp4") or ".partial" in target:
                seconds = self.audio_of.get(target)
                stream = {"codec_type": "audio"} | ({} if seconds is None else {"duration": str(seconds)})
            else:
                stream = {"codec_type": "audio", "duration": str(SOURCE_AUDIO)}
            return SimpleNamespace(stdout=json.dumps({"streams": [{"codec_type": "video"}, stream]}))
        if "ffprobe" in label:
            streams = [{"codec_type": "video", "codec_name": self.video, "pix_fmt": "yuv420p"},
                       {"codec_type": "audio", "codec_name": self.audio}]
            return SimpleNamespace(stdout=json.dumps({"streams": streams, "format": {"duration": "6134", "format_name": self.format_name}}))
        if "playback copy" in label:
            self.encodes.append(list(args))
            seconds = self.copy_audio[0] if len(self.copy_audio) == 1 else self.copy_audio.pop(0)
            self.audio_of[target] = seconds
        Path(target).write_bytes(b"out")
        return SimpleNamespace(stdout="")


def make(tmp_path: Path, runner: Any, suffix: str = ".mp4") -> tuple[MediaPipeline, dict[str, Any]]:
    settings = Settings(root_dir=tmp_path, backend_root=tmp_path, media_progress_write_interval_seconds=0.0, playback_encoder="libx264")
    media = MediaPipeline(settings, runner, events=None, auth=None, gpu=ResourceLease.unbounded())  # type: ignore[arg-type]
    video = tmp_path / f"source{suffix}"
    video.write_bytes(b"source")
    return media, {"id": "s1", "files": {"video": {"absolutePath": str(video)}}}


def audio_filter(args: list[str]) -> str | None:
    return args[args.index("-af") + 1] if "-af" in args else None


def test_a_copy_with_squashed_audio_is_redone_with_sample_timed_audio(tmp_path: Path) -> None:
    runner = TimelineRunner(copy_audio=[SQUASHED, SOURCE_AUDIO])
    media, session = make(tmp_path, runner)
    assert asyncio.run(media.ensure_playback_copy(session)) is not None
    first, second = runner.encodes
    assert audio_filter(first) is None
    assert audio_filter(second) == SAMPLE_TIMED_AUDIO_FILTER
    assert second[second.index("-c:v") + 1] == "libx264"  # the same rung, not a cheaper one
    assert "Browser playback copy with sample-timed audio (ffmpeg)" in runner.labels


def test_a_healthy_copy_is_published_without_a_second_encode(tmp_path: Path) -> None:
    runner = TimelineRunner(copy_audio=[SOURCE_AUDIO - 0.2])
    media, session = make(tmp_path, runner)
    asyncio.run(media.ensure_playback_copy(session))
    assert len(runner.encodes) == 1


def test_a_rewrap_with_broken_audio_retries_by_re_encoding_the_audio(tmp_path: Path) -> None:
    runner = TimelineRunner(video="h264", audio="aac", format_name="avi", copy_audio=[SQUASHED, SOURCE_AUDIO])
    media, session = make(tmp_path, runner, ".avi")
    asyncio.run(media.ensure_playback_copy(session))
    remux, retry = runner.encodes
    assert remux[remux.index("-c") + 1] == "copy"
    assert retry[retry.index("-c:v") + 1] == "copy" and retry[retry.index("-c:a") + 1] == "aac"
    assert audio_filter(retry) == SAMPLE_TIMED_AUDIO_FILTER


def test_a_copy_that_never_gets_its_audio_right_is_never_published(tmp_path: Path) -> None:
    runner = TimelineRunner(copy_audio=[SQUASHED])
    media, session = make(tmp_path, runner)
    with pytest.raises(CopyAudioTimelineError):
        asyncio.run(media.ensure_playback_copy(session))
    # transcode, its sample-timed retry, conservative, its sample-timed retry
    assert [audio_filter(args) for args in runner.encodes] == [None, SAMPLE_TIMED_AUDIO_FILTER] * 2
    assert not list((tmp_path / "storage").rglob("*-playback.mp4"))


def test_a_copy_already_on_disk_with_squashed_audio_is_made_again(tmp_path: Path) -> None:
    runner = TimelineRunner(copy_audio=[SOURCE_AUDIO])
    media, session = make(tmp_path, runner)
    existing = media.settings.paths.output_playback_dir / "s1" / "s1-playback.mp4"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old copy")
    runner.audio_of[str(existing)] = SQUASHED
    asyncio.run(media.ensure_playback_copy(session))
    assert len(runner.encodes) == 1 and existing.read_bytes() == b"out"


def test_a_good_copy_on_disk_is_reused_and_checked_once(tmp_path: Path) -> None:
    runner = TimelineRunner(copy_audio=[SOURCE_AUDIO])
    media, session = make(tmp_path, runner)
    existing = media.settings.paths.output_playback_dir / "s1" / "s1-playback.mp4"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old copy")
    runner.audio_of[str(existing)] = SOURCE_AUDIO
    asyncio.run(media.ensure_playback_copy(session))
    asyncio.run(media.ensure_playback_copy(session))
    assert runner.encodes == [] and existing.read_bytes() == b"old copy"
    assert runner.labels.count("Stream durations (ffprobe)") == 2  # source + copy, once


def test_durations_a_file_does_not_state_are_not_judged(tmp_path: Path) -> None:
    runner = TimelineRunner(copy_audio=[None])
    media, session = make(tmp_path, runner)
    asyncio.run(media.ensure_playback_copy(session))
    assert len(runner.encodes) == 1


# --- real ffmpeg -------------------------------------------------------------


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


def real_media(tmp_path: Path) -> MediaPipeline:
    settings = Settings(root_dir=tmp_path, backend_root=tmp_path, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    settings.paths.ensure_layout()
    return MediaPipeline(settings, CommandRunner(cwd=tmp_path), events=None, auth=None, gpu=ResourceLease.unbounded())  # type: ignore[arg-type]


@needs_ffmpeg
def test_real_squashed_copy_is_caught_and_a_faithful_one_passes(tmp_path: Path) -> None:
    source = tmp_path / "source.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=60",
           "-f", "lavfi", "-i", "sine=frequency=440:duration=60:sample_rate=8000",
           "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "pcm_mulaw", str(source))
    good = tmp_path / "good.mp4"
    ffmpeg("-i", str(source), "-c:v", "copy", "-c:a", "aac", str(good))
    squashed = tmp_path / "squashed.mp4"
    ffmpeg("-i", str(good), "-map", "0", "-c", "copy", "-bsf:a", "setts=ts=TS/5", str(squashed))
    media = real_media(tmp_path)
    assert asyncio.run(media.copy_audio_problem(source, good)) is None
    problem = asyncio.run(media.copy_audio_problem(source, squashed))
    assert problem and "12 s" in problem and "60 s" in problem


@needs_ffmpeg
def test_real_sample_timed_filter_keeps_the_audio_offset_and_length(tmp_path: Path) -> None:
    source = tmp_path / "late_audio.mkv"
    ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=60",
           "-f", "lavfi", "-i", "sine=frequency=440:duration=40:sample_rate=8000",
           "-filter:a", "adelay=20s:all=1,asetpts=PTS", "-c:v", "libx264", "-preset", "ultrafast",
           "-c:a", "pcm_mulaw", str(source))
    out = tmp_path / "out.mp4"
    ffmpeg("-i", str(source), "-c:v", "copy", "-af", SAMPLE_TIMED_AUDIO_FILTER, "-c:a", "aac", str(out))
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                            "stream=start_time,duration", "-of", "json", str(out)],
                           check=True, capture_output=True, text=True)
    (stream,) = json.loads(probe.stdout)["streams"]
    assert abs(float(stream["start_time"]) + float(stream["duration"]) - 60) < 1


@needs_ffmpeg
def test_real_clip_with_no_audio_in_range_is_refused_not_published(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=40",
           "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
           "-c:v", "libx264", "-preset", "ultrafast", "-g", "10", "-c:a", "aac", str(source))
    clip = tmp_path / "clip.mp4"
    ffmpeg("-ss", "20", "-t", "10", "-i", str(source), "-c", "copy", "-map", "0", str(clip))
    media = real_media(tmp_path)
    session = {"id": "s1", "files": {"video": {"absolutePath": str(clip)}}}
    with pytest.raises(AppError) as caught:
        asyncio.run(media.extract_audio_to_mp3(session))
    assert caught.value.message == NO_AUDIO_MESSAGE and caught.value.status_code == 422
    assert not is_retryable_failure(caught.value)
    assert list(media.settings.paths.output_audio_dir.iterdir()) == []


@needs_ffmpeg
def test_real_clip_with_audio_is_extracted(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=10:duration=20",
           "-f", "lavfi", "-i", "sine=frequency=440:duration=20",
           "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", str(source))
    media = real_media(tmp_path)
    info = asyncio.run(media.extract_audio_to_mp3({"id": "s1", "files": {"video": {"absolutePath": str(source)}}}))
    assert Path(info["absolutePath"]).stat().st_size > 10_000


# --- a camera-style MPEG-PS whose video clock flips -------------------------


def _ps_timestamp(prefix: int, ts: int) -> bytes:
    ts &= (1 << 33) - 1
    return bytes([
        (prefix << 4) | (((ts >> 30) & 0x7) << 1) | 1, (ts >> 22) & 0xFF,
        (((ts >> 15) & 0x7F) << 1) | 1, (ts >> 7) & 0xFF, ((ts & 0x7F) << 1) | 1,
    ])


def _ps_pack(scr: int) -> bytes:
    scr &= (1 << 33) - 1
    return bytes([
        0, 0, 1, 0xBA, 0x44 | (((scr >> 30) & 7) << 3) | ((scr >> 28) & 3), (scr >> 20) & 0xFF,
        (((scr >> 15) & 0x1F) << 3) | 0x04 | ((scr >> 13) & 3), (scr >> 5) & 0xFF,
        ((scr & 0x1F) << 3) | 0x04, 0x01, 0x01, 0x89, 0xC3, 0xF8,
    ])


def _ps_map() -> bytes:
    import struct
    import zlib

    entries = bytes([0x1B, 0xE0, 0, 0, 0x91, 0xC0, 0, 0])  # H.264 on 0xE0, mu-law on 0xC0
    body = bytes([0x80, 0x01, 0, 0]) + struct.pack(">H", len(entries)) + entries
    data = b"\x00\x00\x01\xbc" + struct.pack(">H", len(body) + 4) + body
    return data + struct.pack(">I", zlib.crc32(data))


def _ps_pes(stream_id: int, payload: bytes, pts: int) -> bytes:
    import struct

    out = bytearray()
    header = bytes([0x80, 0x80, 5]) + _ps_timestamp(2, pts)
    while payload:
        chunk, payload = payload[:60000], payload[60000:]
        out += b"\x00\x00\x01" + bytes([stream_id]) + struct.pack(">H", len(header) + len(chunk)) + header + chunk
        header = bytes([0x80, 0x00, 0])
    return bytes(out)


def write_camera_ps(tmp_path: Path, seconds: int) -> Path:
    """A Hikvision-style program stream: the IMKH header ffmpeg keys mu-law
    detection on, 25 fps H.264, 40 ms PES packets of 8 kHz mu-law, a large
    wall-clock base, and a video clock that flips 100 s back on every other
    frame. ffmpeg "corrects" each flip by moving the whole file's timestamps,
    audio included, which is what squashed the real camera's audio."""
    raw = tmp_path / "v.h264"
    ffmpeg("-f", "lavfi", "-i", f"testsrc=size=160x120:rate=25:duration={seconds}",
           "-c:v", "libx264", "-preset", "ultrafast", "-bf", "0", "-g", "25", str(raw))
    sound = tmp_path / "a.ul"
    ffmpeg("-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}:sample_rate=8000", "-f", "mulaw", str(sound))
    index = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "packet=size,pos", "-of", "csv=p=0", str(raw)],
                           check=True, capture_output=True, text=True).stdout.split()
    video, audio = raw.read_bytes(), sound.read_bytes()
    base = 40113 * 90000
    out = tmp_path / "1-D02_camera_001.mp4"
    with out.open("wb") as handle:
        handle.write(b"IMKH" + bytes(36))
        for n, line in enumerate(index):
            size, pos = (int(part) for part in line.split(",")[:2])
            vpts = base + n * 3600 - (100 * 90000 if (n // 2) % 2 else 0)
            handle.write(_ps_pack(base + n * 3600 - 3600))
            if n % 25 == 0:
                handle.write(_ps_map())
            handle.write(_ps_pes(0xE0, video[pos:pos + size], vpts))
            chunk = audio[n * 320:(n + 1) * 320]
            if chunk:
                handle.write(_ps_pack(base + n * 3600 - 3600))
                handle.write(_ps_pes(0xC0, chunk, base + n * 3600))
        handle.write(b"\x00\x00\x01\xb9")
    return out


@needs_ffmpeg
def test_real_camera_ps_copy_keeps_all_its_audio(tmp_path: Path) -> None:
    source = write_camera_ps(tmp_path, 40)
    media = real_media(tmp_path)
    session = {"id": "s1", "files": {"video": {"absolutePath": str(source)}}}
    copy = asyncio.run(media.ensure_playback_copy(session))
    assert copy is not None
    assert asyncio.run(media.copy_audio_problem(source, Path(copy["absolutePath"]))) is None
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=duration",
                            "-of", "csv=p=0", copy["absolutePath"]], check=True, capture_output=True, text=True)
    assert abs(float(probe.stdout) - 40) < 1


@needs_ffmpeg
def test_real_camera_ps_is_what_squashes_the_audio_without_the_fix(tmp_path: Path) -> None:
    source = write_camera_ps(tmp_path, 40)
    plain = tmp_path / "plain.mp4"
    ffmpeg("-i", str(source), "-map", "0:v:0", "-map", "0:a?", "-c:v", "libx264", "-preset", "ultrafast",
           "-c:a", "aac", str(plain))
    problem = asyncio.run(real_media(tmp_path).copy_audio_problem(source, plain))
    assert problem is not None and "40 s" in problem
