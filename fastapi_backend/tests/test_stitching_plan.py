"""The join rule: when recordings can be copied into one file, when they must be
re-encoded, and the words that say why. Pure: no ffmpeg."""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.core.exceptions import AppError
from app.domain.enums import StitchMethod
from app.domain.stitching import (
    COPY_JOIN_CONTAINERS,
    MAX_STITCH_PARTS,
    AudioTrack,
    PartFacts,
    VideoTrack,
    concat_list_text,
    join_offsets,
    joined_duration_problem,
    part_facts_from_ffprobe,
    plan_stitch,
)

VIDEO = VideoTrack("h264", "High", 1280, 720, "yuv420p", "30/1", 0, "bt709", "v-hash")
AUDIO = AudioTrack("aac", "LC", 48000, 2, "a-hash")


def part(name: str = "A.mp4", *, container: str = "mp4", video: VideoTrack = VIDEO,
         audio: AudioTrack | None = AUDIO, duration: float = 60.0) -> PartFacts:
    return PartFacts(name, container, video, audio, duration)


def test_the_cap_and_copyable_containers() -> None:
    assert MAX_STITCH_PARTS == 20
    assert COPY_JOIN_CONTAINERS == {"mp4", "mov", "matroska", "webm", "mpegts", "mpeg"}


def test_identical_parts_copy() -> None:
    plan = plan_stitch([part("A.mp4"), part("B.mp4"), part("C.mp4")])
    assert plan.method is StitchMethod.COPY
    assert plan.reasons == () and plan.target is None


def test_fewer_than_two_parts_is_a_programming_error() -> None:
    with pytest.raises(ValueError):
        plan_stitch([part()])


def test_extradata_only_difference_reencodes_and_says_so() -> None:
    other = part("B.mp4", video=replace(VIDEO, extradata_hash="other"))
    plan = plan_stitch([part(), other])
    assert plan.method is StitchMethod.REENCODE
    assert plan.reasons == ("Part 2 (B.mp4) was encoded with different settings.",)


def test_audio_extradata_only_difference_reencodes() -> None:
    other = part("B.mp4", audio=replace(AUDIO, extradata_hash="other"))
    assert plan_stitch([part(), other]).reasons == ("Part 2 (B.mp4) was encoded with different settings.",)


def test_size_difference_names_the_part_and_both_sizes() -> None:
    big = part("C.mp4", video=replace(VIDEO, width=1920, height=1080))
    plan = plan_stitch([part(), part("B.mp4"), big])
    assert plan.reasons == ("Part 3 (C.mp4) is 1920×1080; part 1 is 1280×720.",)
    assert (plan.target.width, plan.target.height) == (1920, 1080)


def test_frame_rate_codec_and_container_differences() -> None:
    fast = part("B.mp4", video=replace(VIDEO, frame_rate="60/1"))
    assert plan_stitch([part(), fast]).reasons == ("Part 2 (B.mp4) runs at 60 fps; part 1 runs at 30 fps.",)
    hevc = part("B.mp4", video=replace(VIDEO, codec="hevc"))
    assert plan_stitch([part(), hevc]).reasons == ("Part 2 (B.mp4) uses hevc video; part 1 uses h264.",)
    mov = part("B.mov", container="mov")
    assert plan_stitch([part(), mov]).reasons == ("Part 2 (B.mov) is a mov file; part 1 is mp4.",)


def test_ntsc_rate_is_worded_to_two_places() -> None:
    ntsc = part("B.mp4", video=replace(VIDEO, frame_rate="30000/1001"))
    assert "29.97 fps" in plan_stitch([part(), ntsc]).reasons[0]


def test_rotation_difference_is_a_reason_and_the_target_is_rotation_aware() -> None:
    portrait = part("B.mp4", video=replace(VIDEO, width=1280, height=720, rotation=90))
    plan = plan_stitch([part(), portrait])
    assert plan.reasons == (
        "Part 2 (B.mp4) is 720×1280; part 1 is 1280×720.",
        "Part 2 (B.mp4) is rotated 90°; part 1 is not rotated.",
    )
    assert (plan.target.width, plan.target.height) == (1280, 720)


def test_a_part_without_sound_among_parts_with_sound() -> None:
    assert plan_stitch([part(), part("B.mov", container="mp4", audio=None)]).reasons == (
        "Part 2 (B.mov) has no sound; part 1 does.",
    )
    assert plan_stitch([part(audio=None), part("B.mp4")]).reasons == ("Part 2 (B.mp4) has sound; part 1 has none.",)


def test_all_parts_silent_copy_like_any_others() -> None:
    assert plan_stitch([part(audio=None), part("B.mp4", audio=None)]).method is StitchMethod.COPY


def test_different_sound_format_is_worded() -> None:
    mono = part("B.mp4", audio=replace(AUDIO, channels=1, sample_rate=44100))
    assert plan_stitch([part(), mono]).reasons == (
        "Part 2 (B.mp4) has sound as aac at 44100 Hz, 1 channel; part 1 has aac at 48000 Hz, 2 channels.",
    )


def test_matching_parts_in_a_container_that_cannot_be_copied_reencode() -> None:
    plan = plan_stitch([part("A.avi", container="avi"), part("B.avi", container="avi")])
    assert plan.method is StitchMethod.REENCODE
    assert plan.reasons == ("Part 1 (A.avi) is in a file type that cannot be joined without re-encoding.",)


def test_mpegts_parts_copy() -> None:
    assert plan_stitch([part("A.ts", container="mpegts"), part("B.ts", container="mpegts")]).method is StitchMethod.COPY


def test_program_stream_parts_copy() -> None:
    assert plan_stitch([part("A.mp4", container="mpeg"), part("B.mp4", container="mpeg")]).method is StitchMethod.COPY


def test_matching_parts_with_sound_on_a_second_clock_are_rewrapped_whatever_the_container() -> None:
    plain = [part("A.ts", container="mpegts"), part("B.ts", container="mpegts")]
    assert not plan_stitch(plain).rewrap
    plan = plan_stitch([plain[0], replace(plain[1], two_clocks=True)])
    assert plan.method is StitchMethod.COPY and plan.rewrap


def test_program_streams_with_frames_out_of_order_are_reencoded() -> None:
    parts = [part("A.mpg", container="mpeg"), replace(part("B.mpg", container="mpeg"), reordered_frames=True)]
    assert plan_stitch(parts).method is StitchMethod.REENCODE
    mp4 = [replace(part(name), reordered_frames=True) for name in ("A.mp4", "B.mp4")]
    assert plan_stitch(mp4).method is StitchMethod.COPY


@pytest.mark.parametrize(
    ("format_name", "sound_start", "file_length", "seconds"),
    [
        ("mpeg", 146.0, 106.0, 60.0),  # another clock: ffmpeg puts the sound back beside the picture
        ("mpegts", 146.0, 106.0, 60.0),
        ("mpeg", 101.5, 61.5, 61.5),  # a real offset, which ffmpeg keeps
        ("mpegts", 101.5, 61.5, 61.5),
        ("mov,mp4,m4a", 146.0, 106.0, 106.0),
    ],
)
def test_a_parts_length_leaves_out_the_gap_between_two_clocks(
    format_name: str, sound_start: float, file_length: float, seconds: float
) -> None:
    document = {"format": {"format_name": format_name, "duration": str(file_length)},
                "streams": [{"codec_type": "video", "start_time": "100.0", "duration": "60.0"},
                            {"codec_type": "audio", "start_time": str(sound_start), "duration": "59.9"}]}
    assert part_facts_from_ffprobe(document, name="A", suffix=".mp4").duration_seconds == seconds


def test_a_program_stream_whose_streams_state_no_length_uses_the_files() -> None:
    document = {"format": {"format_name": "mpeg", "duration": "106.0"},
                "streams": [{"codec_type": "video"}, {"codec_type": "audio", "start_time": "46.0"}]}
    assert part_facts_from_ffprobe(document, name="A", suffix=".mpg").duration_seconds == 106.0


def test_reasons_are_deduplicated() -> None:
    plan = plan_stitch([part(), part("B.mp4", video=replace(VIDEO, extradata_hash="x")), part("B.mp4", video=replace(VIDEO, extradata_hash="x"))])
    assert len(plan.reasons) == 2  # parts 2 and 3 are different positions


def test_target_is_even_the_fastest_rate_and_capped() -> None:
    odd = part("B.mp4", video=replace(VIDEO, width=641, height=361, frame_rate="120/1"))
    plan = plan_stitch([part("A.mp4", video=replace(VIDEO, width=640, height=360)), odd])
    assert (plan.target.width, plan.target.height, plan.target.frame_rate) == (642, 362, 60.0)


def test_target_is_scaled_down_to_the_height_bound_and_never_up() -> None:
    gopro = part("B.mp4", video=replace(VIDEO, width=5312, height=2988, extradata_hash="x"))
    plan = plan_stitch([part(), gopro], max_height=720)
    assert (plan.target.width, plan.target.height) == (1280, 720)
    assert plan_stitch([part(), gopro], max_height=0).target.height == 2988
    small = part("B.mp4", video=replace(VIDEO, width=640, height=360, extradata_hash="x"))
    assert (plan_stitch([part(video=replace(VIDEO, width=640, height=360)), small], max_height=720).target.height) == 360
    # An odd scaled width is made even.
    upright = part("B.mp4", video=replace(VIDEO, width=1080, height=1920, extradata_hash="x"))
    target = plan_stitch([part(video=replace(VIDEO, width=1080, height=1920)), upright], max_height=721).target
    assert target.width % 2 == 0 and target.height % 2 == 0


def test_target_frame_rate_defaults_to_30_when_unknown() -> None:
    unknown = replace(VIDEO, frame_rate="0/0", extradata_hash="x")
    assert plan_stitch([part(video=unknown), part("B.mp4", video=replace(unknown, width=640))]).target.frame_rate == 30.0


def test_display_size_swaps_for_quarter_turns() -> None:
    assert replace(VIDEO, rotation=270).display_size == (720, 1280)
    assert replace(VIDEO, rotation=180).display_size == (1280, 720)


def test_offsets_are_running_sums() -> None:
    assert join_offsets([10.0, 20.5, 5.0]) == [0.0, 10.0, 30.5]
    assert join_offsets([]) == []


def test_duration_tolerance_is_two_seconds_or_one_percent() -> None:
    assert joined_duration_problem(100.0, 101.9, 3) is None
    assert joined_duration_problem(100.0, 103.0, 3) is not None
    assert joined_duration_problem(1000.0, 1009.0, 3) is None
    assert joined_duration_problem(1000.0, 1011.0, 3) is not None
    assert joined_duration_problem(0.0, 5.0, 3) is None


def test_concat_list_escapes_single_quotes() -> None:
    text = concat_list_text(["/tmp/a.mp4", "/tmp/it's here.mp4"])
    assert text == "ffconcat version 1.0\nfile '/tmp/a.mp4'\nfile '/tmp/it'\\''s here.mp4'\n"


def ffprobe_doc(**video: object) -> dict:
    stream = {"codec_type": "video", "codec_name": "H264", "profile": "High", "width": 1280, "height": 720,
              "pix_fmt": "yuv420p", "r_frame_rate": "30/1", "extradata_hash": "SHA256:v", **video}
    return {
        "streams": [stream, {"codec_type": "audio", "codec_name": "aac", "profile": "LC", "sample_rate": "48000",
                             "channels": 2, "extradata_hash": "SHA256:a"}],
        "format": {"format_name": "mov,mp4,m4a,3gp,3g2,mj2", "duration": "12.5"},
    }


def test_facts_from_ffprobe() -> None:
    facts = part_facts_from_ffprobe(ffprobe_doc(tags={"rotate": "90"}), name="A.mp4", suffix=".mp4")
    assert facts.container == "mp4" and facts.duration_seconds == 12.5
    assert facts.video.codec == "h264" and facts.video.rotation == 90 and facts.video.extradata_hash == "SHA256:v"
    assert facts.audio == AudioTrack("aac", "LC", 48000, 2, "SHA256:a")


def test_facts_without_audio_or_video() -> None:
    document = ffprobe_doc()
    document["streams"] = document["streams"][:1]
    assert part_facts_from_ffprobe(document, name="A.mp4", suffix=".mp4").audio is None
    with pytest.raises(AppError) as error:
        part_facts_from_ffprobe({"streams": [], "format": {}}, name="B.mov", suffix=".mov")
    assert error.value.status_code == 422 and "B.mov" in error.value.message


def test_facts_fall_back_to_the_video_streams_length_and_refuse_an_unknown_one() -> None:
    document = ffprobe_doc(duration="8.25")
    document["format"].pop("duration")
    assert part_facts_from_ffprobe(document, name="A.mkv", suffix=".mkv").duration_seconds == 8.25
    document["streams"][0].pop("duration")
    with pytest.raises(AppError) as failure:
        part_facts_from_ffprobe(document, name="A.mkv", suffix=".mkv")
    assert failure.value.status_code == 422 and "A.mkv" in failure.value.message
