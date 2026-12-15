"""The one rule for what a browser plays and which ladder step a file needs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.domain.browser_media import (
    BROWSER_CONTAINERS,
    AudioLength,
    container_family,
    copy_audio_mismatch,
    has_usable_audio,
    mime_type,
    plan_playback,
)
from app.domain.enums import PlaybackStep

REPO_ROOT = Path(__file__).resolve().parents[2]


def probe(container: str, codec: str, audio: str = "", pix: str = "yuv420p", **extra: object) -> dict:
    return {"container": container, "codec": codec, "pixelFormat": pix, "audioCodec": audio, **extra}


@pytest.mark.parametrize(
    ("stream", "step"),
    [
        (probe("avi", "h264", "mp3"), PlaybackStep.REMUX),
        (probe("matroska", "h264", "aac"), PlaybackStep.REMUX),
        (probe("mp4", "h264", "pcm_mulaw"), PlaybackStep.AUDIO),
        (probe("mov", "hevc", "aac"), PlaybackStep.TRANSCODE),
        (probe("webm", "vp9", "opus"), PlaybackStep.DIRECT),
        (probe("mp4", "h264", "aac", pix="yuv420p10le"), PlaybackStep.TRANSCODE),
        (probe("webm", "vp8", "vorbis"), PlaybackStep.DIRECT),
        (probe("matroska", "vp8", "vorbis"), PlaybackStep.TRANSCODE),
        (probe("mp4", "h264"), PlaybackStep.DIRECT),
        (probe("mp4", "h264", "aac"), PlaybackStep.DIRECT),
        (probe("mov", "h264", "aac"), PlaybackStep.DIRECT),
        (probe("matroska", "vp9", "vorbis"), PlaybackStep.AUDIO),
        (probe("", "h264", "aac"), PlaybackStep.REMUX),
    ],
)
def test_plan_playback_picks_the_cheapest_step(stream: dict, step: PlaybackStep) -> None:
    assert plan_playback(stream).step is step


def test_no_video_has_no_plan() -> None:
    assert plan_playback(probe("mp4", "", "aac")) is None


@pytest.mark.parametrize(
    ("transfer", "hdr"), [("smpte2084", True), ("arib-std-b67", True), ("bt709", False), ("", False)]
)
def test_hdr_is_flagged_without_changing_the_step(transfer: str, hdr: bool) -> None:
    plan = plan_playback(probe("mp4", "h264", "aac", colorTransfer=transfer))
    assert plan.hdr is hdr
    assert plan.step is PlaybackStep.DIRECT


@pytest.mark.parametrize(
    ("stream", "copies"),
    [
        (probe("avi", "h264", "mp3"), True),
        (probe("webm", "vp8", "vorbis"), False),
        (probe("mp4", "h264", "pcm_mulaw"), False),
    ],
)
def test_stream_copies_to_mp4(stream: dict, copies: bool) -> None:
    assert plan_playback(stream).stream_copies_to_mp4 is copies


@pytest.mark.parametrize(
    ("format_name", "suffix", "family"),
    [
        ("mov,mp4,m4a,3gp,3g2,mj2", ".mp4", "mp4"),
        ("mov,mp4,m4a,3gp,3g2,mj2", ".mov", "mov"),
        ("matroska,webm", ".mkv", "matroska"),
        ("matroska,webm", ".webm", "webm"),
        ("avi", ".avi", "avi"),
        ("mpegts", ".ts", "mpegts"),
        ("", ".mp4", ""),
    ],
)
def test_container_family(format_name: str, suffix: str, family: str) -> None:
    assert container_family(format_name, suffix) == family


def test_mime_type_names_the_codecs_a_browser_is_asked_about() -> None:
    h264 = probe("mp4", "h264", "aac", profile="High", level=40, audioProfile="LC")
    assert mime_type(h264) == 'video/mp4; codecs="avc1.640028, mp4a.40.2"'
    hevc = probe("mov", "hevc", "aac", pix="yuv420p10le", profile="Main 10", level=153, audioProfile="LC")
    assert mime_type(hevc) == 'video/mp4; codecs="hvc1.2.4.L153.B0, mp4a.40.2"'
    vp9 = probe("webm", "vp9", "opus")
    assert mime_type(vp9) == 'video/webm; codecs="vp09.00.10.08, opus"'
    assert mime_type(probe("mp4", "h264", profile="High", level=40)) == 'video/mp4; codecs="avc1.640028"'
    assert mime_type(probe("avi", "h264", "mp3")) is None
    assert mime_type(probe("matroska", "h264", "aac")) is None


def test_mime_type_distinguishes_aac_profiles_and_unknown_h264_profiles() -> None:
    he = probe("mp4", "h264", "aac", profile="Constrained Baseline", level=30, audioProfile="HE-AAC")
    assert mime_type(he) == 'video/mp4; codecs="avc1.42E01E, mp4a.40.5"'
    unknown = probe("mp4", "h264", "mp3", profile="", level=31)
    assert mime_type(unknown) == 'video/mp4; codecs="avc1.64001F, mp4a.6b"'


def test_the_browser_container_list_is_shared_with_the_ui_fixture() -> None:
    fixture = json.loads((REPO_ROOT / "test/fixtures/browser_containers.json").read_text(encoding="utf-8"))
    assert BROWSER_CONTAINERS == frozenset(fixture["direct"])


def test_mime_type_is_none_when_the_audio_cannot_be_named() -> None:
    # A browser asked about the video alone would say "probably" for a MOV
    # whose G.711 audio it cannot play, and the viewer would get silence.
    assert mime_type(probe("mov", "h264", "pcm_mulaw", profile="High", level=40)) is None


@pytest.mark.parametrize(
    ("stream", "sample_timed"),
    [
        (probe("mpeg", "hevc", "pcm_mulaw"), True),  # the camera's PS
        (probe("mpegts", "h264", "mp2"), True),
        (probe("mpeg", "hevc"), False),  # nothing to time
        (probe("mp4", "h264", "pcm_mulaw"), False),
        (probe("matroska", "hevc", "pcm_alaw"), False),
        (probe("avi", "h264", "mp3"), False),
    ],
)
def test_audio_is_sample_timed_only_where_the_container_clock_jumps(stream: dict, sample_timed: bool) -> None:
    assert plan_playback(stream).sample_timed_audio is sample_timed


@pytest.mark.parametrize(
    ("source", "copy", "broken"),
    [
        (AudioLength(span=6088.5), AudioLength(span=1218.0), True),  # squashed five times
        (AudioLength(span=6088.5), AudioLength(span=6088.6), False),
        (AudioLength(span=6088.5), AudioLength(span=6100.0), False),  # within 5%
        (AudioLength(span=6088.5), AudioLength(span=7000.0), True),  # stretched
        (AudioLength(span=60.0), AudioLength(span=63.0), False),  # within 5 s on a short file
        (AudioLength(span=600.0, samples=570.0), AudioLength(span=570.0), False),  # gap, timed by samples
        (AudioLength(span=600.0, samples=570.0), AudioLength(span=120.0), True),
        (AudioLength(span=600.0), None, True),  # audio dropped
        (None, AudioLength(span=10.0), False),  # the source had none
        (None, None, False),
        (AudioLength(), AudioLength(span=10.0), False),  # source length unknown
        (AudioLength(span=600.0), AudioLength(), False),  # copy length unknown
        (AudioLength(span=0.5), None, False),  # nothing worth keeping
    ],
)
def test_copy_audio_mismatch(source: AudioLength | None, copy: AudioLength | None, broken: bool) -> None:
    assert (copy_audio_mismatch(source, copy) is not None) is broken


@pytest.mark.parametrize(
    ("audio", "usable"),
    [(None, False), (AudioLength(span=0.08), False), (AudioLength(span=1.0), True), (AudioLength(), True)],
)
def test_has_usable_audio(audio: AudioLength | None, usable: bool) -> None:
    assert has_usable_audio(audio) is usable
