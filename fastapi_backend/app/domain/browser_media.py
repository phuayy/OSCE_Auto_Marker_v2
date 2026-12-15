"""What a browser plays, and which playback step a file needs.

Pure: callers hand in the facts ``MediaPipeline.probe_video_stream`` reports.
This is the only place that knows the container and codec rules, so the
transcode decision, the clip cutter and the upload probe cannot disagree. It
also words why a file that cannot even be probed will not play.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from app.domain.enums import PlaybackStep

# Containers every current desktop browser opens. MOV is ISO-BMFF: whatever
# plays in an MP4 plays in a MOV. Matroska and AVI are absent on purpose: Safari
# and Firefox do not open Matroska and no browser opens AVI, whatever codecs
# they carry, so those files need a rewrap even when nothing inside is foreign.
BROWSER_CONTAINERS = frozenset({"mp4", "mov", "webm"})

# H.264 only in 8-bit 4:2:0: Chrome refuses High 10 / 4:2:2 / 4:4:4, and a
# camera that records "H.264" in 10-bit is exactly the file that plays
# black. HEVC is absent on purpose: Chrome plays it only where the GPU and
# OS happen to provide a decoder, which is not something to depend on.
MP4_VIDEO_CODECS = frozenset({"h264", "av1", "vp9"})
H264_PIXEL_FORMATS = frozenset({"yuv420p", "yuvj420p"})
# Audio too: IP/CCTV cameras record G.711 (pcm_mulaw / pcm_alaw) into MP4,
# which no browser plays — the clip would be silent at best.
MP4_AUDIO_CODECS = frozenset({"aac", "mp3", "opus", "flac"})
WEBM_VIDEO_CODECS = frozenset({"vp8", "vp9", "av1"})
WEBM_AUDIO_CODECS = frozenset({"opus", "vorbis"})

INCOMPLETE_RECORDING_MESSAGE = (
    "This recording is incomplete: the camera or phone stopped before it finished writing the file, "
    "so it cannot be played or converted."
)
UNREADABLE_MESSAGE = "The server could not read this video file."

HDR_TRANSFERS = frozenset({"smpte2084", "arib-std-b67"})

# MPEG program and transport streams carry one clock for the whole file, and
# cameras let it jump. ffmpeg "corrects" a jump in any stream by shifting every
# stream of the file, so an audio track that never jumped is thrown back and
# forth with the video: a camera's PS (HEVC + 8 kHz mu-law) came out of the AAC
# encode with every sample present and stamped five times too fast. In these
# containers the copy's audio is timed by its sample count instead.
DISCONTINUOUS_CLOCK_CONTAINERS = frozenset({"mpeg", "mpegts"})

# How far a copy's audio may run from the source's. Generous on purpose: the
# failure this catches is gross (a fifth of the length), and a false alarm costs
# a second encode.
AUDIO_LENGTH_TOLERANCE_SECONDS = 5.0
AUDIO_LENGTH_TOLERANCE_RATIO = 0.05
# Less audio than this is none: nothing to transcribe.
MIN_AUDIO_SECONDS = 1.0
NO_AUDIO_MESSAGE = (
    "This recording has no usable audio in this part, so there is nothing to transcribe. "
    "If the original has sound here, export the clips again so they are re-cut, then re-run."
)

_H264_PROFILES = {
    "constrained baseline": "42E0",
    "baseline": "4200",
    "main": "4D00",
    "extended": "5800",
    "high": "6400",
    "high 10": "6E00",
    "high 4:2:2": "7A00",
    "high 4:4:4 predictive": "F400",
}
_HEVC_PROFILES = {"main": "1.6", "main 10": "2.4", "rext": "4.10"}
_AAC_OBJECT_TYPES = {"lc": "2", "he-aac": "5", "he-aacv2": "29"}
_AUDIO_CODEC_STRINGS = {"mp3": "mp4a.6b", "opus": "opus", "flac": "flac", "vorbis": "vorbis"}


@dataclass(frozen=True)
class PlaybackPlan:
    step: PlaybackStep
    hdr: bool
    # Both streams are ones an MP4 holds, which is what a clip cut into ``.mp4``
    # by ``-c copy`` needs.
    fits_mp4: bool
    # The source's audio timestamps cannot be trusted through a re-encode
    # (``DISCONTINUOUS_CLOCK_CONTAINERS``), so a copy times it by sample count.
    sample_timed_audio: bool = False

    @property
    def stream_copies_to_mp4(self) -> bool:
        return self.fits_mp4


def container_family(format_name: str, suffix: str) -> str:
    """ffprobe lists every name a demuxer answers to ("mov,mp4,m4a,..."); the
    file's suffix says which of them this file is."""
    names = [name for name in str(format_name or "").lower().split(",") if name]
    if not names:
        return ""
    suffix = suffix.lower()
    if "mp4" in names and "mov" in names:
        return "mov" if suffix == ".mov" else "mp4"
    if "matroska" in names and "webm" in names:
        return "webm" if suffix == ".webm" else "matroska"
    return names[0]


def stream_rotation(video: Mapping[str, Any]) -> int:
    """A video stream's display rotation in degrees (0-359), from the ``rotate``
    tag or the display matrix; 0 when it names none. The tag is free text in some
    containers, so anything that is not a number reads as no rotation."""
    sources = [(video.get("tags") or {}).get("rotate")] + [
        side.get("rotation") for side in video.get("side_data_list") or [] if isinstance(side, dict)
    ]
    for value in sources:
        try:
            degrees = int(float(value)) % 360
        except (TypeError, ValueError, OverflowError):
            continue
        if degrees:
            return degrees
    return 0


def describe_unreadable(detail: str) -> str:
    """Why ffprobe could not read a file, in words for the person at the player.
    A phone that died mid-recording leaves an MP4 whose index (``moov``) was
    never written, which ffprobe reports in those words."""
    if "moov atom not found" in str(detail or "").lower():
        return INCOMPLETE_RECORDING_MESSAGE
    return UNREADABLE_MESSAGE


def _video_is_playable(codec: str, pixel_format: str, allowed: frozenset[str]) -> bool:
    if codec not in allowed:
        return False
    return codec != "h264" or not pixel_format or pixel_format in H264_PIXEL_FORMATS


def plan_playback(probe: Mapping[str, Any]) -> PlaybackPlan | None:
    """The cheapest step that makes this file play, or None for a file with no
    video stream (nothing to play, so nothing to spend a copy on)."""
    codec = str(probe.get("codec") or "")
    if not codec:
        return None
    container = str(probe.get("container") or "")
    pixel_format = str(probe.get("pixelFormat") or "")
    audio = str(probe.get("audioCodec") or "")
    hdr = str(probe.get("colorTransfer") or "") in HDR_TRANSFERS

    video_in_mp4 = _video_is_playable(codec, pixel_format, MP4_VIDEO_CODECS)
    audio_in_mp4 = not audio or audio in MP4_AUDIO_CODECS
    if container == "webm":
        direct = _video_is_playable(codec, pixel_format, WEBM_VIDEO_CODECS) and (
            not audio or audio in WEBM_AUDIO_CODECS
        )
    else:
        direct = container in BROWSER_CONTAINERS and video_in_mp4 and audio_in_mp4

    if direct:
        step = PlaybackStep.DIRECT
    elif video_in_mp4 and audio_in_mp4:
        step = PlaybackStep.REMUX
    elif video_in_mp4:
        step = PlaybackStep.AUDIO
    else:
        step = PlaybackStep.TRANSCODE
    return PlaybackPlan(
        step=step,
        hdr=hdr,
        fits_mp4=video_in_mp4 and audio_in_mp4,
        sample_timed_audio=bool(audio) and container in DISCONTINUOUS_CLOCK_CONTAINERS,
    )


@dataclass(frozen=True)
class AudioLength:
    """How long a file's first audio stream lasts: ``span`` by its timestamps,
    ``samples`` by the audio it holds. Either is None when not known. The two
    differ when audio is missing for a stretch (a gap keeps the span, loses
    samples) and when the timestamps are wrong."""

    span: float | None = None
    samples: float | None = None


def copy_audio_mismatch(source: AudioLength | None, copy: AudioLength | None) -> str | None:
    """Why a copy's audio does not stand for the source's, or None if it does.

    ``None`` for either side means that file has no audio stream. A copy keeps
    the source's timestamps or re-times by sample count, so its audio must last
    as long as the source's by one measure or the other; a copy that matches
    neither lost or squashed audio, and every clip cut from it inherits that.
    Nothing is judged where the lengths are not known.
    """
    if source is None:
        return None
    expected = [length for length in (source.span, source.samples) if length]
    if not expected or max(expected) < MIN_AUDIO_SECONDS:
        return None
    if copy is None:
        return "the copy has no audio track though the recording has one"
    if copy.span is None:
        return None
    if any(abs(copy.span - length) <= _tolerance(length) for length in expected):
        return None
    return f"the copy's audio lasts {copy.span:.0f} s where the recording's lasts {max(expected):.0f} s"


def has_usable_audio(audio: AudioLength | None) -> bool:
    """Whether a file has audio worth transcribing: a stream, and, where its
    length is known, at least ``MIN_AUDIO_SECONDS`` of it."""
    if audio is None:
        return False
    return audio.span is None or audio.span >= MIN_AUDIO_SECONDS


def _tolerance(seconds: float) -> float:
    return max(AUDIO_LENGTH_TOLERANCE_SECONDS, AUDIO_LENGTH_TOLERANCE_RATIO * seconds)


def _video_codec_string(probe: Mapping[str, Any]) -> str | None:
    codec = str(probe.get("codec") or "")
    profile = str(probe.get("profile") or "").lower()
    level = int(probe.get("level") or 0)
    ten_bit = "10" in str(probe.get("pixelFormat") or "")
    if codec == "h264":
        return f"avc1.{_H264_PROFILES.get(profile, _H264_PROFILES['high'])}{level:02X}"
    if codec == "hevc":
        idc, compat = _HEVC_PROFILES.get(profile, _HEVC_PROFILES["main"]).split(".")
        return f"hvc1.{idc}.{compat}.L{level}.B0"
    if codec == "av1":
        return f"av01.0.{level:02d}M.{'10' if ten_bit else '08'}"
    if codec == "vp9":
        return f"vp09.{'02' if ten_bit else '00'}.10.{'10' if ten_bit else '08'}"
    if codec == "vp8":
        return "vp8"
    return None


def _audio_codec_string(probe: Mapping[str, Any]) -> str | None:
    audio = str(probe.get("audioCodec") or "")
    if audio == "aac":
        profile = str(probe.get("audioProfile") or "").lower()
        return f"mp4a.40.{_AAC_OBJECT_TYPES.get(profile, _AAC_OBJECT_TYPES['lc'])}"
    return _AUDIO_CODEC_STRINGS.get(audio)


def mime_type(probe: Mapping[str, Any]) -> str | None:
    """An RFC 6381 type to ask a browser about (``canPlayType``): only for a
    container browsers open and streams that can all be named. A type without
    the audio would let a browser answer "probably" for a file whose sound it
    cannot play. MOV answers ``video/mp4``, because browsers answer '' for
    ``video/quicktime`` while playing its H.264."""
    container = str(probe.get("container") or "")
    if container not in BROWSER_CONTAINERS:
        return None
    video = _video_codec_string(probe)
    audio = _audio_codec_string(probe)
    if video is None or (probe.get("audioCodec") and audio is None):
        return None
    codecs = ", ".join(part for part in (video, audio) if part)
    return f'video/{"webm" if container == "webm" else "mp4"}; codecs="{codecs}"'
