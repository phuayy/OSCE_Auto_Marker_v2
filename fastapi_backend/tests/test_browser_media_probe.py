"""The real ffprobe's container facts drive the playback plan: an AVI with
browser codecs still needs a rewrap, which the codec-only rule missed."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
from pathlib import Path

import pytest

from app.core.config import Settings
from app.core.process import CommandRunner
from app.core.resources import ResourceLease
from app.domain.browser_media import mime_type, plan_playback
from app.domain.enums import PlaybackStep
from app.pipeline.media import MediaPipeline

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg/ffprobe not installed"
)


def _make(directory: Path, name: str, audio_codec: str) -> Path:
    out = directory / name
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=320x240:rate=25:duration=2",
         "-f", "lavfi", "-i", "sine=duration=2", "-c:v", "libx264", "-pix_fmt", "yuv420p",
         "-c:a", audio_codec, str(out)],
        check=True,
    )
    return out


def _probe(tmp_path: Path, path: Path) -> dict:
    settings = Settings(root_dir=tmp_path, backend_root=tmp_path, ffprobe_bin="ffprobe")
    media = MediaPipeline(settings, CommandRunner(cwd=tmp_path), events=None, auth=None, gpu=ResourceLease.unbounded())  # type: ignore[arg-type]
    return asyncio.run(media.probe_video_stream(path))


@needs_ffmpeg
def test_an_avi_with_browser_codecs_needs_a_rewrap(tmp_path: Path) -> None:
    probe = _probe(tmp_path, _make(tmp_path, "clip.avi", "libmp3lame"))
    assert probe["container"] == "avi"
    assert plan_playback(probe).step is PlaybackStep.REMUX
    assert mime_type(probe) is None


@needs_ffmpeg
def test_an_mp4_plays_as_it_is(tmp_path: Path) -> None:
    probe = _probe(tmp_path, _make(tmp_path, "clip.mp4", "aac"))
    assert probe["container"] == "mp4"
    assert probe["level"] > 0 and probe["profile"]
    assert plan_playback(probe).step is PlaybackStep.DIRECT
    assert mime_type(probe).startswith('video/mp4; codecs="avc1.')
