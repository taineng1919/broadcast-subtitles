"""Unit tests for standalone skills/broadcast-subtitles/scripts/subtitle_qc.py."""

from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "broadcast-subtitles" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import subtitle_qc  # noqa: E402


class TestBroadcastSubtitlesQC(unittest.TestCase):
    def test_valid_broadcast_srt_and_srt_to_txt_parity(self) -> None:
        srt_text = """1
00:00:01,000 --> 00:00:03,200
2025年我们在赛场相遇

2
00:00:03,400 --> 00:00:05,800
爸爸 妈妈都在看台加油

3
00:00:06,000 --> 00:00:08,500
《远行》记录了“坚持”
"""
        with tempfile.TemporaryDirectory() as tmp:
            srt_p = Path(tmp) / "valid.srt"
            txt_p = Path(tmp) / "valid.txt"
            srt_p.write_text(srt_text, encoding="utf-8")

            r_lint = subtitle_qc.lint_subtitles(str(srt_p), max_chars=13.0)
            self.assertTrue(r_lint["verdict"]["passed"], r_lint["blocking_violations"])
            self.assertEqual(r_lint["stats"]["total_cues_or_lines"], 3)
            self.assertEqual(r_lint["stats"]["blocking_count"], 0)
            self.assertLessEqual(r_lint["stats"]["max_line_width"], 13.0)

            r_conv = subtitle_qc.run_srt_to_txt(
                srt_path=str(srt_p),
                out_txt=str(txt_p),
                lint_after=True,
                max_chars=13.0,
                width_mode="display",
            )
            self.assertTrue(r_conv["passed"], r_conv)
            self.assertEqual(r_conv["line_count"], 3)
            self.assertEqual(
                txt_p.read_text(encoding="utf-8").splitlines(),
                [
                    "2025年我们在赛场相遇",
                    "爸爸 妈妈都在看台加油",
                    "《远行》记录了“坚持”",
                ],
            )

    def test_lint_catches_all_broadcast_violations(self) -> None:
        bad_txt = "\n".join(
            [
                "这一行足足有十四个汉字肯定超过限制",  # > 13 chars
                "为什么这里还有问号？",  # forbidden ？
                "感叹号也不允许！",  # forbidden ！
                "逗号，和顿号、必须换空格",  # forbidden ，、
                "不能有  连续双空格",  # consecutive spaces
                " 前导空格也不行",  # edge whitespace
                "全角空格\u3000不允许",  # full-width space
                "半边书名号《远行",  # unbalanced 《》
                "英文双引号\"不行\"",  # straight ASCII quotes
            ]
        ) + "\n"
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.txt"
            p.write_text(bad_txt, encoding="utf-8")
            report = subtitle_qc.lint_subtitles(str(p), max_chars=13.0)
            self.assertFalse(report["verdict"]["passed"])
            rules = {v["rule"] for v in report["blocking_violations"]}
            self.assertIn("line_exceeds_max_chars", rules)
            self.assertIn("forbidden_punctuation_or_char", rules)
            self.assertIn("consecutive_spaces", rules)
            self.assertIn("edge_whitespace", rules)
            self.assertIn("unbalanced_book_title_marks", rules)

    def test_lint_catches_srt_timecode_and_multiline_and_warnings(self) -> None:
        bad_srt = """1
00:00:01,000 --> 00:00:04,000
第一行
第二行不允许双行

2
00:00:03,500 --> 00:00:03,700
好

3
00:00:04,500 --> 00:00:06,000
我觉得这件事非常
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "bad.srt"
            p.write_text(bad_srt, encoding="utf-8")
            report = subtitle_qc.lint_subtitles(str(p), max_chars=13.0)
            self.assertFalse(report["verdict"]["passed"])
            b_rules = {v["rule"] for v in report["blocking_violations"]}
            w_rules = {w["rule"] for w in report["warnings"]}
            self.assertIn("multiline_cue_not_allowed", b_rules)
            self.assertIn("srt_overlapping_or_reversed_timecode", b_rules)
            self.assertIn("srt_short_cue_duration", w_rules)
            self.assertIn("orphan_short_line", w_rules)
            self.assertIn("dangling_tail_function_word", w_rules)

    def test_last_cue_trailing_space_invalid_sec_60_and_non_destructive_srt_to_txt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trail_srt = Path(tmp) / "trail.srt"
            trail_srt.write_text(
                "1\n00:00:01,000 --> 00:00:02,500\n正常字幕第一句\n\n"
                "2\n00:00:03,000 --> 00:00:04,500\n末行尾随空格 \n",
                encoding="utf-8",
            )
            r_trail = subtitle_qc.lint_subtitles(str(trail_srt), max_chars=13.0)
            self.assertFalse(r_trail["verdict"]["passed"])
            self.assertIn(
                "edge_whitespace",
                {v["rule"] for v in r_trail["blocking_violations"]},
            )

            bad_tc_srt = Path(tmp) / "bad_tc.srt"
            bad_tc_srt.write_text(
                "1\n00:00:60,000 --> 00:01:01,000\n越界秒数时间码\n",
                encoding="utf-8",
            )
            r_tc = subtitle_qc.lint_subtitles(str(bad_tc_srt), max_chars=13.0)
            self.assertFalse(r_tc["verdict"]["passed"])
            self.assertIn(
                "srt_malformed_block",
                {v["rule"] for v in r_tc["blocking_violations"]},
            )

            existing_txt = Path(tmp) / "existing.txt"
            existing_txt.write_text("保留原有合格唱词\n", encoding="utf-8")
            r_conv_fail = subtitle_qc.run_srt_to_txt(
                srt_path=str(trail_srt),
                out_txt=str(existing_txt),
                lint_after=True,
                max_chars=13.0,
                width_mode="display",
            )
            self.assertFalse(r_conv_fail["passed"])
            self.assertFalse(r_conv_fail["out_txt_written"])
            self.assertEqual(existing_txt.read_text(encoding="utf-8"), "保留原有合格唱词\n")

            empty_cue_srt = Path(tmp) / "empty_cue.srt"
            empty_cue_srt.write_text(
                "1\n00:00:01,000 --> 00:00:02,000\n   \n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError):
                subtitle_qc.run_srt_to_txt(
                    srt_path=str(empty_cue_srt),
                    out_txt=str(Path(tmp) / "never.txt"),
                    lint_after=False,
                    max_chars=13.0,
                    width_mode="display",
                )

    def test_extract_speech_stem_auto_lanes_6track_and_standard_roughcut(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            speech_wav = tmp_path / "speech.wav"
            bgm_wav = tmp_path / "bgm.wav"
            for out_w, freq in ((speech_wav, 440), (bgm_wav, 880)):
                proc = subprocess.run(
                    [
                        "ffmpeg",
                        "-y",
                        "-nostdin",
                        "-hide_banner",
                        "-loglevel",
                        "error",
                        "-f",
                        "lavfi",
                        "-i",
                        f"sine=frequency={freq}:sample_rate=48000:duration=1.0",
                        "-af",
                        "volume=+4dB,aformat=channel_layouts=stereo",
                        "-c:a",
                        "pcm_s24le",
                        str(out_w),
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)

            # 1. 6-track fine-cut FCPXML (lane=6 speech + lane=9 BGM): --lanes auto selects [6], strips lane=9
            fcpxml_6t = tmp_path / "mix_6track.fcpxml"
            fcpxml_6t.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="a2_speech.wav" start="0/1s" duration="25/25s" hasVideo="0" hasAudio="1">
      <media-rep kind="original-media" src="file://{speech_wav}"/>
    </asset>
    <asset id="r2" name="a5_bgm.wav" start="0/1s" duration="25/25s" hasVideo="0" hasAudio="1">
      <media-rep kind="original-media" src="file://{bgm_wav}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="SpeechStem6Track">
    <sequence format="r0" duration="25/25s" tcStart="3600/1s" tcFormat="NDF">
      <spine>
        <gap name="Gap" offset="3600/1s" start="3600/1s" duration="25/25s">
          <asset-clip name="a2_speech.wav" ref="r1" offset="3600/1s" start="0/1s" duration="25/25s" lane="6" enabled="1"/>
          <asset-clip name="a5_bgm.wav" ref="r2" offset="3600/1s" start="0/1s" duration="25/25s" lane="9" enabled="1"/>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            out_stem_6t = tmp_path / "clean_6t.wav"
            r_6t = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(fcpxml_6t),
                out_wav=str(out_stem_6t),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertTrue(r_6t["passed"], r_6t)
            self.assertEqual(r_6t["lanes_mode"], "auto_6track_a2_a3")
            self.assertEqual(r_6t["speech_lanes_included"], [6])
            self.assertEqual(r_6t["speech_clips_rendered"], 1)
            self.assertTrue(out_stem_6t.is_file())

            # 2. Standard Roughcut/FCP FCPXML (lane=0 embedded audio): --lanes auto falls back to [0]
            fcpxml_std = tmp_path / "mix_standard.fcpxml"
            fcpxml_std.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="cam01.wav" start="0/1s" duration="25/25s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file://{speech_wav}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="SpeechStemStandard">
    <sequence format="r0" duration="25/25s" tcStart="3600/1s" tcFormat="NDF">
      <spine>
        <asset-clip name="cam01.wav" ref="r1" offset="3600/1s" start="0/1s" duration="25/25s" enabled="1"/>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            out_stem_std = tmp_path / "clean_std.wav"
            r_std = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(fcpxml_std),
                out_wav=str(out_stem_std),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertTrue(r_std["passed"], r_std)
            self.assertEqual(r_std["lanes_mode"], "auto_standard_embedded")
            self.assertEqual(r_std["speech_lanes_included"], [0])
            self.assertEqual(r_std["speech_clips_rendered"], 1)
            self.assertTrue(out_stem_std.is_file())

            # 3. BGM-only FCPXML (lane=9 only): --lanes auto MUST fail closed without writing silent WAV
            fcpxml_bgm_only = tmp_path / "bgm_only.fcpxml"
            fcpxml_bgm_only.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r2" name="a5_bgm.wav" start="0/1s" duration="25/25s" hasVideo="0" hasAudio="1">
      <media-rep kind="original-media" src="file://{bgm_wav}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="BGMOnly">
    <sequence format="r0" duration="25/25s" tcStart="3600/1s" tcFormat="NDF">
      <spine>
        <gap name="Gap" offset="3600/1s" start="3600/1s" duration="25/25s">
          <asset-clip name="a5_bgm.wav" ref="r2" offset="3600/1s" start="0/1s" duration="25/25s" lane="9" enabled="1"/>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            never_wav = tmp_path / "never_written.wav"
            r_bgm = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(fcpxml_bgm_only),
                out_wav=str(never_wav),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertFalse(r_bgm["passed"])
            self.assertEqual(r_bgm["lanes_mode"], "auto_no_speech_lanes")
            self.assertFalse(never_wav.exists())

            # 4. extract-speech-stem MUST refuse overwriting any FCPXML-referenced source media via --out-wav or --output
            orig_speech_bytes = speech_wav.read_bytes()
            for cli_out_wav, cli_out_json in (
                (str(speech_wav), str(tmp_path / "stem_err1.json")),
                (str(tmp_path / "stem_err2.wav"), str(speech_wav)),
            ):
                proc_col = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS_DIR / "subtitle_qc.py"),
                        "extract-speech-stem",
                        "--fcpxml",
                        str(fcpxml_std),
                        "--lanes",
                        "auto",
                        "--out-wav",
                        cli_out_wav,
                        "--output",
                        cli_out_json,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc_col.returncode, 0)
            self.assertEqual(speech_wav.read_bytes(), orig_speech_bytes)

            # 5. Relative FCPXML media path invoked from a different working directory:
            #    MUST both resolve cleanly for normal export AND refuse source-media overwrite collisions
            rel_proj_dir = tmp_path / "rel_project"
            rel_media_dir = rel_proj_dir / "media"
            rel_media_dir.mkdir(parents=True)
            rel_dialogue = rel_media_dir / "dialogue.wav"
            rel_dialogue.write_bytes(orig_speech_bytes)
            other_cwd = tmp_path / "other_cwd"
            other_cwd.mkdir()
            fcpxml_rel = rel_proj_dir / "relative.fcpxml"
            fcpxml_rel.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="dialogue.wav" start="0/1s" duration="25/25s" hasVideo="0" hasAudio="1">
      <media-rep kind="original-media" src="media/dialogue.wav"/>
    </asset>
  </resources>
  <library><event name="E"><project name="RelativeMedia">
    <sequence format="r0" duration="25/25s" tcStart="3600/1s" tcFormat="NDF">
      <spine>
        <gap name="Gap" offset="3600/1s" start="3600/1s" duration="25/25s">
          <asset-clip name="dialogue.wav" ref="r1" offset="3600/1s" start="0/1s" duration="25/25s" lane="6" enabled="1"/>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            for cli_out_wav, cli_out_json in (
                (str(rel_dialogue), str(other_cwd / "rel_err1.json")),
                (str(other_cwd / "rel_err2.wav"), str(rel_dialogue)),
            ):
                proc_rel_col = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS_DIR / "subtitle_qc.py"),
                        "extract-speech-stem",
                        "--fcpxml",
                        str(fcpxml_rel),
                        "--lanes",
                        "auto",
                        "--out-wav",
                        cli_out_wav,
                        "--output",
                        cli_out_json,
                    ],
                    cwd=str(other_cwd),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc_rel_col.returncode, 0)
            self.assertEqual(rel_dialogue.read_bytes(), orig_speech_bytes)
            proc_rel_ok = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "subtitle_qc.py"),
                    "extract-speech-stem",
                    "--fcpxml",
                    str(fcpxml_rel),
                    "--lanes",
                    "auto",
                    "--out-wav",
                    str(other_cwd / "rel_ok.wav"),
                    "--output",
                    str(other_cwd / "rel_ok.json"),
                ],
                cwd=str(other_cwd),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_rel_ok.returncode, 0, proc_rel_ok.stderr)
            self.assertTrue((other_cwd / "rel_ok.wav").is_file())

    def test_project_roughcut_maps_word_timestamps_cross_platform(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rc_dir = tmp_path / "roughcut-project"
            tr_dir = rc_dir / "transcripts" / "src_cam1"
            tr_dir.mkdir(parents=True)

            # Windows-style source path in Roughcut project.json vs POSIX path in FCPXML;
            # also register an unused source whose active transcript is symlinked outside roughcut-dir.
            external_unused_tr = tmp_path / "external_unused_transcript.json"
            external_unused_tr.write_text('{"source_id": "src_unused", "segments": []}\n', encoding="utf-8")
            unused_tr_dir = rc_dir / "transcripts" / "src_unused"
            unused_tr_dir.mkdir(parents=True)
            (unused_tr_dir / "tr_unused.json").symlink_to(external_unused_tr)

            (rc_dir / "project.json").write_text(
                r"""{
  "settings": {"timebase": 120000},
  "persons": {"p1": {"name": "主角"}},
  "active_transcript_versions": {"src_cam1": "tr_v1", "src_unused": "tr_unused"},
  "sources": {
    "src_cam1": {
      "source_id": "src_cam1",
      "locator": {"absolute_path": "D:\\Shoot\\Raw\\CAM01.MP4"}
    },
    "src_unused": {
      "source_id": "src_unused",
      "locator": {"absolute_path": "D:\\Shoot\\Raw\\UNUSED_CAM.MP4"}
    }
  }
}""",
                encoding="utf-8",
            )
            (tr_dir / "tr_v1.json").write_text(
                """{
  "source_id": "src_cam1",
  "segments": [
    {
      "segment_id": "seg_1",
      "person_id": "p1",
      "start_ticks": 1200000,
      "end_ticks": 1680000,
      "original_text": "废话我们赢了",
      "corrected_text": "废话我们赢了",
      "fine_units": [
        {"text": "废话", "start_ticks": 1200000, "end_ticks": 1320000},
        {"text": "我们", "start_ticks": 1464000, "end_ticks": 1560000},
        {"text": "赢了", "start_ticks": 1560000, "end_ticks": 1680000}
      ]
    }
  ]
}""",
                encoding="utf-8",
            )

            fcpxml = tmp_path / "final.fcpxml"
            fcpxml.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="CAM01.MP4" start="100/1s" duration="60/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file:///Volumes/Drive/Project/Raw/CAM01.MP4"/>
    </asset>
    <asset id="r2" name="VO01.wav" start="0/1s" duration="4/1s" hasVideo="0" hasAudio="1">
      <media-rep kind="original-media" src="file:///Volumes/Drive/Project/VO/VO01.wav"/>
    </asset>
  </resources>
  <library><event name="E"><project name="FinalProj">
    <sequence format="r0" duration="10/1s" tcStart="3600/1s" tcFormat="NDF">
      <spine>
        <gap name="Gap" offset="3600/1s" start="3600/1s" duration="2/1s"/>
        <asset-clip name="CAM01.MP4" ref="r1" offset="3602/1s" start="112/1s" duration="4/1s" enabled="1"/>
        <gap name="Gap2" offset="3606/1s" start="3600/1s" duration="4/1s">
          <asset-clip name="VO01.wav" ref="r2" offset="3600/1s" start="0/1s" duration="4/1s" lane="7" enabled="1"/>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )

            report = subtitle_qc.run_project_roughcut(
                fcpxml_path=str(fcpxml),
                roughcut_dir=str(rc_dir),
            )
            self.assertEqual(report["stats"]["v1_clips_matched_roughcut"], 1)
            self.assertEqual(report["stats"]["dialogue_spans_with_words"], 1)
            self.assertEqual(report["stats"]["vo_clips_on_lane"], 1)
            events = report["timeline_events"]
            self.assertEqual(len(events), 2)
            self.assertEqual(events[0]["projected_text"], "我们赢了")
            self.assertEqual(events[0]["speech_start_ms"], 2200)
            self.assertEqual(events[0]["speech_end_ms"], 4000)
            self.assertEqual(events[1]["kind"], "narration_vo")
            self.assertEqual(events[1]["timeline_start_ms"], 6000)
            self.assertEqual(events[1]["timeline_end_ms"], 10000)

            # project-roughcut CLI MUST refuse --output inside read-only --roughcut-dir (including transcripts/,
            # symlink entries inside roughcut-dir pointing outside, symlink/.., AND external active transcripts
            # belonging to sources absent from the final FCPXML).
            orig_tr = (tr_dir / "tr_v1.json").read_text(encoding="utf-8")
            orig_unused_tr = external_unused_tr.read_text(encoding="utf-8")
            outside_target = tmp_path / "outside_target.json"
            outside_target.write_text("KEEP_OUTSIDE\n", encoding="utf-8")
            in_rc_outlink = rc_dir / "report_link.json"
            in_rc_outlink.symlink_to(outside_target)
            rc_sym = tmp_path / "rc_alias"
            rc_sym.symlink_to(tr_dir)
            for bad_out in (
                str(tr_dir / "tr_v1.json"),
                str(rc_dir / "project.json"),
                str(rc_sym / "tr_v1.json"),
                str(rc_sym / ".." / ".." / "new_report.json"),
                str(in_rc_outlink),
                str(external_unused_tr),
            ):
                proc_rc = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS_DIR / "subtitle_qc.py"),
                        "project-roughcut",
                        "--fcpxml",
                        str(fcpxml),
                        "--roughcut-dir",
                        str(rc_dir),
                        "--output",
                        bad_out,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc_rc.returncode, 0, f"Expected refusal for --output: {bad_out}")
            self.assertEqual((tr_dir / "tr_v1.json").read_text(encoding="utf-8"), orig_tr)
            self.assertEqual(external_unused_tr.read_text(encoding="utf-8"), orig_unused_tr)
            self.assertEqual(outside_target.read_text(encoding="utf-8"), "KEEP_OUTSIDE\n")

            # Sibling path outside roughcut-dir via '..' (roughcut-project/../safe_projected.json) MUST succeed
            safe_sibling = rc_dir / ".." / "safe_projected.json"
            proc_rc_ok = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "subtitle_qc.py"),
                    "project-roughcut",
                    "--fcpxml",
                    str(fcpxml),
                    "--roughcut-dir",
                    str(rc_dir),
                    "--output",
                    str(safe_sibling),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_rc_ok.returncode, 0, proc_rc_ok.stderr)
            self.assertTrue((tmp_path / "safe_projected.json").is_file())

    def test_score_colon_parentheses_dialogue_quotes_and_latin_audits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            ok_txt = tmp_path / "ok_extended.txt"
            ok_txt.write_text(
                "\n".join(
                    [
                        "半决赛客队以15:13险胜",
                        "比分从1:5追到了7:8",
                        "他（小李）一直守在工地",
                        "做（完）了就能按时验收",
                        "《远行》记录了“坚持”",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            r_ok = subtitle_qc.lint_subtitles(str(ok_txt), max_chars=13.0)
            self.assertTrue(r_ok["verdict"]["passed"], r_ok["blocking_violations"])
            self.assertEqual(r_ok["stats"]["parenthetical_line_count"], 2)
            self.assertEqual(r_ok["stats"]["latin_token_line_count"], 0)
            ok_warn_rules = {w["rule"] for w in r_ok["warnings"]}
            self.assertIn("parenthetical_clarification_audit", ok_warn_rules)
            self.assertNotIn("suspicious_dialogue_quotes", ok_warn_rules)
            self.assertNotIn("casual_english_greeting", ok_warn_rules)

            bad_marks = tmp_path / "bad_marks.txt"
            bad_marks.write_text(
                "\n".join(
                    [
                        "全角比分15：13不允许",
                        "我说:非数字冒号不行",
                        "尾部冒号15:不行",
                        "连续冒号15::13不行",
                        "连串冒号15:13:11不行",
                        "半角括号(小李)不行",
                        "未闭合全角括号（小李",
                        "嵌套全角括号（（小李））",
                        "空括号（）不允许",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            r_bad = subtitle_qc.lint_subtitles(str(bad_marks), max_chars=13.0)
            self.assertFalse(r_bad["verdict"]["passed"])
            bad_line_indices = {v["index"] for v in r_bad["blocking_violations"]}
            self.assertEqual(bad_line_indices, {1, 2, 3, 4, 5, 6, 7, 8, 9})
            bad_rules = {v["rule"] for v in r_bad["blocking_violations"]}
            self.assertIn("forbidden_punctuation_or_char", bad_rules)
            self.assertIn("unbalanced_parentheses", bad_rules)
            self.assertIn("empty_parentheses", bad_rules)

            audit_txt = tmp_path / "audit_warnings.txt"
            audit_txt.write_text(
                "\n".join(
                    [
                        "她说“我才不放弃呢”",
                        "“什么时候能出发去看看”",
                        "好 hello 大家也来了",
                        "站上了CBA职业赛场",
                        "全国U18青年组比赛",
                        "现场用ＣＢＡ规则",
                        "喝了café就出发",
                        "记住“ABCDEF”标签",
                        "打招呼ｈｅｌｌｏ",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            r_aud_chars = subtitle_qc.lint_subtitles(
                str(audit_txt), max_chars=20.0, width_mode="chars"
            )
            self.assertTrue(r_aud_chars["verdict"]["passed"], r_aud_chars["blocking_violations"])
            w_by_rule: dict[str, list[int]] = {}
            for w in r_aud_chars["warnings"]:
                w_by_rule.setdefault(w["rule"], []).append(w["index"])
            self.assertEqual(w_by_rule.get("suspicious_dialogue_quotes"), [1, 2])
            self.assertEqual(w_by_rule.get("casual_english_greeting"), [3, 9])
            self.assertNotIn("latin_abbreviation_or_word", w_by_rule)
            tokens_by_line = {item["index"]: item["tokens"] for item in r_aud_chars["latin_tokens_audit"]}
            self.assertEqual(tokens_by_line[4], ["CBA"])
            self.assertEqual(tokens_by_line[5], ["U18"])
            self.assertEqual(tokens_by_line[6], ["ＣＢＡ"])
            self.assertEqual(tokens_by_line[7], ["café"])
            self.assertEqual(tokens_by_line[8], ["ABCDEF"])
            self.assertEqual(tokens_by_line[9], ["ｈｅｌｌｏ"])

            # srt-to-txt --lint propagates parenthetical + latin audits + casual_english_greeting on fail & pass
            mixed_fail_srt = tmp_path / "mixed_fail.srt"
            mixed_fail_srt.write_text(
                "1\n00:00:01,000 --> 00:00:03,000\n他（小李）参加了CBA联赛\n\n"
                "2\n00:00:03,100 --> 00:00:04,500\n好 hello 大家也来了\n\n"
                "3\n00:00:05,000 --> 00:00:06,500\n这里有禁用问号？\n",
                encoding="utf-8",
            )
            r_fail_conv = subtitle_qc.run_srt_to_txt(
                srt_path=str(mixed_fail_srt),
                out_txt=str(tmp_path / "never_written.txt"),
                lint_after=True,
                max_chars=13.0,
                width_mode="display",
            )
            self.assertFalse(r_fail_conv["passed"])
            self.assertFalse(r_fail_conv["out_txt_written"])
            self.assertEqual(r_fail_conv["parenthetical_line_count"], 1)
            self.assertEqual(r_fail_conv["latin_token_line_count"], 2)
            fail_warn_rules = {w["rule"] for w in r_fail_conv["srt_warnings"]}
            self.assertIn("casual_english_greeting", fail_warn_rules)
            self.assertNotIn("latin_abbreviation_or_word", fail_warn_rules)

            mixed_pass_srt = tmp_path / "mixed_pass.srt"
            mixed_pass_srt.write_text(
                "1\n00:00:01,000 --> 00:00:03,000\n他（小李）参加了CBA联赛\n\n"
                "2\n00:00:03,100 --> 00:00:04,500\n好 hello 大家也来了\n",
                encoding="utf-8",
            )
            r_pass_conv = subtitle_qc.run_srt_to_txt(
                srt_path=str(mixed_pass_srt),
                out_txt=str(tmp_path / "mixed_pass.txt"),
                lint_after=True,
                max_chars=13.0,
                width_mode="display",
            )
            self.assertTrue(r_pass_conv["passed"])
            self.assertEqual(r_pass_conv["parenthetical_line_count"], 1)
            self.assertEqual(r_pass_conv["latin_token_line_count"], 2)
            pass_warn_rules = {w["rule"] for w in r_pass_conv["srt_warnings"]}
            self.assertIn("casual_english_greeting", pass_warn_rules)
            self.assertNotIn("latin_abbreviation_or_word", pass_warn_rules)

            # Canonically equivalent NFD accented text ('cafe\u0301') == NFC ('café')
            self.assertEqual(subtitle_qc.compute_line_width("好喝的café1"), 5.5)
            self.assertEqual(subtitle_qc.compute_line_width("好喝的cafe\u03011"), 5.5)
            boundary_txt = tmp_path / "nfd_quote_boundary.txt"
            boundary_txt.write_text("记住“好喝的cafe\u03011”吧\n", encoding="utf-8")
            r_boundary = subtitle_qc.lint_subtitles(str(boundary_txt), max_chars=13.0)
            self.assertTrue(r_boundary["verdict"]["passed"], r_boundary["blocking_violations"])
            self.assertNotIn(
                "suspicious_dialogue_quotes",
                {w["rule"] for w in r_boundary["warnings"]},
            )

            # CLI collision guards (srt-to-txt & lint, including symlink/.. & case aliases)
            deep_parent = tmp_path / "a" / "b"
            nested_dir = deep_parent / "target_sub"
            nested_dir.mkdir(parents=True)
            sym_to_nested = tmp_path / "link_deep"
            sym_to_nested.symlink_to(nested_dir)
            good_srt = deep_parent / "Good.srt"
            good_srt.write_text("1\n00:00:01,000 --> 00:00:02,500\n合法字幕\n", encoding="utf-8")
            protected_txt = deep_parent / "Protected.txt"
            protected_txt.write_text("原有唱词\n", encoding="utf-8")
            symlink_parent_alias_srt = str(sym_to_nested / ".." / "Good.srt")
            symlink_parent_alias_new = str(sym_to_nested / ".." / "BrandNew.txt")
            collision_cases = [
                (str(good_srt), str(protected_txt), str(protected_txt)),
                (str(good_srt), str(deep_parent / "a.txt"), str(good_srt)),
                (str(good_srt), str(good_srt), str(deep_parent / "r.json")),
                (str(good_srt), str(deep_parent / "a.txt"), symlink_parent_alias_srt),
                (str(good_srt), str(deep_parent / "BrandNew.txt"), symlink_parent_alias_new),
            ]
            if sys.platform in ("darwin", "win32"):
                collision_cases.extend(
                    [
                        (str(good_srt), str(protected_txt), str(deep_parent / "protected.txt")),
                        (str(good_srt), str(deep_parent / "good.srt"), str(deep_parent / "r2.json")),
                        (str(good_srt), str(deep_parent / "NewOut.txt"), str(deep_parent / "newout.txt")),
                        (str(good_srt), str(deep_parent / "brandnew.txt"), symlink_parent_alias_new),
                    ]
                )
            for c_srt, c_txt, c_out in collision_cases:
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS_DIR / "subtitle_qc.py"),
                        "srt-to-txt",
                        "--srt",
                        c_srt,
                        "--out-txt",
                        c_txt,
                        "--output",
                        c_out,
                        "--lint",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0, f"Expected collision refusal for {(c_srt, c_txt, c_out)}")

            # lint must refuse --output colliding with --input
            proc_lint_col = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "subtitle_qc.py"),
                    "lint",
                    "--input",
                    str(protected_txt),
                    "--output",
                    str(sym_to_nested / ".." / "Protected.txt"),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_lint_col.returncode, 0)
            self.assertEqual(protected_txt.read_text(encoding="utf-8"), "原有唱词\n")
            self.assertIn("合法字幕", good_srt.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
