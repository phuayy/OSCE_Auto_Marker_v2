"""Joining several recordings of one station into a single video.

Pure: callers hand in what ffprobe said about each part, and this module
decides *how* they can be joined and how the result is judged. It is the only
place that knows the rule, so the media pipeline, the job and the tests cannot
disagree about it.

Two methods exist. A **copy** join writes the parts' streams end to end without
decoding them (seconds of disk time, no quality loss), and is possible only when
every part would decode with the one header the output carries: the output has a
single set of codec parameters (SPS/PPS, the AAC configuration), so two parts
that merely look alike (same size, same profile) but were encoded separately
produce a file whose later parts are garbage. The decisive field is therefore
the *extradata hash*, beside the visible parameters. Anything else is a
**re-encode**: every part is brought to one frame size and rate and encoded
again.

A copy of a camera's MPEG program streams goes through a rewrap of each part
(``StitchPlan.rewrap``): the picture is still copied, the sound is encoded.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.core.exceptions import AppError
from app.domain.browser_media import DISCONTINUOUS_CLOCK_CONTAINERS, container_family, stream_rotation
from app.domain.enums import StitchMethod

# More parts than this is not one station recorded in pieces. The same cap
# bounds the upload form, the schema and the length of the re-encode's filter graph.
MAX_STITCH_PARTS = 20

# Containers the concat demuxer joins by copying; anything else (AVI, a raw
# stream, an unknown family) is re-encoded even when every part matches.
COPY_JOIN_CONTAINERS = frozenset({"mp4", "mov", "matroska", "webm", "mpegts", "mpeg"})

# Of those, the ones always rewrapped part by part before they are joined: the
# picture is copied and the sound timed by its samples. So is any part whose
# streams are on two clocks (``PartFacts.two_clocks``): joined as they are, a
# camera's files leave the picture frozen at every join and the sound late, by
# as much as the clocks disagree (46 s).
REWRAP_JOIN_CONTAINERS = frozenset({"mpeg"})

# Two streams of one part that start further apart than this are stamped on two
# clocks. It is ffmpeg's own limit (``-dts_delta_threshold``): past it ffmpeg
# moves the sound back beside the picture, below it the gap stays in the output.
CLOCK_SKEW_SECONDS = 10.0

# The frame rate of a re-encode is the fastest part's, within what a station
# camera plausibly records; 30 when no part says.
MAX_TARGET_FRAME_RATE = 60.0
DEFAULT_TARGET_FRAME_RATE = 30.0

# How far the joined video's length may be from the parts' sum: a re-encode
# lands within a frame or two, a copy join within a packet. Generous, because
# the failure this catches is gross (a part dropped, a stream cut short).
LENGTH_TOLERANCE_SECONDS = 2.0
LENGTH_TOLERANCE_RATIO = 0.01


@dataclass(frozen=True)
class VideoTrack:
    """The first video stream of a part, as far as joining cares."""

    codec: str
    profile: str
    width: int
    height: int
    pixel_format: str
    frame_rate: str
    rotation: int
    color_transfer: str
    extradata_hash: str

    @property
    def display_size(self) -> tuple[int, int]:
        """The frame as a viewer sees it: a part rotated a quarter turn is
        stored sideways."""
        return (self.height, self.width) if self.rotation in (90, 270) else (self.width, self.height)


@dataclass(frozen=True)
class AudioTrack:
    """The first audio stream of a part."""

    codec: str
    profile: str
    sample_rate: int
    channels: int
    extradata_hash: str


@dataclass(frozen=True)
class PartFacts:
    name: str
    container: str
    video: VideoTrack
    audio: AudioTrack | None
    duration_seconds: float
    # Frames stored out of display order (B-frames).
    reordered_frames: bool = False
    # Its sound is stamped on another clock than its picture.
    two_clocks: bool = False

    def copy_signature(self) -> tuple[Any, ...]:
        """Two parts can be copied into one file exactly when these are equal."""
        return (self.container, self.video, self.audio)


@dataclass(frozen=True)
class ReencodeTarget:
    """The one frame every part of a re-encode is fitted into."""

    width: int
    height: int
    frame_rate: float


@dataclass(frozen=True)
class StitchPlan:
    method: StitchMethod
    # Why a re-encode was needed, in words for the marker; empty for a copy.
    reasons: tuple[str, ...]
    target: ReencodeTarget | None
    # A copy that goes through a rewrap of each part.
    rewrap: bool = False


@dataclass(frozen=True)
class JoinedRecording:
    path: Path
    method: StitchMethod
    reasons: tuple[str, ...]


def _number(value: Any, cast: type[int] | type[float] = int) -> Any:
    try:
        number = cast(float(value))
    except (TypeError, ValueError, OverflowError):
        return cast(0)
    return number if number > 0 else cast(0)


def _extradata_hash(stream: Mapping[str, Any]) -> str:
    return str(stream.get("extradata_hash") or "")


def _on_two_clocks(container: str, video: Mapping[str, Any], audio: Mapping[str, Any] | None) -> bool:
    if audio is None or container not in DISCONTINUOUS_CLOCK_CONTAINERS:
        return False
    starts = [_number(stream.get("start_time"), float) for stream in (video, audio)]
    return abs(starts[0] - starts[1]) > CLOCK_SKEW_SECONDS


def part_facts_from_ffprobe(document: Mapping[str, Any], *, name: str, suffix: str) -> PartFacts:
    """What one ffprobe run (``-show_streams -show_format -show_data_hash
    sha256``) says about a part. A file with no video stream is refused naming
    the part: there is nothing to join it into. So is one that does not say
    how long it is: every later part's start, a silent part's generated sound
    and the check on the joined length all depend on it."""
    streams = [stream for stream in document.get("streams") or [] if isinstance(stream, Mapping)]
    video = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video is None:
        raise AppError(f"{name} has no video, so it cannot be joined with the other recordings.", status_code=422)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    fmt = document.get("format") if isinstance(document.get("format"), Mapping) else {}
    container = container_family(str(fmt.get("format_name") or ""), suffix)
    duration_seconds = _number(fmt.get("duration"), float) or _number(video.get("duration"), float)
    two_clocks = _on_two_clocks(container, video, audio)
    if two_clocks and audio is not None:
        # The file's length spans both clocks; ffmpeg reads the part as long as
        # its longer stream.
        longest = max(_number(stream.get("duration"), float) for stream in (video, audio))
        duration_seconds = longest or duration_seconds
    if duration_seconds <= 0:
        raise AppError(f"{name} does not say how long it is, so it cannot be joined.", status_code=422)
    return PartFacts(
        name=name,
        container=container,
        video=VideoTrack(
            codec=str(video.get("codec_name") or "").lower(),
            profile=str(video.get("profile") or ""),
            width=_number(video.get("width")),
            height=_number(video.get("height")),
            pixel_format=str(video.get("pix_fmt") or "").lower(),
            frame_rate=str(video.get("r_frame_rate") or ""),
            rotation=stream_rotation(video),
            color_transfer=str(video.get("color_transfer") or "").lower(),
            extradata_hash=_extradata_hash(video),
        ),
        audio=None
        if audio is None
        else AudioTrack(
            codec=str(audio.get("codec_name") or "").lower(),
            profile=str(audio.get("profile") or ""),
            sample_rate=_number(audio.get("sample_rate")),
            channels=_number(audio.get("channels")),
            extradata_hash=_extradata_hash(audio),
        ),
        duration_seconds=duration_seconds,
        reordered_frames=_number(video.get("has_b_frames")) > 0,
        two_clocks=two_clocks,
    )


def frame_rate_value(frame_rate: str) -> float:
    """``r_frame_rate`` ("30000/1001", "25/1", "30") as frames per second; 0 when unknown."""
    numerator, _, denominator = str(frame_rate or "").partition("/")
    try:
        rate = float(numerator) / (float(denominator) if denominator else 1.0)
    except (ValueError, ZeroDivisionError):
        return 0.0
    return rate if math.isfinite(rate) and rate > 0 else 0.0


def _rate_label(frame_rate: str) -> str:
    rate = frame_rate_value(frame_rate)
    return f"{rate:.2f}".rstrip("0").rstrip(".") + " fps" if rate else "an unknown rate"


def _size_label(size: tuple[int, int]) -> str:
    return f"{size[0]}×{size[1]}"


def _sound_label(audio: AudioTrack) -> str:
    channels = f"{audio.channels} channel{'' if audio.channels == 1 else 's'}"
    return f"{audio.codec} at {audio.sample_rate} Hz, {channels}"


def _rotation_label(rotation: int) -> str:
    return f"rotated {rotation}°" if rotation else "not rotated"


def _differences(first: PartFacts, part: PartFacts) -> list[str]:
    """How ``part`` differs from the first part, as clauses that finish
    "Part N (name) …", most visible first. Empty when the two copy alike."""
    differences: list[str] = []
    one, other = first.video, part.video
    if part.container != first.container:
        differences.append(f"is a {part.container or 'different'} file; part 1 is {first.container or 'another type'}")
    if other.codec != one.codec:
        differences.append(f"uses {other.codec or 'unknown'} video; part 1 uses {one.codec or 'unknown'}")
    if other.display_size != one.display_size:
        differences.append(f"is {_size_label(other.display_size)}; part 1 is {_size_label(one.display_size)}")
    if other.rotation != one.rotation:
        differences.append(f"is {_rotation_label(other.rotation)}; part 1 is {_rotation_label(one.rotation)}")
    if frame_rate_value(other.frame_rate) != frame_rate_value(one.frame_rate) or (
        not frame_rate_value(one.frame_rate) and other.frame_rate != one.frame_rate
    ):
        differences.append(f"runs at {_rate_label(other.frame_rate)}; part 1 runs at {_rate_label(one.frame_rate)}")
    if (first.audio is None) != (part.audio is None):
        sound = "has no sound; part 1 does" if part.audio is None else "has sound; part 1 has none"
        differences.append(sound)
    elif first.audio and part.audio and (first.audio.codec, first.audio.sample_rate, first.audio.channels) != (
        part.audio.codec,
        part.audio.sample_rate,
        part.audio.channels,
    ):
        differences.append(f"has sound as {_sound_label(part.audio)}; part 1 has {_sound_label(first.audio)}")
    if not differences and part.copy_signature() != first.copy_signature():
        # Profile, pixel format, colour or the codec headers: invisible in a
        # list of numbers, and exactly what makes a stream copy decode wrongly.
        differences.append("was encoded with different settings")
    return differences


def reencode_target(parts: Sequence[PartFacts], *, max_height: int = 0) -> ReencodeTarget:
    """The frame every part is fitted into: the largest display frame by area
    (nothing is cropped, smaller parts are padded), scaled down to
    ``max_height`` when it is taller (0 = no bound; never scaled up), even
    because the encoder needs it, at the fastest part's frame rate."""
    width, height = max((part.video.display_size for part in parts), key=lambda size: size[0] * size[1])
    if 0 < max_height < height:
        width, height = round(width * max_height / height), max_height
    rates = [rate for part in parts if (rate := frame_rate_value(part.video.frame_rate))]
    return ReencodeTarget(
        width=width + width % 2,
        height=height + height % 2,
        frame_rate=min(max(rates), MAX_TARGET_FRAME_RATE) if rates else DEFAULT_TARGET_FRAME_RATE,
    )


def plan_stitch(parts: Sequence[PartFacts], *, max_height: int = 0) -> StitchPlan:
    """Copy when every part decodes with the first part's header and its
    container can be copied; otherwise re-encode, with the reasons in words.

    A set of parts that are all silent is joined like any other (a copy has no
    audio to map, a re-encode writes a video-only file); sound in only some of
    them is a difference, because the output cannot have a track that starts
    halfway through. ``max_height`` bounds a re-encode's frame (see
    ``reencode_target``).
    """
    if len(parts) < 2:
        raise ValueError("Joining needs at least two parts.")
    first = parts[0]
    reasons: list[str] = []
    for number, part in enumerate(parts[1:], start=2):
        reasons.extend(f"Part {number} ({part.name}) {difference}." for difference in _differences(first, part))
    rewrap = first.container in REWRAP_JOIN_CONTAINERS or any(part.two_clocks for part in parts)
    # A program stream need not time every frame, and a frame out of display
    # order cannot be timed without decoding it: copied, the picture stutters.
    untimed = rewrap and any(part.reordered_frames for part in parts)
    if not reasons and (untimed or first.container not in COPY_JOIN_CONTAINERS):
        reasons.append(f"Part 1 ({first.name}) is in a file type that cannot be joined without re-encoding.")
    if not reasons:
        return StitchPlan(StitchMethod.COPY, (), None, rewrap=rewrap)
    return StitchPlan(StitchMethod.REENCODE, tuple(dict.fromkeys(reasons)), reencode_target(parts, max_height=max_height))


def join_offsets(durations: Sequence[float]) -> list[float]:
    """Where each part starts in the joined video."""
    offsets: list[float] = []
    elapsed = 0.0
    for duration in durations:
        offsets.append(elapsed)
        elapsed += duration
    return offsets


def joined_duration_problem(expected_seconds: float, actual_seconds: float, part_count: int) -> str | None:
    """Why a joined video cannot be the parts end to end, or None. Nothing is
    judged when the parts' own lengths were unknown."""
    if expected_seconds <= 0:
        return None
    tolerance = max(LENGTH_TOLERANCE_SECONDS, expected_seconds * LENGTH_TOLERANCE_RATIO)
    if abs(actual_seconds - expected_seconds) <= tolerance:
        return None
    return (
        f"The joined video lasts {actual_seconds:.1f} s, but its {part_count} parts add up to {expected_seconds:.1f} s."
    )


def concat_list_text(paths: Sequence[Path | str]) -> str:
    """An ffconcat script for the concat demuxer. A single quote inside a name
    is written the way ffmpeg documents: close the quote, escape it, reopen."""
    lines = ["ffconcat version 1.0"]
    for path in paths:
        escaped = str(path).replace("'", "'\\''")
        lines.append(f"file '{escaped}'")
    return "\n".join(lines) + "\n"
