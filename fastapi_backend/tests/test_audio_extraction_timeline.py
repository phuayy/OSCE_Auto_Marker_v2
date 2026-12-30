"""The sound extracted for transcription and bells keeps the recording's times (C4).

A recording with no sound for a stretch (a microphone dropout, a joined part
whose sound ends early) has a hole in its audio track. A player keeps the hole;
the MP3 and the bell WAV dropped it, so every later word, evidence seek and
bell boundary came early by its length.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from app.pipeline.media import MAX_HOLES, audio_holes
from app.services.session_artifacts import SessionArtifacts
from tests.test_copy_audio_timeline import (
    audio_seconds,
    camera_media,
    chirp_hz,
    ffmpeg,
    needs_ffmpeg,
    tone_at,
    write_camera_ps,
)

pytestmark = needs_ffmpeg

SECONDS = 20
# The sound between 5 and 10 s is missing from the track.
HOLE = "noise=drop='between(pts*tb,5,10)'"


def recording(tmp_path: Path, *, codec: str = "aac", rate: int = 48000, suffix: str = ".mp4", bsf: str = "null") -> Path:
    """20 s whose sound is a chirp (``chirp_hz``), its audio packets passed through ``bsf``."""
    whole = tmp_path / f"whole{suffix}"
    ffmpeg("-f", "lavfi", "-i", f"testsrc=size=160x120:rate=25:duration={SECONDS}",
           "-f", "lavfi", "-i", f"aevalsrc=0.5*sin(2*PI*(200*t+5*t*t)):s={rate}:d={SECONDS}",
           "-c:v", "libx264", "-preset", "ultrafast", "-bf", "0", "-g", "25", "-c:a", codec, str(whole))  # fmt: skip
    out = tmp_path / f"recording{suffix}"
    ffmpeg("-i", str(whole), "-map", "0", "-c", "copy", "-bsf:a", bsf, str(out))
    return out


def extract(tmp_path: Path, source: Path) -> list[Path]:
    media, _ = camera_media(tmp_path)
    mp3 = asyncio.run(media.extract_audio_to_mp3({"id": "s1", "files": {"video": {"absolutePath": str(source)}}}))
    return [Path(mp3["absolutePath"]), asyncio.run(media.create_bell_detection_wav(source, 16000))]


def left_behind(tmp_path: Path) -> list[str]:
    return [p.name for p in tmp_path.rglob("*") if p.name.startswith(".") or p.suffix == ".w64" or ".frames.txt" in p.name]


def assert_heard_on_time(paths: list[Path], moments: tuple[float, ...], length: float = SECONDS) -> None:
    for path in paths:
        assert audio_seconds(path) == pytest.approx(length, abs=0.3), path.suffix
        heard = path.with_suffix(".heard.wav")  # seeking in an MP3 is not exact
        ffmpeg("-i", str(path), str(heard))
        for moment in moments:
            assert tone_at(heard, moment) == pytest.approx(chirp_hz(moment), rel=0.03), f"{path.suffix} at {moment} s"


@pytest.mark.parametrize(
    "kwargs",
    [{}, {"codec": "pcm_mulaw", "rate": 8000, "suffix": ".mkv"}],
    ids=["mp4-aac", "mkv-mono-8k-mu-law"],
)
def test_sound_after_a_hole_is_extracted_at_its_own_time(tmp_path: Path, kwargs: dict) -> None:
    assert_heard_on_time(extract(tmp_path, recording(tmp_path, bsf=HOLE, **kwargs)), (2, 12, 18))


def test_sound_that_starts_late_is_extracted_at_its_own_time(tmp_path: Path) -> None:
    source = recording(tmp_path, bsf="noise=drop='lt(pts*tb,4)'")
    assert_heard_on_time(extract(tmp_path, source), (6, 18))


def test_a_recording_with_no_hole_is_extracted_as_it_is(tmp_path: Path) -> None:
    assert_heard_on_time(extract(tmp_path, recording(tmp_path)), (2, 12, 18))
    assert left_behind(tmp_path) == []


def test_sound_whose_stamps_run_too_fast_is_kept_whole(tmp_path: Path) -> None:
    """Trimming sound to its stamps would throw away what the student said."""
    source = recording(tmp_path, suffix=".mkv", bsf="setts=ts=TS/5")
    assert_heard_on_time(extract(tmp_path, source), (2, 12, 18))


def test_a_clock_jump_of_hours_is_not_filled_with_silence(tmp_path: Path) -> None:
    source = recording(tmp_path, suffix=".mkv", bsf="setts=ts='TS+if(gt(PTS*TB,5),36000/TB,0)'")
    assert_heard_on_time(extract(tmp_path, source), (2, 12, 18))


STRAY = "setts=ts='TS+if(between(PTS*TB,8,8.021),{ahead}/TB,0)'"


@pytest.mark.parametrize("ahead", [3, 30])
def test_one_packet_stamped_wrongly_moves_nothing(tmp_path: Path, ahead: int) -> None:
    source = recording(tmp_path, suffix=".mkv", bsf=STRAY.format(ahead=ahead))
    assert_heard_on_time(extract(tmp_path, source), (2, 12, 18))


def test_sound_stamped_ahead_by_more_than_is_left_moves_nothing(tmp_path: Path) -> None:
    ahead = "setts=ts='TS+if(between(PTS*TB,8,9.5),{}/TB,0)'"
    source = recording(tmp_path, suffix=".mkv", bsf=ahead.format(15))
    assert_heard_on_time(extract(tmp_path, source), (2, 12, 18))


def test_a_hole_after_a_packet_stamped_wrongly_is_filled(tmp_path: Path) -> None:
    source = recording(tmp_path, suffix=".mkv", bsf=STRAY.format(ahead=2) + ",noise=drop='between(pts*tb,13,16)'")
    assert_heard_on_time(extract(tmp_path, source), (2, 11, 18))


def mono_then_stereo(tmp_path: Path) -> Path:
    """Two recordings appended with ``-c copy``: the sound changes format at 10 s."""
    parts = []
    for number, layout in enumerate(("mono", "stereo")):
        parts.append(tmp_path / f"part{number}.mp4")
        chirp = f"0.5*sin(2*PI*(200*(t+{10 * number})+5*(t+{10 * number})^2))"
        ffmpeg("-f", "lavfi", "-i", "testsrc=size=160x120:rate=25:duration=10",
               "-f", "lavfi", "-i", f"aevalsrc={chirp}:s=48000:d=10,aformat=channel_layouts={layout}",
               "-c:v", "libx264", "-preset", "ultrafast", "-bf", "0", "-g", "25", "-c:a", "aac", str(parts[-1]))  # fmt: skip
    listing = tmp_path / "parts.txt"
    listing.write_text("".join(f"file '{part.name}'\n" for part in parts))
    joined = tmp_path / "joined.mp4"
    ffmpeg("-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(joined))
    return joined


def test_sound_that_changes_format_part_way_is_not_moved(tmp_path: Path) -> None:
    assert_heard_on_time(extract(tmp_path, mono_then_stereo(tmp_path)), (2, 12, 18))


@pytest.mark.parametrize("hole", ["between(pts*tb,3,6)", "between(pts*tb,13,16)", "between(pts*tb,8,12)"])
def test_a_hole_is_filled_where_the_sound_also_changes_format(tmp_path: Path, hole: str) -> None:
    source = tmp_path / "recording.mp4"
    ffmpeg("-i", str(mono_then_stereo(tmp_path)), "-c", "copy", "-bsf:a", f"noise=drop='{hole}'", str(source))
    assert_heard_on_time(extract(tmp_path, source), (2, 7 if "13" in hole else 13, 18))


def test_a_transport_stream_with_a_long_dropout_gets_a_copy_its_bells_agree_with(tmp_path: Path) -> None:
    source = tmp_path / "recording.ts"
    ffmpeg("-i", str(recording(tmp_path, bsf="noise=drop='between(pts*tb,4,12)'")), "-c", "copy", str(source))
    media, _ = camera_media(tmp_path)
    copy = asyncio.run(media.ensure_playback_copy({"id": "s1", "files": {"video": {"absolutePath": str(source)}}}))
    assert copy is not None
    bell_wav = extract(tmp_path, source)[1]
    for moment in (2, 6, 10):
        assert tone_at(bell_wav, moment) == pytest.approx(tone_at(copy["absolutePath"], moment), rel=0.03)


def test_a_program_streams_sound_matches_the_copy_the_browser_plays(tmp_path: Path) -> None:
    """Its browser copy and clips time sound by sample count, a dropout left
    out, so its bells and transcript must read the same clock as they do."""
    source = write_camera_ps(tmp_path, SECONDS, audio_gap=(5, 10))
    media, _ = camera_media(tmp_path)
    copy = asyncio.run(media.ensure_playback_copy({"id": "s1", "files": {"video": {"absolutePath": str(source)}}}))
    assert copy is not None
    bell_wav = extract(tmp_path, source)[1]
    for moment in (2, 8, 13):
        assert tone_at(bell_wav, moment) == pytest.approx(tone_at(copy["absolutePath"], moment), rel=0.03)


def test_hundreds_of_holes_are_filled(tmp_path: Path) -> None:
    source = tmp_path / "recording.mkv"
    ffmpeg("-f", "lavfi", "-i", f"aevalsrc=0.5*sin(2*PI*(200*t+0.5*t*t)):s=8000:d={MAX_HOLES}", "-c:a", "pcm_s16le",
           "-bsf:a", "noise=drop='gte(mod(pts*tb,1),0.7)'", str(source))  # fmt: skip
    media, _ = camera_media(tmp_path)
    bell_wav = asyncio.run(media.create_bell_detection_wav(source, 16000))
    assert audio_seconds(bell_wav) == pytest.approx(MAX_HOLES, abs=1)
    # Packets are 0.128 s, so a second's sound may start that late: listen inside it.
    for moment in (100.15, 400.15, 790.15):
        assert tone_at(bell_wav, moment) == pytest.approx(200 + moment, rel=0.03)


def test_a_hole_that_cannot_be_filled_does_not_fail_the_recording(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("app.pipeline.media.GAPLESS_AUDIO_FILTER", "no_such_filter")
    for path in extract(tmp_path, recording(tmp_path, bsf=HOLE)):
        assert audio_seconds(path) == pytest.approx(SECONDS - 5, abs=0.3)
    assert left_behind(tmp_path) == []


@pytest.mark.parametrize("held", [".frames.txt", ".decoded.w64"])
def test_a_temporary_file_another_program_holds_never_fails_the_step(tmp_path: Path, monkeypatch, held: str) -> None:
    source = recording(tmp_path, bsf=HOLE)
    unlink = Path.unlink

    def refuse(path: Path, missing_ok: bool = False) -> None:
        if path.name.endswith(held) and path.exists():
            raise PermissionError(32, "in use by another process", str(path))
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", refuse)
        assert_heard_on_time(extract(tmp_path, source), (2, 12, 18))
    assert left_behind(tmp_path) != []
    extract(tmp_path, source)
    assert left_behind(tmp_path) == []


@pytest.mark.parametrize("step", ["Audio timeline (ffmpeg)", "Audio decoding (ffmpeg)", "Audio extraction (ffmpeg)"])
def test_what_a_kill_leaves_behind_goes_with_the_session_or_the_retry(tmp_path: Path, monkeypatch, step: str) -> None:
    source = recording(tmp_path, bsf=HOLE)
    media, runner = camera_media(tmp_path)
    run, unlink = runner.run, Path.unlink

    async def killed(binary, args, label, **kwargs):
        if label != step:
            return await run(binary, args, label, **kwargs)
        Path(args[-1]).write_bytes(b"half")
        monkeypatch.setattr(Path, "unlink", lambda *_args, **_kwargs: None)  # a dead process cleans nothing up
        raise asyncio.CancelledError

    monkeypatch.setattr(runner, "run", killed)
    session = {"id": "s1", "files": {"video": {"absolutePath": str(source)}}}
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(media.extract_audio_to_mp3(session))
    monkeypatch.setattr(Path, "unlink", unlink)
    monkeypatch.setattr(runner, "run", run)
    folder = media.settings.paths.output_audio_dir
    left = set(folder.iterdir())
    assert left and left <= SessionArtifacts(media.settings).owned_paths({"id": "s1"})
    asyncio.run(media.extract_audio_to_mp3(session))
    assert [path.name for path in folder.iterdir()] == ["s1.mp3"]


def frames(*runs: tuple[float, float]) -> list[tuple[float, float]]:
    """20 ms frames; each run is (timestamp of its first frame, seconds of sound)."""
    return [(start + n * 0.02, 0.02) for start, seconds in runs for n in range(round(seconds * 50))]


@pytest.mark.parametrize(
    ("runs", "expected"),
    [
        ([], []),
        ([(0, 20)], []),
        ([(4, 10)], [(0, 4)]),
        ([(0, 5), (10, 5), (18, 5)], [(5, 5), (10, 3)]),
        ([(0, 5), (8, 0.5), (12, 5)], [(5, 3), (5.5, 3.5)]),  # a word between two holes
        ([(0, 5), (8, 4), (9, 10)], []),  # the clock comes back: 3 s too late until then
        ([(0, 5), (5000, 5), (5010, 5)], [(10, 5)]),  # a broken clock, then a real hole
        ([(0, 5), (5.08, 5)], []),
        ([(0, 5), (8, 5), (68, 1.5), *((69.5 + n / 1000, 0.02) for n in range(500))], [(5, 3)]),  # stamps held still
    ],
)
def test_holes_are_where_the_timestamps_move_ahead_for_good(runs, expected) -> None:
    found = audio_holes(frames(*runs))
    assert [(round(at, 2), round(length, 2)) for at, length in found] == expected


def test_a_recording_full_of_holes_keeps_the_command_short() -> None:
    found = audio_holes(frames(*[(n * 1.32, 1.2) for n in range(3000)]))
    assert 0 < len(found) <= MAX_HOLES
    assert sum(length for _, length in found) == pytest.approx(3000 * 0.12, rel=0.02)
