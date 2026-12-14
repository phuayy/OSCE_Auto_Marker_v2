"""Encoder choice for the browser copy: NVENC when it works, libx264 otherwise,
and HDR sources tone-mapped to SDR."""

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
from app.domain.enums import PlaybackEncoder
from app.pipeline.media import MediaPipeline
from app.pipeline.video_encoders import HDR_TO_SDR_FILTER, EncoderSelector, video_encoder_args

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg/ffprobe not installed"
)

FILTERS_WITH_TONEMAP = """Filters:
  T.. = Timeline support
 ... scale             V->V       Scale the input video size.
 ... tonemap           V->V       Conversion to/from different dynamic ranges.
 ... zscale            V->V       Apply resizing, colorspace and bitdepth conversion.
"""
FILTERS_WITHOUT_ZSCALE = FILTERS_WITH_TONEMAP.replace("zscale", "xscale")


def flag(args: list[str], name: str) -> str:
    return args[args.index(name) + 1]


class ProbeRunner:
    def __init__(self, *, fail: bool = False, filters: str = FILTERS_WITH_TONEMAP) -> None:
        self.fail, self.filters = fail, filters
        self.calls: list[list[str]] = []

    async def run(self, binary: str, args: list[str], label: str, **kwargs: Any) -> Any:
        self.calls.append(list(args))
        await asyncio.sleep(0)
        if "-filters" in args:
            return SimpleNamespace(stdout=self.filters)
        if self.fail:
            raise RuntimeError("Cannot load libcuda.so.1")
        return SimpleNamespace(stdout="")


def selector(runner: Any, encoder: str = "auto") -> EncoderSelector:
    return EncoderSelector(Settings(playback_encoder=encoder), runner)


def test_libx264_args_are_the_established_block() -> None:
    assert video_encoder_args(PlaybackEncoder.LIBX264) == [
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p",
    ]


def test_nvenc_args_make_idr_keyframes_a_clip_cut_can_start_on() -> None:
    args = video_encoder_args(PlaybackEncoder.H264_NVENC)
    assert flag(args, "-c:v") == "h264_nvenc" and flag(args, "-cq") == "26"
    assert flag(args, "-forced-idr") == "1" and flag(args, "-pix_fmt") == "yuv420p"


def test_a_libx264_setting_never_probes() -> None:
    runner = ProbeRunner()
    assert asyncio.run(selector(runner, "libx264").resolve()) is PlaybackEncoder.LIBX264
    assert runner.calls == []


def test_auto_probes_once_for_concurrent_callers_and_caches() -> None:
    runner = ProbeRunner()
    chooser = selector(runner)

    async def go() -> list[PlaybackEncoder]:
        first = await asyncio.gather(*(chooser.resolve() for _ in range(5)))
        return [*first, await chooser.resolve()]

    assert set(asyncio.run(go())) == {PlaybackEncoder.H264_NVENC}
    assert len(runner.calls) == 1 and "h264_nvenc" in runner.calls[0]


@pytest.mark.parametrize("setting", ["auto", "h264_nvenc"])
def test_a_failing_probe_falls_back_to_libx264(setting: str) -> None:
    runner = ProbeRunner(fail=True)
    chooser = selector(runner, setting)
    assert asyncio.run(chooser.resolve()) is PlaybackEncoder.LIBX264
    assert asyncio.run(chooser.resolve()) is PlaybackEncoder.LIBX264
    assert len(runner.calls) == 1


def test_tone_mapping_needs_both_zscale_and_tonemap() -> None:
    assert asyncio.run(selector(ProbeRunner()).tone_mapping_available()) is True
    assert asyncio.run(selector(ProbeRunner(filters=FILTERS_WITHOUT_ZSCALE)).tone_mapping_available()) is False


def test_the_filter_listing_is_read_once() -> None:
    runner = ProbeRunner()
    chooser = selector(runner)

    async def go() -> None:
        await chooser.tone_mapping_available()
        await chooser.tone_mapping_available()

    asyncio.run(go())
    assert len(runner.calls) == 1


class EncodeRunner:
    """Answers ffprobe with a chosen source and records the encodes."""

    def __init__(self, *, codec: str = "hevc", transfer: str = "", fail_first: bool = False, filters: str = FILTERS_WITH_TONEMAP) -> None:
        self.codec, self.transfer, self.fail_first, self.filters = codec, transfer, fail_first, filters
        self.encodes: list[list[str]] = []
        self.labels: list[str] = []

    async def run(self, binary: str, args: list[str], label: str, **_: Any) -> Any:
        if "-filters" in args:
            return SimpleNamespace(stdout=self.filters)
        if "ffprobe" in label:
            video = {"codec_type": "video", "codec_name": self.codec, "pix_fmt": "yuv420p10le"}
            if self.transfer:
                video["color_transfer"] = self.transfer
            streams = [video, {"codec_type": "audio", "codec_name": "aac"}]
            return SimpleNamespace(stdout=json.dumps({"streams": streams, "format": {"duration": "10", "format_name": "mov,mp4,m4a,3gp,3g2,mj2"}}))
        if "playback copy" in label:
            self.labels.append(label)
            self.encodes.append(list(args))
            if self.fail_first and len(self.encodes) == 1:
                raise RuntimeError("nvenc died")
        elif "NVENC" in label:
            return SimpleNamespace(stdout="")
        Path(args[-1]).write_bytes(b"out")
        return SimpleNamespace(stdout="")


def pipeline(tmp_path: Path, runner: Any, encoder: str = "auto") -> tuple[MediaPipeline, dict[str, Any]]:
    settings = Settings(root_dir=tmp_path, backend_root=tmp_path, playback_encoder=encoder)
    media = MediaPipeline(settings, runner, events=None, auth=None, gpu=ResourceLease.unbounded())  # type: ignore[arg-type]
    video = tmp_path / "source.mp4"
    video.write_bytes(b"source")
    return media, {"id": "s1", "files": {"video": {"absolutePath": str(video)}}}


def test_a_transcode_uses_nvenc_then_falls_to_conservative_libx264(tmp_path: Path) -> None:
    runner = EncodeRunner(fail_first=True)
    media, session = pipeline(tmp_path, runner)
    assert asyncio.run(media.ensure_playback_copy(session, duration_seconds=10)) is not None
    first, second = runner.encodes
    assert flag(first, "-c:v") == "h264_nvenc" and flag(first, "-force_key_frames") == "expr:gte(t,n_forced*2)"
    assert flag(second, "-c:v") == "libx264" and "-max_muxing_queue_size" in second
    assert runner.labels == ["Browser playback copy (ffmpeg, h264_nvenc)", "Browser playback copy, conservative (ffmpeg)"]


def test_hdr_sources_are_tone_mapped_before_the_height_cap(tmp_path: Path) -> None:
    runner = EncodeRunner(transfer="arib-std-b67")
    media, session = pipeline(tmp_path, runner, "libx264")
    asyncio.run(media.ensure_playback_copy(session, duration_seconds=10))
    (args,) = runner.encodes
    chain = flag(args, "-vf")
    assert chain.startswith(HDR_TO_SDR_FILTER) and chain.endswith("scale=-2:'min(720,ih)'")


def test_sdr_sources_get_no_tone_mapping(tmp_path: Path) -> None:
    runner = EncodeRunner()
    media, session = pipeline(tmp_path, runner, "libx264")
    asyncio.run(media.ensure_playback_copy(session, duration_seconds=10))
    assert "zscale" not in flag(runner.encodes[0], "-vf")


def test_hdr_without_tone_mapping_filters_is_still_copied(tmp_path: Path) -> None:
    runner = EncodeRunner(transfer="smpte2084", filters=FILTERS_WITHOUT_ZSCALE)
    media, session = pipeline(tmp_path, runner, "libx264")
    assert asyncio.run(media.ensure_playback_copy(session, duration_seconds=10)) is not None
    assert "zscale" not in flag(runner.encodes[0], "-vf")


def test_an_unknown_encoder_setting_warns_and_means_auto() -> None:
    settings = Settings(playback_encoder="bogus")
    assert settings.playback_encoder_choice is PlaybackEncoder.AUTO
    assert any("PLAYBACK_ENCODER" in warning for warning in settings.collect_runtime_warnings())
    assert not any("PLAYBACK_ENCODER" in warning for warning in Settings(playback_encoder="h264_nvenc").collect_runtime_warnings())


@needs_ffmpeg
def test_without_a_gpu_auto_resolves_to_libx264(tmp_path: Path) -> None:
    chooser = EncoderSelector(Settings(root_dir=tmp_path, backend_root=tmp_path, ffmpeg_bin="ffmpeg"), CommandRunner(tmp_path))
    assert asyncio.run(chooser.resolve()) is PlaybackEncoder.LIBX264


def _probe(path: Path) -> dict[str, Any]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name,pix_fmt,color_transfer", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(out)["streams"][0]


@needs_ffmpeg
@pytest.mark.skipif(
    shutil.which("ffmpeg") is None or "libx265" not in subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout,
    reason="libx265 not installed",
)
def test_a_real_hlg_source_becomes_a_direct_sdr_copy(tmp_path: Path) -> None:
    source = tmp_path / "source.mp4"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=25:duration=2", "-c:v", "libx265",
         "-pix_fmt", "yuv420p10le", "-color_trc", "arib-std-b67", "-color_primaries", "bt2020", "-colorspace", "bt2020nc",
         "-tag:v", "hvc1", "-y", str(source)],
        check=True,
    )
    assert _probe(source)["color_transfer"] == "arib-std-b67"
    settings = Settings(root_dir=tmp_path, backend_root=tmp_path, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe")
    media = MediaPipeline(settings, CommandRunner(tmp_path), events=None, auth=None, gpu=ResourceLease.unbounded())  # type: ignore[arg-type]
    session = {"id": "s1", "files": {"video": {"absolutePath": str(source)}}}
    copy = asyncio.run(media.ensure_playback_copy(session, duration_seconds=2))
    assert copy is not None
    produced = settings.paths.output_playback_dir / "s1" / "s1-playback.mp4"
    facts = _probe(produced)
    assert facts["codec_name"] == "h264" and facts["pix_fmt"] == "yuv420p"
    assert facts.get("color_transfer", "") != "arib-std-b67"
    probed = asyncio.run(media.probe_video_stream(produced))
    from app.domain.browser_media import plan_playback
    from app.domain.enums import PlaybackStep
    assert plan_playback(probed).step is PlaybackStep.DIRECT
