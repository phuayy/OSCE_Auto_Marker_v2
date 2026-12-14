# Decision trail — playback ladder

| Step | Hypothesis / decision | Evidence | Verdict |
|---|---|---|---|
| Baseline | Capture pre-change state | Python 6 env-only fails / 2899 pass; UI 784 pass (BASELINE.txt) | recorded |
| P1 RED | main judges an AVI (H.264+MP3) browser-playable | real ffprobe on generated AVI, main's is_browser_playable -> True | VERIFIED bug |
| P1 GREEN | container-aware rule in app/domain/browser_media.py; AVI -> REMUX, MKV -> WILL_CONVERT | test_browser_media(+_probe) pass with real ffprobe; full suite = baseline | VERIFIED (02393b6) |
| P2 RED | ladder missing: AVI/G.711/truncated MP4 all fail | 11 failed / 2 passed before implementation (implementer log) | VERIFIED red |
| P2 GREEN | remux/audio/transcode with fall-through; unreadable file fails plainly | 13/13 test_playback_ladder incl. 4 real-ffmpeg end-to-end (AVI->mp4 h264 DIRECT, G.711 MOV->aac, HEVC->h264, truncated MP4->incomplete message), re-run by Opus; suite = baseline | VERIFIED (962e727) |
| P2 note | G.711 fixture is MOV (ffmpeg 6.1 MP4 muxer refuses pcm_mulaw) | same AUDIO path | accepted |
| P3 | NVENC when a trial encode works, libx264 otherwise; HDR tone-map | test_video_encoders 13 pass incl. real libx264 fallback and real HLG(libx265 10-bit)->SDR copy; NVENC args/selector only (no GPU here) | VERIFIED / NVENC INCONCLUSIVE |
| P4 | viewer's browser decides via canPlayType(media.mimeType) | node tests 797 pass, eslint clean; list projection carries plan + mimeType | VERIFIED (unit) |
| Merge | P3 and P4 merged cleanly | full Python 6 env-only fails / 2952 pass; UI 797 pass; enums --check ok | VERIFIED |
| Real browser | do the generated codec strings and copies work in a real browser? | Chromium 158 headless: canPlayType "probably" for avc1/av01/vp09/vp8 strings, "" for hvc1 (no HW decoder) as intended; AVI source fails to play, its remux copy plays 320x240; HEVC 10-bit HLG source plays black (0x0), its copy plays with picture; G.711 MOV copy plays | VERIFIED |
| Fix (Opus) | a MOV with G.711 audio got a video-only MIME type, so a browser would say "probably" and play it silent | mime_type now returns None when the audio cannot be named; test added (RED then GREEN) | VERIFIED |

Out of scope, by decision: watch-while-converting (fragmented MP4/HLS), in-browser conversion, deferring the copy, QSV/VAAPI encoders, NVENC for the clip re-encode fallback, VFR handling.
