"""Unit tests for standalone skills/broadcast-subtitles/scripts/subtitle_qc.py."""

from __future__ import annotations

import json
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


def _make_sine_wav(out_path: Path, freq: int = 440, duration: float = 1.0) -> None:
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
            f"sine=frequency={freq}:sample_rate=48000:duration={duration}",
            "-af",
            "volume=+2dB,aformat=channel_layouts=stereo",
            "-c:a",
            "pcm_s24le",
            str(out_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {proc.stderr}")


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
            _make_sine_wav(speech_wav, 440)
            _make_sine_wav(bgm_wav, 880)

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

            # 5. Relative FCPXML media path invoked from a different working directory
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

    def test_lint_flags_fast_speech_rate_and_long_cue_duration_as_warnings(self) -> None:
        srt_text = """1
00:00:01,000 --> 00:00:01,800
这一句话语速非常快十二个字

2
00:00:02,000 --> 00:00:10,500
这一句拉得太长了
"""
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rate_and_len.srt"
            p.write_text(srt_text, encoding="utf-8")
            rep = subtitle_qc.lint_subtitles(str(p), max_chars=13.0, max_cps=10.0, max_cue_ms=7000)
            self.assertTrue(rep["verdict"]["passed"], rep["blocking_violations"])
            w_rules = {w["rule"] for w in rep["warnings"]}
            self.assertIn("srt_fast_speech_rate", w_rules)
            self.assertIn("srt_long_cue_duration", w_rules)

            conv = subtitle_qc.run_srt_to_txt(
                srt_path=str(p),
                out_txt=str(Path(tmp) / "out.txt"),
                lint_after=True,
                max_chars=13.0,
                width_mode="display",
                max_cps=10.0,
                max_cue_ms=7000,
            )
            self.assertTrue(conv["passed"])
            conv_rules = {w["rule"] for w in conv["srt_warnings"]}
            self.assertIn("srt_fast_speech_rate", conv_rules)
            self.assertIn("srt_long_cue_duration", conv_rules)

    def test_project_roughcut_a2_driven_clipping_disambiguation_and_all_muted_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rc_dir = tmp_path / "roughcut-project"
            for sid, text_words in (
                ("src_cardA", [("前边缘幽灵", 10.0, 11.0), ("核心对白", 11.5, 13.5), ("尾边缘幽灵", 14.2, 15.0)]),
                ("src_cardB", [("错卡内容", 11.5, 13.5)]),
                ("src_unique", [("直连源头台词", 20.0, 22.0)]),
            ):
                td = rc_dir / "transcripts" / sid
                td.mkdir(parents=True)
                fus = [
                    {"text": w, "start_ticks": int(s * 120000), "end_ticks": int(e * 120000)}
                    for w, s, e in text_words
                ]
                (td / "tr_v1.json").write_text(
                    json.dumps(
                        {
                            "source_id": sid,
                            "segments": [
                                {
                                    "segment_id": "s1",
                                    "person_id": "p1",
                                    "start_ticks": fus[0]["start_ticks"],
                                    "end_ticks": fus[-1]["end_ticks"],
                                    "fine_units": fus,
                                }
                            ],
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )

            # Cross-platform Windows paths in project.json disambiguated against POSIX FCPXML paths
            (rc_dir / "project.json").write_text(
                r"""{
  "settings": {"timebase": 120000},
  "persons": {"p1": {"name": "主角"}},
  "active_transcript_versions": {"src_cardA": "tr_v1", "src_cardB": "tr_v1", "src_unique": "tr_v1"},
  "sources": {
    "src_cardA": {"source_id": "src_cardA", "locator": {"absolute_path": "D:\\Old\\CardA\\C0001.MP4"}},
    "src_cardB": {"source_id": "src_cardB", "locator": {"absolute_path": "D:\\Old\\CardB\\C0001.MP4"}},
    "src_unique": {"source_id": "src_unique", "locator": {"absolute_path": "D:\\Old\\Cam2\\C0099.MP4"}}
  }
}""",
                encoding="utf-8",
            )

            fcpxml = tmp_path / "finecut_a2.fcpxml"
            fcpxml.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r_v1" name="C0001.MP4" start="0/1s" duration="60/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file:///NewSSD/CardA/C0001.MP4"/>
    </asset>
    <asset id="r_broll" name="BROLL.MP4" start="0/1s" duration="60/1s" hasVideo="1" format="r0">
      <media-rep kind="original-media" src="file:///NewSSD/BROLL.MP4"/>
    </asset>
    <asset id="r_stem" name="A2v10_blk.wav" start="0/1s" duration="10/1s" hasAudio="1">
      <media-rep kind="original-media" src="file:///NewSSD/A2/A2v10_blk.wav"/>
    </asset>
    <asset id="r_direct" name="C0099.MP4" start="0/1s" duration="60/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file:///NewSSD/AnyMount/Cam2/C0099.MP4"/>
    </asset>
    <asset id="r_ambig" name="C0001.MP4" start="0/1s" duration="60/1s" hasAudio="1">
      <media-rep kind="original-media" src="file:///NewSSD/Flat/C0001.MP4"/>
    </asset>
  </resources>
  <library><event name="E"><project name="A2Driven">
    <sequence format="r0" duration="10/1s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <asset-clip name="C0001.MP4" ref="r_v1" offset="0/1s" start="10/1s" duration="6/1s" enabled="1">
          <adjust-volume amount="-96"/>
        </asset-clip>
        <asset-clip name="BROLL.MP4" ref="r_broll" offset="6/1s" start="0/1s" duration="4/1s" enabled="1"/>
        <gap name="AudioTracksAnchor" offset="10/1s" start="10/1s" duration="0/1s">
          <spine lane="-1" offset="0/1s">
            <gap offset="0/1s" start="0/1s" duration="30/25s"/>
            <asset-clip name="A2v10_blk.wav" ref="r_stem" offset="30/25s" start="0/1s" duration="70/25s" enabled="1"/>
            <gap offset="100/25s" start="0/1s" duration="50/25s"/>
            <asset-clip name="C0099.MP4" ref="r_direct" offset="150/25s" start="20/1s" duration="50/25s" enabled="1"/>
            <asset-clip name="C0001.MP4" ref="r_ambig" offset="200/25s" start="11/1s" duration="50/25s" enabled="1"/>
          </spine>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            rep = subtitle_qc.run_project_roughcut(fcpxml_path=str(fcpxml), roughcut_dir=str(rc_dir))
            self.assertEqual(rep["projection_mode"], "dedicated_a2")
            self.assertEqual(rep["stats"]["a2_edge_words_clipped_count"], 2)
            self.assertEqual(len(rep["timeline_events"]), 2)
            self.assertEqual(rep["timeline_events"][0]["projected_text"], "核心对白")
            self.assertEqual(rep["timeline_events"][0]["projection_source"], "v1_inferred_by_a2_overlap")
            self.assertTrue(rep["timeline_events"][0]["needs_source_verification"])
            self.assertEqual(rep["timeline_events"][1]["projected_text"], "直连源头台词")
            self.assertEqual(rep["timeline_events"][1]["projection_source"], "a2_direct_source")
            self.assertEqual(len(rep["unmatched_a2_clips"]), 1)
            self.assertEqual(rep["unmatched_a2_clips"][0]["reason"], "ambiguous_duplicate_basename")

            # All-muted V1 with A2 cleared MUST NOT resurrect deleted V1 dialogue
            fcpxml_cleared = tmp_path / "cleared_a2.fcpxml"
            fcpxml_cleared.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r_v1" name="C0001.MP4" start="0/1s" duration="60/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file:///NewSSD/CardA/C0001.MP4"/>
    </asset>
  </resources>
  <library><event name="E"><project name="ClearedA2">
    <sequence format="r0" duration="6/1s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <asset-clip name="C0001.MP4" ref="r_v1" offset="0/1s" start="10/1s" duration="6/1s" enabled="1">
          <adjust-volume amount="-96"/>
        </asset-clip>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            rep_cleared = subtitle_qc.run_project_roughcut(
                fcpxml_path=str(fcpxml_cleared), roughcut_dir=str(rc_dir)
            )
            self.assertEqual(rep_cleared["projection_mode"], "dedicated_a2")
            self.assertEqual(len(rep_cleared["timeline_events"]), 0)

    def test_extract_speech_stem_secspine_auto_fcp_fallback_nonlinear_and_non_clobber(self) -> None:
        """Verifies Tail-Gap SecSpine auto, ordinary FCP lane=-3 preservation, mixed lanes, nonlinear & offline non-clobber, and report publish order."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            a2_wav = tmp_path / "a2.wav"
            a3_wav = tmp_path / "a3.wav"
            bgm_wav = tmp_path / "bgm.wav"
            _make_sine_wav(a2_wav, 440)
            _make_sine_wav(a3_wav, 660)
            _make_sine_wav(bgm_wav, 880)

            # 1. Resolve 21+ Tail-Gap SecSpine: --lanes auto selects [-2, -1] and strips -4 BGM
            secspine_xml = tmp_path / "tail_gap_secspine.fcpxml"
            secspine_xml.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="a2.wav" start="0/1s" duration="25/25s" hasAudio="1">
      <media-rep kind="original-media" src="file://{a2_wav}"/>
    </asset>
    <asset id="r2" name="a3.wav" start="0/1s" duration="25/25s" hasAudio="1">
      <media-rep kind="original-media" src="file://{a3_wav}"/>
    </asset>
    <asset id="r3" name="bgm.wav" start="0/1s" duration="25/25s" hasAudio="1">
      <media-rep kind="original-media" src="file://{bgm_wav}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="TailGapSecSpine">
    <sequence format="r0" duration="25/25s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <gap name="V1Gap" offset="0/1s" start="0/1s" duration="25/25s"/>
        <gap name="AudioTracksAnchor" offset="25/25s" start="25/25s" duration="0/1s">
          <spine lane="-1" offset="0/1s">
            <asset-clip name="a2.wav" ref="r1" offset="0/1s" start="0/1s" duration="25/25s" enabled="1"/>
          </spine>
          <spine lane="-2" offset="0/1s">
            <asset-clip name="a3.wav" ref="r2" offset="0/1s" start="0/1s" duration="25/25s" enabled="1"/>
          </spine>
          <spine lane="-4" offset="0/1s">
            <asset-clip name="bgm.wav" ref="r3" offset="0/1s" start="0/1s" duration="25/25s" enabled="1"/>
          </spine>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            rep_ss = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(secspine_xml),
                out_wav=str(tmp_path / "secspine_stem.wav"),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertTrue(rep_ss["passed"], rep_ss)
            self.assertEqual(rep_ss["lanes_mode"], "auto_6track_a2_a3")
            self.assertEqual(rep_ss["speech_lanes_included"], [-2, -1])
            self.assertEqual(rep_ss["speech_clips_rendered"], 2)

            # 2. Tail-Gap SecSpine BGM-only (-4 only): --lanes auto MUST fail closed without writing WAV
            secspine_bgm = tmp_path / "tail_gap_bgm_only.fcpxml"
            secspine_bgm.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r3" name="bgm.wav" start="0/1s" duration="25/25s" hasAudio="1">
      <media-rep kind="original-media" src="file://{bgm_wav}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="TailGapBGMOnly">
    <sequence format="r0" duration="25/25s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <gap name="V1Gap" offset="0/1s" start="0/1s" duration="25/25s"/>
        <gap name="AudioTracksAnchor" offset="25/25s" start="25/25s" duration="0/1s">
          <spine lane="-4" offset="0/1s">
            <asset-clip name="bgm.wav" ref="r3" offset="0/1s" start="0/1s" duration="25/25s" enabled="1"/>
          </spine>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            never_ss_wav = tmp_path / "never_ss.wav"
            rep_ss_bgm = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(secspine_bgm),
                out_wav=str(never_ss_wav),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertFalse(rep_ss_bgm["passed"])
            self.assertEqual(rep_ss_bgm["lanes_mode"], "auto_no_speech_lanes")
            self.assertFalse(never_ss_wav.exists())

            # 3. Ordinary FCP secondary storyline on lane="-3" (attached to non-zero gap/clip):
            #    --lanes auto MUST preserve lane=-3 under standard lane<=0 fallback!
            fcp_sec_xml = tmp_path / "ordinary_fcp_lane_m3.fcpxml"
            fcp_sec_xml.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="dialogue_m3.wav" start="0/1s" duration="25/25s" hasAudio="1">
      <media-rep kind="original-media" src="file://{a2_wav}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="OrdinaryFCP">
    <sequence format="r0" duration="25/25s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <gap name="NormalGap" offset="0/1s" start="0/1s" duration="25/25s">
          <spine lane="-3" offset="0/1s">
            <asset-clip name="dialogue_m3.wav" ref="r1" offset="0/1s" start="0/1s" duration="25/25s" enabled="1"/>
          </spine>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            rep_fcp = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(fcp_sec_xml),
                out_wav=str(tmp_path / "fcp_m3.wav"),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertTrue(rep_fcp["passed"], rep_fcp)
            self.assertEqual(rep_fcp["lanes_mode"], "auto_standard_embedded")
            self.assertEqual(rep_fcp["speech_lanes_included"], [-3])
            self.assertEqual(rep_fcp["speech_clips_rendered"], 1)

            # 4. Mixed legacy lane=6 (A2) + Tail-Gap SecSpine lane=-2 (A3):
            #    both --lanes auto and explicit --lanes 6,7 include [-2, 6]; --exact-lanes restricts to [6].
            mixed_xml = tmp_path / "mixed_lanes.fcpxml"
            mixed_xml.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="a2.wav" start="0/1s" duration="25/25s" hasAudio="1">
      <media-rep kind="original-media" src="file://{a2_wav}"/>
    </asset>
    <asset id="r2" name="a3.wav" start="0/1s" duration="25/25s" hasAudio="1">
      <media-rep kind="original-media" src="file://{a3_wav}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="MixedSpeech">
    <sequence format="r0" duration="25/25s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <gap name="Gap" offset="0/1s" start="0/1s" duration="25/25s">
          <asset-clip name="a2.wav" ref="r1" offset="0/1s" start="0/1s" duration="25/25s" lane="6" enabled="1"/>
        </gap>
        <gap name="AudioTracksAnchor" offset="25/25s" start="25/25s" duration="0/1s">
          <spine lane="-2" offset="0/1s">
            <asset-clip name="a3.wav" ref="r2" offset="0/1s" start="0/1s" duration="25/25s" enabled="1"/>
          </spine>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            rep_mixed = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(mixed_xml),
                out_wav=str(tmp_path / "mixed_stem.wav"),
                lanes=[6, 7],
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertTrue(rep_mixed["passed"], rep_mixed)
            self.assertEqual(rep_mixed["speech_clips_rendered"], 2)
            self.assertEqual(rep_mixed["speech_lanes_included"], [-2, 6])

            rep_exact = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(mixed_xml),
                out_wav=str(tmp_path / "exact_stem.wav"),
                lanes=[6, 7],
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
                exact_lanes=True,
            )
            self.assertTrue(rep_exact["passed"], rep_exact)
            self.assertEqual(rep_exact["speech_clips_rendered"], 1)
            self.assertEqual(rep_exact["speech_lanes_included"], [6])

            # 5. Retimed nonlinear speech clip MUST fail closed without clobbering existing WAV
            protected_wav = tmp_path / "existing_valid.wav"
            protected_wav.write_bytes(b"KEEP_EXISTING_WAV_BYTES")
            retimed_xml = tmp_path / "retimed_speech.fcpxml"
            retimed_xml.write_text(
                mixed_xml.read_text(encoding="utf-8").replace(
                    '<asset-clip name="a2.wav" ref="r1" offset="0/1s" start="0/1s" duration="25/25s" lane="6" enabled="1"/>',
                    '<asset-clip name="a2.wav" ref="r1" offset="0/1s" start="0/1s" duration="25/25s" lane="6" enabled="1">'
                    '<timeMap><timept time="0/1s" value="0/1s" interp="linear"/></timeMap></asset-clip>',
                ),
                encoding="utf-8",
            )
            rep_ret = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(retimed_xml),
                out_wav=str(protected_wav),
                lanes=[6, 7],
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertFalse(rep_ret["passed"])
            self.assertFalse(rep_ret["out_wav_written"])
            self.assertEqual(rep_ret["unverified_nonlinear_clips_count"], 1)
            self.assertEqual(protected_wav.read_bytes(), b"KEEP_EXISTING_WAV_BYTES")

            # 6. Partial offline media with strict_missing=False MUST NOT clobber existing WAV
            partial_missing_xml = tmp_path / "partial_missing.fcpxml"
            partial_missing_xml.write_text(
                mixed_xml.read_text(encoding="utf-8").replace(
                    f"file://{a3_wav}", f"file://{tmp_path / 'offline_a3.wav'}"
                ),
                encoding="utf-8",
            )
            rep_miss = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(partial_missing_xml),
                out_wav=str(protected_wav),
                lanes=[6, 7],
                sample_rate=48000,
                path_maps=[],
                strict_missing=False,
            )
            self.assertFalse(rep_miss["passed"])
            self.assertFalse(rep_miss["out_wav_written"])
            self.assertEqual(rep_miss["missing_clips_count"], 1)
            self.assertEqual(protected_wav.read_bytes(), b"KEEP_EXISTING_WAV_BYTES")

            # 7. Report write failure (--output points to existing directory) MUST NOT clobber existing WAV
            dir_as_report = tmp_path / "report_is_dir"
            dir_as_report.mkdir()
            proc_bad_rep = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "subtitle_qc.py"),
                    "extract-speech-stem",
                    "--fcpxml",
                    str(mixed_xml),
                    "--lanes",
                    "auto",
                    "--out-wav",
                    str(protected_wav),
                    "--output",
                    str(dir_as_report),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertNotEqual(proc_bad_rep.returncode, 0)
            self.assertEqual(protected_wav.read_bytes(), b"KEEP_EXISTING_WAV_BYTES")

    def test_clip_independent_streams_pure_video_and_trimmed_keyframe_audibility(self) -> None:
        """Verifies <clip> with separate <video>/<audio> refs, pure-video <clip>, and trimmed keyframe audibility."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rec_wav = tmp_path / "ext_rec.wav"
            _make_sine_wav(rec_wav, 520, duration=4.0)

            # Separate <video ref="r_cam"> (non-existent video-only) & <audio ref="r_rec" start="2/1s"> inside <clip>,
            # PLUS a pure-video <clip> omitting <audio> whose asset says hasAudio="1",
            # PLUS a <clip> whose 0dB keyframe was trimmed off (-1s) leaving only -96dB across [0..2s].
            fcpxml = tmp_path / "split_clip.fcpxml"
            fcpxml.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r_cam" name="CAM_VIDEO.MP4" start="0/1s" duration="20/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file://{tmp_path / 'CAM_VIDEO.MP4'}"/>
    </asset>
    <asset id="r_rec" name="ext_rec.wav" start="0/1s" duration="20/1s" hasVideo="0" hasAudio="1">
      <media-rep kind="original-media" src="file://{rec_wav}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="SplitClipTest">
    <sequence format="r0" duration="6/1s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <clip name="SyncedShot" offset="0/1s" start="0/1s" duration="2/1s" enabled="1">
          <video ref="r_cam" offset="0/1s" start="10/1s" duration="2/1s"/>
          <audio ref="r_rec" offset="0/1s" start="2/1s" duration="2/1s"/>
        </clip>
        <clip name="PureVideoShot" offset="2/1s" start="0/1s" duration="2/1s" enabled="1">
          <video ref="r_cam" offset="0/1s" start="0/1s" duration="2/1s"/>
        </clip>
        <clip name="TrimmedMutedTail" offset="4/1s" start="2/1s" duration="2/1s" enabled="1">
          <video ref="r_cam" offset="2/1s" start="2/1s" duration="2/1s"/>
          <audio ref="r_rec" offset="0/1s" start="0/1s" duration="4/1s">
            <adjust-volume amount="0">
              <param name="volume">
                <keyframeAnimation>
                  <keyframe time="0/1s" value="0"/>
                  <keyframe time="1/1s" value="-96"/>
                  <keyframe time="4/1s" value="-96"/>
                </keyframeAnimation>
              </param>
            </adjust-volume>
          </audio>
        </clip>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            tl = subtitle_qc.parse_fcpxml(fcpxml)
            self.assertEqual(len(tl.video_clips), 3)
            # PureVideoShot omits <audio>, so ONLY 2 audio clips exist (SyncedShot + TrimmedMutedTail)
            self.assertEqual(len(tl.audio_clips), 2)
            self.assertEqual(tl.audio_clips[0].asset_ref, "r_rec")
            self.assertEqual(float(tl.audio_clips[0].source_start_sec), 2.0)
            self.assertTrue(subtitle_qc.is_clip_effectively_audible(tl.audio_clips[0]))
            # TrimmedMutedTail trimmed [0..2s] off the audio; retained [2..4s] is -96dB everywhere -> NOT audible!
            self.assertFalse(subtitle_qc.is_clip_effectively_audible(tl.audio_clips[1]))

            # extract-speech-stem uses r_rec (NOT missing r_cam) and extracts 1 audible clip cleanly!
            out_wav = tmp_path / "split_stem.wav"
            rep_stem = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(fcpxml),
                out_wav=str(out_wav),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertTrue(rep_stem["passed"], rep_stem)
            self.assertEqual(rep_stem["speech_clips_rendered"], 1)

            # project-roughcut legacy_v1_embedded matches ext_rec.wav at source_start=2.0s (NOT CAM_VIDEO.MP4)!
            rc_dir = tmp_path / "rc_split"
            (rc_dir / "transcripts" / "src_rec").mkdir(parents=True)
            (rc_dir / "project.json").write_text(
                json.dumps(
                    {
                        "settings": {"timebase": 120000},
                        "persons": {"p1": {"name": "受访者"}},
                        "active_transcript_versions": {"src_rec": "v1"},
                        "sources": {
                            "src_rec": {
                                "source_id": "src_rec",
                                "locator": {"absolute_path": "/Audio/ext_rec.wav"},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            (rc_dir / "transcripts" / "src_rec" / "v1.json").write_text(
                json.dumps(
                    {
                        "segments": [
                            {
                                "person_id": "p1",
                                "start_ticks": 0,
                                "end_ticks": 480000,
                                "fine_units": [
                                    {"text": "前两秒不在入点", "start_ticks": 24000, "end_ticks": 120000},
                                    {"text": "同步外录对白", "start_ticks": 264000, "end_ticks": 420000},
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rep_proj = subtitle_qc.run_project_roughcut(fcpxml_path=str(fcpxml), roughcut_dir=str(rc_dir))
            self.assertEqual(rep_proj["projection_mode"], "legacy_v1_embedded")
            self.assertEqual(rep_proj["stats"]["v1_clips_muted_skipped"], 2)
            self.assertEqual(len(rep_proj["timeline_events"]), 1)
            self.assertEqual(rep_proj["timeline_events"][0]["projected_text"], "同步外录对白")

    def test_project_roughcut_legacy_v1_skips_muted_clips_and_flags_retimed_v1(self) -> None:
        """Legacy V1 auto mode MUST skip muted V1 shots and route plain <timeMap> retimed V1 to unmatched_v1_clips."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rc_dir = tmp_path / "rc_legacy"
            (rc_dir / "transcripts" / "s1").mkdir(parents=True)
            (rc_dir / "project.json").write_text(
                """{
  "settings": {"timebase": 120000},
  "persons": {"p1": {"name": "受访者"}},
  "active_transcript_versions": {"s1": "v1"},
  "sources": {
    "s1": {"source_id": "s1", "locator": {"absolute_path": "/Media/CAM_A.MP4"}}
  }
}""",
                encoding="utf-8",
            )
            (rc_dir / "transcripts" / "s1" / "v1.json").write_text(
                """{
  "segments": [
    {
      "person_id": "p1",
      "start_ticks": 120000,
      "end_ticks": 2400000,
      "fine_units": [
        {"text": "正常有声台词", "start_ticks": 120000, "end_ticks": 360000},
        {"text": "已静音不应出现", "start_ticks": 600000, "end_ticks": 840000},
        {"text": "变速不可线性投影", "start_ticks": 960000, "end_ticks": 1200000},
        {"text": "全通道禁用不应出现", "start_ticks": 1560000, "end_ticks": 1800000},
        {"text": "单通道保留应投影", "start_ticks": 2040000, "end_ticks": 2280000}
      ]
    }
  ]
}""",
                encoding="utf-8",
            )
            legacy_xml = tmp_path / "legacy_v1.fcpxml"
            legacy_xml.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="CAM_A.MP4" start="0/1s" duration="30/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file:///Media/CAM_A.MP4"/>
    </asset>
  </resources>
  <library><event name="E"><project name="LegacyV1Mixed">
    <sequence format="r0" duration="20/1s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <asset-clip name="CAM_A_audible" ref="r1" offset="0/1s" start="0/1s" duration="4/1s" enabled="1"/>
        <asset-clip name="CAM_A_muted" ref="r1" offset="4/1s" start="4/1s" duration="4/1s" enabled="1">
          <adjust-volume amount="-96"/>
        </asset-clip>
        <asset-clip name="CAM_A_retimed" ref="r1" offset="8/1s" start="8/1s" duration="4/1s" enabled="1">
          <timeMap>
            <timept time="8/1s" value="8/1s" interp="linear"/>
            <timept time="12/1s" value="14/1s" interp="linear"/>
          </timeMap>
        </asset-clip>
        <asset-clip name="CAM_A_all_ch_disabled" ref="r1" offset="12/1s" start="12/1s" duration="4/1s" enabled="1">
          <audio-channel-source srcCh="1" enabled="0"/>
          <audio-channel-source srcCh="2" enabled="0"/>
        </asset-clip>
        <asset-clip name="CAM_A_partial_ch_enabled" ref="r1" offset="16/1s" start="16/1s" duration="4/1s" enabled="1">
          <audio-channel-source srcCh="1" enabled="1"/>
          <audio-channel-source srcCh="2" enabled="0"/>
        </asset-clip>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            rep = subtitle_qc.run_project_roughcut(fcpxml_path=str(legacy_xml), roughcut_dir=str(rc_dir))
            self.assertEqual(rep["projection_mode"], "legacy_v1_embedded")
            self.assertEqual(rep["stats"]["v1_clips_muted_skipped"], 2)
            self.assertEqual(len(rep["timeline_events"]), 2)
            self.assertEqual(rep["timeline_events"][0]["projected_text"], "正常有声台词")
            self.assertEqual(rep["timeline_events"][1]["projected_text"], "单通道保留应投影")
            self.assertEqual(len(rep["unmatched_v1_clips"]), 1)
            self.assertEqual(rep["unmatched_v1_clips"][0]["clip_name"], "CAM_A_retimed")
            self.assertEqual(rep["unmatched_v1_clips"][0]["reason"], "nonlinear_retimed_v1")

    def test_trimmed_segment_without_fine_units_and_hybrid_sync_unmatched_protocol(self) -> None:
        """1-frame (40ms@25fps) trim on segment-only Roughcut transcript withholds deleted text and preserves base-SRT anchor in hybrid sync."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rc_dir = tmp_path / "rc_seg_trim"
            (rc_dir / "transcripts" / "s_seg").mkdir(parents=True)
            (rc_dir / "project.json").write_text(
                json.dumps(
                    {
                        "settings": {"timebase": 120000},
                        "persons": {"p1": {"name": "主角"}},
                        "active_transcript_versions": {"s_seg": "v1"},
                        "sources": {
                            "s_seg": {
                                "source_id": "s_seg",
                                "locator": {"absolute_path": "/Raw/SEG_CAM.MP4"},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            # Segment 1 [0.00s..2.00s]: lacks fine_units; clip starts at 1/25s (0.04s) -> 1-frame trim -> MUST withhold!
            # Segment 2 [2.00s..4.00s]: has word-level fine_units -> projected cleanly!
            (rc_dir / "transcripts" / "s_seg" / "v1.json").write_text(
                json.dumps(
                    {
                        "segments": [
                            {
                                "person_id": "p1",
                                "start_ticks": 0,
                                "end_ticks": 240000,
                                "original_text": "被剪掉前段的整段文字",
                            },
                            {
                                "person_id": "p1",
                                "start_ticks": 240000,
                                "end_ticks": 480000,
                                "fine_units": [
                                    {"text": "后面正常词级", "start_ticks": 252000, "end_ticks": 468000}
                                ],
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            fcpxml = tmp_path / "trim_1f.fcpxml"
            fcpxml.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="SEG_CAM.MP4" start="0/1s" duration="10/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file:///Raw/SEG_CAM.MP4"/>
    </asset>
  </resources>
  <library><event name="E"><project name="Trim1Frame">
    <sequence format="r0" duration="99/25s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <asset-clip name="SEG_CAM.MP4" ref="r1" offset="0/1s" start="1/25s" duration="99/25s" enabled="1"/>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            rep = subtitle_qc.run_project_roughcut(fcpxml_path=str(fcpxml), roughcut_dir=str(rc_dir))
            self.assertEqual(rep["projection_mode"], "legacy_v1_embedded")
            self.assertEqual(rep["stats"]["partial_segments_unprojected_count"], 1)
            self.assertEqual(len(rep["timeline_events"]), 1)
            # Deleted segment text MUST NOT leak into projected_text!
            self.assertEqual(rep["timeline_events"][0]["projected_text"], "后面正常词级")
            self.assertEqual(len(rep["unmatched_v1_clips"]), 1)
            self.assertEqual(rep["unmatched_v1_clips"][0]["reason"], "partial_segment_without_fine_units")
            self.assertEqual(rep["unmatched_v1_clips"][0]["untrimmed_segment_text"], "被剪掉前段的整段文字")

            # Hybrid sync reads unmatched_v1_clips so base-SRT anchor for the trimmed segment window is preserved!
            proj_p = tmp_path / "proj_trim.json"
            proj_p.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
            base_srt = tmp_path / "base_trim.srt"
            base_srt.write_text(
                "1\n00:00:00,200 --> 00:00:01,900\n保留的后半句台词\n\n"
                "2\n00:00:02,060 --> 00:00:03,860\n后面正常词级\n",
                encoding="utf-8",
            )
            txt_p = tmp_path / "clean_trim.txt"
            txt_p.write_text("保留的后半句台词\n后面正常词级\n", encoding="utf-8")
            out_srt = tmp_path / "synced_trim.srt"
            sync_rep = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(txt_p),
                out_srt=str(out_srt),
                projected_path=str(proj_p),
                base_srt_path=str(base_srt),
                lint_after=True,
            )
            self.assertTrue(sync_rep["passed"], sync_rep)
            cues, _ = subtitle_qc.parse_srt(out_srt.read_text(encoding="utf-8"))
            self.assertEqual(cues[0]["start_ms"], 200)
            self.assertEqual(cues[0]["end_ms"], 1900)
            self.assertEqual(sync_rep["timing_sources_summary"].get("base_srt_anchor"), 1)
            self.assertEqual(sync_rep["timing_sources_summary"].get("projected_word"), 1)

    def test_de_di_de_review_list_zero_wordlist_and_no_substring_false_skips(self) -> None:
        """de_di_de_review_list must capture ALL structural particles (including tricky cross-word substrings & dangling '的')."""
        lines = [
            "我就觉得他特别的伟大",
            "毫不犹豫的冲上去救人",
            "这个项目的负责人来了",
            "小心地下楼别摔着",
            "认真地面对镜头说话",
            "他把活做得体面极了",
            "当时回来的时候",
            "如果换位思考的话",
            "这是他亲手做的",
            "第一件木雕作品",
            "脸有点白白的",
            "然后我们家女儿打电话",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "dedide.txt"
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rep = subtitle_qc.lint_subtitles(str(p), max_chars=13.0)
            self.assertTrue(rep["verdict"]["passed"], rep["blocking_violations"])

            items = rep["de_di_de_review_list"]
            by_line = {item["index"]: item["particle"] for item in items}
            self.assertEqual(by_line.get(1), "的")
            self.assertEqual(by_line.get(2), "的")
            self.assertEqual(by_line.get(3), "的")
            self.assertEqual(by_line.get(4), "地")
            self.assertEqual(by_line.get(5), "地")
            self.assertEqual(by_line.get(6), "得")
            self.assertNotIn(7, by_line)
            self.assertNotIn(8, by_line)
            self.assertEqual(by_line.get(9), "的")
            self.assertNotIn(11, by_line)
            self.assertEqual(rep["stats"]["de_di_de_review_count"], len(items))

            srt_p = Path(tmp) / "dedide.srt"
            srt_p.write_text(
                "1\n00:00:01,000 --> 00:00:03,000\n这个项目的负责人来了\n\n"
                "2\n00:00:03,100 --> 00:00:05,000\n小心地下楼别摔着\n",
                encoding="utf-8",
            )
            conv = subtitle_qc.run_srt_to_txt(
                srt_path=str(srt_p),
                out_txt=str(Path(tmp) / "dedide_out.txt"),
                lint_after=True,
                max_chars=13.0,
                width_mode="display",
            )
            self.assertTrue(conv["passed"])
            self.assertEqual(conv["de_di_de_review_count"], 2)

            # Also propagated via sync-txt-to-srt --lint
            sync_rep = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(Path(tmp) / "dedide_out.txt"),
                out_srt=str(Path(tmp) / "dedide_synced.srt"),
                base_srt_path=str(srt_p),
                lint_after=True,
            )
            self.assertTrue(sync_rep["passed"])
            self.assertEqual(sync_rep["de_di_de_review_count"], 2)

    def test_denoised_dangling_de_and_editorial_spotcheck_warnings(self) -> None:
        """Sentence-final modal '的' is de-noised; dangling modifiers, stacked 就, repeated 然后, and leading '对 ' warn."""
        lines = [
            "挺伟大的",
            "大家会理解的",
            "然后我们家女儿",
            "然后就给我打电话",
            "然后我就决定闭店",
            "免费给大家提供帮助的",
            "这个公益的队伍当中",
            "就一直就收藏下去",
            "就是过来就是照顾生意",
            "就是能帮一下就帮一下",
            "我们俩就吵起来 就老吵",
            "然后然后我就跑了",
            "对 我们是6月初租的店",
            "对",
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "editorial.txt"
            p.write_text("\n".join(lines) + "\n", encoding="utf-8")
            rep = subtitle_qc.lint_subtitles(str(p), max_chars=13.0)
            self.assertTrue(rep["verdict"]["passed"], rep["blocking_violations"])

            w_by_rule: dict[str, list[int]] = {}
            for w in rep["warnings"]:
                w_by_rule.setdefault(w["rule"], []).append(w["index"])

            self.assertNotIn(1, w_by_rule.get("dangling_tail_function_word", []))
            self.assertNotIn(2, w_by_rule.get("dangling_tail_function_word", []))
            self.assertIn(6, w_by_rule.get("dangling_tail_function_word", []))
            self.assertEqual(w_by_rule.get("stacked_inline_filler"), [8, 9])
            self.assertEqual(sorted(w_by_rule.get("repeated_ranhou_filler", [])), [3, 12])
            self.assertEqual(w_by_rule.get("dangling_leading_dui"), [13])

    def test_project_roughcut_boundary_words_audit_and_granularity(self) -> None:
        """boundary_words_audit flags true A2 audio cut edges (NOT mid-stem V1 visual cuts) and tags word vs segment granularity."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            rc_dir = tmp_path / "rc_bounds"
            for sid, seg_json in (
                (
                    "src_a",
                    '{"segments": [{"person_id": "p1", "start_ticks": 0, "end_ticks": 720000, '
                    '"fine_units": ['
                    '{"text": "入点边缘词", "start_ticks": 6000, "end_ticks": 120000}, '
                    '{"text": "中间画面切点前", "start_ticks": 348000, "end_ticks": 358000}, '
                    '{"text": "中间画面切点后", "start_ticks": 362000, "end_ticks": 480000}, '
                    '{"text": "出点边缘词", "start_ticks": 600000, "end_ticks": 714000}'
                    ']}]}',
                ),
                (
                    "src_seg",
                    '{"segments": [{"person_id": "p1", "start_ticks": 0, "end_ticks": 240000, '
                    '"original_text": "无词级整段文本"}]}',
                ),
            ):
                td = rc_dir / "transcripts" / sid
                td.mkdir(parents=True)
                (td / "v1.json").write_text(seg_json, encoding="utf-8")

            (rc_dir / "project.json").write_text(
                """{
  "settings": {"timebase": 120000},
  "persons": {"p1": {"name": "主角"}},
  "active_transcript_versions": {"src_a": "v1", "src_seg": "v1"},
  "sources": {
    "src_a": {"source_id": "src_a", "locator": {"absolute_path": "/Raw/CAM_A.MP4"}},
    "src_seg": {"source_id": "src_seg", "locator": {"absolute_path": "/Raw/CAM_SEG.MP4"}}
  }
}""",
                encoding="utf-8",
            )
            fcpxml = tmp_path / "bounds.fcpxml"
            fcpxml.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r_a" name="CAM_A.MP4" start="0/1s" duration="20/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file:///SSD/Raw/CAM_A.MP4"/>
    </asset>
    <asset id="r_stem" name="A2v10_continuous.wav" start="0/1s" duration="6/1s" hasAudio="1">
      <media-rep kind="original-media" src="file:///SSD/A2/A2v10_continuous.wav"/>
    </asset>
    <asset id="r_seg" name="CAM_SEG.MP4" start="0/1s" duration="10/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file:///SSD/Raw/CAM_SEG.MP4"/>
    </asset>
  </resources>
  <library><event name="E"><project name="BoundsTest">
    <sequence format="r0" duration="8/1s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <asset-clip name="CAM_A_part1" ref="r_a" offset="0/1s" start="0/1s" duration="3/1s" enabled="1">
          <adjust-volume amount="-96"/>
        </asset-clip>
        <asset-clip name="CAM_A_part2" ref="r_a" offset="3/1s" start="3/1s" duration="3/1s" enabled="1">
          <adjust-volume amount="-96"/>
        </asset-clip>
        <asset-clip name="CAM_SEG" ref="r_seg" offset="6/1s" start="0/1s" duration="2/1s" enabled="1">
          <adjust-volume amount="-96"/>
        </asset-clip>
        <gap name="AudioAnchor" offset="8/1s" start="8/1s" duration="0/1s">
          <spine lane="-1" offset="0/1s">
            <asset-clip name="A2v10_continuous.wav" ref="r_stem" offset="0/1s" start="0/1s" duration="6/1s" enabled="1"/>
            <asset-clip name="CAM_SEG.MP4" ref="r_seg" offset="6/1s" start="0/1s" duration="2/1s" enabled="1"/>
          </spine>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            rep = subtitle_qc.run_project_roughcut(
                fcpxml_path=str(fcpxml),
                roughcut_dir=str(rc_dir),
                boundary_margin_ms=120,
            )
            hits = rep["boundary_words_audit"]
            hit_texts = [(h["text"], h["edge"], h["boundary_kind"]) for h in hits]
            self.assertIn(("入点边缘词", "in", "a2_audio_cut"), hit_texts)
            self.assertIn(("出点边缘词", "out", "a2_audio_cut"), hit_texts)
            self.assertNotIn("中间画面切点前", [h["text"] for h in hits])
            self.assertNotIn("中间画面切点后", [h["text"] for h in hits])
            evs = rep["timeline_events"]
            self.assertEqual(evs[0]["words"][0]["granularity"], "word")
            self.assertEqual(evs[-1]["words"][0]["granularity"], "segment")

    def test_sync_txt_to_srt_global_chaining_hybrid_vo_overlap_and_granularity(self) -> None:
        """sync-txt-to-srt avoids greedy teaser cross-match, trims A2/VO partial overlap, flags repeats & coarse estimates."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proj_teaser = {
                "duration_sec": 20.0,
                "timeline_events": [
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 1000,
                        "speech_end_ms": 3000,
                        "words": [
                            {"text": "一定要", "start_ms": 1000, "end_ms": 1800, "granularity": "word"},
                            {"text": "坚持", "start_ms": 1800, "end_ms": 3000, "granularity": "word"},
                        ],
                    },
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 5000,
                        "speech_end_ms": 7200,
                        "words": [
                            {"text": "后来", "start_ms": 5000, "end_ms": 5600, "granularity": "word"},
                            {"text": "家人帮忙", "start_ms": 5600, "end_ms": 7200, "granularity": "word"},
                        ],
                    },
                    {
                        "kind": "narration_vo",
                        "timeline_start_ms": 7000,
                        "timeline_end_ms": 9500,
                    },
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 10000,
                        "speech_end_ms": 13000,
                        "words": [
                            {"text": "一定要", "start_ms": 10000, "end_ms": 11000, "granularity": "word"},
                            {"text": "坚持到底", "start_ms": 11000, "end_ms": 13000, "granularity": "word"},
                        ],
                    },
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 14000,
                        "speech_end_ms": 16500,
                        "words": [
                            {"text": "无词级整段粗估文本", "start_ms": 14000, "end_ms": 16500, "granularity": "segment"},
                        ],
                    },
                ],
                "unmatched_a2_clips": [],
            }
            proj_p = tmp_path / "proj.json"
            proj_p.write_text(json.dumps(proj_teaser, ensure_ascii=False), encoding="utf-8")

            base_srt_p = tmp_path / "base.srt"
            base_srt_p.write_text(
                "1\n00:00:01,000 --> 00:00:03,000\n一定要坚持\n\n"
                "2\n00:00:05,000 --> 00:00:07,000\n后来家人帮忙\n\n"
                "3\n00:00:07,000 --> 00:00:09,500\n那段日子并不容易\n\n"
                "4\n00:00:10,000 --> 00:00:13,000\n一定要坚持到底\n",
                encoding="utf-8",
            )
            txt_p = tmp_path / "edited.txt"
            txt_p.write_text(
                "\n".join(
                    [
                        "一定要坚持到底",
                        "后来全家支持我",
                        "那段日子并不容易",
                        "一定要坚持下去",
                        "无词级整段粗估文本",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            out_srt_p = tmp_path / "synced.srt"
            rep = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(txt_p),
                out_srt=str(out_srt_p),
                projected_path=str(proj_p),
                base_srt_path=str(base_srt_p),
                lint_after=True,
                max_chars=13.0,
                width_mode="display",
            )
            self.assertTrue(rep["passed"], rep)
            self.assertTrue(rep["out_srt_written"])
            cues, errs = subtitle_qc.parse_srt(out_srt_p.read_text(encoding="utf-8"))
            self.assertEqual(errs, [])
            self.assertEqual(len(cues), 5)
            self.assertLess(cues[0]["start_ms"], 1500)
            self.assertLess(cues[0]["end_ms"], 4000)
            self.assertGreaterEqual(cues[2]["start_ms"], cues[1]["end_ms"])
            self.assertGreaterEqual(cues[2]["start_ms"], 7000)
            self.assertLessEqual(cues[2]["end_ms"], 9800)
            self.assertGreaterEqual(cues[3]["start_ms"], 9800)
            self.assertLessEqual(cues[3]["end_ms"], 13500)
            review_by_idx = {r["index"]: r["reasons"] for r in rep["needs_timing_review"]}
            self.assertIn("coarse_segment_estimate", review_by_idx.get(5, []))
            self.assertEqual(rep["timing_granularity_summary"].get("segment_level"), 1)
            self.assertEqual(rep["timing_granularity_summary"].get("base_srt_cue_level"), 1)

            ambig_txt = tmp_path / "ambig.txt"
            ambig_txt.write_text("一定要坚持\n完全改写的新旁白\n", encoding="utf-8")
            rep_ambig = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(ambig_txt),
                out_srt=str(tmp_path / "ambig.srt"),
                projected_path=str(proj_p),
                lint_after=True,
            )
            self.assertTrue(rep_ambig["passed"], rep_ambig)
            ambig_reasons = {r["index"]: r["reasons"] for r in rep_ambig["needs_timing_review"]}
            self.assertIn("ambiguous_repeated_match", ambig_reasons.get(1, []))

            legacy_proj = {
                "duration_sec": 10.0,
                "timeline_events": [
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 1000,
                        "speech_end_ms": 4000,
                        "words": [
                            {"text": "这是旧缓存没有粒度字段的整句", "start_ms": 1000, "end_ms": 4000},
                        ],
                    }
                ],
            }
            leg_p = tmp_path / "legacy_proj.json"
            leg_p.write_text(json.dumps(legacy_proj, ensure_ascii=False), encoding="utf-8")
            leg_txt = tmp_path / "leg.txt"
            leg_txt.write_text("这是旧缓存没有粒度字段的\n整句\n", encoding="utf-8")
            rep_leg = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(leg_txt),
                out_srt=str(tmp_path / "leg.srt"),
                projected_path=str(leg_p),
                lint_after=True,
            )
            self.assertTrue(rep_leg["passed"], rep_leg)
            self.assertIn("legacy_unspecified", rep_leg["timing_granularity_summary"])
            self.assertNotIn("word_level", rep_leg["timing_granularity_summary"])
            leg_reasons = {r["index"]: r["reasons"] for r in rep_leg["needs_timing_review"]}
            self.assertIn("coarse_segment_estimate", leg_reasons.get(1, []))

    def test_sync_txt_to_srt_standalone_zero_gap_borrow_and_fail_closed(self) -> None:
        """Standalone base-SRT mode, zero-gap borrowing, zero-anchor fail-closed, lint & report-error protection, & collision guards."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            base_srt = tmp_path / "base_only.srt"
            base_srt.write_text(
                "1\n00:00:01,000 --> 00:00:04,000\n我们是六月初租下这个店面的\n\n"
                "2\n00:00:04,000 --> 00:00:07,000\n七月初店铺就开始试营业了\n",
                encoding="utf-8",
            )
            edited_txt = tmp_path / "edited_standalone.txt"
            edited_txt.write_text(
                "我们是六月初\n租下这个店面的\n中间补回一句漏听的台词\n七月初店铺就开始试营业\n",
                encoding="utf-8",
            )
            out_srt = tmp_path / "synced_standalone.srt"
            rep = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(edited_txt),
                out_srt=str(out_srt),
                base_srt_path=str(base_srt),
                lint_after=True,
            )
            self.assertTrue(rep["passed"], rep)
            self.assertTrue(rep["out_srt_written"])
            cues, errs = subtitle_qc.parse_srt(out_srt.read_text(encoding="utf-8"))
            self.assertEqual(errs, [])
            self.assertEqual(len(cues), 4)
            for i, c in enumerate(cues):
                self.assertGreater(c["end_ms"], c["start_ms"])
                if i > 0:
                    self.assertGreaterEqual(c["start_ms"], cues[i - 1]["end_ms"])
            rev = {r["index"]: r["reasons"] for r in rep["needs_timing_review"]}
            self.assertIn("zero_gap_borrowed_slot", rev.get(3, []))

            # Fail-closed 1: zero timing anchors MUST NOT clobber existing SRT
            empty_proj = tmp_path / "empty_proj.json"
            empty_proj.write_text(json.dumps({"timeline_events": []}), encoding="utf-8")
            protected_srt = tmp_path / "protected.srt"
            protected_srt.write_text("1\n00:00:01,000 --> 00:00:02,000\n原有合格字幕\n", encoding="utf-8")
            rep_zero = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(edited_txt),
                out_srt=str(protected_srt),
                projected_path=str(empty_proj),
                lint_after=True,
            )
            self.assertFalse(rep_zero["passed"])
            self.assertFalse(rep_zero["out_srt_written"])
            self.assertEqual(rep_zero["error"], "no_usable_timing_anchors")
            self.assertIn("原有合格字幕", protected_srt.read_text(encoding="utf-8"))

            # Fail-closed 2: TXT failing lint MUST NOT clobber existing SRT
            bad_txt = tmp_path / "bad_edited.txt"
            bad_txt.write_text("这一行有禁用问号？\n", encoding="utf-8")
            rep_bad = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(bad_txt),
                out_srt=str(protected_srt),
                base_srt_path=str(base_srt),
                lint_after=True,
            )
            self.assertFalse(rep_bad["passed"])
            self.assertFalse(rep_bad["out_srt_written"])
            self.assertIn("原有合格字幕", protected_srt.read_text(encoding="utf-8"))

            # Fail-closed 3: CLI refuses path collisions AND report write failures without clobbering existing SRT
            report_dir = tmp_path / "report_dir"
            report_dir.mkdir()
            for c_out_srt, c_report in (
                (str(base_srt), str(tmp_path / "r1.json")),
                (str(protected_srt), str(protected_srt)),
                (str(tmp_path / "new.srt"), str(edited_txt)),
                (str(protected_srt), str(report_dir)),
            ):
                proc = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS_DIR / "subtitle_qc.py"),
                        "sync-txt-to-srt",
                        "--txt",
                        str(edited_txt),
                        "--base-srt",
                        str(base_srt),
                        "--out-srt",
                        c_out_srt,
                        "--output",
                        c_report,
                        "--lint",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc.returncode, 0, f"Expected refusal for {(c_out_srt, c_report)}")
            self.assertIn("原有合格字幕", protected_srt.read_text(encoding="utf-8"))

    def test_sync_txt_to_srt_regressions_contiguity_eof_bound_mixed_granularity_and_split_adverbial(self) -> None:
        """Regression tests for contiguity DP, Fenwick pause boundaries, EOF clamping, mixed granularity, & split adverbials."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            proj_rep = {
                "duration_sec": 7.0,
                "timeline_events": [
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 1000,
                        "speech_end_ms": 2400,
                        "words": [
                            {"text": "一定要坚吃到底", "start_ms": 1000, "end_ms": 2400, "granularity": "word"},
                        ],
                    },
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 4000,
                        "speech_end_ms": 5400,
                        "words": [
                            {"text": "一定要坚持到底", "start_ms": 4000, "end_ms": 5400, "granularity": "word"},
                        ],
                    },
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 5600,
                        "speech_end_ms": 6000,
                        "words": [{"text": "好", "start_ms": 5600, "end_ms": 6000, "granularity": "word"}],
                    },
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 6200,
                        "speech_end_ms": 6600,
                        "words": [{"text": "好", "start_ms": 6200, "end_ms": 6600, "granularity": "word"}],
                    },
                ],
            }
            p_rep = tmp_path / "rep.json"
            p_rep.write_text(json.dumps(proj_rep, ensure_ascii=False), encoding="utf-8")
            t_rep = tmp_path / "rep.txt"
            t_rep.write_text("一定要坚持到底\n好\n", encoding="utf-8")
            out_rep = tmp_path / "rep.srt"
            r1 = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(t_rep), out_srt=str(out_rep), projected_path=str(p_rep), lint_after=True
            )
            self.assertTrue(r1["passed"], r1)
            cues1, _ = subtitle_qc.parse_srt(out_rep.read_text(encoding="utf-8"))
            self.assertGreaterEqual(cues1[0]["start_ms"], 3900)
            self.assertLessEqual(cues1[0]["end_ms"], 5500)
            rev1 = {r["index"]: r["reasons"] for r in r1["needs_timing_review"]}
            self.assertIn("ambiguous_repeated_match", rev1.get(2, []))

            old_long_base = tmp_path / "old_long.srt"
            old_long_base.write_text(
                "1\n00:00:04,000 --> 00:00:05,400\n一定要坚持到底\n\n"
                "2\n00:00:08,500 --> 00:00:09,500\n旧版尾段已经被剪掉了\n",
                encoding="utf-8",
            )
            t_eof = tmp_path / "eof.txt"
            t_eof.write_text("一定要坚持到底\n旧版尾段已经被剪掉了\n", encoding="utf-8")
            out_eof = tmp_path / "eof.srt"
            r2 = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(t_eof),
                out_srt=str(out_eof),
                projected_path=str(p_rep),
                base_srt_path=str(old_long_base),
                lint_after=True,
            )
            if r2["passed"]:
                cues2, _ = subtitle_qc.parse_srt(out_eof.read_text(encoding="utf-8"))
                for c in cues2:
                    self.assertLessEqual(c["end_ms"], 7000)
                rev2 = {r["index"]: r["reasons"] for r in r2["needs_timing_review"]}
                self.assertIn("boundary_extrapolated", rev2.get(2, []))
            else:
                self.assertFalse(r2["out_srt_written"])

            proj_mix = {
                "duration_sec": 10.0,
                "timeline_events": [
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 1000,
                        "speech_end_ms": 5000,
                        "words": [
                            {"text": "我们", "start_ms": 1000, "end_ms": 1600, "granularity": "word"},
                            {"text": "今天", "start_ms": 1600, "end_ms": 2200, "granularity": "word"},
                            {"text": "去镇上", "start_ms": 2200, "end_ms": 5000, "granularity": "segment"},
                        ],
                    }
                ],
            }
            p_mix = tmp_path / "mix_gran.json"
            p_mix.write_text(json.dumps(proj_mix, ensure_ascii=False), encoding="utf-8")
            t_mix = tmp_path / "mix_gran.txt"
            t_mix.write_text("我们今天去镇上\n", encoding="utf-8")
            r3 = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(t_mix), out_srt=str(tmp_path / "mix_gran.srt"), projected_path=str(p_mix), lint_after=True
            )
            self.assertTrue(r3["passed"], r3)
            self.assertEqual(r3["timing_granularity_summary"], {"segment_level": 1})
            rev3 = {r["index"]: r["reasons"] for r in r3["needs_timing_review"]}
            self.assertIn("coarse_segment_estimate", rev3.get(1, []))

            t_adv = tmp_path / "split_adv.txt"
            t_adv.write_text("我刚才仔细的\n把视频看完了\n我们一直很认真的\n对待这份工作\n", encoding="utf-8")
            r4 = subtitle_qc.lint_subtitles(str(t_adv), max_chars=13.0)
            self.assertTrue(r4["verdict"]["passed"])
            dangling_idxs = [w["index"] for w in r4["warnings"] if w["rule"] == "dangling_tail_function_word"]
            self.assertEqual(dangling_idxs, [1, 3])
            self.assertEqual([it["index"] for it in r4["de_di_de_review_list"]], [1, 3])

            proj_restart = {
                "duration_sec": 10.0,
                "timeline_events": [
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 1000,
                        "speech_end_ms": 4250,
                        "words": [
                            {"text": "后来我就说", "start_ms": 1000, "end_ms": 1900, "granularity": "word"},
                            {"text": "一定要坚", "start_ms": 1900, "end_ms": 2600, "granularity": "word"},
                            {"text": "一定要坚持到底", "start_ms": 2850, "end_ms": 4250, "granularity": "word"},
                        ],
                    }
                ],
            }
            p_rst = tmp_path / "restart.json"
            p_rst.write_text(json.dumps(proj_restart, ensure_ascii=False), encoding="utf-8")
            t_rst = tmp_path / "restart.txt"
            t_rst.write_text("后来我就说\n一定要坚持到底\n", encoding="utf-8")
            out_rst = tmp_path / "restart.srt"
            r5 = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(t_rst), out_srt=str(out_rst), projected_path=str(p_rst), lint_after=True
            )
            self.assertTrue(r5["passed"], r5)
            cues5, _ = subtitle_qc.parse_srt(out_rst.read_text(encoding="utf-8"))
            self.assertEqual(cues5[1]["start_ms"], 2850)
            self.assertEqual(cues5[1]["end_ms"], 4250)

            pad_words = [
                {"text": f"测试背景句子{idx:03d}", "start_ms": 5000 + idx * 500, "end_ms": 5400 + idx * 500, "granularity": "word"}
                for idx in range(55)
            ]
            proj_restart_long = {
                "duration_sec": 60.0,
                "timeline_events": [
                    proj_restart["timeline_events"][0],
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 5000,
                        "speech_end_ms": 33000,
                        "words": pad_words,
                    },
                ],
            }
            p_rst_l = tmp_path / "restart_long.json"
            p_rst_l.write_text(json.dumps(proj_restart_long, ensure_ascii=False), encoding="utf-8")
            t_rst_l = tmp_path / "restart_long.txt"
            t_rst_l.write_text(
                "后来我就说\n一定要坚持到底\n" + "\n".join(w["text"] for w in pad_words) + "\n",
                encoding="utf-8",
            )
            out_rst_l = tmp_path / "restart_long.srt"
            r5_l = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(t_rst_l), out_srt=str(out_rst_l), projected_path=str(p_rst_l), lint_after=True
            )
            self.assertTrue(r5_l["passed"], r5_l)
            cues5_l, _ = subtitle_qc.parse_srt(out_rst_l.read_text(encoding="utf-8"))
            self.assertEqual(cues5_l[1]["start_ms"], 2850)
            self.assertEqual(cues5_l[1]["end_ms"], 4250)

            proj_vo_hao = {
                "duration_sec": 5.0,
                "timeline_events": [
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 1000,
                        "speech_end_ms": 1400,
                        "words": [{"text": "好", "start_ms": 1000, "end_ms": 1400, "granularity": "word"}],
                    },
                    {"kind": "narration_vo", "timeline_start_ms": 2500, "timeline_end_ms": 3000},
                    {"kind": "narration_vo", "timeline_start_ms": 4000, "timeline_end_ms": 5000},
                ],
            }
            p_vh = tmp_path / "vo_hao.json"
            p_vh.write_text(json.dumps(proj_vo_hao, ensure_ascii=False), encoding="utf-8")
            b_vh = tmp_path / "vo_hao.srt"
            b_vh.write_text(
                "1\n00:00:02,500 --> 00:00:03,000\n好\n\n"
                "2\n00:00:04,000 --> 00:00:06,000\n收尾解说句\n",
                encoding="utf-8",
            )
            t_vh = tmp_path / "vo_hao.txt"
            t_vh.write_text("好\n收尾解说句\n", encoding="utf-8")
            out_vh = tmp_path / "vo_hao_out.srt"
            r6 = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(t_vh),
                out_srt=str(out_vh),
                projected_path=str(p_vh),
                base_srt_path=str(b_vh),
                lint_after=True,
            )
            self.assertTrue(r6["passed"], r6)
            rev6 = {r["index"]: r["reasons"] for r in r6["needs_timing_review"]}
            self.assertIn("ambiguous_repeated_match", rev6.get(1, []))
            self.assertIn("clamped_to_timeline_end", rev6.get(2, []))
            cues6, _ = subtitle_qc.parse_srt(out_vh.read_text(encoding="utf-8"))
            self.assertEqual(cues6[1]["end_ms"], 5000)

    def test_verify_round1_fixes_pathmap_synced_a2_token_gap_channels_and_neg_lanes(self) -> None:
        """Regression tests for all 5 Advisor VERIFY R1 findings."""
        import re

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 1. --path-map MUST still protect original unmapped FCPXML media paths from --out-wav / --output overwrite
            orig_dir = tmp_path / "orig_drive"
            work_dir = tmp_path / "work_drive"
            orig_dir.mkdir()
            work_dir.mkdir()
            orig_wav = orig_dir / "speech.wav"
            work_wav = work_dir / "speech.wav"
            _make_sine_wav(orig_wav, 440)
            work_wav.write_bytes(orig_wav.read_bytes())
            orig_bytes = orig_wav.read_bytes()

            pm_xml = tmp_path / "pathmap.fcpxml"
            pm_xml.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="speech.wav" start="0/1s" duration="25/25s" hasAudio="1">
      <media-rep kind="original-media" src="file://{orig_wav}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="PathMapGuard">
    <sequence format="r0" duration="25/25s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <gap name="Gap" offset="0/1s" start="0/1s" duration="25/25s"/>
        <gap name="AudioTracksAnchor" offset="25/25s" start="25/25s" duration="0/1s">
          <spine lane="-1" offset="0/1s">
            <asset-clip name="speech.wav" ref="r1" offset="0/1s" start="0/1s" duration="25/25s" enabled="1"/>
          </spine>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            for bad_wav, bad_json in (
                (str(orig_wav), str(tmp_path / "r1.json")),
                (str(tmp_path / "ok1.wav"), str(orig_wav)),
                (str(work_wav), str(tmp_path / "r2.json")),
            ):
                proc_pm = subprocess.run(
                    [
                        sys.executable,
                        str(SCRIPTS_DIR / "subtitle_qc.py"),
                        "extract-speech-stem",
                        "--fcpxml",
                        str(pm_xml),
                        "--path-map",
                        f"{orig_dir}={work_dir}",
                        "--lanes",
                        "-1,-2",
                        "--out-wav",
                        bad_wav,
                        "--output",
                        bad_json,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(proc_pm.returncode, 0, f"Expected collision refusal for {(bad_wav, bad_json)}")
            self.assertEqual(orig_wav.read_bytes(), orig_bytes)

            # 2. Space-separated negative lane list `--lanes -1,-2` succeeds cleanly via CLI
            neg_out = tmp_path / "neg_lanes_ok.wav"
            neg_rep = tmp_path / "neg_lanes_ok.json"
            proc_neg = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "subtitle_qc.py"),
                    "extract-speech-stem",
                    "--fcpxml",
                    str(pm_xml),
                    "--path-map",
                    f"{orig_dir}={work_dir}",
                    "--lanes",
                    "-1,-2",
                    "--out-wav",
                    str(neg_out),
                    "--output",
                    str(neg_rep),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_neg.returncode, 0, proc_neg.stderr)
            self.assertTrue(neg_out.is_file())

            # 3. Disabled individual <audio-channel-source srcCh="2" enabled="0"/> MUST NOT bleed into rendered WAV!
            #    Build stereo WAV: Ch1 (left) = digital silence, Ch2 (right) = loud 880Hz sine (-2 dBFS).
            dual_wav = tmp_path / "dual_ch.wav"
            proc_gen = subprocess.run(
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
                    "anullsrc=r=48000:cl=mono:d=1.0",
                    "-f",
                    "lavfi",
                    "-i",
                    "sine=frequency=880:sample_rate=48000:duration=1.0",
                    "-filter_complex",
                    "[0:a][1:a]amerge=inputs=2[out]",
                    "-map",
                    "[out]",
                    "-c:a",
                    "pcm_s24le",
                    str(dual_wav),
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_gen.returncode, 0, proc_gen.stderr)
            ch_xml = tmp_path / "partial_ch.fcpxml"
            ch_xml.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r1" name="dual_ch.wav" start="0/1s" duration="25/25s" hasAudio="1">
      <media-rep kind="original-media" src="file://{dual_wav}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="PartialChannelExclusion">
    <sequence format="r0" duration="25/25s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <asset-clip name="dual_ch.wav" ref="r1" offset="0/1s" start="0/1s" duration="25/25s" enabled="1">
          <audio-channel-source srcCh="1" enabled="1"/>
          <audio-channel-source srcCh="2" enabled="0"/>
        </asset-clip>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            ch_stem = tmp_path / "ch1_only_stem.wav"
            rep_ch = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(ch_xml),
                out_wav=str(ch_stem),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertTrue(rep_ch["passed"], rep_ch)
            # Measure overall peak of rendered ch1_only_stem.wav -> MUST be -inf (Ch2 880Hz fully excluded!)
            proc_astats = subprocess.run(
                [
                    "ffmpeg",
                    "-nostdin",
                    "-hide_banner",
                    "-i",
                    str(ch_stem),
                    "-af",
                    "astats=measure_perchannel=0:measure_overall=Peak_level",
                    "-f",
                    "null",
                    "-",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc_astats.returncode, 0, proc_astats.stderr)
            peaks = re.findall(r"Peak level dB:\s*([-+]?\d+(?:\.\d+)?|-inf)", proc_astats.stderr, re.IGNORECASE)
            self.assertTrue(peaks, proc_astats.stderr)
            self.assertTrue(
                peaks[-1].lower() == "-inf" or float(peaks[-1]) < -80.0,
                f"Disabled Ch2 bled into speech stem! Peak={peaks[-1]} dB",
            )

            # 4. Processed A2 WAV over muted synced <clip><video ref="r_cam"/><audio ref="r_rec" start="2s"/></clip>
            #    MUST look up Roughcut transcript via r_rec (and clip strictly to A2 window)!
            rc_dir = tmp_path / "rc_synced_a2"
            (rc_dir / "transcripts" / "src_rec").mkdir(parents=True)
            (rc_dir / "project.json").write_text(
                json.dumps(
                    {
                        "settings": {"timebase": 120000},
                        "persons": {"p1": {"name": "受访者"}},
                        "active_transcript_versions": {"src_rec": "v1"},
                        "sources": {
                            "src_rec": {
                                "source_id": "src_rec",
                                "locator": {"absolute_path": "/Audio/ext_rec.wav"},
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            (rc_dir / "transcripts" / "src_rec" / "v1.json").write_text(
                json.dumps(
                    {
                        "segments": [
                            {
                                "person_id": "p1",
                                "start_ticks": 240000,
                                "end_ticks": 960000,
                                "fine_units": [
                                    {"text": "前边缘被裁", "start_ticks": 264000, "end_ticks": 336000},
                                    {"text": "外录同步核心句", "start_ticks": 420000, "end_ticks": 660000},
                                    {"text": "尾边缘被裁", "start_ticks": 840000, "end_ticks": 924000},
                                ],
                            }
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            synced_a2_xml = tmp_path / "synced_a2.fcpxml"
            synced_a2_xml.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r_cam" name="CAM_VIDEO.MP4" start="0/1s" duration="20/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file:///Media/CAM_VIDEO.MP4"/>
    </asset>
    <asset id="r_rec" name="ext_rec.wav" start="0/1s" duration="20/1s" hasAudio="1">
      <media-rep kind="original-media" src="file:///Audio/ext_rec.wav"/>
    </asset>
    <asset id="r_stem" name="A2_denoised.wav" start="0/1s" duration="6/1s" hasAudio="1">
      <media-rep kind="original-media" src="file:///A2/A2_denoised.wav"/>
    </asset>
  </resources>
  <library><event name="E"><project name="SyncedClipA2Fallback">
    <sequence format="r0" duration="6/1s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <clip name="SyncedInterview" offset="0/1s" start="0/1s" duration="6/1s" enabled="1">
          <video ref="r_cam" offset="0/1s" start="10/1s" duration="6/1s"/>
          <audio ref="r_rec" offset="0/1s" start="2/1s" duration="6/1s">
            <adjust-volume amount="-96"/>
          </audio>
        </clip>
        <gap name="AudioTracksAnchor" offset="6/1s" start="6/1s" duration="0/1s">
          <spine lane="-1" offset="0/1s">
            <gap offset="0/1s" start="0/1s" duration="1/1s"/>
            <asset-clip name="A2_denoised.wav" ref="r_stem" offset="1/1s" start="0/1s" duration="3/1s" enabled="1"/>
          </spine>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            rep_sa2 = subtitle_qc.run_project_roughcut(
                fcpxml_path=str(synced_a2_xml), roughcut_dir=str(rc_dir)
            )
            self.assertEqual(rep_sa2["projection_mode"], "dedicated_a2")
            self.assertEqual(len(rep_sa2["unmatched_a2_clips"]), 0)
            self.assertEqual(len(rep_sa2["timeline_events"]), 1)
            self.assertEqual(rep_sa2["timeline_events"][0]["projected_text"], "外录同步核心句")
            self.assertEqual(rep_sa2["timeline_events"][0]["source_id"], "src_rec")

            # 5. Hybrid sync-txt-to-srt token-level coverage: base_srt cue inside a silent ASR-miss gap
            #    of a long projected span MUST NOT be suppressed by an earlier repeat in the same span!
            proj_gap = {
                "duration_sec": 22.0,
                "timeline_events": [
                    {
                        "kind": "sync_dialogue",
                        "a2_active": True,
                        "speech_start_ms": 1000,
                        "speech_end_ms": 20000,
                        "words": [
                            {"text": "我们再等等", "start_ms": 1000, "end_ms": 3000, "granularity": "word"},
                            {"text": "先看看情况", "start_ms": 3200, "end_ms": 5000, "granularity": "word"},
                            {"text": "最后还是出发了", "start_ms": 18000, "end_ms": 20000, "granularity": "word"},
                        ],
                    }
                ],
            }
            pg_p = tmp_path / "proj_gap.json"
            pg_p.write_text(json.dumps(proj_gap, ensure_ascii=False), encoding="utf-8")
            bg_srt = tmp_path / "base_gap.srt"
            bg_srt.write_text(
                "1\n00:00:03,200 --> 00:00:05,000\n先看看情况\n\n"
                "2\n00:00:12,000 --> 00:00:15,000\n我们再等等\n\n"
                "3\n00:00:18,000 --> 00:00:20,000\n最后还是出发了\n",
                encoding="utf-8",
            )
            tg_txt = tmp_path / "gap.txt"
            tg_txt.write_text("先看看情况\n我们再等等\n最后还是出发了\n", encoding="utf-8")
            out_gap_srt = tmp_path / "gap_out.srt"
            r_gap = subtitle_qc.run_sync_txt_to_srt(
                txt_path=str(tg_txt),
                out_srt=str(out_gap_srt),
                projected_path=str(pg_p),
                base_srt_path=str(bg_srt),
                lint_after=True,
            )
            self.assertTrue(r_gap["passed"], r_gap)
            cues_gap, _ = subtitle_qc.parse_srt(out_gap_srt.read_text(encoding="utf-8"))
            # Cue 2 ("我们再等等") sits between "先看看情况" (3.2..5s) and "最后还是出发了" (18..20s)
            # -> MUST align to the 12..15s base_srt anchor, NOT get dropped or snapped back to 1..3s!
            self.assertEqual(cues_gap[1]["start_ms"], 12000)
            self.assertEqual(cues_gap[1]["end_ms"], 15000)

    def test_verify_round2_fixes_empty_synced_a1_fallback_and_multi_audio_clip_channels(self) -> None:
        """Regression tests for Advisor VERIFY R2 P1 findings:
        1. Synced <clip> external audio with zero words in A2 window MUST fall back to V1 transcript (not mask it).
        2. Multi-<audio> <clip> with outer partial <audio-channel-source> maps composite channels per child
           (excluding disabled mono sources) and fails closed when composite channel counts are unknown.
        """
        import re

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 1. Empty synced external audio window falls back to V1 transcript cleanly
            rc_dir = tmp_path / "rc_fallback"
            for sid, fus in (
                ("src_rec", [{"text": "很远之外的词", "start_ticks": 1200000, "end_ticks": 1320000}]),
                ("src_cam", [{"text": "机内参考保留句", "start_ticks": 1380000, "end_ticks": 1560000}]),
            ):
                td = rc_dir / "transcripts" / sid
                td.mkdir(parents=True)
                (td / "v1.json").write_text(
                    json.dumps(
                        {
                            "segments": [
                                {
                                    "person_id": "p1",
                                    "start_ticks": fus[0]["start_ticks"],
                                    "end_ticks": fus[-1]["end_ticks"],
                                    "fine_units": fus,
                                }
                            ]
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
            (rc_dir / "project.json").write_text(
                json.dumps(
                    {
                        "settings": {"timebase": 120000},
                        "persons": {"p1": {"name": "受访者"}},
                        "active_transcript_versions": {"src_rec": "v1", "src_cam": "v1"},
                        "sources": {
                            "src_rec": {"source_id": "src_rec", "locator": {"absolute_path": "/Audio/ext_rec.wav"}},
                            "src_cam": {"source_id": "src_cam", "locator": {"absolute_path": "/Media/CAM_REF.MP4"}},
                        },
                    }
                ),
                encoding="utf-8",
            )
            fb_xml = tmp_path / "a1_empty_fallback.fcpxml"
            fb_xml.write_text(
                """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r_cam" name="CAM_REF.MP4" start="0/1s" duration="30/1s" hasVideo="1" hasAudio="1" format="r0">
      <media-rep kind="original-media" src="file:///Media/CAM_REF.MP4"/>
    </asset>
    <asset id="r_rec" name="ext_rec.wav" start="0/1s" duration="30/1s" hasAudio="1">
      <media-rep kind="original-media" src="file:///Audio/ext_rec.wav"/>
    </asset>
    <asset id="r_stem" name="A2_denoised.wav" start="0/1s" duration="6/1s" hasAudio="1">
      <media-rep kind="original-media" src="file:///A2/A2_denoised.wav"/>
    </asset>
  </resources>
  <library><event name="E"><project name="EmptyA1Fallback">
    <sequence format="r0" duration="6/1s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <clip name="SyncedShot" offset="0/1s" start="0/1s" duration="6/1s" enabled="1">
          <video ref="r_cam" offset="0/1s" start="10/1s" duration="6/1s"/>
          <audio ref="r_rec" offset="0/1s" start="0/1s" duration="6/1s">
            <adjust-volume amount="-96"/>
          </audio>
        </clip>
        <gap name="AudioTracksAnchor" offset="6/1s" start="6/1s" duration="0/1s">
          <spine lane="-1" offset="0/1s">
            <gap offset="0/1s" start="0/1s" duration="1/1s"/>
            <asset-clip name="A2_denoised.wav" ref="r_stem" offset="1/1s" start="0/1s" duration="3/1s" enabled="1"/>
          </spine>
        </gap>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            rep_fb = subtitle_qc.run_project_roughcut(fcpxml_path=str(fb_xml), roughcut_dir=str(rc_dir))
            self.assertEqual(len(rep_fb["timeline_events"]), 1)
            self.assertEqual(rep_fb["timeline_events"][0]["projected_text"], "机内参考保留句")
            self.assertEqual(rep_fb["timeline_events"][0]["source_id"], "src_cam")

            # 2. Multi-<audio> <clip> with two separate mono sources (r_lav=silence, r_scratch=880Hz)
            #    and outer <audio-channel-source srcCh="1" enabled="1"/> + <audio-channel-source srcCh="2" enabled="0"/>
            lav_mono = tmp_path / "lav_mono.wav"
            scratch_mono = tmp_path / "scratch_mono.wav"
            proc_lav = subprocess.run(
                [
                    "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono:d=1.0",
                    "-c:a", "pcm_s24le", str(lav_mono),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_lav.returncode, 0, proc_lav.stderr)
            proc_scr = subprocess.run(
                [
                    "ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error",
                    "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000:duration=1.0",
                    "-ac", "1", "-c:a", "pcm_s24le", str(scratch_mono),
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_scr.returncode, 0, proc_scr.stderr)

            multi_known_xml = tmp_path / "multi_audio_known.fcpxml"
            multi_known_xml.write_text(
                f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE fcpxml>
<fcpxml version="1.10">
  <resources>
    <format id="r0" name="FFVideoFormat1080p25" frameDuration="1/25s" width="1920" height="1080"/>
    <asset id="r_lav" name="lav_mono.wav" start="0/1s" duration="25/25s" hasAudio="1" audioChannels="1">
      <media-rep kind="original-media" src="file://{lav_mono}"/>
    </asset>
    <asset id="r_scr" name="scratch_mono.wav" start="0/1s" duration="25/25s" hasAudio="1" audioChannels="1">
      <media-rep kind="original-media" src="file://{scratch_mono}"/>
    </asset>
  </resources>
  <library><event name="E"><project name="MultiAudioClipKnown">
    <sequence format="r0" duration="25/25s" tcStart="0/1s" tcFormat="NDF">
      <spine>
        <clip name="SyncedDualMono" offset="0/1s" start="0/1s" duration="25/25s" enabled="1">
          <audio ref="r_lav" offset="0/1s" start="0/1s" duration="25/25s"/>
          <audio ref="r_scr" offset="0/1s" start="0/1s" duration="25/25s"/>
          <audio-channel-source srcCh="1" enabled="1"/>
          <audio-channel-source srcCh="2" enabled="0"/>
        </clip>
      </spine>
    </sequence>
  </project></event></library>
</fcpxml>
""",
                encoding="utf-8",
            )
            multi_stem = tmp_path / "multi_known_stem.wav"
            rep_mk = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(multi_known_xml),
                out_wav=str(multi_stem),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertTrue(rep_mk["passed"], rep_mk)
            self.assertEqual(rep_mk["speech_clips_rendered"], 1)
            proc_astats = subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-hide_banner", "-i", str(multi_stem),
                    "-af", "astats=measure_perchannel=0:measure_overall=Peak_level", "-f", "null", "-",
                ],
                capture_output=True, text=True, check=False,
            )
            peaks = re.findall(r"Peak level dB:\s*([-+]?\d+(?:\.\d+)?|-inf)", proc_astats.stderr, re.IGNORECASE)
            self.assertTrue(peaks and (peaks[-1].lower() == "-inf" or float(peaks[-1]) < -80.0), peaks)

            # Also verify FCPXML 1.10 `active="0"` disables the scratch mono source identically to `enabled="0"`
            multi_active_xml = tmp_path / "multi_audio_active0.fcpxml"
            multi_active_xml.write_text(
                multi_known_xml.read_text(encoding="utf-8").replace('enabled="0"', 'active="0"'),
                encoding="utf-8",
            )
            multi_active_stem = tmp_path / "multi_active0_stem.wav"
            rep_ma = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(multi_active_xml),
                out_wav=str(multi_active_stem),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertTrue(rep_ma["passed"], rep_ma)
            self.assertEqual(rep_ma["speech_clips_rendered"], 1)
            proc_astats_a = subprocess.run(
                [
                    "ffmpeg", "-nostdin", "-hide_banner", "-i", str(multi_active_stem),
                    "-af", "astats=measure_perchannel=0:measure_overall=Peak_level", "-f", "null", "-",
                ],
                capture_output=True, text=True, check=False,
            )
            peaks_a = re.findall(r"Peak level dB:\s*([-+]?\d+(?:\.\d+)?|-inf)", proc_astats_a.stderr, re.IGNORECASE)
            self.assertTrue(peaks_a and (peaks_a[-1].lower() == "-inf" or float(peaks_a[-1]) < -80.0), peaks_a)

            # Unknown channel counts across multiple <audio> children + outer partial disable -> fail closed!
            multi_unknown_xml = tmp_path / "multi_audio_unknown.fcpxml"
            multi_unknown_xml.write_text(
                multi_known_xml.read_text(encoding="utf-8").replace(' audioChannels="1"', ""),
                encoding="utf-8",
            )
            never_multi_wav = tmp_path / "never_multi.wav"
            rep_mu = subtitle_qc.run_extract_speech_stem(
                fcpxml_path=str(multi_unknown_xml),
                out_wav=str(never_multi_wav),
                lanes=None,
                sample_rate=48000,
                path_maps=[],
                strict_missing=True,
            )
            self.assertFalse(rep_mu["passed"])
            self.assertFalse(rep_mu["out_wav_written"])
            self.assertEqual(rep_mu["unverified_nonlinear_clips_count"], 2)
            self.assertEqual(
                rep_mu["unverified_nonlinear_clips"][0]["reason"],
                "ambiguous_multistream_audio_channel_layout",
            )


if __name__ == "__main__":
    unittest.main()
