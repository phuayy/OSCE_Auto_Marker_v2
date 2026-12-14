"""Which encoder writes the browser copy, and the HDR filter chain.

NVENC is a fixed-function block on the GPU, separate from the CUDA cores the
transcription models use, so it is several times faster than libx264 and
barely competes with WhisperX. It is used only when a trial encode shows the
driver and card really provide it; every other case is libx264.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Protocol

from app.core.config import Settings
from app.domain.enums import PlaybackEncoder

logger = logging.getLogger(__name__)

# PQ or HLG (BT.2020) to BT.709 SDR: linearise, work in float RGB, map the
# highlights with Hable's curve, then re-encode as limited-range BT.709. Without
# it a 10-bit HDR phone clip squeezed to 8-bit yuv420p plays flat and grey.
HDR_TO_SDR_FILTER = (
    "zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,"
    "tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=tv,format=yuv420p"
)

_PROBE_TIMEOUT_SECONDS = 20.0


class _Runner(Protocol):
    async def run(self, command: str, args: list[str], label: str, **kwargs: object) -> object: ...


def video_encoder_args(encoder: PlaybackEncoder) -> list[str]:
    """The ``-c:v`` block of the standard transcode. ``-forced-idr`` makes the
    2 s ``-force_key_frames`` IDR frames, which a stream-copy cut can start on."""
    if encoder is PlaybackEncoder.H264_NVENC:
        return [
            "-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "26", "-b:v", "0",
            "-profile:v", "high", "-pix_fmt", "yuv420p", "-forced-idr", "1",
        ]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p"]


class EncoderSelector:
    """Answers once per process which encoder this machine has."""

    def __init__(self, settings: Settings, runner: _Runner) -> None:
        self.settings = settings
        self.runner = runner
        self._encoder: PlaybackEncoder | None = None
        self._tone_mapping: bool | None = None
        self._lock = asyncio.Lock()

    async def resolve(self) -> PlaybackEncoder:
        wanted = self.settings.playback_encoder_choice
        if wanted is PlaybackEncoder.LIBX264:
            return PlaybackEncoder.LIBX264
        async with self._lock:
            if self._encoder is None:
                self._encoder = await self._probe(explicit=wanted is PlaybackEncoder.H264_NVENC)
            return self._encoder

    async def tone_mapping_available(self) -> bool:
        async with self._lock:
            if self._tone_mapping is None:
                self._tone_mapping = await self._has_filters({"zscale", "tonemap"})
            return self._tone_mapping

    async def _probe(self, *, explicit: bool) -> PlaybackEncoder:
        args = [
            "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=256x144:rate=25",
            "-frames:v", "10", "-c:v", "h264_nvenc", "-f", "null", "-",
        ]
        try:
            await self.runner.run(
                self.settings.ffmpeg_bin, args, "NVENC probe (ffmpeg)", timeout_seconds=_PROBE_TIMEOUT_SECONDS
            )
        except Exception as error:
            log = logger.warning if explicit else logger.info
            log("NVENC is not usable here (%s); browser copies are encoded with libx264.", error)
            return PlaybackEncoder.LIBX264
        logger.info("NVENC works here; browser copies are encoded on the GPU.")
        return PlaybackEncoder.H264_NVENC

    async def _has_filters(self, wanted: set[str]) -> bool:
        try:
            result = await self.runner.run(
                self.settings.ffmpeg_bin, ["-hide_banner", "-filters"], "ffmpeg filter list",
                timeout_seconds=_PROBE_TIMEOUT_SECONDS,
            )
        except Exception:
            return False
        names = {parts[1] for line in str(getattr(result, "stdout", "")).splitlines() if len(parts := line.split()) > 1}
        return wanted <= names
