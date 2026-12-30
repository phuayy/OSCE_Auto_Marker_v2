"""Joining recordings with real ffmpeg: the parts are tiny lavfi clips, the
joined file is probed to see what the join really wrote."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from app.core.config import Settings
from app.core.exceptions import AppError, is_retryable_failure
from app.core.process import CommandRunner
from app.core.resources import ResourceLease
from app.domain.enums import PlaybackEncoder, StitchMethod
from app.pipeline.media import COPY_JOIN_FAILED_REASON, JOIN_FAILED_MESSAGE, MediaPipeline
from tests.test_copy_audio_timeline import chirp_hz, tone_at, write_camera_ps

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg/ffprobe not installed"
)
pytestmark = needs_ffmpeg

SECONDS = 3


def ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", *args], check=True)


def make_part(path: Path, *, size: str = "320x240", rate: int = 25, codec: str = "libx264", audio: bool = True,
              seconds: int = SECONDS, extra: tuple[str, ...] = (), preset: str = "ultrafast") -> Path:
    inputs = ["-f", "lavfi", "-i", f"testsrc=size={size}:rate={rate}:duration={seconds}"]
    if audio:
        inputs += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={seconds}:sample_rate=48000"]
    codecs = ["-c:v", codec, *(["-preset", preset] if codec == "libx264" else []), "-pix_fmt", "yuv420p"]
    ffmpeg(*inputs, *codecs, *(["-c:a", "aac"] if audio else []), *extra, str(path))
    return path


def make_pipeline(tmp_path: Path, **settings_overrides: Any) -> MediaPipeline:
    settings = Settings(root_dir=tmp_path, backend_root=tmp_path, ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
                        playback_encoder="libx264", **settings_overrides)
    return MediaPipeline(settings, CommandRunner(cwd=tmp_path), events=None, auth=None, gpu=ResourceLease.unbounded())  # type: ignore[arg-type]


def probe(path: Path) -> dict[str, Any]:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                         check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def join(tmp_path: Path, parts: list[Path], **kwargs: Any):
    media = make_pipeline(tmp_path)
    facts = [asyncio.run(media.probe_part_facts(part)) for part in parts]
    out = tmp_path / "out"
    return asyncio.run(media.join_recordings(parts, facts, out, **kwargs)), media


def kinds(document: dict[str, Any]) -> list[str]:
    return [stream["codec_type"] for stream in document["streams"]]


def split_parts(tmp_path: Path, count: int = 3) -> list[Path]:
    """One recording cut into parts by ffmpeg, so they share one header."""
    whole = make_part(tmp_path / "whole.mp4", seconds=count * SECONDS, extra=("-g", "25"))
    ffmpeg("-i", str(whole), "-c", "copy", "-f", "segment", "-segment_time", str(SECONDS), "-reset_timestamps", "1",
           str(tmp_path / "seg%d.mp4"))
    return [tmp_path / f"seg{n}.mp4" for n in range(count)]


def test_identical_split_parts_are_copied_to_the_exact_length(tmp_path: Path) -> None:
    parts = split_parts(tmp_path)
    progress: list[float] = []

    async def on_progress(fraction: float) -> None:
        progress.append(fraction)

    joined, _ = join(tmp_path, parts, on_progress=on_progress)
    assert joined.method is StitchMethod.COPY and joined.reasons == ()
    assert joined.path.name == "joined.mp4"
    document = probe(joined.path)
    assert sorted(kinds(document)) == ["audio", "video"]
    expected = sum(float(probe(p)["format"]["duration"]) for p in parts)
    assert abs(float(document["format"]["duration"]) - expected) < 0.2
    assert all(0.0 <= fraction <= 0.99 for fraction in progress)
    assert not list(joined.path.parent.glob(".*"))  # no list file or partial left behind


def test_copy_keeps_the_first_parts_extension_for_mpegts(tmp_path: Path) -> None:
    whole = make_part(tmp_path / "whole.mp4", seconds=2 * SECONDS, extra=("-g", "25"))
    parts = []
    for number in range(2):
        part = tmp_path / f"p{number}.ts"
        ffmpeg("-ss", str(number * SECONDS), "-t", str(SECONDS), "-i", str(whole), "-c", "copy", "-f", "mpegts", str(part))
        parts.append(part)
    joined, _ = join(tmp_path, parts)
    assert joined.method is StitchMethod.COPY and joined.path.name == "joined.ts"
    assert abs(float(probe(joined.path)["format"]["duration"]) - 2 * SECONDS) < 0.6


def test_separately_encoded_lookalikes_are_reencoded(tmp_path: Path) -> None:
    # Same size, codec, rate and profile name: only the codec headers differ.
    a = make_part(tmp_path / "a.mp4")
    b = make_part(tmp_path / "b.mp4", preset="medium")
    joined, _ = join(tmp_path, [a, b])
    assert joined.method is StitchMethod.REENCODE
    assert joined.reasons and "Part 2 (b.mp4)" in joined.reasons[0]
    assert abs(float(probe(joined.path)["format"]["duration"]) - 2 * SECONDS) < 0.3


def test_size_and_rate_differences_become_one_frame_and_one_rate(tmp_path: Path) -> None:
    a = make_part(tmp_path / "a.mp4", size="320x240", rate=25)
    b = make_part(tmp_path / "b.mp4", size="640x360", rate=30)
    joined, _ = join(tmp_path, [a, b])
    assert joined.method is StitchMethod.REENCODE
    assert "Part 2 (b.mp4) is 640×360; part 1 is 320×240." in joined.reasons
    video = next(s for s in probe(joined.path)["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (640, 360) and video["r_frame_rate"] == "30/1"
    assert abs(float(probe(joined.path)["format"]["duration"]) - 2 * SECONDS) < 0.3


def test_a_different_codec_and_container_are_reencoded(tmp_path: Path) -> None:
    a = make_part(tmp_path / "a.mp4")
    b = tmp_path / "b.mkv"
    ffmpeg("-f", "lavfi", "-i", f"testsrc=size=320x240:rate=25:duration={SECONDS}", "-f", "lavfi", "-i",
           f"sine=duration={SECONDS}:sample_rate=48000", "-c:v", "mpeg4", "-c:a", "aac", str(b))
    joined, _ = join(tmp_path, [a, b])
    assert joined.method is StitchMethod.REENCODE
    assert any("mpeg4" in reason for reason in joined.reasons)
    assert any("matroska" in reason for reason in joined.reasons)


def test_a_rotated_part_comes_out_upright_in_the_target_frame(tmp_path: Path) -> None:
    a = make_part(tmp_path / "a.mp4", size="320x240")
    b = make_part(tmp_path / "b.mp4", size="320x240")
    # -display_rotation on the input writes a display matrix into the remux.
    rotated = tmp_path / "rot.mp4"
    ffmpeg("-display_rotation", "90", "-i", str(b), "-c", "copy", str(rotated))
    joined, _ = join(tmp_path, [a, rotated])
    assert joined.method is StitchMethod.REENCODE
    assert any("rotated" in reason for reason in joined.reasons)
    video = next(s for s in probe(joined.path)["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (320, 240)  # equal areas: the first part's frame
    assert not video.get("side_data_list")


def test_a_silent_part_among_parts_with_sound_gets_silence(tmp_path: Path) -> None:
    a = make_part(tmp_path / "a.mp4")
    b = make_part(tmp_path / "b.mp4", audio=False)
    joined, _ = join(tmp_path, [a, b])
    assert joined.method is StitchMethod.REENCODE and "Part 2 (b.mp4) has no sound; part 1 does." in joined.reasons
    document = probe(joined.path)
    audio = next(s for s in document["streams"] if s["codec_type"] == "audio")
    assert abs(float(audio["duration"]) - 2 * SECONDS) < 0.3


def test_all_silent_parts_join_without_an_audio_track_by_both_methods(tmp_path: Path) -> None:
    whole = make_part(tmp_path / "whole.mp4", audio=False, seconds=2 * SECONDS, extra=("-g", "25"))
    ffmpeg("-i", str(whole), "-c", "copy", "-f", "segment", "-segment_time", str(SECONDS), "-reset_timestamps", "1",
           str(tmp_path / "s%d.mp4"))
    copied, _ = join(tmp_path, [tmp_path / "s0.mp4", tmp_path / "s1.mp4"])
    assert copied.method is StitchMethod.COPY and kinds(probe(copied.path)) == ["video"]
    other = make_part(tmp_path / "o.mp4", audio=False, size="640x360")
    mixed, _ = join(tmp_path, [tmp_path / "s0.mp4", other])
    assert mixed.method is StitchMethod.REENCODE and kinds(probe(mixed.path)) == ["video"]


def test_an_unreadable_part_is_a_422_naming_the_file(tmp_path: Path) -> None:
    broken = tmp_path / "broken.mp4"
    broken.write_bytes(b"not a video")
    with pytest.raises(AppError) as error:
        asyncio.run(make_pipeline(tmp_path).probe_part_facts(broken))
    assert error.value.status_code == 422 and "broken.mp4" in error.value.message


def test_a_copy_that_fails_verification_falls_back_to_reencoding(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    parts = split_parts(tmp_path, 2)
    real = MediaPipeline._verify_joined_length
    calls: list[int] = []

    async def fail_first(self: MediaPipeline, expected: float, count: int, path: Path) -> None:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("simulated short copy")
        await real(self, expected, count, path)

    monkeypatch.setattr(MediaPipeline, "_verify_joined_length", fail_first)
    joined, _ = join(tmp_path, parts)
    assert joined.method is StitchMethod.REENCODE and joined.reasons == (COPY_JOIN_FAILED_REASON,)
    assert abs(float(probe(joined.path)["format"]["duration"]) - 2 * SECONDS) < 0.3


def test_a_failed_reencode_is_a_plain_non_retryable_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    a = make_part(tmp_path / "a.mp4")
    b = make_part(tmp_path / "b.mp4", size="640x360")

    async def always_fail(self: MediaPipeline, *args: Any) -> None:
        raise RuntimeError("simulated")

    monkeypatch.setattr(MediaPipeline, "_verify_joined_length", always_fail)
    with pytest.raises(AppError) as error:
        join(tmp_path, [a, b])
    assert error.value.message == JOIN_FAILED_MESSAGE and error.value.status_code == 422
    assert not is_retryable_failure(error.value)
    assert not list((tmp_path / "out").glob("joined*"))


def test_a_quote_in_a_part_path_still_joins_by_copy(tmp_path: Path) -> None:
    parts = split_parts(tmp_path, 2)
    quoted = tmp_path / "it's one.mp4"
    parts[0].rename(quoted)
    joined, _ = join(tmp_path, [quoted, parts[1]])
    assert joined.method is StitchMethod.COPY


@needs_ffmpeg
def test_an_unreadable_part_is_named_as_the_person_named_it(tmp_path: Path) -> None:
    broken = tmp_path / "joined-safe-name.mp4"
    broken.write_bytes(b"not a video")
    with pytest.raises(AppError) as failure:
        asyncio.run(make_pipeline(tmp_path).probe_part_facts(broken, name="GX020123.MP4"))
    assert failure.value.message.startswith("GX020123.MP4:")


def test_a_gpu_encoder_that_fails_is_retried_with_libx264(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """NVENC refuses frames past its size limit (and fails on a bad driver);
    that costs an attempt, as in the browser-copy ladder, not the join."""
    a = make_part(tmp_path / "a.mp4")
    b = make_part(tmp_path / "b.mp4", size="640x360")
    media = make_pipeline(tmp_path)
    tried: list[str] = []
    original = MediaPipeline._join_by_reencode

    async def nvenc_then_real(self: MediaPipeline, parts, facts, output_dir, plan, encoder, *rest):
        tried.append(str(encoder))
        if encoder is PlaybackEncoder.H264_NVENC:
            raise RuntimeError("simulated: frame dimension exceeds the encoder's limit")
        return await original(self, parts, facts, output_dir, plan, encoder, *rest)

    async def resolve() -> PlaybackEncoder:
        return PlaybackEncoder.H264_NVENC

    monkeypatch.setattr(MediaPipeline, "_join_by_reencode", nvenc_then_real)
    monkeypatch.setattr(media.encoders, "resolve", resolve)
    facts = [asyncio.run(media.probe_part_facts(part)) for part in (a, b)]
    joined = asyncio.run(media.join_recordings([a, b], facts, tmp_path / "out"))

    assert tried == [PlaybackEncoder.H264_NVENC, PlaybackEncoder.LIBX264]
    assert joined.method is StitchMethod.REENCODE and joined.path.is_file()


def test_a_reencode_is_bounded_by_the_playback_height(tmp_path: Path) -> None:
    a = make_part(tmp_path / "a.mp4", size="320x240")
    b = make_part(tmp_path / "b.mp4", size="1280x720")
    media = make_pipeline(tmp_path, playback_copy_max_height=360)
    facts = [asyncio.run(media.probe_part_facts(part)) for part in (a, b)]
    joined = asyncio.run(media.join_recordings([a, b], facts, tmp_path / "out"))
    video = next(s for s in probe(joined.path)["streams"] if s["codec_type"] == "video")
    assert (video["width"], video["height"]) == (640, 360)


# --- a camera's MPEG program streams ---------------------------------------


def camera_parts(tmp_path: Path, seconds: int, **first_part: Any) -> list[Path]:
    """Two recordings off one camera, each with its sound stamped 46 s late."""
    parts = []
    for number, options in enumerate((first_part, {}), start=1):
        folder = tmp_path / f"camera{number}"
        folder.mkdir()
        parts.append(write_camera_ps(folder, seconds, audio_ahead=46.0, **options))
    return parts


def video_packets(path: Path) -> list[tuple[float, int]]:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "packet=pts_time,size",
                          "-of", "csv=p=0", str(path)], check=True, capture_output=True, text=True).stdout
    return [(float(line.split(",")[0]), int(line.split(",")[1])) for line in out.split()]


def test_a_cameras_program_streams_are_joined_without_re_encoding_the_picture(tmp_path: Path) -> None:
    parts = camera_parts(tmp_path, 30)
    progress: list[float] = []

    async def on_progress(fraction: float) -> None:
        progress.append(fraction)

    joined, _ = join(tmp_path, parts, on_progress=on_progress)
    assert joined.method is StitchMethod.COPY and joined.reasons == () and joined.path.name == "joined.mp4"
    assert [path.name for path in joined.path.parent.iterdir()] == ["joined.mp4"]
    times = [time for time, _ in video_packets(joined.path)]
    assert len(times) == 2 * 30 * 25
    assert max(b - a for a, b in zip(times, times[1:])) < 0.1  # no frozen picture at the join
    for moment in (5, 25, 35, 55):
        assert tone_at(joined.path, moment) == pytest.approx(chirp_hz(moment % 30), rel=0.03)
    assert progress == sorted(progress) and progress[-1] > 0.9


def test_sound_missing_from_one_part_does_not_shift_the_next(tmp_path: Path) -> None:
    """Judged in the sound extracted for bells and transcription as well: that
    drops a hole in the joined track, though a player does not."""
    joined, media = join(tmp_path, camera_parts(tmp_path, 30, audio_gap=(10, 20)))
    assert joined.method is StitchMethod.COPY
    extracted = asyncio.run(media.create_bell_detection_wav(joined.path, 16000))
    for path in (joined.path, extracted):
        for moment in (35, 55):
            assert tone_at(path, moment) == pytest.approx(chirp_hz(moment - 30), rel=0.03)


def test_extracted_sound_does_not_drift_over_many_joins(tmp_path: Path) -> None:
    source = write_camera_ps(tmp_path, 6, audio_ahead=46.0)
    joined, media = join(tmp_path, [source] * 12)
    assert joined.method is StitchMethod.COPY
    extracted = asyncio.run(media.create_bell_detection_wav(joined.path, 16000))
    assert abs(float(probe(extracted)["format"]["duration"]) - 72) < 0.1


def test_program_streams_whose_sound_is_a_few_seconds_off_keep_the_recorded_starts(tmp_path: Path) -> None:
    parts = []
    for number in (1, 2):
        folder = tmp_path / f"camera{number}"
        folder.mkdir()
        parts.append(write_camera_ps(folder, 20, audio_ahead=3.0))
    joined, media = join(tmp_path, parts)
    recorded = asyncio.run(media.probe_part_facts(parts[0])).duration_seconds
    second_part_starts = video_packets(joined.path)[20 * 25][0]
    assert second_part_starts == pytest.approx(recorded, abs=0.1)


def test_transport_streams_whose_picture_starts_late_are_still_copied(tmp_path: Path) -> None:
    whole = make_part(tmp_path / "whole.mp4", seconds=10, extra=("-g", "25"))
    part = tmp_path / "late.ts"
    ffmpeg("-i", str(whole), "-itsoffset", "1.5", "-i", str(whole), "-map", "1:v", "-map", "0:a", "-t", "10",
           "-c", "copy", "-f", "mpegts", str(part))
    joined, _ = join(tmp_path, [part, part])
    assert joined.method is StitchMethod.COPY and joined.path.name == "joined.ts"


def test_transport_streams_with_sound_on_a_second_clock_do_not_freeze_at_the_join(tmp_path: Path) -> None:
    whole = make_part(tmp_path / "whole.mp4", seconds=10, extra=("-g", "25", "-bf", "0"))
    part = tmp_path / "skewed.ts"
    ffmpeg("-i", str(whole), "-c", "copy", "-bsf:a", "setts=ts=TS+46/TB", "-max_interleave_delta", "1",
           "-f", "mpegts", str(part))
    joined, _ = join(tmp_path, [part, part])
    assert joined.method is StitchMethod.COPY
    times = [time for time, _ in video_packets(joined.path)]
    # 46 s without the rewrap; ffmpeg leaves a fraction of a second.
    assert len(times) == 2 * 10 * 25 and max(b - a for a, b in zip(times, times[1:])) < 1


def test_a_program_stream_with_frames_out_of_order_is_re_encoded(tmp_path: Path) -> None:
    """Such a file need not time every frame, and copying it would stutter."""
    part = tmp_path / "b.mpg"
    ffmpeg("-f", "lavfi", "-i", f"testsrc=size=320x240:rate=25:duration={SECONDS}", "-c:v", "libx264", "-bf", "3",
           "-pix_fmt", "yuv420p", "-f", "vob", str(part))
    joined, _ = join(tmp_path, [part, part])
    assert joined.method is StitchMethod.REENCODE
    times = sorted(time for time, _ in video_packets(joined.path))
    assert max(b - a for a, b in zip(times, times[1:])) < 0.06


def test_program_streams_that_cannot_be_rewrapped_are_re_encoded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def fail(*_: Any) -> None:
        raise RuntimeError("simulated")

    monkeypatch.setattr(MediaPipeline, "_verify_copy_audio", fail)
    joined, _ = join(tmp_path, camera_parts(tmp_path, 30))
    assert joined.method is StitchMethod.REENCODE and joined.reasons == (COPY_JOIN_FAILED_REASON,)
    assert abs(float(probe(joined.path)["format"]["duration"]) - 60) < 0.5
    assert [path.name for path in joined.path.parent.iterdir()] == ["joined.mp4"]


def test_silent_program_streams_join_without_an_audio_track(tmp_path: Path) -> None:
    parts = [tmp_path / "a.mpg", tmp_path / "b.mpg"]
    for path in parts:
        ffmpeg("-f", "lavfi", "-i", f"testsrc=size=320x240:rate=25:duration={SECONDS}", "-c:v", "libx264", "-bf", "0",
               "-pix_fmt", "yuv420p", "-f", "vob", str(path))
    joined, _ = join(tmp_path, parts)
    assert joined.method is StitchMethod.COPY and kinds(probe(joined.path)) == ["video"]
    assert abs(float(probe(joined.path)["format"]["duration"]) - 2 * SECONDS) < 0.3


@pytest.mark.parametrize("rates", [(48000, 44100), (16000, 48000)])
@pytest.mark.parametrize("suffix", ["mp4", "mkv", "ts"])
def test_parts_recorded_at_different_sound_rates_are_heard_in_full(
    tmp_path: Path, suffix: str, rates: tuple[int, int]
) -> None:
    """Copied under the first part's header, the second part's sound is decoded
    wrongly. The length check cannot see that: the picture is as long as it
    should be."""
    parts = [make_part(tmp_path / f"{rate}.{suffix}", extra=("-ar", str(rate))) for rate in rates]
    joined, _ = join(tmp_path, parts)
    heard = tmp_path / "heard.wav"
    ffmpeg("-i", str(joined.path), "-vn", str(heard))

    assert float(probe(heard)["format"]["duration"]) == pytest.approx(2 * SECONDS, abs=0.2)
    for at in (1, SECONDS + 1, SECONDS + 2):
        assert tone_at(heard, at) == pytest.approx(440, abs=5)
    assert f"{rates[1]} Hz" in joined.reasons[0] and f"{rates[0]} Hz" in joined.reasons[0]
