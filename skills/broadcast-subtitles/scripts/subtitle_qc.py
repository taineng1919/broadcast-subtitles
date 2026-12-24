#!/usr/bin/env python3
"""Standalone broadcast Chinese subtitle linter, Roughcut projector, bidirectional TXT<->SRT syncer, and speech stem extractor.

Zero external Python dependencies (Python 3.10+ stdlib only; `ffmpeg` is required only for `extract-speech-stem`).

Subcommands:
- project-roughcut:    Project existing word-level ASR transcripts from an upstream Roughcut project
                       directly onto the final timeline's exact FCPXML cut windows (A2-driven by
                       default with Resolve 21+ SecSpine support, cross-platform duplicate-basename
                       disambiguation, cut-boundary word audit, granularity tags, trimmed segment
                       protection, and legacy V1 embedded compatibility).
- extract-speech-stem: Render a clean 48kHz speech WAV from Info.fcpxml for external/cloud ASR
                       (`--lanes auto` selects canonical A2+A3 on 6-track mixes — both legacy 6,7
                       and Resolve 21+ Tail-Gap SecSpine -1,-2 — or falls back to standard lane<=0
                       audio on ordinary Roughcut/FCP exports; fails closed on missing or nonlinear
                       speech clips without clobbering existing WAV deliverables).
- lint:                Deterministically verify broadcast TV caption text (.txt or .srt) against:
                       - Max visual character width per line (default 13.0, NFC-normalized)
                       - Punctuation whitelist (only paired 《》, “”, （）, single-colon ASCII score ':'
                         strictly inside numeric scores like 15:13, and single ASCII space for pauses;
                         forbids ？, ！, 。, ，, 、, ；, ：, chained colons, ——, ……, half-width (),
                         ASCII quotes, full-width spaces)
                       - Zero leading/trailing/double spaces & balanced/non-empty 《》/“”/（） pairs
                       - Single-line cues, monotonic non-overlapping SRT timecodes, reading speed
                         (--max-cps) & cue length (--max-cue-ms) alerts, zero-wordlist de/di/de
                         review extraction (de_di_de_review_list), and editorial audits (parenthetical
                         clarifications, suspicious dialogue quotes, casual English greetings,
                         informational Latin token casing audit, de-noised dangling tails, stacked
                         inline fillers, repeated 然后 runs, dangling leading 对)
- srt-to-txt:          Validate .srt and derive 1:1 pure line-by-line broadcast .txt without clobbering
                       existing outputs on failure or colliding paths.
- sync-txt-to-srt:     Monotonically align a clean/edited .txt caption script back to timed .srt cues
                       using projected Roughcut word timestamps and/or a base .srt via boundary-aware
                       short DP and O(S log M) Fenwick weighted anchor chaining (fail-closed on zero
                       anchors, unplaceable lines, collisions, or --lint failure).
"""

from __future__ import annotations

import argparse
import dataclasses
import difflib
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import unicodedata
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

# ---------------------------------------------------------------------------
# Self-contained FCPXML, path-safety & atomic JSON utilities (stdlib-only)
# ---------------------------------------------------------------------------

BATCH_SIZE = 24


def parse_rational_seconds(value: str | None) -> Fraction:
    """Parse an FCPXML rational time string (e.g. '362/25s', '720/1s', '0s') into Fraction seconds."""
    if not value:
        return Fraction(0)
    raw = value.strip()
    if raw.endswith("s"):
        raw = raw[:-1].strip()
    if not raw:
        return Fraction(0)
    return Fraction(raw)


def parse_db(value: str | None, default: float = 0.0) -> float:
    """Parse FCPXML volume dB attribute (e.g. '-17.6', '-96dB', '+2.5dB')."""
    if value is None:
        return default
    raw = value.strip()
    if raw.lower().endswith("db"):
        raw = raw[:-2].strip()
    if not raw:
        return default
    return float(raw)


def rational_to_frames(seconds: Fraction, fps: Fraction) -> int:
    """Convert exact rational seconds to nearest integer timeline frame count."""
    return int(round(seconds * fps))


def frames_to_tc(frame: int, fps: Fraction) -> str:
    """Format a frame offset into non-drop HH:MM:SS:FF timecode."""
    fps_int = max(1, int(round(float(fps))))
    sign = "-" if frame < 0 else ""
    total = abs(frame)
    ff = total % fps_int
    total_sec = total // fps_int
    ss = total_sec % 60
    mm = (total_sec // 60) % 60
    hh = total_sec // 3600
    return f"{sign}{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def normalize_media_path(uri_or_path: str) -> str:
    """Decode file:// URI or filesystem path into a normalized path string (Windows & POSIX safe)."""
    if not uri_or_path:
        return ""
    if uri_or_path.startswith("file://"):
        parsed = urlparse(uri_or_path)
        decoded = unquote(parsed.path)
        # On Windows file:///C:/... leaves a leading slash before drive letter
        if re.match(r"^/[A-Za-z]:/", decoded):
            return decoded[1:]
        return decoded
    return uri_or_path


def apply_path_maps(path: str, path_maps: list[tuple[str, str]]) -> str:
    """Apply ordered prefix remappings (e.g. remote volume path -> local path)."""
    for src_prefix, dst_prefix in path_maps:
        if path.startswith(src_prefix):
            return dst_prefix + path[len(src_prefix) :]
    return path


def _resolve_fcpxml_media_path(
    raw_path: str,
    fcpxml_path: str,
    path_maps: list[tuple[str, str]],
) -> str:
    """Apply --path-map and anchor relative FCPXML media references to the FCPXML file's directory."""
    mapped = apply_path_maps(raw_path, path_maps)
    if not mapped:
        return ""
    if os.path.isabs(mapped) or re.match(r"^[A-Za-z]:[/\\]", mapped):
        return mapped
    return str(Path(fcpxml_path).resolve().parent / mapped)


def parse_path_map_args(raw_maps: list[str] | None) -> list[tuple[str, str]]:
    """Parse repeatable --path-map FROM=TO CLI arguments."""
    result: list[tuple[str, str]] = []
    for item in raw_maps or []:
        if "=" not in item:
            raise ValueError(f"Invalid --path-map '{item}': expected FROM=TO")
        src, dst = item.split("=", 1)
        if not src:
            raise ValueError(f"Invalid --path-map '{item}': empty source prefix")
        result.append((src, dst))
    return result


def _write_json_atomic(data: Any, output_path: str) -> Path:
    """Atomically serialize and write JSON report to output_path (never clobbering on error)."""
    out = Path(output_path)
    if out.is_dir():
        raise IsADirectoryError(f"Output JSON path points to an existing directory: {out}")
    out.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".subtitle_qc_report_", suffix=".tmp", dir=str(out.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_path, out)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return out


def _publish_staged_artifact_and_optional_report(
    tmp_artifact: Path,
    dst_artifact: Path,
    report: dict[str, Any],
    report_output_path: str | None,
) -> bool:
    """Publish optional JSON report FIRST, then atomically replace dst_artifact.

    Guarantees that if writing --output JSON fails (e.g. read-only report dir or existing directory),
    the existing primary deliverable (WAV/SRT/TXT) is never clobbered and tmp_artifact is cleaned up.
    Returns True if report_output_path was written.
    """
    if dst_artifact.is_dir():
        try:
            tmp_artifact.unlink(missing_ok=True)
        except OSError:
            pass
        raise IsADirectoryError(f"Output deliverable path points to an existing directory: {dst_artifact}")

    report_written = False
    if report_output_path:
        try:
            written_path = _write_json_atomic(report, report_output_path)
            print(f"OK: wrote JSON report to {written_path}")
            report_written = True
        except Exception:
            try:
                tmp_artifact.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    try:
        os.replace(tmp_artifact, dst_artifact)
    except Exception:
        try:
            tmp_artifact.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return report_written


def write_json_output(data: Any, output_path: str) -> None:
    """Write JSON payload with indent=2 to output_path and emit a concise status line."""
    try:
        out = _write_json_atomic(data, output_path)
        print(f"OK: wrote JSON report to {out}")
    except (OSError, TypeError) as exc:
        print(f"ERROR: failed to write output '{output_path}': {exc}", file=sys.stderr)
        sys.exit(1)


def fail(message: str, code: int = 1) -> None:
    """Print an actionable error message to stderr and exit non-zero."""
    print(f"ERROR: {message}", file=sys.stderr)
    sys.exit(code)


def canonical_audio_track_index(lane: int) -> int | None:
    """Map FCPXML audio lane to canonical 1-based Resolve audio track index (A1=1, A2=2, ...).

    Supports both legacy positive audio lanes (A1=0, A2=6, A3=7, A4=8, A5=9, A6=10, ...)
    and Resolve 21+ Tail-Gap secondary storyline negative lanes (A2=-1, A3=-2, A4=-3, A5=-4, A6=-5, ...).
    Returns None for lane=5 (collision-guarded lane) and positive video lanes 1..4.
    """
    if lane == 0:
        return 1
    if lane >= 6:
        return lane - 4
    if lane <= -1:
        return 1 - lane
    return None


def find_project_sequence(root: ET.Element) -> tuple[ET.Element | None, ET.Element | None]:
    """Locate the primary <project> and its direct <sequence>, never shadowed by <resources>/<media>/<sequence>."""
    project = root.find(".//project")
    seq = project.find("sequence") if project is not None else None
    if seq is None:
        seq = root.find(".//project/sequence")
    if seq is None:
        seq = root.find(".//sequence")
    return project, seq


@dataclasses.dataclass(frozen=True)
class VolumeKeyframe:
    """Audio volume keyframe relative to the start of the timeline clip (seconds)."""

    clip_local_sec: float
    db: float
    raw_time: str


@dataclasses.dataclass(frozen=True)
class TimelineClip:
    """Normalized clip extracted from an FCPXML sequence."""

    tag: str
    name: str
    lane: int
    enabled: bool
    start_frame: int
    end_frame: int
    tl_start_sec: Fraction
    duration_sec: Fraction
    source_start_sec: Fraction
    asset_start_sec: Fraction
    asset_ref: str
    media_path: str
    has_video: bool
    has_audio: bool
    has_time_map: bool
    volume_db: float
    volume_keyframes: tuple[VolumeKeyframe, ...]
    has_keyframe_animation: bool
    is_compound_or_multicam: bool = False
    linear_audio_decodable: bool = True
    storyline_id: int | None = None
    storyline_index: int | None = None
    all_audio_channels_disabled: bool = False
    enabled_audio_src_channels: tuple[int, ...] | None = None
    is_tail_gap_secspine: bool = False


@dataclasses.dataclass(frozen=True)
class SpineTransition:
    """Native transition element on a primary or secondary storyline."""

    name: str
    start_frame: int
    end_frame: int
    offset_sec: Fraction
    duration_sec: Fraction
    storyline_id: int = 0
    lane: int = 0
    prev_storyline_index: int | None = None
    next_storyline_index: int | None = None


@dataclasses.dataclass(frozen=True)
class ParsedTimeline:
    """Structured representation of a parsed FCPXML timeline."""

    fcpxml_path: str
    sequence_name: str
    fps: Fraction
    frame_duration_sec: Fraction
    tc_start_sec: Fraction
    total_frames: int
    duration_sec: Fraction
    video_clips: tuple[TimelineClip, ...]
    audio_clips: tuple[TimelineClip, ...]
    transitions: tuple[SpineTransition, ...]
    assets: dict[str, dict[str, Any]]
    referenced_asset_refs: frozenset[str]
    keyframe_curves_total: int
    keyframe_curves_enabled: int
    has_tail_gap_secspine_audio: bool = False


def _eval_piecewise_db(points: list[tuple[float, float]], t_sec: float) -> float:
    """Evaluate a sorted piecewise-linear dB curve at time t_sec (clamping outside keyframe bounds)."""
    if not points:
        return 0.0
    if len(points) == 1 or t_sec <= points[0][0]:
        return points[0][1]
    if t_sec >= points[-1][0]:
        return points[-1][1]
    for i in range(len(points) - 1):
        t0, db0 = points[i]
        t1, db1 = points[i + 1]
        if t0 <= t_sec <= t1:
            if abs(t1 - t0) < 1e-9:
                return db1
            ratio = (t_sec - t0) / (t1 - t0)
            return db0 + (db1 - db0) * ratio
    return points[-1][1]


def _combine_volume_envelopes(
    outer_db: float,
    outer_kfs: tuple[VolumeKeyframe, ...],
    outer_shift_sec: float,
    inner_db: float,
    inner_kfs: tuple[VolumeKeyframe, ...],
    inner_shift_sec: float,
) -> tuple[float, tuple[VolumeKeyframe, ...], bool]:
    """Combine outer <clip> and inner <audio> volume gains into one local-time piecewise-linear envelope."""
    total_base = outer_db + inner_db
    if not outer_kfs and not inner_kfs:
        return total_base, (), False

    o_pts = [(kf.clip_local_sec - outer_shift_sec, kf.db) for kf in outer_kfs]
    i_pts = [(kf.clip_local_sec - inner_shift_sec, kf.db) for kf in inner_kfs]

    if o_pts and not i_pts:
        combined = tuple(
            VolumeKeyframe(clip_local_sec=t, db=db + inner_db, raw_time=f"{t:.6f}s")
            for t, db in o_pts
        )
        return total_base, combined, True
    if i_pts and not o_pts:
        combined = tuple(
            VolumeKeyframe(clip_local_sec=t, db=db + outer_db, raw_time=f"{t:.6f}s")
            for t, db in i_pts
        )
        return total_base, combined, True

    ts = sorted({t for t, _ in o_pts} | {t for t, _ in i_pts})
    combined = tuple(
        VolumeKeyframe(
            clip_local_sec=t,
            db=_eval_piecewise_db(o_pts, t) + _eval_piecewise_db(i_pts, t),
            raw_time=f"{t:.6f}s",
        )
        for t in ts
    )
    return total_base, combined, True


def is_clip_effectively_audible(clip: TimelineClip) -> bool:
    """Return True if an audio clip is enabled, has active channels, and exceeds -90 dB within [0, duration].

    Evaluates piecewise-linear volume keyframes strictly over the active clip window [0, clip.duration_sec]
    so trimmed-off keyframes outside the retained clip range cannot misclassify a muted clip as audible.
    """
    if not clip.enabled or not clip.has_audio or clip.all_audio_channels_disabled:
        return False
    if clip.volume_keyframes:
        pts = [(kf.clip_local_sec, kf.db) for kf in clip.volume_keyframes]
        dur = max(0.0, float(clip.duration_sec))
        samples = [
            _eval_piecewise_db(pts, 0.0),
            _eval_piecewise_db(pts, dur),
        ]
        for t_sec, db in pts:
            if 0.0 <= t_sec <= dur:
                samples.append(db)
        return max(samples) > -90.0
    return clip.volume_db > -90.0


def _is_clip_effectively_audible(clip: TimelineClip) -> bool:
    """Backward-compatible alias for is_clip_effectively_audible."""
    return is_clip_effectively_audible(clip)


def parse_fcpxml(path: str | Path) -> ParsedTimeline:
    """Parse an FCPXML 1.9/1.10 file into a structured ParsedTimeline.

    Supports Resolve 21+ Tail-Gap secondary storylines (<spine lane="-1..-N">), independent <clip>
    <video>/<audio> stream resolution, <audio-channel-source> audibility, <asset-clip srcEnable>,
    and <ref-clip>/<mc-clip>/<timeMap> nonlinear detection.
    """
    fcpxml_path = str(path)
    tree = ET.parse(fcpxml_path)
    root = tree.getroot()

    formats: dict[str, dict[str, str]] = {}
    for fmt in root.findall("./resources/format"):
        fmt_id = fmt.attrib.get("id")
        if fmt_id:
            formats[fmt_id] = dict(fmt.attrib)

    assets: dict[str, dict[str, Any]] = {}
    for asset in root.findall("./resources/asset"):
        asset_id = asset.attrib.get("id")
        if not asset_id:
            continue
        media_rep = asset.find("media-rep")
        raw_src = ""
        if media_rep is not None:
            raw_src = media_rep.attrib.get("src", "")
        elif "src" in asset.attrib:
            raw_src = asset.attrib.get("src", "")
        raw_audio_chs = asset.attrib.get("audioChannels", "").strip()
        audio_channels = int(raw_audio_chs) if raw_audio_chs.isdigit() and int(raw_audio_chs) > 0 else None
        assets[asset_id] = {
            "id": asset_id,
            "name": asset.attrib.get("name", ""),
            "src": normalize_media_path(raw_src),
            "raw_src": raw_src,
            "hasVideo": asset.attrib.get("hasVideo") == "1",
            "hasAudio": asset.attrib.get("hasAudio") == "1",
            "audioChannels": audio_channels,
            "start_sec": parse_rational_seconds(asset.attrib.get("start", "0s")),
            "duration_sec": parse_rational_seconds(asset.attrib.get("duration", "0s")),
            "format": asset.attrib.get("format", ""),
        }

    media_elements: dict[str, ET.Element] = {}
    for media_el in root.findall("./resources/media"):
        mid = media_el.attrib.get("id")
        if mid:
            media_elements[mid] = media_el

    def resolve_media_asset_refs(media_id: str, seen: set[str] | None = None) -> set[str]:
        """Recursively resolve all <asset id>s referenced inside a <media> (multicam/compound)."""
        visited = set() if seen is None else seen
        if media_id in visited or media_id not in media_elements:
            return set()
        visited.add(media_id)
        found: set[str] = set()
        for sub in media_elements[media_id].iter():
            ref_id = sub.attrib.get("ref", "")
            if not ref_id:
                continue
            if ref_id in assets:
                found.add(ref_id)
            elif ref_id in media_elements:
                found.update(resolve_media_asset_refs(ref_id, visited))
        return found

    def inspect_media_streams(
        media_id: str, seen: set[str] | None = None
    ) -> tuple[bool, bool]:
        """Determine whether a <resources>/<media> container produces video and/or audio streams."""
        visited = set() if seen is None else set(seen)
        if media_id in visited or media_id not in media_elements:
            return False, False
        visited.add(media_id)
        media_el = media_elements[media_id]
        has_v = False
        has_a = False

        for sub in media_el.iter():
            stag = sub.tag
            if stag == "video":
                ref_id = sub.attrib.get("ref", "")
                if not ref_id or assets.get(ref_id, {}).get("hasVideo", True):
                    has_v = True
            elif stag == "audio":
                has_a = True
            elif stag == "clip":
                cv = next((c for c in sub if c.tag == "video" and "lane" not in c.attrib), None)
                ca = next((c for c in sub if c.tag == "audio" and "lane" not in c.attrib), None)
                if cv is not None:
                    cv_ref = cv.attrib.get("ref", "")
                    if not cv_ref or assets.get(cv_ref, {}).get("hasVideo", True):
                        has_v = True
                if ca is not None:
                    has_a = True
            elif stag == "asset-clip":
                se = sub.attrib.get("srcEnable", "all").lower()
                ainfo = assets.get(sub.attrib.get("ref", ""), {})
                if se != "audio" and ainfo.get("hasVideo", False):
                    has_v = True
                if se != "video" and ainfo.get("hasAudio", False):
                    has_a = True
            elif stag in ("ref-clip", "mc-clip"):
                sub_ref = sub.attrib.get("ref", "")
                se = sub.attrib.get("srcEnable", "all").lower()
                sv, sa = inspect_media_streams(sub_ref, visited)
                if se != "audio" and sv:
                    has_v = True
                if se != "video" and sa:
                    has_a = True
        return has_v, has_a

    project, seq = find_project_sequence(root)
    if seq is None:
        raise ValueError(f"No <sequence> element found in FCPXML: {fcpxml_path}")

    seq_name = (
        project.attrib.get("name")
        if project is not None and project.attrib.get("name")
        else seq.attrib.get("name", Path(fcpxml_path).stem)
    )

    fmt_id = seq.attrib.get("format", "")
    if fmt_id not in formats:
        raise ValueError(f"Sequence format '{fmt_id}' missing from <resources>")
    frame_duration_sec = parse_rational_seconds(formats[fmt_id].get("frameDuration", "1/25s"))
    if frame_duration_sec <= 0:
        raise ValueError(f"Invalid frameDuration for format '{fmt_id}'")
    fps = Fraction(1) / frame_duration_sec

    tc_start_sec = parse_rational_seconds(seq.attrib.get("tcStart", "0s"))
    raw_duration = seq.attrib.get("duration")
    if not raw_duration:
        raise ValueError(f"Invalid or partial FCPXML: <sequence> is missing 'duration' attribute ({fcpxml_path})")
    duration_sec = parse_rational_seconds(raw_duration)
    total_frames = rational_to_frames(duration_sec, fps)
    if total_frames <= 0:
        raise ValueError(
            f"Invalid or partial FCPXML: <sequence duration='{raw_duration}'> resolves to {total_frames} frames ({fcpxml_path})"
        )

    spine = seq.find("spine")
    if spine is None:
        raise ValueError(f"No <spine> element found in FCPXML: {fcpxml_path}")

    video_clips: list[TimelineClip] = []
    audio_clips: list[TimelineClip] = []
    transitions: list[SpineTransition] = []
    referenced_asset_refs: set[str] = set()
    kf_total = 0
    kf_enabled = 0
    next_storyline_id = 1
    has_tail_gap_secspine_audio = False

    def extract_volume(el: ET.Element, clip_start_sec: Fraction) -> tuple[float, tuple[VolumeKeyframe, ...], bool]:
        av = el.find("adjust-volume")
        if av is None:
            return 0.0, (), False
        base_db = parse_db(av.attrib.get("amount"), default=0.0)
        kfa = av.find(".//keyframeAnimation")
        if kfa is None:
            return base_db, (), False
        points: list[VolumeKeyframe] = []
        for kf in kfa.findall("keyframe"):
            raw_t = kf.attrib.get("time", "0s")
            kf_sec = parse_rational_seconds(raw_t)
            local_sec = float(kf_sec - clip_start_sec)
            val_db = parse_db(kf.attrib.get("value"), default=base_db)
            points.append(VolumeKeyframe(clip_local_sec=local_sec, db=val_db, raw_time=raw_t))
        points.sort(key=lambda item: item.clip_local_sec)
        return base_db, tuple(points), True

    def _walk_attached_children(
        parent_el: ET.Element,
        *,
        parent_tl_start: Fraction,
        parent_clip_start: Fraction,
        parent_lane: int,
        is_tail_gap_anchor: bool = False,
        skip_direct_av_streams: bool = False,
    ) -> None:
        nonlocal next_storyline_id, has_tail_gap_secspine_audio
        for child in parent_el:
            ctag = child.tag
            if ctag == "spine":
                sec_id = next_storyline_id
                next_storyline_id += 1
                sec_lane = int(child.attrib.get("lane", "0"))
                sec_off = parse_rational_seconds(child.attrib.get("offset", "0s"))
                sec_tl_start = parent_tl_start + (sec_off - parent_clip_start)
                is_tg_sec = is_tail_gap_anchor and sec_lane <= -1
                if is_tg_sec:
                    has_tail_gap_secspine_audio = True
                walk_spine(
                    child,
                    spine_tl_start_sec=sec_tl_start,
                    spine_lane=sec_lane,
                    storyline_id=sec_id,
                    is_primary_spine=False,
                    is_tail_gap_secspine=is_tg_sec,
                )
            elif ctag == "transition":
                off = parse_rational_seconds(child.attrib.get("offset", "0s"))
                tdur = parse_rational_seconds(child.attrib.get("duration", "0s"))
                tr_tl_s = parent_tl_start + (off - parent_clip_start)
                tr_sf = rational_to_frames(tr_tl_s, fps)
                tr_df = rational_to_frames(tdur, fps)
                transitions.append(
                    SpineTransition(
                        name=child.attrib.get("name", "Transition"),
                        start_frame=tr_sf,
                        end_frame=tr_sf + tr_df,
                        offset_sec=tr_tl_s,
                        duration_sec=tdur,
                        storyline_id=-1,
                        lane=int(child.attrib.get("lane", str(parent_lane))),
                        prev_storyline_index=None,
                        next_storyline_index=None,
                    )
                )
            elif ctag in ("asset-clip", "clip", "video", "audio", "gap", "mc-clip", "ref-clip"):
                if skip_direct_av_streams and ctag in ("video", "audio") and "lane" not in child.attrib:
                    continue
                c_off = parse_rational_seconds(child.attrib.get("offset", "0s"))
                c_tl_start = parent_tl_start + (c_off - parent_clip_start)
                c_lane = int(child.attrib.get("lane", "0"))
                walk_clip_element(
                    child,
                    tl_start=c_tl_start,
                    lane=c_lane,
                    storyline_id=None,
                    storyline_index=None,
                    is_tail_gap_secspine=False,
                )

    def _parse_audio_channel_sources(
        ch_sources: list[ET.Element],
    ) -> tuple[bool, tuple[int, ...] | None]:
        """Inspect <audio-channel-source> tags for all-disabled or partial-channel enable state.

        Honors both `enabled="0"` and FCPXML 1.10 `active="0"` channel-off attributes.
        """
        if not ch_sources:
            return False, None

        def _is_ch_off(cs: ET.Element) -> bool:
            return cs.attrib.get("enabled", "1") == "0" or cs.attrib.get("active", "1") == "0"

        if all(_is_ch_off(cs) for cs in ch_sources):
            return True, None
        if not any(_is_ch_off(cs) for cs in ch_sources):
            return False, None
        enabled_chs: set[int] = set()
        disabled_chs: set[int] = set()
        for cs in ch_sources:
            nums = [int(tok) for tok in re.findall(r"\d+", cs.attrib.get("srcCh", "")) if int(tok) >= 1]
            if _is_ch_off(cs):
                disabled_chs.update(nums)
            else:
                enabled_chs.update(nums)
        effective = sorted(enabled_chs - disabled_chs)
        if not effective:
            return True, None
        return False, tuple(effective)

    def walk_clip_element(
        el: ET.Element,
        *,
        tl_start: Fraction,
        lane: int,
        storyline_id: int | None,
        storyline_index: int | None,
        is_tail_gap_secspine: bool = False,
    ) -> None:
        nonlocal kf_total, kf_enabled
        tag = el.tag
        if tag not in ("asset-clip", "clip", "video", "audio", "gap", "mc-clip", "ref-clip"):
            return

        enabled = el.attrib.get("enabled", "1") != "0"
        clip_start = parse_rational_seconds(el.attrib.get("start", "0s"))
        dur = parse_rational_seconds(el.attrib.get("duration", "0s"))
        sf = rational_to_frames(tl_start, fps)
        df = rational_to_frames(dur, fps)
        ef = sf + df

        has_time_map = el.find("timeMap") is not None
        vol_db, vol_kfs, has_kfa = extract_volume(el, clip_start)
        if has_kfa:
            kf_total += 1
            if enabled:
                kf_enabled += 1

        direct_ch_sources = [c for c in el if c.tag == "audio-channel-source"]
        all_channels_disabled, enabled_src_channels = _parse_audio_channel_sources(direct_ch_sources)

        if tag in ("mc-clip", "ref-clip"):
            ref_id = el.attrib.get("ref", "")
            if ref_id in assets:
                referenced_asset_refs.add(ref_id)
            elif ref_id in media_elements:
                referenced_asset_refs.update(resolve_media_asset_refs(ref_id))

            outer_se = el.attrib.get("srcEnable", "all").lower()
            m_vid, m_aud = (
                inspect_media_streams(ref_id)
                if ref_id in media_elements
                else (
                    bool(assets.get(ref_id, {}).get("hasVideo", False)),
                    bool(assets.get(ref_id, {}).get("hasAudio", False)),
                )
            )
            if tag == "mc-clip":
                mc_sources = [c for c in el if c.tag == "mc-source"]
                if mc_sources:
                    mc_enables = {c.attrib.get("srcEnable", "all").lower() for c in mc_sources}
                    has_video = (outer_se != "audio") and (("all" in mc_enables) or ("video" in mc_enables))
                    has_audio = (outer_se != "video") and (("all" in mc_enables) or ("audio" in mc_enables))
                else:
                    has_video = (outer_se != "audio") and (m_vid or outer_se == "video")
                    has_audio = (outer_se != "video") and (m_aud or outer_se == "audio")
            else:
                has_video = (outer_se != "audio") and (m_vid or outer_se == "video")
                has_audio = (outer_se != "video") and (m_aud or outer_se == "audio")

            if df > 0:
                clip_obj = TimelineClip(
                    tag=tag,
                    name=el.attrib.get("name", ""),
                    lane=lane,
                    enabled=enabled,
                    start_frame=sf,
                    end_frame=ef,
                    tl_start_sec=tl_start,
                    duration_sec=dur,
                    source_start_sec=clip_start,
                    asset_start_sec=Fraction(0),
                    asset_ref=ref_id,
                    media_path="",
                    has_video=has_video,
                    has_audio=has_audio,
                    has_time_map=has_time_map,
                    volume_db=vol_db,
                    volume_keyframes=vol_kfs,
                    has_keyframe_animation=has_kfa,
                    is_compound_or_multicam=True,
                    linear_audio_decodable=False,
                    storyline_id=storyline_id,
                    storyline_index=storyline_index,
                    all_audio_channels_disabled=all_channels_disabled,
                    is_tail_gap_secspine=is_tail_gap_secspine,
                )
                if has_video:
                    video_clips.append(clip_obj)
                if has_audio:
                    audio_clips.append(clip_obj)
            _walk_attached_children(
                el,
                parent_tl_start=tl_start,
                parent_clip_start=clip_start,
                parent_lane=lane,
            )
            return

        if tag == "clip":
            outer_ref = el.attrib.get("ref", "")
            if outer_ref in assets:
                referenced_asset_refs.add(outer_ref)
            elif outer_ref in media_elements:
                referenced_asset_refs.update(resolve_media_asset_refs(outer_ref))

            # Direct non-lane <video>/<audio> children define the <clip>'s own independent media streams.
            # Attached child clips on other lanes carry an explicit lane="..." attribute and are walked separately.
            direct_videos = [c for c in el if c.tag == "video" and "lane" not in c.attrib]
            direct_audios = [c for c in el if c.tag == "audio" and "lane" not in c.attrib]

            def _clip_child_bounds(child_el: ET.Element) -> tuple[Fraction, Fraction, Fraction, Fraction, Fraction]:
                c_raw_start = (
                    parse_rational_seconds(child_el.attrib["start"])
                    if "start" in child_el.attrib
                    else clip_start
                )
                raw_tl_s = (
                    tl_start + (parse_rational_seconds(child_el.attrib["offset"]) - clip_start)
                    if "offset" in child_el.attrib
                    else tl_start
                )
                raw_dur = (
                    parse_rational_seconds(child_el.attrib["duration"])
                    if "duration" in child_el.attrib
                    else dur
                )
                eff_s = max(tl_start, raw_tl_s)
                eff_e = min(tl_start + dur, raw_tl_s + raw_dur)
                eff_dur = max(Fraction(0), eff_e - eff_s)
                trim_head = max(Fraction(0), eff_s - raw_tl_s)
                eff_src_start = c_raw_start + trim_head
                return eff_s, eff_dur, eff_src_start, c_raw_start, trim_head

            for cv in direct_videos:
                v_ref = cv.attrib.get("ref", "") or outer_ref
                if v_ref in assets:
                    referenced_asset_refs.add(v_ref)
                elif v_ref in media_elements:
                    referenced_asset_refs.update(resolve_media_asset_refs(v_ref))
                v_asset = assets.get(v_ref, {})
                v_has_video = bool(v_asset.get("hasVideo", True))
                v_tl_s, v_dur, v_src_s, v_raw_start, _ = _clip_child_bounds(cv)
                v_sf = rational_to_frames(v_tl_s, fps)
                v_df = rational_to_frames(v_dur, fps)
                v_enabled = enabled and (cv.attrib.get("enabled", "1") != "0")
                v_tm = has_time_map or (cv.find("timeMap") is not None)
                v_media_path = v_asset.get("src", "")
                v_asset_start = v_asset.get("start_sec", Fraction(0))
                if v_has_video and v_df > 0:
                    video_clips.append(
                        TimelineClip(
                            tag=tag,
                            name=el.attrib.get("name") or cv.attrib.get("name") or v_asset.get("name", ""),
                            lane=lane,
                            enabled=v_enabled,
                            start_frame=v_sf,
                            end_frame=v_sf + v_df,
                            tl_start_sec=v_tl_s,
                            duration_sec=v_dur,
                            source_start_sec=v_src_s,
                            asset_start_sec=v_asset_start,
                            asset_ref=v_ref,
                            media_path=v_media_path,
                            has_video=True,
                            has_audio=bool(direct_audios),
                            has_time_map=v_tm,
                            volume_db=vol_db,
                            volume_keyframes=vol_kfs,
                            has_keyframe_animation=has_kfa,
                            is_compound_or_multicam=False,
                            linear_audio_decodable=(not v_tm) and bool(v_media_path),
                            storyline_id=storyline_id,
                            storyline_index=storyline_index,
                            all_audio_channels_disabled=all_channels_disabled,
                            is_tail_gap_secspine=is_tail_gap_secspine,
                        )
                    )
                cv_raw_tl = (
                    tl_start + (parse_rational_seconds(cv.attrib["offset"]) - clip_start)
                    if "offset" in cv.attrib
                    else tl_start
                )
                _walk_attached_children(
                    cv,
                    parent_tl_start=cv_raw_tl,
                    parent_clip_start=v_raw_start,
                    parent_lane=lane,
                )

            # Pure-video <clip> omitting <audio> emits ZERO audio_clips (never falls back to video asset's hasAudio).
            # When multiple direct <audio> streams exist and outer <clip> partially disables channels, map the
            # parent composite channel indices to each child stream via audioChannels/srcCh (or fail closed if unknown).
            multi_audio_outer_partial = len(direct_audios) > 1 and enabled_src_channels is not None
            per_audio_outer_slice: list[tuple[bool, tuple[int, ...] | None, bool]] = []
            if multi_audio_outer_partial:
                assert enabled_src_channels is not None
                enabled_set = set(enabled_src_channels)
                child_ch_specs: list[list[int] | None] = []
                for ca in direct_audios:
                    ca_ref_tmp = ca.attrib.get("ref", "") or outer_ref
                    ca_src_nums = [
                        int(tok) for tok in re.findall(r"\d+", ca.attrib.get("srcCh", "")) if int(tok) >= 1
                    ]
                    if ca_src_nums:
                        child_ch_specs.append(ca_src_nums)
                    else:
                        ac_cnt = assets.get(ca_ref_tmp, {}).get("audioChannels")
                        child_ch_specs.append(list(range(1, ac_cnt + 1)) if ac_cnt else None)
                if all(spec is not None for spec in child_ch_specs):
                    comp_offset = 0
                    for spec in child_ch_specs:
                        assert spec is not None
                        ch_cnt = len(spec)
                        kept_local = tuple(
                            spec[local_i]
                            for local_i in range(ch_cnt)
                            if (comp_offset + local_i + 1) in enabled_set
                        )
                        comp_offset += ch_cnt
                        if not kept_local:
                            per_audio_outer_slice.append((True, None, False))
                        elif len(kept_local) == ch_cnt:
                            per_audio_outer_slice.append((False, None, False))
                        else:
                            per_audio_outer_slice.append((False, kept_local, False))
                else:
                    # Unknown composite channel layout across multiple <audio> children -> fail closed!
                    per_audio_outer_slice = [(False, None, True) for _ in direct_audios]
            else:
                per_audio_outer_slice = [(False, enabled_src_channels, False) for _ in direct_audios]

            for ca, (outer_slice_disabled, outer_slice_enabled, ambiguous_ch_layout) in zip(
                direct_audios, per_audio_outer_slice
            ):
                a_ref = ca.attrib.get("ref", "") or outer_ref
                if a_ref in assets:
                    referenced_asset_refs.add(a_ref)
                elif a_ref in media_elements:
                    referenced_asset_refs.update(resolve_media_asset_refs(a_ref))
                a_asset = assets.get(a_ref, {})
                a_tl_s, a_dur, a_src_s, a_raw_start, a_trim_head = _clip_child_bounds(ca)
                a_sf = rational_to_frames(a_tl_s, fps)
                a_df = rational_to_frames(a_dur, fps)
                a_enabled = enabled and (ca.attrib.get("enabled", "1") != "0")
                ca_ch_sources = [c for c in ca if c.tag == "audio-channel-source"]
                ca_all_disabled, ca_enabled_chs = _parse_audio_channel_sources(ca_ch_sources)
                a_all_ch_disabled = all_channels_disabled or outer_slice_disabled or ca_all_disabled
                if a_all_ch_disabled:
                    a_enabled_chs: tuple[int, ...] | None = None
                elif ca_enabled_chs is not None and outer_slice_enabled is not None:
                    inter_chs = tuple(sorted(set(ca_enabled_chs) & set(outer_slice_enabled)))
                    if not inter_chs:
                        a_all_ch_disabled = True
                        a_enabled_chs = None
                    else:
                        a_enabled_chs = inter_chs
                else:
                    a_enabled_chs = ca_enabled_chs if ca_enabled_chs is not None else outer_slice_enabled
                a_tm = has_time_map or (ca.find("timeMap") is not None)
                inner_db, inner_kfs, inner_has_kfa = extract_volume(ca, a_raw_start)
                if inner_has_kfa:
                    kf_total += 1
                    if a_enabled:
                        kf_enabled += 1
                comb_db, comb_kfs, comb_has_kfa = _combine_volume_envelopes(
                    vol_db,
                    vol_kfs,
                    float(a_tl_s - tl_start),
                    inner_db,
                    inner_kfs,
                    float(a_trim_head),
                )
                a_media_path = a_asset.get("src", "")
                a_asset_start = a_asset.get("start_sec", Fraction(0))
                if a_df > 0:
                    audio_clips.append(
                        TimelineClip(
                            tag=tag,
                            name=ca.attrib.get("name") or el.attrib.get("name") or a_asset.get("name", ""),
                            lane=lane,
                            enabled=a_enabled,
                            start_frame=a_sf,
                            end_frame=a_sf + a_df,
                            tl_start_sec=a_tl_s,
                            duration_sec=a_dur,
                            source_start_sec=a_src_s,
                            asset_start_sec=a_asset_start,
                            asset_ref=a_ref,
                            media_path=a_media_path,
                            has_video=False,
                            has_audio=True,
                            has_time_map=a_tm,
                            volume_db=comb_db,
                            volume_keyframes=comb_kfs,
                            has_keyframe_animation=comb_has_kfa,
                            is_compound_or_multicam=False,
                            linear_audio_decodable=(not a_tm) and (not ambiguous_ch_layout) and bool(a_media_path),
                            storyline_id=storyline_id,
                            storyline_index=storyline_index,
                            all_audio_channels_disabled=a_all_ch_disabled,
                            enabled_audio_src_channels=a_enabled_chs,
                            is_tail_gap_secspine=is_tail_gap_secspine,
                        )
                    )
                ca_raw_tl = (
                    tl_start + (parse_rational_seconds(ca.attrib["offset"]) - clip_start)
                    if "offset" in ca.attrib
                    else tl_start
                )
                _walk_attached_children(
                    ca,
                    parent_tl_start=ca_raw_tl,
                    parent_clip_start=a_raw_start,
                    parent_lane=lane,
                )

            _walk_attached_children(
                el,
                parent_tl_start=tl_start,
                parent_clip_start=clip_start,
                parent_lane=lane,
                skip_direct_av_streams=True,
            )
            return

        # Standard <asset-clip>, <video>, <audio>, or <gap>
        ref = el.attrib.get("ref", "")
        if ref in assets:
            referenced_asset_refs.add(ref)
        elif ref in media_elements:
            referenced_asset_refs.update(resolve_media_asset_refs(ref))

        asset_info = assets.get(ref, {})
        media_path = asset_info.get("src", "")
        asset_start_sec = asset_info.get("start_sec", Fraction(0))

        if tag == "video":
            has_video = True
            has_audio = False
        elif tag == "audio":
            has_video = False
            has_audio = True
        elif tag == "asset-clip":
            se = el.attrib.get("srcEnable", "all").lower()
            has_video = (se != "audio") and bool(asset_info.get("hasVideo", False))
            has_audio = (se != "video") and bool(asset_info.get("hasAudio", False))
        else:
            has_video = False
            has_audio = False

        linear_decodable = (not has_time_map) and bool(media_path)

        if tag != "gap" and df > 0:
            clip_obj = TimelineClip(
                tag=tag,
                name=el.attrib.get("name", asset_info.get("name", "")),
                lane=lane,
                enabled=enabled,
                start_frame=sf,
                end_frame=ef,
                tl_start_sec=tl_start,
                duration_sec=dur,
                source_start_sec=clip_start,
                asset_start_sec=asset_start_sec,
                asset_ref=ref,
                media_path=media_path,
                has_video=has_video,
                has_audio=has_audio,
                has_time_map=has_time_map,
                volume_db=vol_db,
                volume_keyframes=vol_kfs,
                has_keyframe_animation=has_kfa,
                is_compound_or_multicam=False,
                linear_audio_decodable=linear_decodable,
                storyline_id=storyline_id,
                storyline_index=storyline_index,
                all_audio_channels_disabled=all_channels_disabled,
                enabled_audio_src_channels=enabled_src_channels,
                is_tail_gap_secspine=is_tail_gap_secspine,
            )
            if has_video:
                video_clips.append(clip_obj)
            if has_audio:
                audio_clips.append(clip_obj)

        is_tail_gap_anchor = tag == "gap" and storyline_id == 0 and dur == Fraction(0)
        _walk_attached_children(
            el,
            parent_tl_start=tl_start,
            parent_clip_start=clip_start,
            parent_lane=lane,
            is_tail_gap_anchor=is_tail_gap_anchor,
        )

    def walk_spine(
        spine_el: ET.Element,
        *,
        spine_tl_start_sec: Fraction,
        spine_lane: int,
        storyline_id: int,
        is_primary_spine: bool,
        is_tail_gap_secspine: bool = False,
    ) -> None:
        cursor_sec = spine_tl_start_sec
        seq_idx = 0
        last_item_idx: int | None = None
        pending_tr: dict[str, Any] | None = None

        for child in spine_el:
            ctag = child.tag
            if ctag == "transition":
                if pending_tr is not None:
                    tr_sf = rational_to_frames(pending_tr["tl_s"], fps)
                    tr_df = rational_to_frames(pending_tr["dur"], fps)
                    transitions.append(
                        SpineTransition(
                            name=pending_tr["name"],
                            start_frame=tr_sf,
                            end_frame=tr_sf + tr_df,
                            offset_sec=pending_tr["tl_s"],
                            duration_sec=pending_tr["dur"],
                            storyline_id=storyline_id,
                            lane=spine_lane,
                            prev_storyline_index=pending_tr["prev_idx"],
                            next_storyline_index=None,
                        )
                    )
                tdur = parse_rational_seconds(child.attrib.get("duration", "0s"))
                has_explicit_off = "offset" in child.attrib
                if has_explicit_off:
                    off = parse_rational_seconds(child.attrib["offset"])
                    tr_tl_s = (off - tc_start_sec) if is_primary_spine else (spine_tl_start_sec + off)
                else:
                    tr_tl_s = cursor_sec - tdur
                pending_tr = {
                    "name": child.attrib.get("name", "Transition"),
                    "tl_s": tr_tl_s,
                    "dur": tdur,
                    "prev_idx": last_item_idx,
                    "omitted_offset": not has_explicit_off,
                }
                continue

            if ctag not in ("asset-clip", "clip", "video", "audio", "gap", "mc-clip", "ref-clip"):
                continue

            if "offset" in child.attrib:
                off = parse_rational_seconds(child.attrib["offset"])
                c_tl_start = (off - tc_start_sec) if is_primary_spine else (spine_tl_start_sec + off)
            elif pending_tr is not None and pending_tr["omitted_offset"]:
                c_tl_start = pending_tr["tl_s"]
            else:
                c_tl_start = cursor_sec

            this_idx = seq_idx
            seq_idx += 1

            if pending_tr is not None:
                tr_sf = rational_to_frames(pending_tr["tl_s"], fps)
                tr_df = rational_to_frames(pending_tr["dur"], fps)
                transitions.append(
                    SpineTransition(
                        name=pending_tr["name"],
                        start_frame=tr_sf,
                        end_frame=tr_sf + tr_df,
                        offset_sec=pending_tr["tl_s"],
                        duration_sec=pending_tr["dur"],
                        storyline_id=storyline_id,
                        lane=spine_lane,
                        prev_storyline_index=pending_tr["prev_idx"],
                        next_storyline_index=this_idx,
                    )
                )
                pending_tr = None

            c_lane = int(child.attrib["lane"]) if "lane" in child.attrib else spine_lane
            c_dur = parse_rational_seconds(child.attrib.get("duration", "0s"))
            walk_clip_element(
                child,
                tl_start=c_tl_start,
                lane=c_lane,
                storyline_id=storyline_id,
                storyline_index=this_idx,
                is_tail_gap_secspine=is_tail_gap_secspine,
            )
            cursor_sec = c_tl_start + c_dur
            last_item_idx = this_idx

        if pending_tr is not None:
            tr_sf = rational_to_frames(pending_tr["tl_s"], fps)
            tr_df = rational_to_frames(pending_tr["dur"], fps)
            transitions.append(
                SpineTransition(
                    name=pending_tr["name"],
                    start_frame=tr_sf,
                    end_frame=tr_sf + tr_df,
                    offset_sec=pending_tr["tl_s"],
                    duration_sec=pending_tr["dur"],
                    storyline_id=storyline_id,
                    lane=spine_lane,
                    prev_storyline_index=pending_tr["prev_idx"],
                    next_storyline_index=None,
                )
            )

    walk_spine(
        spine,
        spine_tl_start_sec=Fraction(0),
        spine_lane=0,
        storyline_id=0,
        is_primary_spine=True,
        is_tail_gap_secspine=False,
    )

    return ParsedTimeline(
        fcpxml_path=fcpxml_path,
        sequence_name=seq_name,
        fps=fps,
        frame_duration_sec=frame_duration_sec,
        tc_start_sec=tc_start_sec,
        total_frames=total_frames,
        duration_sec=duration_sec,
        video_clips=tuple(video_clips),
        audio_clips=tuple(audio_clips),
        transitions=tuple(transitions),
        assets=assets,
        referenced_asset_refs=frozenset(referenced_asset_refs),
        keyframe_curves_total=kf_total,
        keyframe_curves_enabled=kf_enabled,
        has_tail_gap_secspine_audio=has_tail_gap_secspine_audio,
    )


# ---------------------------------------------------------------------------
# Self-contained zero-simulation FFmpeg speech stem renderer
# ---------------------------------------------------------------------------


def _build_piecewise_db_expr(
    points: list[tuple[float, float]],
    clip_shift_sec: float,
) -> str:
    """Build an FFmpeg aeval expression for piecewise-linear dB envelope interpolation."""
    if not points:
        return "0"
    if len(points) == 1:
        return f"{points[0][1]:.6f}"

    shifted = [(t_sec - clip_shift_sec, db) for t_sec, db in points]
    expr = f"{shifted[-1][1]:.6f}"
    for i in range(len(shifted) - 2, -1, -1):
        t0, db0 = shifted[i]
        t1, db1 = shifted[i + 1]
        if abs(t1 - t0) < 1e-9:
            seg = f"{db1:.6f}"
        elif abs(db1 - db0) < 1e-9:
            seg = f"{db0:.6f}"
        else:
            slope = (db1 - db0) / (t1 - t0)
            seg = f"({db0:.6f}+({slope:.8f})*(t-({t0:.8f})))"
        expr = f"if(lt(t,{t1:.8f}),{seg},{expr})"
    t_first, db_first = shifted[0]
    expr = f"if(lt(t,{t_first:.8f}),{db_first:.6f},{expr})"
    return expr


def _collect_window_clips(
    tl: ParsedTimeline,
    win_start_sec: float,
    win_end_sec: float,
    path_maps: list[tuple[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    """Select audible clips overlapping [win_start_sec, win_end_sec), separating missing files
    and non-linearly-decodable compound/multicam/retimed clips (never guessing offsets).
    """
    active: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    unverified_nonlinear: list[dict[str, Any]] = []

    for clip in tl.audio_clips:
        if not is_clip_effectively_audible(clip):
            continue
        c_start = float(clip.tl_start_sec)
        c_end = float(clip.tl_start_sec + clip.duration_sec)
        if c_end <= win_start_sec or c_start >= win_end_sec:
            continue

        if not clip.linear_audio_decodable:
            reason = (
                "compound_or_multicam_ref"
                if clip.is_compound_or_multicam
                else (
                    "retimed_timeMap"
                    if clip.has_time_map
                    else (
                        "ambiguous_multistream_audio_channel_layout"
                        if clip.media_path
                        else "missing_linear_source_path"
                    )
                )
            )
            unverified_nonlinear.append(
                {
                    "name": clip.name,
                    "tag": clip.tag,
                    "lane": clip.lane,
                    "timeline_start_frame": clip.start_frame,
                    "timeline_end_frame": clip.end_frame,
                    "start_tc": frames_to_tc(clip.start_frame, tl.fps),
                    "end_tc": frames_to_tc(clip.end_frame, tl.fps),
                    "reason": reason,
                }
            )
            continue

        resolved_path = _resolve_fcpxml_media_path(clip.media_path, tl.fcpxml_path, path_maps)
        if not resolved_path or not os.path.exists(resolved_path):
            missing.append(
                {
                    "name": clip.name,
                    "lane": clip.lane,
                    "timeline_start_frame": clip.start_frame,
                    "original_path": clip.media_path,
                    "resolved_path": resolved_path,
                }
            )
            continue

        ov_start = max(c_start, win_start_sec)
        ov_end = min(c_end, win_end_sec)
        ov_dur = ov_end - ov_start
        if ov_dur <= 1e-6:
            continue

        in_clip_offset = ov_start - c_start
        media_seek = max(0.0, float(clip.source_start_sec - clip.asset_start_sec) + in_clip_offset)
        delay_sec = max(0.0, ov_start - win_start_sec)

        active.append(
            {
                "clip": clip,
                "path": resolved_path,
                "media_seek_sec": media_seek,
                "seg_dur_sec": ov_dur,
                "delay_sec": delay_sec,
                "in_clip_offset_sec": in_clip_offset,
            }
        )

    return active, missing, unverified_nonlinear


def _render_batch_stem(
    batch: list[dict[str, Any]],
    *,
    total_samples: int,
    sample_rate: int,
    out_wav: Path,
) -> None:
    """Mix a batch of clips into an exact-length 32-bit float stereo WAV stem with 0 sample drift."""
    cmd: list[str] = ["ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error"]
    filter_parts: list[str] = []
    labels: list[str] = []

    for idx, item in enumerate(batch):
        clip: TimelineClip = item["clip"]
        cmd.extend(
            [
                "-ss",
                f"{item['media_seek_sec']:.8f}",
                "-t",
                f"{item['seg_dur_sec']:.8f}",
                "-i",
                item["path"],
            ]
        )
        seg_samples = max(1, int(round(item["seg_dur_sec"] * sample_rate)))
        delay_samples = max(0, int(round(item["delay_sec"] * sample_rate)))

        chain = [f"aresample={sample_rate}"]
        if clip.enabled_audio_src_channels:
            chs = clip.enabled_audio_src_channels
            if len(chs) == 1:
                ch0 = chs[0] - 1
                chain.append(f"pan=stereo|c0=c{ch0}|c1=c{ch0}")
            elif len(chs) == 2:
                chain.append(f"pan=stereo|c0=c{chs[0] - 1}|c1=c{chs[1] - 1}")
            else:
                gain = 1.0 / len(chs)
                mix_expr = "+".join(f"{gain:.6f}*c{k - 1}" for k in chs)
                chain.append(f"pan=stereo|c0={mix_expr}|c1={mix_expr}")
        chain.extend(
            [
                "aformat=sample_fmts=fltp:channel_layouts=stereo",
                "asetpts=PTS-STARTPTS",
                f"apad=whole_len={seg_samples}",
                f"atrim=start_sample=0:end_sample={seg_samples}",
                "asetpts=PTS-STARTPTS",
            ]
        )

        if clip.volume_keyframes:
            pts = [(kf.clip_local_sec, kf.db) for kf in clip.volume_keyframes]
            db_expr = _build_piecewise_db_expr(pts, item["in_clip_offset_sec"])
            gain_expr = f"pow(10,({db_expr})/20)"
            chain.append(f"aeval='val(0)*{gain_expr}|val(1)*{gain_expr}':c=stereo")
        elif abs(clip.volume_db) > 1e-6:
            chain.append(f"volume={clip.volume_db:.6f}dB")

        if delay_samples > 0:
            chain.append(f"adelay={delay_samples}S:all=1")

        chain.extend(
            [
                f"apad=whole_len={total_samples}",
                f"atrim=start_sample=0:end_sample={total_samples}",
                "asetpts=PTS-STARTPTS",
            ]
        )

        label = f"c{idx}"
        filter_parts.append(f"[{idx}:a:0]" + ",".join(chain) + f"[{label}]")
        labels.append(f"[{label}]")

    if len(labels) == 1:
        filter_parts.append(f"{labels[0]}anull[out]")
    else:
        filter_parts.append(
            "".join(labels)
            + f"amix=inputs={len(labels)}:duration=longest:dropout_transition=0:normalize=0[out]"
        )

    cmd.extend(
        [
            "-filter_complex",
            ";".join(filter_parts),
            "-map",
            "[out]",
            "-c:a",
            "pcm_f32le",
            "-ar",
            str(sample_rate),
            "-ac",
            "2",
            str(out_wav),
        ]
    )
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg batch stem mix failed: {proc.stderr.strip()[-1000:]}")


def _render_active_clips_to_wav(
    active: list[dict[str, Any]],
    *,
    total_samples: int,
    sample_rate: int,
    out_wav: Path,
) -> None:
    """Render pre-collected linear active clips into a 24-bit stereo PCM WAV at out_wav."""
    if not active:
        dur_sec = total_samples / float(sample_rate)
        cmd = [
            "ffmpeg",
            "-y",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"anullsrc=r={sample_rate}:cl=stereo",
            "-t",
            f"{dur_sec:.8f}",
            "-c:a",
            "pcm_s24le",
            str(out_wav),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg silence render failed: {proc.stderr.strip()}")
        return

    with tempfile.TemporaryDirectory(prefix="broadcast_subtitles_mix_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        stems: list[Path] = []
        for b_idx in range(0, len(active), BATCH_SIZE):
            batch = active[b_idx : b_idx + BATCH_SIZE]
            stem_wav = tmp_path / f"stem_{b_idx // BATCH_SIZE:03d}.wav"
            _render_batch_stem(
                batch,
                total_samples=total_samples,
                sample_rate=sample_rate,
                out_wav=stem_wav,
            )
            stems.append(stem_wav)

        if len(stems) == 1:
            cmd = [
                "ffmpeg",
                "-y",
                "-nostdin",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(stems[0]),
                "-c:a",
                "pcm_s24le",
                str(out_wav),
            ]
        else:
            cmd = ["ffmpeg", "-y", "-nostdin", "-hide_banner", "-loglevel", "error"]
            for s in stems:
                cmd.extend(["-i", str(s)])
            in_labels = "".join(f"[{i}:a:0]" for i in range(len(stems)))
            cmd.extend(
                [
                    "-filter_complex",
                    f"{in_labels}amix=inputs={len(stems)}:duration=longest:dropout_transition=0:normalize=0[out]",
                    "-map",
                    "[out]",
                    "-c:a",
                    "pcm_s24le",
                    str(out_wav),
                ]
            )
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"FFmpeg final stem sum failed: {proc.stderr.strip()[-1000:]}")


# ---------------------------------------------------------------------------
# Broadcast subtitle text linter, SRT -> TXT, Roughcut projection, TXT -> SRT
# ---------------------------------------------------------------------------

ALLOWED_PUNCTUATION = frozenset({"《", "》", "“", "”", "（", "）"})
CASUAL_ENGLISH_WORDS = frozenset(
    {"hello", "hi", "hey", "ok", "okay", "bye", "byebye", "yeah", "yes", "no"}
)
PARENTHETICAL_RE = re.compile(r"（([^（）]*)）")
QUOTED_SPAN_RE = re.compile(r"“([^“”]*)”")
SPEECH_VERB_PREFIX_RE = re.compile(r"(?:说|讲|问|喊|叫|念叨|回答|答|回复|告诉|觉得|想)\s*$")
DANGLING_TAIL_WORDS = (
    "因为",
    "但是",
    "所以",
    "如果",
    "虽然",
    "而且",
    "或者",
    "非常",
    "比较",
    "一个",
    "这个",
    "那个",
    "的",
    "地",
    "得",
    "在",
    "把",
    "被",
    "和",
    "与",
    "跟",
    "对",
    "向",
    "从",
    "于",
    "着",
)

# Unambiguous multi-char discourse markers & personal pronouns (NEVER single-char verbs/prepositions like 把/对/好/行
# that could be prefixes of '对待'/'好像'/'行业' and falsely hide split adverbials such as '很认真的 / 对待这份工作')
NEW_CLAUSE_PREFIXES = (
    "我们",
    "你们",
    "他们",
    "她们",
    "它们",
    "咱们",
    "大家",
    "然后",
    "但是",
    "不过",
    "可是",
    "所以",
    "因为",
    "如果",
    "虽然",
    "而且",
    "或者",
    "后来",
    "当时",
    "现在",
    "其实",
    "反正",
    "毕竟",
    "本来",
    "原本",
    "已经",
    "只是",
    "就是",
    "我",
    "你",
    "您",
    "他",
    "她",
    "它",
)
# Standalone reply interjections matched ONLY as whole tokens (exact match or followed by space), NEVER as word prefixes
STANDALONE_INTERJECTIONS = ("对", "嗯", "好", "行")
DEMONSTRATIVE_CONTINUATIONS = ("这个", "那个", "这些", "那些", "这种", "那种", "这一", "那一")
SENTENCE_FINAL_DE_RE = re.compile(
    r"(?:是.+的|[挺很太蛮最真怪有点].{1,6}的|一样的|时候.+的|[了过来去完好着]的|"
    r"(.)\1(.)\2的|(.)\3的|理解的|商量的|可控的|安全的|放心的|负责的|真实的|自愿的|健康的|幸福的|快乐的)$"
)
STACKED_JIUSHI_RE = re.compile(r"就是.{1,6}就是")
STACKED_JIU_RE = re.compile(r"就([^ ]{1,5})就")
LEGIT_JIU_CORRELATIVE_RE = re.compile(
    r"(?:(?<!就)一(?!直|定|样|起|下|点|个|共|半|些|生|辈|夜|年|天|次|句|块)|"
    r"越|能|想|只要|如果|怎么|什么|谁|哪|刚|才|不|早|再|光|凡)[^就 ]{0,4}就"
)
INTRA_LINE_RANHOU_RE = re.compile(r"然后.{0,3}然后")

SRT_TIME_RE = re.compile(
    r"^\s*(\d{2}):([0-5]\d):([0-5]\d)[,.](\d{3})\s*-->\s*(\d{2}):([0-5]\d):([0-5]\d)[,.](\d{3})\s*$"
)


def _time_to_ms(h: str, m: str, s: str, ms: str) -> int:
    return ((int(h) * 3600 + int(m) * 60 + int(s)) * 1000) + int(ms)


def _is_cjk_or_fullwidth(ch: str) -> bool:
    """Return True if ch occupies a full-width Chinese character cell on broadcast TV."""
    if ch in ALLOWED_PUNCTUATION:
        return True
    eaw = unicodedata.east_asian_width(ch)
    return eaw in ("W", "F")


def compute_line_width(text: str, width_mode: str = "display") -> float:
    """Compute subtitle line length in standard Chinese caption character units.

    Normalizes to NFC first so canonically equivalent accented text (e.g. 'café' vs 'cafe\\u0301')
    produces identical width and verdict results.

    - display (default): full-width CJK chars & 《》“”（） count as 1.0; ASCII alnum, ':', & space count as 0.5.
    - chars: every non-space character counts as 1.0 (spaces count as 0.0).
    """
    nfc = unicodedata.normalize("NFC", text)
    if width_mode == "chars":
        return float(sum(1 for ch in nfc if not ch.isspace()))
    total = 0.0
    for ch in nfc:
        if _is_cjk_or_fullwidth(ch):
            total += 1.0
        else:
            total += 0.5
    return round(total, 4)


def _is_ascii_digit(ch: str) -> bool:
    return "0" <= ch <= "9"


def _is_latin_letter(ch: str) -> bool:
    """Return True for ASCII, accented, and full-width Latin letters (excluding CJK)."""
    if not unicodedata.category(ch).startswith("L"):
        return False
    return "LATIN" in unicodedata.name(ch, "")


def _is_ascii_or_fullwidth_digit(ch: str) -> bool:
    return ("0" <= ch <= "9") or ("\uff10" <= ch <= "\uff19")


def _extract_latin_tokens(line: str) -> list[str]:
    """Extract contiguous Latin/alphanumeric tokens including full-width (ＣＢＡ) and accented (café) forms."""
    nfc = unicodedata.normalize("NFC", line)
    tokens: list[str] = []
    cur: list[str] = []
    has_latin = False

    def flush() -> None:
        nonlocal cur, has_latin
        if cur and has_latin:
            tokens.append("".join(cur))
        cur = []
        has_latin = False

    for ch in nfc:
        if _is_latin_letter(ch):
            cur.append(ch)
            has_latin = True
        elif _is_ascii_or_fullwidth_digit(ch):
            cur.append(ch)
        else:
            flush()
    flush()
    return tokens


def _paths_refer_to_same_file(path_a: str, path_b: str) -> bool:
    """Return True if path_a and path_b resolve to the same target file, including symlinks, '..' via symlinks, & case aliases."""
    if os.path.exists(path_a) and os.path.exists(path_b):
        try:
            if os.path.samefile(path_a, path_b):
                return True
        except OSError:
            pass

    real_a = os.path.realpath(path_a)
    real_b = os.path.realpath(path_b)
    if real_a == real_b or os.path.normcase(real_a) == os.path.normcase(real_b):
        return True
    if os.path.exists(real_a) and os.path.exists(real_b):
        try:
            if os.path.samefile(real_a, real_b):
                return True
        except OSError:
            pass

    def _split_existing_ancestor(p: str) -> tuple[str, list[str]]:
        cur = p
        tail: list[str] = []
        while cur and not os.path.exists(cur):
            parent, base = os.path.split(cur)
            if parent == cur:
                break
            if base:
                tail.append(base)
            cur = parent
        return os.path.realpath(cur), list(reversed(tail))

    anc_a, tail_a = _split_existing_ancestor(real_a)
    anc_b, tail_b = _split_existing_ancestor(real_b)
    same_anc = False
    if anc_a == anc_b:
        same_anc = True
    elif os.path.exists(anc_a) and os.path.exists(anc_b):
        try:
            same_anc = os.path.samefile(anc_a, anc_b)
        except OSError:
            same_anc = False
    if same_anc and len(tail_a) == len(tail_b):
        if tail_a == tail_b:
            return True
        if sys.platform in ("darwin", "win32") and [s.casefold() for s in tail_a] == [
            s.casefold() for s in tail_b
        ]:
            return True
    return False


def _path_is_inside_dir(target_path: str, directory: str) -> bool:
    """Return True if target_path (lexically or after resolving symlinks) is directory or inside it."""
    if _paths_refer_to_same_file(target_path, directory):
        return True
    dir_real = os.path.realpath(directory)

    for start in (os.path.realpath(target_path), os.path.abspath(target_path)):
        if _paths_refer_to_same_file(start, dir_real):
            return True
        cur = start
        while True:
            parent = os.path.dirname(cur)
            if not parent or parent == cur:
                break
            if _paths_refer_to_same_file(parent, dir_real):
                return True
            cur = parent
    return False


def _is_valid_score_colon(line: str, idx: int) -> bool:
    """Allow ASCII ':' strictly inside a single-colon numeric score token like 15:13 (forbids 15:13:11 & 15::13)."""
    n = len(line)
    if not (0 < idx < n - 1 and _is_ascii_digit(line[idx - 1]) and _is_ascii_digit(line[idx + 1])):
        return False
    left = idx
    while left > 0 and (_is_ascii_digit(line[left - 1]) or line[left - 1] == ":"):
        left -= 1
    right = idx
    while right + 1 < n and (_is_ascii_digit(line[right + 1]) or line[right + 1] == ":"):
        right += 1
    span = line[left : right + 1]
    return span.count(":") == 1 and bool(re.fullmatch(r"[0-9]+:[0-9]+", span))


def _find_forbidden_chars(line: str) -> list[str]:
    """Return unique disallowed characters on a caption line.

    Permits:
    - Single ASCII space (' ')
    - Paired full-width marks in ALLOWED_PUNCTUATION: 《 》 “ ” （ ）
    - ASCII colon ':' strictly inside a single-colon numeric score like 15:13, 2:1 (forbids 15:13:11)
    - Unicode letters (L*) and numbers (N*)
    """
    nfc = unicodedata.normalize("NFC", line)
    bad: list[str] = []
    for idx, ch in enumerate(nfc):
        if ch == " ":
            continue
        if ch in ALLOWED_PUNCTUATION:
            continue
        if ch == ":":
            if _is_valid_score_colon(nfc, idx):
                continue
            if ch not in bad:
                bad.append(ch)
            continue
        if ch.isspace():
            if ch not in bad:
                bad.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat.startswith(("L", "N")):
            continue
        if ch not in bad:
            bad.append(ch)
    return bad


def _check_balanced_pairs(text: str, open_ch: str, close_ch: str) -> bool:
    """Verify paired delimiters (《》, “”, or （）) are balanced and non-nested."""
    depth = 0
    for ch in text:
        if ch == open_ch:
            depth += 1
            if depth > 1:
                return False
        elif ch == close_ch:
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def parse_srt(raw_text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Parse SRT content into structured cues and structural parse errors.

    Preserves exact horizontal whitespace on every cue line (including the final cue's trailing spaces)
    so lint catches edge whitespace violations reliably.
    """
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    trimmed = text.strip("\n")
    if not trimmed or not trimmed.strip():
        return [], []
    blocks = re.split(r"\n[ \t]*\n+", trimmed)
    cues: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for b_idx, block in enumerate(blocks, start=1):
        lines = [ln for ln in block.split("\n")]
        if not lines:
            continue
        ts_idx = None
        for i, ln in enumerate(lines[:2]):
            if SRT_TIME_RE.match(ln):
                ts_idx = i
                break
        if ts_idx is None:
            errors.append(
                {
                    "block": b_idx,
                    "rule": "srt_malformed_block",
                    "detail": f"Missing valid SRT timecode line in block #{b_idx}: {lines[0][:60]!r}",
                }
            )
            continue

        seq_num = lines[0].strip() if ts_idx == 1 else str(b_idx)
        m = SRT_TIME_RE.match(lines[ts_idx])
        assert m is not None
        start_ms = _time_to_ms(m.group(1), m.group(2), m.group(3), m.group(4))
        end_ms = _time_to_ms(m.group(5), m.group(6), m.group(7), m.group(8))
        body_lines = lines[ts_idx + 1 :]
        cues.append(
            {
                "index": b_idx,
                "seq": seq_num,
                "start_ms": start_ms,
                "end_ms": end_ms,
                "duration_ms": end_ms - start_ms,
                "timecode": lines[ts_idx].strip(),
                "lines": body_lines,
            }
        )
    return cues, errors


def _is_likely_sentence_final_de(
    stripped: str,
    next_line: str | None,
    gap_ms: int | None,
) -> bool:
    """Return True when a line-final '的' is almost certainly a complete sentence-final modal/nominalizer.

    Conservative by design: returns False for genuine split modifiers/adverbials such as
    '这是他亲手做的 / 第一件木雕', '我刚才仔细的 / 把视频看完了', or '我们一直很认真的 / 对待这份工作'.
    """
    if not stripped.endswith("的") or len(stripped) <= 1:
        return False
    if next_line is None:
        return True
    nxt = unicodedata.normalize("NFC", next_line).strip()
    if any(nxt.startswith(pref) for pref in DEMONSTRATIVE_CONTINUATIONS):
        return False
    if gap_ms is not None and gap_ms >= 400:
        return True
    next_opens_clause = any(nxt.startswith(op) for op in NEW_CLAUSE_PREFIXES) or any(
        nxt == tok or nxt.startswith(tok + " ") for tok in STANDALONE_INTERJECTIONS
    )
    if next_opens_clause and SENTENCE_FINAL_DE_RE.search(stripped) is not None:
        return True
    return False


def _build_de_di_de_review_list(
    entries: list[dict[str, Any]],
    dangling_de_indices: set[int],
) -> list[dict[str, Any]]:
    """Extract every structural-particle candidate ('的'/'地'/'得') for focused syntactic review.

    Zero adverb wordlists and zero risky disyllabic noun substring blacklists (so phrases like
    '这个项目的负责人', '小心地下楼', '认真地面对镜头', '做得体面' are NEVER falsely skipped).
    Skips ONLY 3 unambiguous non-particle patterns:
    1. '的时候' and '的话' (fixed time/topic suffixes)
    2. '觉得' (unambiguous high-frequency verb)
    3. Non-dangling sentence-final '的' (while keeping dangling line-final '的' and ALL line-final '地'/'得').
    """
    review_items: list[dict[str, Any]] = []
    total = len(entries)
    for pos_idx, entry in enumerate(entries):
        text = entry["text"]
        nfc = unicodedata.normalize("NFC", text).strip()
        if not nfc:
            continue
        prev_text = entries[pos_idx - 1]["text"] if pos_idx > 0 else None
        next_text = entries[pos_idx + 1]["text"] if pos_idx + 1 < total else None
        ref_index = entry["index"]
        timecode = entry.get("timecode")
        n = len(nfc)
        for ch_idx, ch in enumerate(nfc):
            if ch not in ("的", "地", "得"):
                continue
            if ch == "的":
                if ch_idx == n - 1 and ref_index not in dangling_de_indices:
                    continue
                if nfc[ch_idx : ch_idx + 3] == "的时候" or nfc[ch_idx : ch_idx + 2] == "的话":
                    continue
            elif ch == "得":
                if ch_idx >= 1 and nfc[ch_idx - 1 : ch_idx + 1] == "觉得":
                    continue
            s_lo = max(0, ch_idx - 8)
            s_hi = min(n, ch_idx + 9)
            snippet = (
                ("…" if s_lo > 0 else "")
                + nfc[s_lo:ch_idx]
                + f"【{ch}】"
                + nfc[ch_idx + 1 : s_hi]
                + ("…" if s_hi < n else "")
            )
            item: dict[str, Any] = {
                "index": ref_index,
                "particle": ch,
                "position": ch_idx,
                "snippet": snippet,
                "text": nfc,
                "prev_text": prev_text,
                "next_text": next_text,
            }
            if timecode is not None:
                item["timecode"] = timecode
            review_items.append(item)
    return review_items


def _lint_subtitle_content(
    raw_text: str,
    *,
    input_path: str,
    eff_fmt: str,
    max_chars: float = 13.0,
    width_mode: str = "display",
    orphan_max_chars: float = 2.0,
    min_cue_ms: int = 400,
    max_cue_ms: int = 7000,
    max_cps: float = 10.0,
    allow_multiline: bool = False,
) -> dict[str, Any]:
    """Core deterministic broadcast subtitle compliance audit on raw .txt or .srt text."""
    blocking_violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    parenthetical_items: list[dict[str, Any]] = []
    latin_tokens_audit: list[dict[str, Any]] = []
    cue_widths: list[float] = []
    dangling_de_indices: set[int] = set()
    entries: list[dict[str, Any]] = []

    if eff_fmt == "srt":
        cues, parse_errors = parse_srt(raw_text)
        blocking_violations.extend(parse_errors)
        if not cues:
            blocking_violations.append(
                {
                    "index": 0,
                    "rule": "empty_subtitle_file",
                    "detail": "SRT contains zero valid subtitle cues",
                }
            )
        prev_end_ms: int | None = None
        for cue_i, cue in enumerate(cues):
            idx = cue["index"]
            body_lines = cue["lines"]
            next_cue = cues[cue_i + 1] if cue_i + 1 < len(cues) else None
            next_line_text = (
                next_cue["lines"][0] if (next_cue and next_cue["lines"]) else None
            )
            next_gap_ms = (
                (next_cue["start_ms"] - cue["end_ms"]) if next_cue is not None else None
            )
            if cue["end_ms"] <= cue["start_ms"]:
                blocking_violations.append(
                    {
                        "index": idx,
                        "rule": "srt_non_positive_duration",
                        "timecode": cue["timecode"],
                        "detail": f"Cue end ({cue['end_ms']}ms) <= start ({cue['start_ms']}ms)",
                    }
                )
            elif cue["duration_ms"] < min_cue_ms:
                warnings.append(
                    {
                        "index": idx,
                        "rule": "srt_short_cue_duration",
                        "timecode": cue["timecode"],
                        "duration_ms": cue["duration_ms"],
                        "detail": f"Cue duration {cue['duration_ms']}ms < {min_cue_ms}ms minimum readability floor",
                    }
                )
            elif max_cue_ms > 0 and cue["duration_ms"] > max_cue_ms:
                warnings.append(
                    {
                        "index": idx,
                        "rule": "srt_long_cue_duration",
                        "timecode": cue["timecode"],
                        "duration_ms": cue["duration_ms"],
                        "max_cue_ms": max_cue_ms,
                        "detail": f"Cue duration {cue['duration_ms']}ms > {max_cue_ms}ms; check for stretched silence gap",
                    }
                )
            if prev_end_ms is not None and cue["start_ms"] < prev_end_ms:
                blocking_violations.append(
                    {
                        "index": idx,
                        "rule": "srt_overlapping_or_reversed_timecode",
                        "timecode": cue["timecode"],
                        "detail": f"Cue starts at {cue['start_ms']}ms before previous cue ends at {prev_end_ms}ms",
                    }
                )
            prev_end_ms = cue["end_ms"]

            if not body_lines or all(not ln.strip() for ln in body_lines):
                blocking_violations.append(
                    {
                        "index": idx,
                        "rule": "empty_cue_text",
                        "timecode": cue["timecode"],
                        "detail": "Cue has empty text",
                    }
                )
                continue
            if not allow_multiline and len(body_lines) > 1:
                blocking_violations.append(
                    {
                        "index": idx,
                        "rule": "multiline_cue_not_allowed",
                        "timecode": cue["timecode"],
                        "lines_count": len(body_lines),
                        "detail": f"Broadcast sync caption must be single-line (found {len(body_lines)} lines)",
                    }
                )
            cue_total_width = 0.0
            for ln_pos, line_text in enumerate(body_lines):
                eff_next = body_lines[ln_pos + 1] if ln_pos + 1 < len(body_lines) else next_line_text
                eff_gap = 0 if ln_pos + 1 < len(body_lines) else next_gap_ms
                entries.append({"index": idx, "timecode": cue["timecode"], "text": line_text})
                _lint_single_line(
                    line_text,
                    ref_index=idx,
                    timecode=cue["timecode"],
                    next_line=eff_next,
                    next_gap_ms=eff_gap,
                    max_chars=max_chars,
                    width_mode=width_mode,
                    orphan_max_chars=orphan_max_chars,
                    blocking=blocking_violations,
                    warnings=warnings,
                    parenthetical_items=parenthetical_items,
                    latin_tokens_audit=latin_tokens_audit,
                    dangling_de_indices=dangling_de_indices,
                    widths=cue_widths,
                )
                cue_total_width += compute_line_width(line_text, width_mode=width_mode)
            if max_cps > 0 and cue["duration_ms"] > 0 and cue_total_width > 0:
                cps = round(cue_total_width / (cue["duration_ms"] / 1000.0), 2)
                if cps > max_cps + 1e-9:
                    warnings.append(
                        {
                            "index": idx,
                            "rule": "srt_fast_speech_rate",
                            "timecode": cue["timecode"],
                            "text": " / ".join(body_lines),
                            "chars_per_sec": cps,
                            "max_cps": max_cps,
                            "line_width": round(cue_total_width, 4),
                            "duration_ms": cue["duration_ms"],
                            "detail": (
                                f"Cue reading speed {cps} chars/s > {max_cps} chars/s "
                                f"(width={cue_total_width}, duration={cue['duration_ms']}ms); verify timing/splitting"
                            ),
                        }
                    )
        total_items = len(cues)
    else:
        clean_raw = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
        raw_lines = clean_raw.split("\n")
        if raw_lines and raw_lines[-1] == "":
            raw_lines = raw_lines[:-1]
        if not raw_lines:
            blocking_violations.append(
                {
                    "index": 0,
                    "rule": "empty_subtitle_file",
                    "detail": "TXT caption file contains zero lines",
                }
            )
        for line_i, line_text in enumerate(raw_lines):
            line_no = line_i + 1
            if not line_text.strip():
                blocking_violations.append(
                    {
                        "index": line_no,
                        "rule": "blank_line_in_txt",
                        "detail": f"Line {line_no} is blank (pure broadcast TXT must be one caption per non-empty line)",
                    }
                )
                continue
            next_line_text = None
            for look in range(line_i + 1, len(raw_lines)):
                if raw_lines[look].strip():
                    next_line_text = raw_lines[look]
                    break
            entries.append({"index": line_no, "timecode": None, "text": line_text})
            _lint_single_line(
                line_text,
                ref_index=line_no,
                timecode=None,
                next_line=next_line_text,
                next_gap_ms=None,
                max_chars=max_chars,
                width_mode=width_mode,
                orphan_max_chars=orphan_max_chars,
                blocking=blocking_violations,
                warnings=warnings,
                parenthetical_items=parenthetical_items,
                latin_tokens_audit=latin_tokens_audit,
                dangling_de_indices=dangling_de_indices,
                widths=cue_widths,
            )
        total_items = len(raw_lines)

    # Cross-line editorial check: flag >= 3 consecutive lines starting with '然后'
    ranhou_run: list[dict[str, Any]] = []

    def _flush_ranhou_run() -> None:
        nonlocal ranhou_run
        if len(ranhou_run) >= 3:
            first_e, last_e = ranhou_run[0], ranhou_run[-1]
            item: dict[str, Any] = {
                "index": first_e["index"],
                "end_index": last_e["index"],
                "run_length": len(ranhou_run),
                "rule": "repeated_ranhou_filler",
                "text": " / ".join(e["text"].strip() for e in ranhou_run),
                "detail": (
                    f"{len(ranhou_run)} consecutive lines (#{first_e['index']}..#{last_e['index']}) start with '然后'; "
                    "spot-check audio and trim fast/mumbled or visually repetitive '然后'"
                ),
            }
            if first_e.get("timecode") is not None:
                item["timecode"] = first_e["timecode"]
            warnings.append(item)
        ranhou_run = []

    for e in entries:
        if unicodedata.normalize("NFC", e["text"]).strip().startswith("然后"):
            ranhou_run.append(e)
        else:
            _flush_ranhou_run()
    _flush_ranhou_run()

    de_di_de_review_list = _build_de_di_de_review_list(entries, dangling_de_indices)

    max_observed = max(cue_widths) if cue_widths else 0.0
    avg_observed = round(sum(cue_widths) / len(cue_widths), 2) if cue_widths else 0.0

    return {
        "input_path": input_path,
        "format": eff_fmt,
        "rules": {
            "max_chars": max_chars,
            "width_mode": width_mode,
            "allowed_punctuation": sorted(ALLOWED_PUNCTUATION),
            "ascii_score_colon_allowed": True,
            "single_line_enforced": not allow_multiline,
            "orphan_max_chars": orphan_max_chars,
            "min_cue_ms": min_cue_ms if eff_fmt == "srt" else None,
            "max_cue_ms": max_cue_ms if eff_fmt == "srt" else None,
            "max_cps": max_cps if eff_fmt == "srt" else None,
        },
        "stats": {
            "total_cues_or_lines": total_items,
            "max_line_width": max_observed,
            "avg_line_width": avg_observed,
            "blocking_count": len(blocking_violations),
            "warning_count": len(warnings),
            "parenthetical_line_count": len(parenthetical_items),
            "latin_token_line_count": len(latin_tokens_audit),
            "de_di_de_review_count": len(de_di_de_review_list),
        },
        "blocking_violations": blocking_violations,
        "warnings": warnings,
        "parenthetical_items": parenthetical_items,
        "latin_tokens_audit": latin_tokens_audit,
        "de_di_de_review_list": de_di_de_review_list,
        "verdict": {
            "passed": len(blocking_violations) == 0,
        },
    }


def lint_subtitles(
    input_path: str,
    *,
    fmt: str = "auto",
    max_chars: float = 13.0,
    width_mode: str = "display",
    orphan_max_chars: float = 2.0,
    min_cue_ms: int = 400,
    max_cue_ms: int = 7000,
    max_cps: float = 10.0,
    allow_multiline: bool = False,
) -> dict[str, Any]:
    """Run deterministic broadcast subtitle compliance audit on .txt or .srt."""
    path = Path(input_path)
    if not path.is_file():
        raise FileNotFoundError(f"Subtitle file not found: {input_path}")
    raw_text = path.read_text(encoding="utf-8")

    eff_fmt = fmt
    if eff_fmt == "auto":
        eff_fmt = "srt" if path.suffix.lower() == ".srt" else "txt"

    return _lint_subtitle_content(
        raw_text,
        input_path=str(path),
        eff_fmt=eff_fmt,
        max_chars=max_chars,
        width_mode=width_mode,
        orphan_max_chars=orphan_max_chars,
        min_cue_ms=min_cue_ms,
        max_cue_ms=max_cue_ms,
        max_cps=max_cps,
        allow_multiline=allow_multiline,
    )


def _lint_single_line(
    line: str,
    *,
    ref_index: int,
    timecode: str | None,
    next_line: str | None,
    next_gap_ms: int | None,
    max_chars: float,
    width_mode: str,
    orphan_max_chars: float,
    blocking: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    parenthetical_items: list[dict[str, Any]],
    latin_tokens_audit: list[dict[str, Any]],
    dangling_de_indices: set[int],
    widths: list[float],
) -> None:
    def make_issue(rule: str, detail: str, extra: dict[str, Any] | None = None) -> dict[str, Any]:
        item: dict[str, Any] = {
            "index": ref_index,
            "rule": rule,
            "text": line,
            "detail": detail,
        }
        if timecode is not None:
            item["timecode"] = timecode
        if extra:
            item.update(extra)
        return item

    # 1. Leading / trailing / consecutive whitespace checks
    if line != line.strip(" \t\u3000"):
        blocking.append(
            make_issue("edge_whitespace", "Line has leading or trailing whitespace")
        )
    if "  " in line:
        blocking.append(
            make_issue("consecutive_spaces", "Line contains consecutive spaces (use a single ASCII space)")
        )

    # 2. Disallowed punctuation / symbols / non-ASCII spaces
    bad_chars = _find_forbidden_chars(line)
    if bad_chars:
        blocking.append(
            make_issue(
                "forbidden_punctuation_or_char",
                (
                    f"Disallowed character(s) found: {bad_chars!r} "
                    "(only paired 《》, “”, （）, ASCII ':' strictly between digits like 15:13, and single ASCII space allowed)"
                ),
                {"forbidden_chars": bad_chars},
            )
        )

    # 3. Balanced and non-empty pairs for 《》, “”, and （）
    if not _check_balanced_pairs(line, "《", "》"):
        blocking.append(
            make_issue("unbalanced_book_title_marks", "Unmatched or nested 《》 pair on line")
        )
    elif re.search(r"《\s*》", line):
        blocking.append(
            make_issue("empty_book_title_marks", "Empty 《》 pair on line")
        )

    if not _check_balanced_pairs(line, "“", "”"):
        blocking.append(
            make_issue("unbalanced_double_quotes", "Unmatched or nested “” pair on line")
        )
    elif re.search(r"“\s*”", line):
        blocking.append(
            make_issue("empty_double_quotes", "Empty “” pair on line")
        )

    if not _check_balanced_pairs(line, "（", "）"):
        blocking.append(
            make_issue("unbalanced_parentheses", "Unmatched or nested （） pair on line")
        )
    elif re.search(r"（\s*）", line):
        blocking.append(
            make_issue("empty_parentheses", "Empty （） pair on line")
        )

    # 4. Line width ceiling
    width = compute_line_width(line, width_mode=width_mode)
    widths.append(width)
    if width > max_chars + 1e-9:
        blocking.append(
            make_issue(
                "line_exceeds_max_chars",
                f"Line width {width} exceeds max_chars {max_chars}",
                {"line_width": width, "max_chars": max_chars},
            )
        )

    # 5. Non-blocking editorial audits & warnings
    stripped = line.strip()

    # 5a. Audit every full-width parenthetical clarification so zero unapproved （） sneak through
    paren_spans = [m.strip() for m in PARENTHETICAL_RE.findall(line) if m.strip()]
    if paren_spans:
        rec: dict[str, Any] = {
            "index": ref_index,
            "text": line,
            "clarifications": paren_spans,
        }
        if timecode is not None:
            rec["timecode"] = timecode
        parenthetical_items.append(rec)
        warnings.append(
            make_issue(
                "parenthetical_clarification_audit",
                f"Contains parenthetical clarification {paren_spans!r}; confirm user-approved and restrained",
                {"clarifications": paren_spans},
            )
        )

    # 5b. Flag suspicious dialogue double quotes (“” must NOT wrap quoted speech, only emphasized terms)
    for qm in QUOTED_SPAN_RE.finditer(line):
        inner = qm.group(1).strip()
        if not inner:
            continue
        prefix = line[: qm.start()]
        inner_display_width = compute_line_width(inner, width_mode="display")
        if SPEECH_VERB_PREFIX_RE.search(prefix) or inner_display_width >= 6.0:
            warnings.append(
                make_issue(
                    "suspicious_dialogue_quotes",
                    (
                        f"Quoted span “{inner}” looks like direct speech rather than an emphasized term; "
                        "remove “” around spoken dialogue"
                    ),
                    {"quoted_text": inner, "quoted_display_width": inner_display_width},
                )
            )
            break

    # 5c. Audit Latin/English tokens: warn on casual English greetings (hello/hi/ok),
    #     and keep standard acronyms/terms (e.g. CBA, U18, 5G) in informational latin_tokens_audit
    #     for spelling/casing checks without emitting acronym warnings.
    latin_tokens = _extract_latin_tokens(line)
    if latin_tokens:
        casual = [
            t for t in latin_tokens if unicodedata.normalize("NFKC", t).lower() in CASUAL_ENGLISH_WORDS
        ]
        acronyms = [
            t for t in latin_tokens if unicodedata.normalize("NFKC", t).lower() not in CASUAL_ENGLISH_WORDS
        ]
        l_rec: dict[str, Any] = {
            "index": ref_index,
            "text": line,
            "tokens": latin_tokens,
            "casual_english": casual,
            "acronyms_or_terms": acronyms,
        }
        if timecode is not None:
            l_rec["timecode"] = timecode
        latin_tokens_audit.append(l_rec)
        if casual:
            warnings.append(
                make_issue(
                    "casual_english_greeting",
                    f"Casual English word(s) {casual!r} found; broadcast Chinese captions normally drop casual greetings like hello/hi/ok",
                    {"tokens": casual},
                )
            )

    # 5d. Short line & de-noised dangling tail function word notices
    if 0 < width <= orphan_max_chars:
        warnings.append(
            make_issue(
                "orphan_short_line",
                (
                    f"Very short line (width={width} <= {orphan_max_chars}); "
                    "keep standalone if this is an independent speaker turn (e.g. 对/好/想), "
                    "otherwise consider rebalancing with adjacent same-speaker line"
                ),
                {"line_width": width},
            )
        )
    nfc_stripped = unicodedata.normalize("NFC", stripped)
    for tail_word in DANGLING_TAIL_WORDS:
        if len(nfc_stripped) > len(tail_word) and nfc_stripped.endswith(tail_word):
            if tail_word == "的":
                if _is_likely_sentence_final_de(nfc_stripped, next_line, next_gap_ms):
                    break
                dangling_de_indices.add(ref_index)
            warnings.append(
                make_issue(
                    "dangling_tail_function_word",
                    f"Line ends with potential dangling function word {tail_word!r}; verify semantic continuity",
                    {"tail_word": tail_word},
                )
            )
            break

    # 5e. Non-blocking spot-check clues: stacked inline 就/就是, intra-line repeated 然后, dangling leading '对 '
    if nfc_stripped.startswith("对 ") and len(nfc_stripped) > 2:
        warnings.append(
            make_issue(
                "dangling_leading_dui",
                "Line starts with '对 ' followed by a clause; verify whether it is an orphaned interview ack after cutting the question",
            )
        )
    if INTRA_LINE_RANHOU_RE.search(nfc_stripped):
        warnings.append(
            make_issue(
                "repeated_ranhou_filler",
                "Repeated '然后' within a single line; spot-check audio and trim fast/mumbled repetition",
            )
        )
    for seg in nfc_stripped.split(" "):
        if not seg:
            continue
        if STACKED_JIUSHI_RE.search(seg):
            warnings.append(
                make_issue(
                    "stacked_inline_filler",
                    f"Repeated '就是' inside clause {seg!r}; spot-check whether redundant (keep if natural emphasis)",
                    {"clause": seg},
                )
            )
            break
        if STACKED_JIU_RE.search(seg) and not LEGIT_JIU_CORRELATIVE_RE.search(seg):
            warnings.append(
                make_issue(
                    "stacked_inline_filler",
                    f"Repeated '就' inside clause {seg!r}; spot-check whether redundant (keep if natural emphasis)",
                    {"clause": seg},
                )
            )
            break


def run_srt_to_txt(
    *,
    srt_path: str,
    out_txt: str,
    lint_after: bool,
    max_chars: float,
    width_mode: str,
    max_cue_ms: int = 7000,
    max_cps: float = 10.0,
    report_output_path: str | None = None,
) -> dict[str, Any]:
    """Derive pure broadcast .txt (one cue per line) directly from a validated .srt file.

    Validates source SRT and optional --output report target BEFORE replacing --out-txt so a failed
    conversion/lint/report write never clobbers an existing valid TXT deliverable.
    """
    src = Path(srt_path)
    if not src.is_file():
        raise FileNotFoundError(f"SRT file not found: {srt_path}")
    cues, parse_errors = parse_srt(src.read_text(encoding="utf-8"))
    if parse_errors:
        raise ValueError(f"Cannot convert malformed SRT ({len(parse_errors)} parse error(s)): {parse_errors[0]}")
    if not cues:
        raise ValueError(f"SRT contains zero cues: {srt_path}")

    for cue in cues:
        if not cue["lines"] or all(not ln.strip() for ln in cue["lines"]):
            raise ValueError(
                f"Cannot convert SRT with empty cue text at block #{cue['index']} ({cue['timecode']})"
            )

    srt_lint = None
    if lint_after:
        srt_lint = lint_subtitles(
            str(src),
            fmt="srt",
            max_chars=max_chars,
            width_mode=width_mode,
            max_cue_ms=max_cue_ms,
            max_cps=max_cps,
        )
        if not srt_lint["verdict"]["passed"]:
            return {
                "srt_path": str(src),
                "out_txt": out_txt,
                "out_txt_written": False,
                "line_count": 0,
                "srt_lint": srt_lint["verdict"],
                "srt_blocking_count": srt_lint["stats"]["blocking_count"],
                "srt_blocking_violations": srt_lint["blocking_violations"],
                "srt_warning_count": srt_lint["stats"]["warning_count"],
                "parenthetical_line_count": srt_lint["stats"]["parenthetical_line_count"],
                "parenthetical_items": srt_lint["parenthetical_items"],
                "latin_token_line_count": srt_lint["stats"]["latin_token_line_count"],
                "latin_tokens_audit": srt_lint["latin_tokens_audit"],
                "de_di_de_review_count": srt_lint["stats"]["de_di_de_review_count"],
                "de_di_de_review_list": srt_lint["de_di_de_review_list"],
                "srt_warnings": srt_lint["warnings"],
                "txt_lint": None,
                "txt_blocking_count": None,
                "passed": False,
            }

    out_lines: list[str] = []
    for cue in cues:
        if len(cue["lines"]) == 1:
            out_lines.append(cue["lines"][0])
        else:
            out_lines.append(" ".join(ln.strip() for ln in cue["lines"] if ln.strip()))
    txt_content = "\n".join(out_lines) + "\n"

    dst = Path(out_txt)
    txt_lint = None
    if lint_after and srt_lint is not None:
        txt_lint = _lint_subtitle_content(
            txt_content,
            input_path=str(dst),
            eff_fmt="txt",
            max_chars=max_chars,
            width_mode=width_mode,
        )
        if not txt_lint["verdict"]["passed"]:
            return {
                "srt_path": str(src),
                "out_txt": str(dst),
                "out_txt_written": False,
                "line_count": len(out_lines),
                "srt_lint": srt_lint["verdict"],
                "txt_lint": txt_lint["verdict"],
                "srt_blocking_count": srt_lint["stats"]["blocking_count"],
                "txt_blocking_count": txt_lint["stats"]["blocking_count"],
                "srt_warning_count": srt_lint["stats"]["warning_count"],
                "parenthetical_line_count": srt_lint["stats"]["parenthetical_line_count"],
                "parenthetical_items": srt_lint["parenthetical_items"],
                "latin_token_line_count": srt_lint["stats"]["latin_token_line_count"],
                "latin_tokens_audit": srt_lint["latin_tokens_audit"],
                "de_di_de_review_count": srt_lint["stats"]["de_di_de_review_count"],
                "de_di_de_review_list": srt_lint["de_di_de_review_list"],
                "srt_warnings": srt_lint["warnings"],
                "passed": False,
            }

    result: dict[str, Any] = {
        "srt_path": str(src),
        "out_txt": str(dst),
        "out_txt_written": True,
        "line_count": len(out_lines),
        "passed": True,
    }
    if lint_after and srt_lint is not None and txt_lint is not None:
        result["srt_lint"] = srt_lint["verdict"]
        result["txt_lint"] = txt_lint["verdict"]
        result["srt_blocking_count"] = srt_lint["stats"]["blocking_count"]
        result["txt_blocking_count"] = txt_lint["stats"]["blocking_count"]
        result["srt_warning_count"] = srt_lint["stats"]["warning_count"]
        result["parenthetical_line_count"] = srt_lint["stats"]["parenthetical_line_count"]
        result["parenthetical_items"] = srt_lint["parenthetical_items"]
        result["latin_token_line_count"] = srt_lint["stats"]["latin_token_line_count"]
        result["latin_tokens_audit"] = srt_lint["latin_tokens_audit"]
        result["de_di_de_review_count"] = srt_lint["stats"]["de_di_de_review_count"]
        result["de_di_de_review_list"] = srt_lint["de_di_de_review_list"]
        result["srt_warnings"] = srt_lint["warnings"]
        result["passed"] = bool(srt_lint["verdict"]["passed"] and txt_lint["verdict"]["passed"])

    if dst.is_dir():
        raise IsADirectoryError(f"--out-txt path points to an existing directory: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".subtitle_qc_txt_", suffix=".tmp", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(txt_content)
        report_written = _publish_staged_artifact_and_optional_report(
            tmp_path, dst, result, report_output_path
        )
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if report_written:
        result["_report_written"] = True
    return result


def _ms_to_srt_tc(ms: int) -> str:
    ms_clamped = max(0, int(round(ms)))
    hh = ms_clamped // 3_600_000
    rem = ms_clamped % 3_600_000
    mm = rem // 60_000
    rem %= 60_000
    ss = rem // 1000
    rem %= 1000
    return f"{hh:02d}:{mm:02d}:{ss:02d},{rem:03d}"


def _portable_basename_lower(path_str: str) -> str:
    """Extract lowercase filename across both POSIX ('/') and Windows ('\\') paths."""
    cleaned = (path_str or "").rstrip("/\\")
    if not cleaned:
        return ""
    return re.split(r"[\\/]", cleaned)[-1].lower()


def _path_suffix_parts(path_str: str) -> list[str]:
    """Split a Windows or POSIX path into normalized lowercase path segments."""
    if not path_str:
        return []
    unix_like = path_str.replace("\\", "/")
    norm = posixpath.normpath(unix_like)
    return [p.lower() for p in norm.split("/") if p and p != "."]


def _resolve_roughcut_source(
    src_by_basename: dict[str, list[dict[str, Any]]],
    media_path: str,
    fallback_name: str,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Resolve a timeline clip's media path to a unique Roughcut source (cross-platform Windows/POSIX).

    Disambiguates duplicate basenames across camera cards using the longest unique
    trailing path suffix (>=2 segments). Refuses to guess on remaining ambiguity.
    """
    base = _portable_basename_lower(media_path or fallback_name)
    cands = src_by_basename.get(base) or []
    if not cands:
        return None, None
    if len(cands) == 1:
        return cands[0], None

    target_parts = _path_suffix_parts(media_path)
    scored: list[tuple[int, dict[str, Any]]] = []
    for rec in cands:
        abs_p = (rec.get("locator") or {}).get("absolute_path") or ""
        cand_parts = _path_suffix_parts(abs_p)
        matched = 0
        for a, b in zip(reversed(target_parts), reversed(cand_parts)):
            if a == b:
                matched += 1
            else:
                break
        scored.append((matched, rec))

    max_match = max(s for s, _ in scored)
    best = [rec for s, rec in scored if s == max_match]
    if max_match >= 2 and len(best) == 1:
        return best[0], None

    return None, {
        "reason": "ambiguous_duplicate_basename",
        "basename": base,
        "candidate_source_ids": [r.get("source_id") for r in cands],
    }


def _merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    if not intervals:
        return []
    ordered = sorted((s, e) for s, e in intervals if e > s)
    if not ordered:
        return []
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe + 1e-6:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _merge_int_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted((s, e) for s, e in intervals if e > s)
    if not ordered:
        return []
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        ps, pe = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e))
        else:
            merged.append((s, e))
    return merged


def _subtract_intervals(
    span_start: float,
    span_end: float,
    covered: list[tuple[float, float]],
) -> list[tuple[float, float]]:
    gaps: list[tuple[float, float]] = []
    cur = span_start
    for cs, ce in _merge_intervals(covered):
        if ce <= cur:
            continue
        if cs >= span_end:
            break
        if cs > cur:
            gaps.append((cur, min(cs, span_end)))
        cur = max(cur, min(ce, span_end))
    if cur < span_end:
        gaps.append((cur, span_end))
    return gaps


def _project_words_in_window(
    *,
    tr_data: dict[str, Any],
    person_names: dict[str, str],
    timebase: float,
    tl_s_sec: float,
    clip_dur_sec: float,
    src_in_sec: float,
    keep_tl_start_sec: float | None = None,
    keep_tl_end_sec: float | None = None,
    audio_cut_start_sec: float | None = None,
    audio_cut_end_sec: float | None = None,
    boundary_margin_ms: int = 120,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, list[dict[str, Any]], list[dict[str, Any]]]:
    """Project Roughcut words from [src_in_sec, src_in_sec + clip_dur_sec] onto timeline ms,
    optionally clipping to an active A2 intersection [keep_tl_start_sec, keep_tl_end_sec] and
    flagging leading/trailing words within boundary_margin_ms of the true audio cut edges.

    For segments lacking word-level fine_units:
    - If fully contained within the audible source window (within 5ms float/tick tolerance), emits
      the segment with granularity='segment'.
    - If partially trimmed by a clip cut or A2 overlap (>5ms outside audible source bounds), does NOT
      emit untrimmed deleted text into projected words; instead returns the clipped timeline window
      in partial_segments so the caller routes it to unmatched_*_clips for ear-check / base-SRT anchoring.
    """
    src_out_sec = src_in_sec + clip_dur_sec
    if keep_tl_start_sec is not None and keep_tl_end_sec is not None:
        eff_src_in = src_in_sec + max(0.0, keep_tl_start_sec - tl_s_sec)
        eff_src_out = src_in_sec + min(clip_dur_sec, max(0.0, keep_tl_end_sec - tl_s_sec))
    else:
        eff_src_in = src_in_sec
        eff_src_out = src_out_sec

    clip_words: list[dict[str, Any]] = []
    seg_notes: list[dict[str, Any]] = []
    partial_segments: list[dict[str, Any]] = []
    clipped_out = 0

    for seg in tr_data.get("segments") or []:
        seg_s = float(seg.get("start_ticks", 0)) / timebase
        seg_e = float(seg.get("end_ticks", 0)) / timebase
        if seg_e <= src_in_sec or seg_s >= src_out_sec:
            continue
        speaker = person_names.get(seg.get("person_id") or "", seg.get("local_speaker_id") or "")
        fine_units = seg.get("fine_units") or []
        if fine_units:
            kept_words_in_seg: list[str] = []
            for fu in fine_units:
                ws = float(fu.get("start_ticks", 0)) / timebase
                we = float(fu.get("end_ticks", 0)) / timebase
                w_mid = (ws + we) / 2.0
                if w_mid < src_in_sec - 0.02 or w_mid > src_out_sec + 0.02:
                    continue
                tl_ws = tl_s_sec + max(0.0, ws - src_in_sec)
                tl_we = tl_s_sec + min(clip_dur_sec, max(0.0, we - src_in_sec))
                if keep_tl_start_sec is not None and keep_tl_end_sec is not None:
                    tl_mid = (tl_ws + tl_we) / 2.0
                    if tl_mid < keep_tl_start_sec - 0.02 or tl_mid > keep_tl_end_sec + 0.02:
                        clipped_out += 1
                        continue
                    tl_ws = max(keep_tl_start_sec, min(keep_tl_end_sec, tl_ws))
                    tl_we = max(tl_ws, min(keep_tl_end_sec, tl_we))
                tl_ws_ms = int(round(tl_ws * 1000))
                tl_we_ms = int(round(tl_we * 1000))
                w_text = fu.get("text") or ""
                if w_text:
                    clip_words.append(
                        {
                            "text": w_text,
                            "start_ms": tl_ws_ms,
                            "end_ms": max(tl_ws_ms + 1, tl_we_ms),
                            "speaker": speaker,
                            "granularity": "word",
                        }
                    )
                    kept_words_in_seg.append(w_text)
            if kept_words_in_seg and seg.get("corrected_text"):
                seg_notes.append(
                    {
                        "original_text": seg.get("original_text"),
                        "corrected_text": seg.get("corrected_text"),
                        "speaker": speaker,
                    }
                )
        else:
            txt = seg.get("corrected_text") or seg.get("original_text") or ""
            if not txt:
                continue
            if seg_e <= eff_src_in + 0.005 or seg_s >= eff_src_out - 0.005:
                if keep_tl_start_sec is not None and keep_tl_end_sec is not None:
                    clipped_out += 1
                continue
            # 5ms tolerance absorbs float/tick conversion rounding while catching any real 1-frame cut (16.7ms@60fps, 40ms@25fps)
            is_partially_trimmed = (seg_s < eff_src_in - 0.005) or (seg_e > eff_src_out + 0.005)
            ov_src_s = max(seg_s, eff_src_in)
            ov_src_e = min(seg_e, eff_src_out)
            tl_ws = tl_s_sec + max(0.0, ov_src_s - src_in_sec)
            tl_we = tl_s_sec + min(clip_dur_sec, max(0.0, ov_src_e - src_in_sec))
            if keep_tl_start_sec is not None and keep_tl_end_sec is not None:
                tl_ws = max(keep_tl_start_sec, min(keep_tl_end_sec, tl_ws))
                tl_we = max(tl_ws, min(keep_tl_end_sec, tl_we))
            tl_ws_ms = int(round(tl_ws * 1000))
            tl_we_ms = max(tl_ws_ms + 1, int(round(tl_we * 1000)))
            if is_partially_trimmed:
                partial_segments.append(
                    {
                        "timeline_start_sec": tl_ws,
                        "timeline_end_sec": tl_we,
                        "timeline_start_ms": tl_ws_ms,
                        "timeline_end_ms": tl_we_ms,
                        "start_tc": _ms_to_srt_tc(tl_ws_ms),
                        "end_tc": _ms_to_srt_tc(tl_we_ms),
                        "untrimmed_segment_text": txt,
                        "speaker": speaker,
                        "segment_start_sec": round(seg_s, 4),
                        "segment_end_sec": round(seg_e, 4),
                        "audible_source_in_sec": round(eff_src_in, 4),
                        "audible_source_out_sec": round(eff_src_out, 4),
                    }
                )
            else:
                clip_words.append(
                    {
                        "text": txt,
                        "start_ms": tl_ws_ms,
                        "end_ms": tl_we_ms,
                        "speaker": speaker,
                        "granularity": "segment",
                    }
                )

    boundary_hits: list[dict[str, Any]] = []
    if (
        clip_words
        and boundary_margin_ms > 0
        and audio_cut_start_sec is not None
        and audio_cut_end_sec is not None
    ):
        cut_in_ms = int(round(audio_cut_start_sec * 1000))
        cut_out_ms = int(round(audio_cut_end_sec * 1000))
        first_w = clip_words[0]
        last_w = clip_words[-1]
        near_in = (first_w["start_ms"] - cut_in_ms) <= boundary_margin_ms and first_w["start_ms"] >= cut_in_ms - 50
        near_out = (cut_out_ms - last_w["end_ms"]) <= boundary_margin_ms and last_w["end_ms"] <= cut_out_ms + 50
        if first_w is last_w and near_in and near_out:
            first_w["near_cut_boundary"] = "both"
            boundary_hits.append(
                {
                    "text": first_w["text"],
                    "edge": "both",
                    "start_ms": first_w["start_ms"],
                    "end_ms": first_w["end_ms"],
                    "start_tc": _ms_to_srt_tc(first_w["start_ms"]),
                    "dist_to_in_ms": max(0, first_w["start_ms"] - cut_in_ms),
                    "dist_to_out_ms": max(0, cut_out_ms - first_w["end_ms"]),
                }
            )
        else:
            if near_in:
                first_w["near_cut_boundary"] = "in"
                boundary_hits.append(
                    {
                        "text": first_w["text"],
                        "edge": "in",
                        "start_ms": first_w["start_ms"],
                        "end_ms": first_w["end_ms"],
                        "start_tc": _ms_to_srt_tc(first_w["start_ms"]),
                        "dist_to_in_ms": max(0, first_w["start_ms"] - cut_in_ms),
                    }
                )
            if near_out:
                last_w["near_cut_boundary"] = "out"
                boundary_hits.append(
                    {
                        "text": last_w["text"],
                        "edge": "out",
                        "start_ms": last_w["start_ms"],
                        "end_ms": last_w["end_ms"],
                        "start_tc": _ms_to_srt_tc(last_w["start_ms"]),
                        "dist_to_out_ms": max(0, cut_out_ms - last_w["end_ms"]),
                    }
                )

    return clip_words, seg_notes, clipped_out, boundary_hits, partial_segments


def run_project_roughcut(
    *,
    fcpxml_path: str,
    roughcut_dir: str,
    vo_lane: int = 7,
    dialogue_lane: int = 6,
    source_mode: str = "auto",
    boundary_margin_ms: int = 120,
    report_output_path: str | None = None,
) -> dict[str, Any]:
    """Project upstream Roughcut word-level ASR transcripts onto final FCPXML timeline windows.

    Supports two modes:
    - dedicated_a2: Drives projection from actual audible A2 clips (supporting both legacy lane=6
      and Resolve 21+ SecSpine lane=-1), matching A2's own source directly or intersecting processed
      A2 stems against Roughcut-matched V1 clips, while flagging unmatched/ambiguous/retimed/trimmed-segment
      windows in unmatched_a2_clips. Never resurrects muted V1 dialogue when A2 is empty.
    - legacy_v1_embedded: Used when requested (--source-mode v1) or in auto mode when zero clips
      exist on canonical A2 AND at least one lane=0 audio stream is effectively audible. Drives
      projection directly from audible lane=0 audio streams (supporting synced <clip><video/><audio/>).
    """
    tl = parse_fcpxml(fcpxml_path)
    rc_root = Path(roughcut_dir)
    proj_file = rc_root / "project.json"
    if not proj_file.is_file():
        raise FileNotFoundError(f"Roughcut project.json not found: {proj_file}")

    proj = json.loads(proj_file.read_text(encoding="utf-8"))
    timebase = float(proj.get("settings", {}).get("timebase") or 120000.0)
    persons = proj.get("persons") or {}
    person_names: dict[str, str] = {}
    if isinstance(persons, dict):
        for pid, pinfo in persons.items():
            if isinstance(pinfo, dict):
                person_names[pid] = pinfo.get("name") or pinfo.get("display_name") or pid
    elif isinstance(persons, list):
        for pinfo in persons:
            if isinstance(pinfo, dict) and pinfo.get("person_id"):
                person_names[pinfo["person_id"]] = pinfo.get("name") or pinfo["person_id"]

    active_versions = proj.get("active_transcript_versions") or {}
    sources_raw = proj.get("sources") or {}
    sources_iter = list(sources_raw.values()) if isinstance(sources_raw, dict) else list(sources_raw)

    # Upfront collision guard against project.json and ALL Roughcut transcripts (including active/candidate
    # transcripts for sources absent from the final FCPXML, even when symlinked outside roughcut_dir).
    if report_output_path:
        protected_rc_files: list[Path] = [proj_file]
        seen_src_ids: set[str] = set()
        if isinstance(active_versions, dict):
            for sid, vid in active_versions.items():
                sid_s = str(sid)
                seen_src_ids.add(sid_s)
                if vid:
                    protected_rc_files.append(rc_root / "transcripts" / sid_s / f"{vid}.json")
        for src_rec in sources_iter:
            if isinstance(src_rec, dict) and src_rec.get("source_id"):
                seen_src_ids.add(str(src_rec["source_id"]))
        for sid_s in sorted(seen_src_ids):
            cand_dir = rc_root / "transcripts" / sid_s
            if cand_dir.is_dir():
                protected_rc_files.extend(sorted(cand_dir.glob("*.json")))
        tr_root = rc_root / "transcripts"
        if tr_root.is_dir():
            for entry in sorted(tr_root.iterdir()):
                if entry.is_dir():
                    protected_rc_files.extend(sorted(entry.glob("*.json")))
                elif entry.suffix.lower() == ".json":
                    protected_rc_files.append(entry)
        for prot_p in protected_rc_files:
            if _paths_refer_to_same_file(report_output_path, str(prot_p)):
                raise ValueError(f"--output must not refer to a Roughcut project or transcript file: {prot_p}")

    # Index ALL Roughcut sources by portable lowercase basename as a list (never silently clobber duplicate filenames)
    src_by_basename: dict[str, list[dict[str, Any]]] = {}
    for src_rec in sources_iter:
        if not isinstance(src_rec, dict):
            continue
        abs_p = (src_rec.get("locator") or {}).get("absolute_path") or ""
        base = _portable_basename_lower(abs_p)
        if base:
            src_by_basename.setdefault(base, []).append(src_rec)

    transcript_cache: dict[str, dict[str, Any] | None] = {}

    def load_transcript(source_id: str) -> dict[str, Any] | None:
        if source_id in transcript_cache:
            return transcript_cache[source_id]
        ver_id = active_versions.get(source_id)
        tr_path = None
        if ver_id:
            cand = rc_root / "transcripts" / source_id / f"{ver_id}.json"
            if cand.is_file():
                tr_path = cand
        if tr_path is None:
            cand_dir = rc_root / "transcripts" / source_id
            if cand_dir.is_dir():
                jsons = sorted(cand_dir.glob("*.json"))
                if jsons:
                    tr_path = jsons[-1]
        if report_output_path and tr_path is not None and _paths_refer_to_same_file(report_output_path, str(tr_path)):
            raise ValueError(f"--output must not refer to an active Roughcut transcript file: {tr_path}")
        data = json.loads(tr_path.read_text(encoding="utf-8")) if tr_path else None
        transcript_cache[source_id] = data
        return data

    dialogue_track_idx = canonical_audio_track_index(dialogue_lane)
    vo_track_idx = canonical_audio_track_index(vo_lane)

    def matches_track(c: TimelineClip, raw_lane: int, canon_idx: int | None) -> bool:
        if c.lane == raw_lane:
            return True
        if canon_idx is not None and canonical_audio_track_index(c.lane) == canon_idx:
            return True
        return False

    v1_clips = sorted(
        (c for c in tl.video_clips if c.enabled and c.lane == 0),
        key=lambda c: c.start_frame,
    )
    primary_synced_audio_clips = sorted(
        (c for c in tl.audio_clips if c.lane == 0 and c.tag == "clip" and c.media_path),
        key=lambda c: c.start_frame,
    )
    all_dialogue_lane_clips = [
        c for c in tl.audio_clips if matches_track(c, dialogue_lane, dialogue_track_idx)
    ]
    audible_a2_clips = sorted(
        (c for c in all_dialogue_lane_clips if is_clip_effectively_audible(c)),
        key=lambda c: c.start_frame,
    )
    audible_v1_audio_clips = sorted(
        (c for c in tl.audio_clips if c.lane == 0 and is_clip_effectively_audible(c)),
        key=lambda c: c.start_frame,
    )

    if source_mode == "v1":
        effective_mode = "legacy_v1_embedded"
    elif source_mode == "a2":
        effective_mode = "dedicated_a2"
    else:
        if len(all_dialogue_lane_clips) == 0 and len(audible_v1_audio_clips) > 0:
            effective_mode = "legacy_v1_embedded"
        else:
            effective_mode = "dedicated_a2"

    dialogue_spans: list[dict[str, Any]] = []
    unmatched_v1_clips: list[dict[str, Any]] = []
    unmatched_a2_clips: list[dict[str, Any]] = []
    boundary_words_audit: list[dict[str, Any]] = []
    matched_v1_count = 0
    v1_clips_muted_skipped = 0
    matched_a2_direct_count = 0
    matched_a2_stem_count = 0
    total_a2_clipped_words = 0
    partial_segments_count = 0

    if effective_mode == "legacy_v1_embedded":
        # Count muted/pure-video V1 video clips with zero overlapping audible lane=0 audio
        for vclip in v1_clips:
            vs = float(vclip.tl_start_sec)
            ve = float(vclip.tl_start_sec + vclip.duration_sec)
            if not any(
                float(ac.tl_start_sec + ac.duration_sec) > vs + 0.02
                and float(ac.tl_start_sec) < ve - 0.02
                for ac in audible_v1_audio_clips
            ):
                v1_clips_muted_skipped += 1

        # Drive projection directly from audible lane=0 audio streams so synced <clip><video/><audio/>
        # always uses the audio stream's own ref, media_path, and trimmed source_start_sec.
        for ac in audible_v1_audio_clips:
            ac_s = float(ac.tl_start_sec)
            ac_e = float(ac.tl_start_sec + ac.duration_sec)
            ac_s_ms = int(round(ac_s * 1000))
            ac_e_ms = int(round(ac_e * 1000))

            if (not ac.linear_audio_decodable) or ac.has_time_map:
                unmatched_v1_clips.append(
                    {
                        "clip_name": ac.name,
                        "media_path": ac.media_path,
                        "timeline_start_ms": ac_s_ms,
                        "timeline_end_ms": ac_e_ms,
                        "start_tc": _ms_to_srt_tc(ac_s_ms),
                        "end_tc": _ms_to_srt_tc(ac_e_ms),
                        "a2_active": True,
                        "reason": (
                            "nonlinear_compound_or_multicam_v1"
                            if ac.is_compound_or_multicam
                            else "nonlinear_retimed_v1"
                        ),
                    }
                )
                continue

            src_rec, ambig = _resolve_roughcut_source(src_by_basename, ac.media_path, ac.name)
            tr_data = load_transcript(src_rec["source_id"]) if src_rec else None
            if not src_rec or not tr_data:
                rec_out: dict[str, Any] = {
                    "clip_name": ac.name,
                    "media_path": ac.media_path,
                    "timeline_start_ms": ac_s_ms,
                    "timeline_end_ms": ac_e_ms,
                    "start_tc": _ms_to_srt_tc(ac_s_ms),
                    "end_tc": _ms_to_srt_tc(ac_e_ms),
                    "a2_active": True,
                    "reason": ambig["reason"] if ambig else "no_roughcut_transcript_for_source",
                }
                if ambig:
                    rec_out["candidate_source_ids"] = ambig["candidate_source_ids"]
                unmatched_v1_clips.append(rec_out)
                continue

            matched_v1_count += 1
            src_in_sec = max(0.0, float(ac.source_start_sec - ac.asset_start_sec))
            clip_words, seg_notes, _, b_hits, partial_segs = _project_words_in_window(
                tr_data=tr_data,
                person_names=person_names,
                timebase=timebase,
                tl_s_sec=ac_s,
                clip_dur_sec=float(ac.duration_sec),
                src_in_sec=src_in_sec,
                keep_tl_start_sec=ac_s,
                keep_tl_end_sec=ac_e,
                audio_cut_start_sec=ac_s,
                audio_cut_end_sec=ac_e,
                boundary_margin_ms=boundary_margin_ms,
            )
            for bh in b_hits:
                bh["clip_name"] = ac.name
                bh["boundary_kind"] = "v1_audible_window"
                boundary_words_audit.append(bh)
            for ps in partial_segs:
                partial_segments_count += 1
                unmatched_v1_clips.append(
                    {
                        "clip_name": ac.name,
                        "media_path": ac.media_path,
                        "source_id": src_rec["source_id"],
                        "timeline_start_ms": ps["timeline_start_ms"],
                        "timeline_end_ms": ps["timeline_end_ms"],
                        "start_tc": ps["start_tc"],
                        "end_tc": ps["end_tc"],
                        "a2_active": True,
                        "reason": "partial_segment_without_fine_units",
                        "untrimmed_segment_text": ps["untrimmed_segment_text"],
                        "speaker": ps["speaker"],
                        "segment_start_sec": ps["segment_start_sec"],
                        "segment_end_sec": ps["segment_end_sec"],
                        "audible_source_in_sec": ps["audible_source_in_sec"],
                        "audible_source_out_sec": ps["audible_source_out_sec"],
                    }
                )
            if clip_words:
                dialogue_spans.append(
                    {
                        "kind": "sync_dialogue",
                        "projection_source": "legacy_v1_embedded",
                        "needs_source_verification": False,
                        "clip_name": ac.name,
                        "source_id": src_rec["source_id"],
                        "a2_active": True,
                        "timeline_start_ms": ac_s_ms,
                        "timeline_end_ms": ac_e_ms,
                        "start_tc": _ms_to_srt_tc(ac_s_ms),
                        "end_tc": _ms_to_srt_tc(ac_e_ms),
                        "speech_start_ms": clip_words[0]["start_ms"],
                        "speech_end_ms": clip_words[-1]["end_ms"],
                        "speech_start_tc": _ms_to_srt_tc(clip_words[0]["start_ms"]),
                        "speech_end_tc": _ms_to_srt_tc(clip_words[-1]["end_ms"]),
                        "projected_text": "".join(w["text"] for w in clip_words),
                        "corrected_segment_hints": seg_notes,
                        "words": clip_words,
                    }
                )
    else:
        # dedicated_a2 mode: drive projection from actual audible A2 clips
        for a2 in audible_a2_clips:
            a2_s = float(a2.tl_start_sec)
            a2_e = float(a2.tl_start_sec + a2.duration_sec)
            a2_s_ms = int(round(a2_s * 1000))
            a2_e_ms = int(round(a2_e * 1000))

            if (not a2.linear_audio_decodable) or a2.has_time_map:
                unmatched_a2_clips.append(
                    {
                        "clip_name": a2.name,
                        "media_path": a2.media_path,
                        "lane": a2.lane,
                        "timeline_start_ms": a2_s_ms,
                        "timeline_end_ms": a2_e_ms,
                        "start_tc": _ms_to_srt_tc(a2_s_ms),
                        "end_tc": _ms_to_srt_tc(a2_e_ms),
                        "reason": "nonlinear_compound_or_retimed_a2",
                    }
                )
                continue

            src_rec, ambig = _resolve_roughcut_source(src_by_basename, a2.media_path, a2.name)
            if ambig is not None:
                unmatched_a2_clips.append(
                    {
                        "clip_name": a2.name,
                        "media_path": a2.media_path,
                        "lane": a2.lane,
                        "timeline_start_ms": a2_s_ms,
                        "timeline_end_ms": a2_e_ms,
                        "start_tc": _ms_to_srt_tc(a2_s_ms),
                        "end_tc": _ms_to_srt_tc(a2_e_ms),
                        "reason": ambig["reason"],
                        "candidate_source_ids": ambig["candidate_source_ids"],
                    }
                )
                continue

            tr_data = load_transcript(src_rec["source_id"]) if src_rec else None
            if src_rec is not None and tr_data is not None:
                matched_a2_direct_count += 1
                a2_src_in = max(0.0, float(a2.source_start_sec - a2.asset_start_sec))
                clip_words, seg_notes, _, b_hits, partial_segs = _project_words_in_window(
                    tr_data=tr_data,
                    person_names=person_names,
                    timebase=timebase,
                    tl_s_sec=a2_s,
                    clip_dur_sec=float(a2.duration_sec),
                    src_in_sec=a2_src_in,
                    audio_cut_start_sec=a2_s,
                    audio_cut_end_sec=a2_e,
                    boundary_margin_ms=boundary_margin_ms,
                )
                for bh in b_hits:
                    bh["clip_name"] = a2.name
                    bh["a2_clip_name"] = a2.name
                    bh["boundary_kind"] = "a2_audio_cut"
                    boundary_words_audit.append(bh)
                for ps in partial_segs:
                    partial_segments_count += 1
                    unmatched_a2_clips.append(
                        {
                            "clip_name": a2.name,
                            "media_path": a2.media_path,
                            "lane": a2.lane,
                            "source_id": src_rec["source_id"],
                            "timeline_start_ms": ps["timeline_start_ms"],
                            "timeline_end_ms": ps["timeline_end_ms"],
                            "start_tc": ps["start_tc"],
                            "end_tc": ps["end_tc"],
                            "reason": "partial_segment_without_fine_units",
                            "untrimmed_segment_text": ps["untrimmed_segment_text"],
                            "speaker": ps["speaker"],
                            "segment_start_sec": ps["segment_start_sec"],
                            "segment_end_sec": ps["segment_end_sec"],
                            "audible_source_in_sec": ps["audible_source_in_sec"],
                            "audible_source_out_sec": ps["audible_source_out_sec"],
                        }
                    )
                if clip_words:
                    dialogue_spans.append(
                        {
                            "kind": "sync_dialogue",
                            "projection_source": "a2_direct_source",
                            "needs_source_verification": False,
                            "clip_name": a2.name,
                            "a2_clip_name": a2.name,
                            "source_id": src_rec["source_id"],
                            "a2_active": True,
                            "timeline_start_ms": a2_s_ms,
                            "timeline_end_ms": a2_e_ms,
                            "start_tc": _ms_to_srt_tc(a2_s_ms),
                            "end_tc": _ms_to_srt_tc(a2_e_ms),
                            "speech_start_ms": clip_words[0]["start_ms"],
                            "speech_end_ms": clip_words[-1]["end_ms"],
                            "speech_start_tc": _ms_to_srt_tc(clip_words[0]["start_ms"]),
                            "speech_end_tc": _ms_to_srt_tc(clip_words[-1]["end_ms"]),
                            "projected_text": "".join(w["text"] for w in clip_words),
                            "corrected_segment_hints": seg_notes,
                            "words": clip_words,
                        }
                    )
                continue

            # Path 2: Processed A2 stem not directly in Roughcut sources -> intersect overlapping primary-spine
            # synced <clip> audio streams first (preserves external recorder ref & in-point), then V1 video clips.
            handled_ivs: list[tuple[float, float]] = []
            a1_matched_ivs: list[tuple[float, float]] = []
            matched_any_v1 = False
            saw_partial_seg = False

            def _project_overlap_candidate(
                cand: TimelineClip,
                keep_s: float,
                keep_e: float,
                *,
                is_synced_a1: bool,
            ) -> bool:
                nonlocal matched_any_v1, matched_v1_count, total_a2_clipped_words, partial_segments_count, saw_partial_seg
                if cand.is_compound_or_multicam or cand.has_time_map:
                    return False
                c_src, c_ambig = _resolve_roughcut_source(src_by_basename, cand.media_path, cand.name)
                if c_ambig is not None or c_src is None:
                    return False
                c_tr = load_transcript(c_src["source_id"])
                if c_tr is None:
                    return False

                c_s = float(cand.tl_start_sec)
                c_src_in = max(0.0, float(cand.source_start_sec - cand.asset_start_sec))
                # Pass true A2 clip bounds [a2_s, a2_e] (NOT visual cut bounds keep_s/keep_e)
                # so boundary_words_audit flags only true audio-cut edges, never mid-speech B-roll/angle cuts!
                clip_words, seg_notes, clipped_out, b_hits, partial_segs = _project_words_in_window(
                    tr_data=c_tr,
                    person_names=person_names,
                    timebase=timebase,
                    tl_s_sec=c_s,
                    clip_dur_sec=float(cand.duration_sec),
                    src_in_sec=c_src_in,
                    keep_tl_start_sec=keep_s,
                    keep_tl_end_sec=keep_e,
                    audio_cut_start_sec=a2_s,
                    audio_cut_end_sec=a2_e,
                    boundary_margin_ms=boundary_margin_ms,
                )
                for bh in b_hits:
                    bh["clip_name"] = cand.name
                    bh["a2_clip_name"] = a2.name
                    bh["boundary_kind"] = "a2_audio_cut"
                    boundary_words_audit.append(bh)
                total_a2_clipped_words += clipped_out
                for ps in partial_segs:
                    partial_segments_count += 1
                    saw_partial_seg = True
                    handled_ivs.append((ps["timeline_start_sec"], ps["timeline_end_sec"]))
                    if is_synced_a1:
                        a1_matched_ivs.append((ps["timeline_start_sec"], ps["timeline_end_sec"]))
                    unmatched_a2_clips.append(
                        {
                            "clip_name": a2.name,
                            "v1_clip_name": cand.name,
                            "media_path": a2.media_path,
                            "lane": a2.lane,
                            "source_id": c_src["source_id"],
                            "timeline_start_ms": ps["timeline_start_ms"],
                            "timeline_end_ms": ps["timeline_end_ms"],
                            "start_tc": ps["start_tc"],
                            "end_tc": ps["end_tc"],
                            "reason": "partial_segment_without_fine_units",
                            "untrimmed_segment_text": ps["untrimmed_segment_text"],
                            "speaker": ps["speaker"],
                            "segment_start_sec": ps["segment_start_sec"],
                            "segment_end_sec": ps["segment_end_sec"],
                            "audible_source_in_sec": ps["audible_source_in_sec"],
                            "audible_source_out_sec": ps["audible_source_out_sec"],
                        }
                    )
                if clip_words:
                    handled_ivs.append((keep_s, keep_e))
                    if is_synced_a1:
                        a1_matched_ivs.append((keep_s, keep_e))
                    matched_any_v1 = True
                    matched_v1_count += 1
                elif not partial_segs and not is_synced_a1:
                    handled_ivs.append((keep_s, keep_e))
                    matched_any_v1 = True
                    matched_v1_count += 1
                if clip_words:
                    ov_s_ms = int(round(keep_s * 1000))
                    ov_e_ms = int(round(keep_e * 1000))
                    dialogue_spans.append(
                        {
                            "kind": "sync_dialogue",
                            "projection_source": "v1_inferred_by_a2_overlap",
                            "needs_source_verification": True,
                            "clip_name": cand.name,
                            "a2_clip_name": a2.name,
                            "source_id": c_src["source_id"],
                            "a2_active": True,
                            "a2_clipped_words_count": clipped_out,
                            "timeline_start_ms": ov_s_ms,
                            "timeline_end_ms": ov_e_ms,
                            "start_tc": _ms_to_srt_tc(ov_s_ms),
                            "end_tc": _ms_to_srt_tc(ov_e_ms),
                            "speech_start_ms": clip_words[0]["start_ms"],
                            "speech_end_ms": clip_words[-1]["end_ms"],
                            "speech_start_tc": _ms_to_srt_tc(clip_words[0]["start_ms"]),
                            "speech_end_tc": _ms_to_srt_tc(clip_words[-1]["end_ms"]),
                            "projected_text": "".join(w["text"] for w in clip_words),
                            "corrected_segment_hints": seg_notes,
                            "words": clip_words,
                        }
                    )
                return True

            for a1_cand in primary_synced_audio_clips:
                a1_s = float(a1_cand.tl_start_sec)
                a1_e = float(a1_cand.tl_start_sec + a1_cand.duration_sec)
                if a1_e <= a2_s + 1e-6 or a1_s >= a2_e - 1e-6:
                    continue
                ov_s = max(a1_s, a2_s)
                ov_e = min(a1_e, a2_e)
                if ov_e - ov_s <= 1e-4:
                    continue
                _project_overlap_candidate(a1_cand, ov_s, ov_e, is_synced_a1=True)

            for v1 in v1_clips:
                v1_s = float(v1.tl_start_sec)
                v1_e = float(v1.tl_start_sec + v1.duration_sec)
                if v1_e <= a2_s + 1e-6 or v1_s >= a2_e - 1e-6:
                    continue
                ov_s = max(v1_s, a2_s)
                ov_e = min(v1_e, a2_e)
                if ov_e - ov_s <= 1e-4:
                    continue
                rem_ivs = _subtract_intervals(ov_s, ov_e, a1_matched_ivs) if a1_matched_ivs else [(ov_s, ov_e)]
                for rs, re_s in rem_ivs:
                    if re_s - rs <= 1e-4:
                        continue
                    _project_overlap_candidate(v1, rs, re_s, is_synced_a1=False)

            if matched_any_v1 or saw_partial_seg:
                if matched_any_v1:
                    matched_a2_stem_count += 1
                for gs, ge in _subtract_intervals(a2_s, a2_e, handled_ivs):
                    if ge - gs > 0.30:
                        gs_ms, ge_ms = int(round(gs * 1000)), int(round(ge * 1000))
                        unmatched_a2_clips.append(
                            {
                                "clip_name": a2.name,
                                "media_path": a2.media_path,
                                "lane": a2.lane,
                                "timeline_start_ms": gs_ms,
                                "timeline_end_ms": ge_ms,
                                "start_tc": _ms_to_srt_tc(gs_ms),
                                "end_tc": _ms_to_srt_tc(ge_ms),
                                "reason": "partial_a2_uncovered_by_roughcut_v1",
                            }
                        )
            else:
                unmatched_a2_clips.append(
                    {
                        "clip_name": a2.name,
                        "media_path": a2.media_path,
                        "lane": a2.lane,
                        "timeline_start_ms": a2_s_ms,
                        "timeline_end_ms": a2_e_ms,
                        "start_tc": _ms_to_srt_tc(a2_s_ms),
                        "end_tc": _ms_to_srt_tc(a2_e_ms),
                        "reason": "no_roughcut_transcript_for_a2_or_overlapping_v1",
                    }
                )

    vo_clips = sorted(
        (
            c
            for c in tl.audio_clips
            if matches_track(c, vo_lane, vo_track_idx) and is_clip_effectively_audible(c)
        ),
        key=lambda c: c.start_frame,
    )
    vo_spans = [
        {
            "kind": "narration_vo",
            "clip_name": c.name,
            "media_path": c.media_path,
            "source_offset_sec": round(max(0.0, float(c.source_start_sec - c.asset_start_sec)), 4),
            "duration_sec": round(float(c.duration_sec), 4),
            "timeline_start_ms": int(round(float(c.tl_start_sec) * 1000)),
            "timeline_end_ms": int(round(float(c.tl_start_sec + c.duration_sec) * 1000)),
            "start_tc": _ms_to_srt_tc(int(round(float(c.tl_start_sec) * 1000))),
            "end_tc": _ms_to_srt_tc(int(round(float(c.tl_start_sec + c.duration_sec) * 1000))),
        }
        for c in vo_clips
    ]

    timeline_events = sorted(
        dialogue_spans + vo_spans,
        key=lambda item: item["timeline_start_ms"],
    )

    return {
        "fcpxml_path": fcpxml_path,
        "roughcut_dir": str(rc_root),
        "timeline_name": tl.sequence_name,
        "projection_mode": effective_mode,
        "requested_source_mode": source_mode,
        "duration_sec": round(float(tl.duration_sec), 4),
        "roughcut_timebase_ticks_per_sec": timebase,
        "stats": {
            "v1_clips_total": len(v1_clips),
            "v1_clips_matched_roughcut": matched_v1_count,
            "v1_clips_muted_skipped": v1_clips_muted_skipped,
            "a2_clips_total": len(all_dialogue_lane_clips),
            "a2_clips_audible": len(audible_a2_clips),
            "a2_clips_matched_direct_source": matched_a2_direct_count,
            "a2_clips_matched_via_v1_overlap": matched_a2_stem_count,
            "a2_edge_words_clipped_count": total_a2_clipped_words,
            "dialogue_spans_with_words": len(dialogue_spans),
            "vo_clips_on_lane": len(vo_spans),
            "unmatched_v1_clips_count": len(unmatched_v1_clips),
            "unmatched_a2_clips_count": len(unmatched_a2_clips),
            "partial_segments_unprojected_count": partial_segments_count,
            "boundary_words_count": len(boundary_words_audit),
        },
        "timeline_events": timeline_events,
        "unmatched_v1_clips": unmatched_v1_clips,
        "unmatched_a2_clips": unmatched_a2_clips,
        "boundary_words_audit": boundary_words_audit,
    }


@dataclasses.dataclass(frozen=True)
class _RefChar:
    ch: str
    start_ms: int
    end_ms: int
    source: str             # "projected_word" | "projected_segment" | "base_srt_anchor"
    granularity: str        # "word_level" | "segment_level" | "legacy_unspecified" | "base_srt_cue_level"
    span_id: str
    word_len: int
    independent_slot: bool = False  # True for VO / unmatched-A2 / unmatched-V1 / non-overlapping base_srt cues


def _normalize_match_text(text: str) -> str:
    """Build normalized match-only character key (never alters emitted caption text)."""
    nfkc = unicodedata.normalize("NFKC", text).lower()
    nfkc = nfkc.replace("100%", "百分之百")
    return "".join(
        ch for ch in nfkc if ("\u4e00" <= ch <= "\u9fff") or ("a" <= ch <= "z") or ("0" <= ch <= "9")
    )


def _expand_token_to_ref_chars(
    text: str,
    start_ms: int,
    end_ms: int,
    *,
    source: str,
    granularity: str,
    span_id: str,
    word_len: int,
    independent_slot: bool = False,
) -> list[_RefChar]:
    norm = _normalize_match_text(text)
    if not norm:
        return []
    n = len(norm)
    eff_end = max(start_ms + 1, end_ms)
    span_dur = eff_end - start_ms
    out: list[_RefChar] = []
    for i, ch in enumerate(norm):
        cs = start_ms + int(round(span_dur * i / n))
        ce = start_ms + int(round(span_dur * (i + 1) / n))
        if ce <= cs:
            ce = cs + 1
        out.append(
            _RefChar(
                ch=ch,
                start_ms=cs,
                end_ms=ce,
                source=source,
                granularity=granularity,
                span_id=span_id,
                word_len=word_len,
                independent_slot=independent_slot,
            )
        )
    return out


def _char_multiset_overlap(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    counts: dict[str, int] = {}
    for ch in b:
        counts[ch] = counts.get(ch, 0) + 1
    common = 0
    for ch in a:
        if counts.get(ch, 0) > 0:
            common += 1
            counts[ch] -= 1
    return common / len(a)


def _exact_lcs_align(
    sub_t: str,
    sub_r: str,
    sub_t_lines: list[int] | None = None,
    sub_r_breaks: list[bool] | None = None,
) -> list[tuple[int, int]]:
    """Boundary-aware, contiguity-preferring exact character-level monotonic alignment."""
    n, m = len(sub_t), len(sub_r)
    if n == 0 or m == 0:
        return []
    match_w = 100
    cont_bonus = 15
    dp_free = [[0] * (m + 1) for _ in range(n + 1)]
    dp_cont = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n - 1, -1, -1):
        ti = sub_t[i]
        row_f = dp_free[i]
        row_c = dp_cont[i]
        nxt_f = dp_free[i + 1]
        nxt_c = dp_cont[i + 1]
        same_t_next = (i + 1 < n) and (sub_t_lines is None or sub_t_lines[i + 1] == sub_t_lines[i])
        for j in range(m - 1, -1, -1):
            skip_t = nxt_f[j]
            skip_r = row_f[j + 1]
            best_skip = skip_t if skip_t >= skip_r else skip_r
            if ti == sub_r[j]:
                can_cont_next = same_t_next and (j + 1 < m) and (sub_r_breaks is None or not sub_r_breaks[j + 1])
                nxt_after = nxt_c[j + 1] if can_cont_next else nxt_f[j + 1]
                m_free = match_w + nxt_after
                m_cont = match_w + cont_bonus + nxt_after
                row_f[j] = m_free if m_free >= best_skip else best_skip
                row_c[j] = m_cont if m_cont >= best_skip else best_skip
            else:
                row_f[j] = best_skip
                row_c[j] = best_skip

    pairs: list[tuple[int, int]] = []
    i, j = 0, 0
    in_run = False
    while i < n and j < m:
        cur_table = dp_cont if in_run else dp_free
        cur_val = cur_table[i][j]
        if sub_t[i] == sub_r[j]:
            can_cont_next = (
                (i + 1 < n)
                and (j + 1 < m)
                and (sub_t_lines is None or sub_t_lines[i + 1] == sub_t_lines[i])
                and (sub_r_breaks is None or not sub_r_breaks[j + 1])
            )
            nxt_after = dp_cont[i + 1][j + 1] if can_cont_next else dp_free[i + 1][j + 1]
            m_val = (match_w + (cont_bonus if in_run else 0)) + nxt_after
            if cur_val == m_val:
                pairs.append((i, j))
                i += 1
                j += 1
                in_run = can_cont_next
                continue
        in_run = False
        if dp_free[i + 1][j] >= dp_free[i][j + 1]:
            i += 1
        else:
            j += 1
    return pairs


def _align_chars_monotonic(
    t_str: str,
    r_str: str,
    t_line_ids: list[int] | None = None,
    r_boundary_breaks: list[bool] | None = None,
) -> list[int | None]:
    """Globally optimal boundary-aware monotonic character alignment from t_str -> r_str.

    Preserves TXT line boundaries and speech-span/pause boundaries in BOTH the exact DP path
    (small inputs) and the O(S log M) Fenwick-tree anchor chaining path (full-length documentaries).
    """
    n, m = len(t_str), len(r_str)
    mapping: list[int | None] = [None] * n
    if n == 0 or m == 0:
        return mapping

    if n * m <= 120_000:
        for ti, rj in _exact_lcs_align(t_str, r_str, t_line_ids, r_boundary_breaks):
            mapping[ti] = rj
        return mapping

    # Step 1: Collect maximal exact match seeds (length >= 3) strictly within single TXT line & speech unit
    k = 3
    r_index: dict[str, list[int]] = {}
    for j in range(m - k + 1):
        if r_boundary_breaks is not None and (r_boundary_breaks[j + 1] or r_boundary_breaks[j + 2]):
            continue
        gram = r_str[j : j + k]
        lst = r_index.get(gram)
        if lst is None:
            r_index[gram] = [j]
        elif len(lst) < 60:
            lst.append(j)

    seeds: list[tuple[int, int, int, int]] = []
    for i in range(n - k + 1):
        if t_line_ids is not None and not (t_line_ids[i] == t_line_ids[i + 1] == t_line_ids[i + 2]):
            continue
        cands = r_index.get(t_str[i : i + k])
        if not cands:
            continue
        for j in cands:
            can_extend_left = (
                i > 0
                and j > 0
                and t_str[i - 1] == r_str[j - 1]
                and (t_line_ids is None or t_line_ids[i] == t_line_ids[i - 1])
                and (r_boundary_breaks is None or not r_boundary_breaks[j])
            )
            if can_extend_left:
                continue
            ext = k
            while (
                i + ext < n
                and j + ext < m
                and t_str[i + ext] == r_str[j + ext]
                and (t_line_ids is None or t_line_ids[i + ext] == t_line_ids[i])
                and (r_boundary_breaks is None or not r_boundary_breaks[j + ext])
            ):
                ext += 1
            seeds.append((i, i + ext, j, j + ext))

    # Step 2: O(S log M) Fenwick-tree global weighted monotonic chain DP
    chain: list[tuple[int, int, int, int]] = []
    if seeds:
        events: list[tuple[int, int, int]] = []
        for idx, (ts, te, rs, re_pos) in enumerate(seeds):
            events.append((ts, 1, idx))
            events.append((te, 0, idx))
        events.sort(key=lambda e: (e[0], e[1]))

        bit_size = m + 2
        bit_score = [0] * bit_size
        bit_idx = [-1] * bit_size

        def _bit_update(pos_1based: int, sc: int, s_idx: int) -> None:
            p = pos_1based
            while p < bit_size:
                if sc > bit_score[p]:
                    bit_score[p] = sc
                    bit_idx[p] = s_idx
                p += p & -p

        def _bit_query(pos_1based: int) -> tuple[int, int]:
            p = pos_1based
            best_sc = 0
            best_i = -1
            while p > 0:
                if bit_score[p] > best_sc:
                    best_sc = bit_score[p]
                    best_i = bit_idx[p]
                p -= p & -p
            return best_sc, best_i

        dp_score = [0] * len(seeds)
        dp_prev = [-1] * len(seeds)
        best_global_sc = 0
        best_global_idx = -1

        for _, kind, s_idx in events:
            ts, te, rs, re_pos = seeds[s_idx]
            if kind == 1:
                prev_sc, prev_i = _bit_query(rs + 1)
                cur_sc = prev_sc + (te - ts) * 100 - 15
                dp_score[s_idx] = cur_sc
                dp_prev[s_idx] = prev_i
                if cur_sc > best_global_sc:
                    best_global_sc = cur_sc
                    best_global_idx = s_idx
            else:
                _bit_update(re_pos + 1, dp_score[s_idx], s_idx)

        cur_i = best_global_idx
        while cur_i != -1:
            chain.append(seeds[cur_i])
            cur_i = dp_prev[cur_i]
        chain.reverse()

    # Step 3: Fill anchors and run boundary-aware local exact LCS (or bounded SequenceMatcher) in every gap
    for ts, te, rs, _ in chain:
        for off in range(te - ts):
            mapping[ts + off] = rs + off

    gaps: list[tuple[int, int, int, int]] = []
    cur_t, cur_r = 0, 0
    for ts, te, rs, re_pos in chain:
        if ts > cur_t and rs > cur_r:
            gaps.append((cur_t, ts, cur_r, rs))
        cur_t, cur_r = te, re_pos
    if cur_t < n and cur_r < m:
        gaps.append((cur_t, n, cur_r, m))

    for t0, t1, r0, r1 in gaps:
        sub_t = t_str[t0:t1]
        sub_r = r_str[r0:r1]
        if (t1 - t0) * (r1 - r0) <= 200_000:
            sub_tl = t_line_ids[t0:t1] if t_line_ids is not None else None
            sub_rb = r_boundary_breaks[r0:r1] if r_boundary_breaks is not None else None
            for ti, rj in _exact_lcs_align(sub_t, sub_r, sub_tl, sub_rb):
                mapping[t0 + ti] = r0 + rj
        else:
            sm = difflib.SequenceMatcher(None, sub_t, sub_r, autojunk=False)
            for block in sm.get_matching_blocks():
                for off in range(block.size):
                    mapping[t0 + block.a + off] = r0 + block.b + off

    return mapping


def _find_occurrences(haystack: str, needle: str, lo: int, hi: int) -> list[int]:
    if not needle or lo >= hi:
        return []
    found: list[int] = []
    pos = haystack.find(needle, lo, hi)
    while pos != -1:
        found.append(pos)
        pos = haystack.find(needle, pos + 1, hi)
    return found


def run_sync_txt_to_srt(
    *,
    txt_path: str,
    out_srt: str,
    projected_path: str | None = None,
    base_srt_path: str | None = None,
    lint_after: bool = False,
    max_chars: float = 13.0,
    width_mode: str = "display",
    min_cue_ms: int = 400,
    max_cue_ms: int = 7000,
    max_cps: float = 10.0,
    max_internal_gap_ms: int = 4000,
    report_output_path: str | None = None,
) -> dict[str, Any]:
    """Monotonically align a clean/edited broadcast .txt caption script back to timed .srt cues.

    Uses projected Roughcut word timestamps (--projected) and/or an existing SRT (--base-srt) via
    globally optimal weighted anchor chaining. Strictly fail-closed: never writes or clobbers
    --out-srt on invalid TXT, zero anchors, unplaceable lines, failed --lint gate, or report write failure.
    """
    if not projected_path and not base_srt_path:
        raise ValueError("sync-txt-to-srt requires at least one timing source (--projected and/or --base-srt)")

    txt_src = Path(txt_path)
    if not txt_src.is_file():
        raise FileNotFoundError(f"TXT caption file not found: {txt_path}")
    raw_txt = txt_src.read_text(encoding="utf-8")

    clean_txt = raw_txt.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    raw_lines = clean_txt.split("\n")
    if raw_lines and raw_lines[-1] == "":
        raw_lines = raw_lines[:-1]
    if not raw_lines:
        raise ValueError(f"TXT caption file contains zero lines: {txt_path}")
    for ln_i, ln in enumerate(raw_lines, start=1):
        if not ln.strip():
            raise ValueError(
                f"TXT line {ln_i} is blank (pure broadcast TXT must have one caption per non-empty line without headers/blanks)"
            )

    txt_lint = None
    if lint_after:
        txt_lint = _lint_subtitle_content(
            raw_txt,
            input_path=str(txt_src),
            eff_fmt="txt",
            max_chars=max_chars,
            width_mode=width_mode,
        )
        if not txt_lint["verdict"]["passed"]:
            return {
                "txt_path": str(txt_src),
                "out_srt": out_srt,
                "out_srt_written": False,
                "line_count": len(raw_lines),
                "error": "txt_lint_failed",
                "txt_lint": txt_lint["verdict"],
                "txt_blocking_count": txt_lint["stats"]["blocking_count"],
                "txt_blocking_violations": txt_lint["blocking_violations"],
                "de_di_de_review_count": txt_lint["stats"]["de_di_de_review_count"],
                "de_di_de_review_list": txt_lint["de_di_de_review_list"],
                "srt_lint": None,
                "passed": False,
            }

    # 1. Load timing sources & construct hybrid reference character stream R
    ref_segments: list[tuple[int, int, list[_RefChar]]] = []
    projected_speech_ivs: list[tuple[int, int, str]] = []
    raw_non_projected_ivs: list[tuple[int, int]] = []
    timeline_duration_ms: int | None = None

    if projected_path:
        proj_p = Path(projected_path)
        if not proj_p.is_file():
            raise FileNotFoundError(f"Projected JSON file not found: {projected_path}")
        proj_data = json.loads(proj_p.read_text(encoding="utf-8"))
        if proj_data.get("duration_sec"):
            timeline_duration_ms = int(round(float(proj_data["duration_sec"]) * 1000))
        for ev_idx, ev in enumerate(proj_data.get("timeline_events") or []):
            kind = ev.get("kind")
            if kind == "narration_vo":
                vs = int(ev.get("timeline_start_ms", 0))
                ve = int(ev.get("timeline_end_ms", 0))
                if ve > vs:
                    raw_non_projected_ivs.append((vs, ve))
                continue
            if kind != "sync_dialogue":
                continue
            if ev.get("a2_active") is False:
                continue
            words = ev.get("words") or []
            if not words:
                continue
            span_chars_all: list[_RefChar] = []
            span_id = f"proj_{ev_idx}"
            for w in words:
                w_txt = w.get("text") or ""
                ws = int(w.get("start_ms", 0))
                we = max(ws + 1, int(w.get("end_ms", ws + 1)))
                raw_gran = w.get("granularity")
                if raw_gran == "word":
                    gran = "word_level"
                    src_tag = "projected_word"
                elif raw_gran == "segment":
                    gran = "segment_level"
                    src_tag = "projected_segment"
                else:
                    gran = "legacy_unspecified"
                    src_tag = "projected_word"
                norm_len = len(_normalize_match_text(w_txt))
                w_chars = _expand_token_to_ref_chars(
                    w_txt,
                    ws,
                    we,
                    source=src_tag,
                    granularity=gran,
                    span_id=span_id,
                    word_len=norm_len,
                )
                if w_chars:
                    ref_segments.append((ws, we, w_chars))
                    span_chars_all.extend(w_chars)
                    projected_speech_ivs.append((ws, we, "".join(rc.ch for rc in w_chars)))

        # Collect ALL unprojected windows from BOTH dedicated A2 and legacy V1 modes (including partial segments)
        for u_key in ("unmatched_a2_clips", "unmatched_v1_clips"):
            for u_item in proj_data.get(u_key) or []:
                us = int(u_item.get("timeline_start_ms", 0))
                ue = int(u_item.get("timeline_end_ms", 0))
                if ue > us:
                    raw_non_projected_ivs.append((us, ue))

    non_projected_ivs = _merge_int_intervals(raw_non_projected_ivs)

    fallback_cues: list[dict[str, Any]] = []
    clamped_base_span_ids: set[str] = set()
    if base_srt_path:
        base_p = Path(base_srt_path)
        if not base_p.is_file():
            raise FileNotFoundError(f"Base SRT file not found: {base_srt_path}")
        base_cues, base_errs = parse_srt(base_p.read_text(encoding="utf-8"))
        if base_errs:
            raise ValueError(f"Base SRT is malformed ({len(base_errs)} error(s)): {base_errs[0]}")
        if not base_cues:
            raise ValueError(f"Base SRT contains zero cues: {base_srt_path}")
        for bc in base_cues:
            cs, ce = int(bc["start_ms"]), int(bc["end_ms"])
            if ce <= cs:
                continue
            was_clamped = False
            if projected_path and timeline_duration_ms is not None:
                if cs >= timeline_duration_ms:
                    continue
                if ce > timeline_duration_ms:
                    ce = timeline_duration_ms
                    was_clamped = True
                if ce <= cs:
                    continue
            cue_text = " ".join(ln.strip() for ln in bc["lines"] if ln.strip())
            cue_norm = _normalize_match_text(cue_text)
            if not cue_norm:
                continue
            b_span_id = f"base_{bc['index']}"
            if was_clamped:
                clamped_base_span_ids.add(b_span_id)
            cue_rec = {"start_ms": cs, "end_ms": ce, "text": cue_text, "norm": cue_norm, "span_id": b_span_id}
            if not projected_path:
                chars = _expand_token_to_ref_chars(
                    cue_text,
                    cs,
                    ce,
                    source="base_srt_anchor",
                    granularity="base_srt_cue_level",
                    span_id=b_span_id,
                    word_len=len(cue_norm),
                    independent_slot=True,
                )
                if chars:
                    ref_segments.append((cs, ce, chars))
            else:
                cue_dur = max(1, ce - cs)
                # Sum overlap across merged non-projected windows (VO + unmatched_a2 + unmatched_v1)
                non_proj_ov_ms = sum(
                    max(0, min(ce, ne) - max(cs, ns)) for ns, ne in non_projected_ivs
                )
                ov_raw_ivs: list[tuple[int, int]] = []
                ov_texts: list[str] = []
                for ps, pe, pnorm in projected_speech_ivs:
                    inter_s = max(cs, ps)
                    inter_e = min(ce, pe)
                    if inter_e > inter_s:
                        ov_raw_ivs.append((inter_s, inter_e))
                        ov_texts.append(pnorm)
                ov_ms = sum(e - s for s, e in _merge_int_intervals(ov_raw_ivs))
                ov_ratio = min(1.0, ov_ms / cue_dur)
                text_ov = _char_multiset_overlap(cue_norm, "".join(ov_texts)) if ov_texts else 0.0
                # Preserve base_srt anchor in primary stream whenever it overlaps merged non-projected windows
                # (unless already nearly verbatim covered by projected text) OR is uncovered/low-overlap in projected speech.
                covers_unprojected = non_proj_ov_ms > 0 and (
                    (non_proj_ov_ms / cue_dur) >= 0.25 or text_ov < 0.85
                )
                if covers_unprojected or ov_ratio < 0.50 or text_ov < 0.35:
                    chars = _expand_token_to_ref_chars(
                        cue_text,
                        cs,
                        ce,
                        source="base_srt_anchor",
                        granularity="base_srt_cue_level",
                        span_id=b_span_id,
                        word_len=len(cue_norm),
                        independent_slot=bool(covers_unprojected or ov_ratio == 0.0),
                    )
                    if chars:
                        ref_segments.append((cs, ce, chars))
                else:
                    fallback_cues.append(cue_rec)

    ref_segments.sort(key=lambda item: (item[0], item[1]))
    ref_chars: list[_RefChar] = []
    for _, _, seg_c in ref_segments:
        ref_chars.extend(seg_c)

    if not ref_chars:
        return {
            "txt_path": str(txt_src),
            "out_srt": out_srt,
            "out_srt_written": False,
            "line_count": len(raw_lines),
            "error": "no_usable_timing_anchors",
            "detail": "Reference timing source(s) contain zero usable timed tokens; refusing to fabricate timestamps",
            "passed": False,
        }

    # 2. Build normalized TXT stream with line IDs & reference speech-boundary breaks, then align
    line_norms: list[str] = []
    line_ranges: list[tuple[int, int]] = []
    t_parts: list[str] = []
    t_line_ids: list[int] = []
    cur_off = 0
    for ln_idx, ln in enumerate(raw_lines):
        ln_norm = _normalize_match_text(ln)
        line_norms.append(ln_norm)
        line_ranges.append((cur_off, cur_off + len(ln_norm)))
        t_parts.append(ln_norm)
        t_line_ids.extend([ln_idx] * len(ln_norm))
        cur_off += len(ln_norm)
    t_str = "".join(t_parts)
    r_str = "".join(rc.ch for rc in ref_chars)
    r_boundary_breaks: list[bool] = []
    for r_i, rc in enumerate(ref_chars):
        if r_i == 0:
            r_boundary_breaks.append(True)
        else:
            prev_rc = ref_chars[r_i - 1]
            is_break = (rc.span_id != prev_rc.span_id) or ((rc.start_ms - prev_rc.end_ms) > 150)
            r_boundary_breaks.append(is_break)

    t_to_r = _align_chars_monotonic(t_str, r_str, t_line_ids, r_boundary_breaks)
    total_matched_chars = sum(1 for v in t_to_r if v is not None)
    if total_matched_chars == 0:
        return {
            "txt_path": str(txt_src),
            "out_srt": out_srt,
            "out_srt_written": False,
            "line_count": len(raw_lines),
            "error": "no_usable_timing_anchors",
            "detail": "TXT captions share zero matching characters with supplied timing source(s); refusing to fabricate timestamps",
            "passed": False,
        }

    # 3. Extract per-line provisional anchors, cluster on large internal gaps, check granularity & repeats
    line_records: list[dict[str, Any]] = []
    for k, (ln, ln_norm, (c0, c1)) in enumerate(zip(raw_lines, line_norms, line_ranges)):
        matched_pairs = [(ti - c0, t_to_r[ti]) for ti in range(c0, c1) if t_to_r[ti] is not None]
        rec: dict[str, Any] = {
            "index": k + 1,
            "text": ln,
            "norm": ln_norm,
            "matched_pairs": matched_pairs,
            "matched_ratio": round(len(matched_pairs) / max(1, len(ln_norm)), 4) if ln_norm else 0.0,
            "start_ms": None,
            "end_ms": None,
            "r_start": None,
            "r_end": None,
            "timing_source": "interpolated",
            "granularity": "interpolated",
            "reasons": [],
        }
        if matched_pairs:
            cross_span_gap_ms = min(max_internal_gap_ms, 1200)
            clusters: list[list[tuple[int, int]]] = [[matched_pairs[0]]]
            for mp in matched_pairs[1:]:
                prev_r = clusters[-1][-1][1]
                cur_r = mp[1]
                assert prev_r is not None and cur_r is not None
                gap_ms = ref_chars[cur_r].start_ms - ref_chars[prev_r].end_ms
                diff_span = ref_chars[cur_r].span_id != ref_chars[prev_r].span_id
                if gap_ms > max_internal_gap_ms or (diff_span and gap_ms > cross_span_gap_ms):
                    clusters.append([mp])
                else:
                    clusters[-1].append(mp)
            chosen = max(clusters, key=len)
            if len(clusters) > 1:
                rec["reasons"].append("large_internal_time_gap")
            rec["matched_pairs"] = chosen
            rec["matched_ratio"] = round(len(chosen) / max(1, len(ln_norm)), 4) if ln_norm else 0.0
            first_rel, first_r = chosen[0]
            last_rel, last_r = chosen[-1]
            assert first_r is not None and last_r is not None
            rec["r_start"] = first_r
            rec["r_end"] = last_r

            lead_unmatched = first_rel
            trail_unmatched = max(0, len(ln_norm) - 1 - last_rel)
            s_ms = max(0, ref_chars[first_r].start_ms - min(360, lead_unmatched * 120))
            e_ms = ref_chars[last_r].end_ms + min(360, trail_unmatched * 120)
            if timeline_duration_ms is not None and s_ms < timeline_duration_ms and e_ms > timeline_duration_ms:
                e_ms = max(s_ms + 1, timeline_duration_ms)
            rec["start_ms"] = s_ms
            rec["end_ms"] = max(s_ms + 1, e_ms)

            src_counts: dict[str, int] = {}
            seen_grans: set[str] = set()
            max_legacy_w_len = 0
            hit_clamped_base = False
            for _, r_idx in chosen:
                assert r_idx is not None
                rc = ref_chars[r_idx]
                src_counts[rc.source] = src_counts.get(rc.source, 0) + 1
                seen_grans.add(rc.granularity)
                if rc.granularity == "legacy_unspecified" and rc.word_len > max_legacy_w_len:
                    max_legacy_w_len = rc.word_len
                if rc.span_id in clamped_base_span_ids:
                    hit_clamped_base = True
            if hit_clamped_base:
                rec["reasons"].append("clamped_to_timeline_end")
            rec["timing_source"] = max(src_counts.items(), key=lambda x: x[1])[0]
            if "segment_level" in seen_grans:
                rec["granularity"] = "segment_level"
                rec["reasons"].append("coarse_segment_estimate")
            elif "legacy_unspecified" in seen_grans:
                rec["granularity"] = "legacy_unspecified"
                if max_legacy_w_len >= 10:
                    rec["reasons"].append("coarse_segment_estimate")
            elif "base_srt_cue_level" in seen_grans:
                rec["granularity"] = "base_srt_cue_level"
            else:
                rec["granularity"] = "word_level"
        line_records.append(rec)

    # Identify globally unique landmark lines
    unique_landmark = [False] * len(line_records)
    for k, rec in enumerate(line_records):
        if rec["matched_pairs"] and rec["matched_ratio"] >= 0.5:
            core = "".join(ref_chars[r_i].ch for _, r_i in rec["matched_pairs"] if r_i is not None)
            if len(core) >= 3 and len(_find_occurrences(r_str, core, 0, len(r_str))) == 1:
                unique_landmark[k] = True

    # Any-length repeated-match ambiguity check between surrounding unique landmarks
    for k, rec in enumerate(line_records):
        if not rec["matched_pairs"] or unique_landmark[k]:
            continue
        core = "".join(ref_chars[r_i].ch for _, r_i in rec["matched_pairs"] if r_i is not None)
        if len(core) < 1:
            continue
        r_lo = 0
        for p in range(k - 1, -1, -1):
            if unique_landmark[p] and line_records[p]["r_end"] is not None:
                r_lo = int(line_records[p]["r_end"]) + 1
                break
        r_hi = len(r_str)
        for q in range(k + 1, len(line_records)):
            if unique_landmark[q] and line_records[q]["r_start"] is not None:
                r_hi = int(line_records[q]["r_start"])
                break
        occs = _find_occurrences(r_str, core, r_lo, r_hi)
        if len(occs) >= 2:
            distinct_clusters: list[tuple[int, str, bool]] = []
            for o_pos in occs:
                rc_o = ref_chars[o_pos]
                o_ms = rc_o.start_ms
                o_src = "proj" if rc_o.source.startswith("projected") else "base"
                o_indep = bool(rc_o.independent_slot)
                is_cross_dup = (
                    len(core) >= 3
                    and any(
                        abs(o_ms - c_ms) <= 2000 and o_src != c_src and not (o_indep or c_indep)
                        for c_ms, c_src, c_indep in distinct_clusters
                    )
                )
                if not is_cross_dup:
                    distinct_clusters.append((o_ms, o_src, o_indep))
            if len(distinct_clusters) >= 2:
                rec["reasons"].append("ambiguous_repeated_match")

    # 4. Monotonic-window fallback to base_srt cues for low-match garbled ASR lines
    if fallback_cues:
        for k, rec in enumerate(line_records):
            if rec["matched_ratio"] >= 0.45 or not rec["norm"]:
                continue
            left_ms = 0
            for p in range(k - 1, -1, -1):
                if line_records[p]["end_ms"] is not None and line_records[p]["matched_ratio"] >= 0.45:
                    left_ms = int(line_records[p]["end_ms"])
                    break
            right_ms = 10**12
            for q in range(k + 1, len(line_records)):
                if line_records[q]["start_ms"] is not None and line_records[q]["matched_ratio"] >= 0.45:
                    right_ms = int(line_records[q]["start_ms"])
                    break
            best_fc = None
            best_ov = 0.0
            for fc in fallback_cues:
                if fc["end_ms"] <= left_ms - 500 or fc["start_ms"] >= right_ms + 500:
                    continue
                ov = _char_multiset_overlap(rec["norm"], fc["norm"])
                if ov >= 0.70 and ov > best_ov:
                    best_ov = ov
                    best_fc = fc
            if best_fc is not None:
                rec["start_ms"] = best_fc["start_ms"]
                rec["end_ms"] = best_fc["end_ms"]
                rec["timing_source"] = "base_srt_fallback"
                rec["granularity"] = "base_srt_cue_level"
                rec["matched_ratio"] = round(best_ov, 4)
                rec["reasons"] = [r for r in rec["reasons"] if r != "large_internal_time_gap"]

    for rec in line_records:
        if rec["start_ms"] is not None and rec["matched_ratio"] < 0.45:
            rec["reasons"].append("low_match_ratio")

    # 5. Interpolate unmatched lines (interior gap / zero-gap excess borrow / head-tail extrapolation)
    anchored_indices = [i for i, r in enumerate(line_records) if r["start_ms"] is not None]
    if not anchored_indices:
        return {
            "txt_path": str(txt_src),
            "out_srt": out_srt,
            "out_srt_written": False,
            "line_count": len(raw_lines),
            "error": "no_usable_timing_anchors",
            "passed": False,
        }

    unplaceable_lines: list[dict[str, Any]] = []
    idx_cursor = 0
    total_lines = len(line_records)
    while idx_cursor < total_lines:
        if line_records[idx_cursor]["start_ms"] is not None:
            idx_cursor += 1
            continue
        u_start = idx_cursor
        while idx_cursor < total_lines and line_records[idx_cursor]["start_ms"] is None:
            idx_cursor += 1
        u_end = idx_cursor
        group = line_records[u_start:u_end]
        cnt = len(group)
        weights = [max(1, len(r["norm"]) or len(r["text"].strip())) for r in group]
        w_sum = sum(weights)

        left_rec = line_records[u_start - 1] if u_start > 0 else None
        right_rec = line_records[u_end] if u_end < total_lines else None

        if left_rec is not None and right_rec is not None:
            l_end = int(left_rec["end_ms"])
            r_start = int(right_rec["start_ms"])
            gap = r_start - l_end
            reason_tag = "interpolated_unmatched"
            slot_s, slot_e = l_end, r_start
            if gap < cnt * 100:
                l_dur = int(left_rec["end_ms"]) - int(left_rec["start_ms"])
                r_dur = int(right_rec["end_ms"]) - int(right_rec["start_ms"])
                l_borrow = int(max(0, l_dur - min_cue_ms) * 0.40)
                r_borrow = int(max(0, r_dur - min_cue_ms) * 0.40)
                needed = max(cnt * min_cue_ms, cnt * 200) - max(0, gap)
                if l_borrow + r_borrow > 0 and needed > 0:
                    take_l = min(l_borrow, (needed + 1) // 2)
                    take_r = min(r_borrow, needed - take_l)
                    if take_l + take_r < needed:
                        take_l = min(l_borrow, needed - take_r)
                    left_rec["end_ms"] = int(left_rec["end_ms"]) - take_l
                    right_rec["start_ms"] = int(right_rec["start_ms"]) + take_r
                    slot_s = int(left_rec["end_ms"])
                    slot_e = int(right_rec["start_ms"])
                    reason_tag = "zero_gap_borrowed_slot"
            if slot_e - slot_s < cnt:
                for gr in group:
                    unplaceable_lines.append(
                        {"index": gr["index"], "text": gr["text"], "reason": "no_positive_time_slot"}
                    )
            else:
                cum = 0
                for gr, wt in zip(group, weights):
                    gs = slot_s + int(round((slot_e - slot_s) * cum / w_sum))
                    cum += wt
                    ge = slot_s + int(round((slot_e - slot_s) * cum / w_sum))
                    if ge <= gs:
                        ge = min(slot_e, gs + 1)
                    gr["start_ms"] = gs
                    gr["end_ms"] = ge
                    gr["reasons"].append(reason_tag)
        elif left_rec is None and right_rec is not None:
            r_start = int(right_rec["start_ms"])
            desired_total = sum(min(3500, max(min_cue_ms, int(compute_line_width(g["text"]) * 200))) for g in group)
            if r_start < cnt:
                r_dur = int(right_rec["end_ms"]) - int(right_rec["start_ms"])
                r_borrow = int(max(0, r_dur - min_cue_ms) * 0.40)
                if r_start + r_borrow >= cnt:
                    right_rec["start_ms"] = r_start + r_borrow
                    r_start = int(right_rec["start_ms"])
            if r_start < cnt:
                for gr in group:
                    unplaceable_lines.append(
                        {"index": gr["index"], "text": gr["text"], "reason": "no_leading_headroom"}
                    )
            else:
                alloc = min(desired_total, r_start)
                slot_s = r_start - alloc
                slot_e = r_start
                cum = 0
                for gr, wt in zip(group, weights):
                    gs = slot_s + int(round((slot_e - slot_s) * cum / w_sum))
                    cum += wt
                    ge = slot_s + int(round((slot_e - slot_s) * cum / w_sum))
                    if ge <= gs:
                        ge = min(slot_e, gs + 1)
                    gr["start_ms"] = gs
                    gr["end_ms"] = ge
                    gr["reasons"].append("boundary_extrapolated")
        elif left_rec is not None and right_rec is None:
            l_end = int(left_rec["end_ms"])
            desired_total = sum(min(3500, max(min_cue_ms, int(compute_line_width(g["text"]) * 200))) for g in group)
            if timeline_duration_ms is not None:
                avail = timeline_duration_ms - l_end
                if avail < cnt:
                    l_dur = int(left_rec["end_ms"]) - int(left_rec["start_ms"])
                    l_borrow = int(max(0, l_dur - min_cue_ms) * 0.40)
                    if avail + l_borrow >= cnt:
                        left_rec["end_ms"] = l_end - l_borrow
                        l_end = int(left_rec["end_ms"])
                        avail = timeline_duration_ms - l_end
                if avail < cnt:
                    for gr in group:
                        unplaceable_lines.append(
                            {"index": gr["index"], "text": gr["text"], "reason": "no_trailing_headroom"}
                        )
                    continue
                alloc = min(desired_total, avail)
            else:
                alloc = desired_total
            slot_s = l_end
            slot_e = l_end + alloc
            cum = 0
            for gr, wt in zip(group, weights):
                gs = slot_s + int(round((slot_e - slot_s) * cum / w_sum))
                cum += wt
                ge = slot_s + int(round((slot_e - slot_s) * cum / w_sum))
                if ge <= gs:
                    ge = min(slot_e, gs + 1)
                gr["start_ms"] = gs
                gr["end_ms"] = ge
                gr["reasons"].append("boundary_extrapolated")

    if unplaceable_lines:
        return {
            "txt_path": str(txt_src),
            "out_srt": out_srt,
            "out_srt_written": False,
            "line_count": len(raw_lines),
            "error": "unplaceable_lines",
            "unplaceable_lines": unplaceable_lines,
            "passed": False,
        }

    # 6. Cross-source / jitter overlap boundary trimming
    for k in range(1, total_lines):
        prev_r = line_records[k - 1]
        cur_r = line_records[k]
        ps, pe = int(prev_r["start_ms"]), int(prev_r["end_ms"])
        cs, ce = int(cur_r["start_ms"]), int(cur_r["end_ms"])
        if pe <= cs:
            continue
        cross_source = prev_r["timing_source"] != cur_r["timing_source"]
        if ps < cs and ce > pe:
            if (
                prev_r["timing_source"] == "projected_word"
                and cur_r["timing_source"] != "projected_word"
                and (ce - pe) >= min_cue_ms
            ):
                cut = pe
            elif (
                cur_r["timing_source"] == "projected_word"
                and prev_r["timing_source"] != "projected_word"
                and (cs - ps) >= min_cue_ms
            ):
                cut = cs
            else:
                cut = (cs + pe) // 2
            cut = max(ps + 1, min(ce - 1, cut))
            trim_delta = max(abs(pe - cut), abs(cut - cs))
            prev_r["end_ms"] = cut
            cur_r["start_ms"] = cut
            if trim_delta > 150 or cross_source:
                prev_r["reasons"].append("overlap_boundary_trimmed")
                cur_r["reasons"].append("overlap_boundary_trimmed")
        else:
            lo = min(ps, cs)
            hi = max(pe, ce)
            if hi - lo < 2:
                unplaceable_lines.append(
                    {"index": cur_r["index"], "text": cur_r["text"], "reason": "unresolvable_overlap"}
                )
            else:
                w1 = max(1, len(prev_r["norm"]) or 1)
                w2 = max(1, len(cur_r["norm"]) or 1)
                cut = lo + int(round((hi - lo) * w1 / (w1 + w2)))
                cut = max(lo + 1, min(hi - 1, cut))
                prev_r["start_ms"] = lo
                prev_r["end_ms"] = cut
                cur_r["start_ms"] = cut
                cur_r["end_ms"] = hi
                prev_r["reasons"].append("overlap_boundary_trimmed")
                cur_r["reasons"].append("overlap_boundary_trimmed")

    # Final safety pass: enforce strict monotonicity, positive duration, & current timeline upper bound
    for k, rec in enumerate(line_records):
        s_ms, e_ms = int(rec["start_ms"]), int(rec["end_ms"])
        if timeline_duration_ms is not None:
            if s_ms >= timeline_duration_ms:
                unplaceable_lines.append(
                    {"index": rec["index"], "text": rec["text"], "reason": "exceeds_timeline_duration"}
                )
            elif e_ms > timeline_duration_ms:
                e_ms = timeline_duration_ms
                rec["end_ms"] = e_ms
                rec["reasons"].append("clamped_to_timeline_end")
        if k > 0 and s_ms < int(line_records[k - 1]["end_ms"]):
            unplaceable_lines.append(
                {"index": rec["index"], "text": rec["text"], "reason": "non_monotonic_after_trim"}
            )
        if e_ms <= s_ms:
            unplaceable_lines.append(
                {"index": rec["index"], "text": rec["text"], "reason": "non_positive_duration"}
            )
        if max_cue_ms > 0 and (e_ms - s_ms) > max_cue_ms:
            rec["reasons"].append("overlong_aligned_span")

    if unplaceable_lines:
        return {
            "txt_path": str(txt_src),
            "out_srt": out_srt,
            "out_srt_written": False,
            "line_count": len(raw_lines),
            "error": "unplaceable_lines",
            "unplaceable_lines": unplaceable_lines,
            "passed": False,
        }

    # 7. Format SRT in memory & run --lint BEFORE writing --out-srt (fail-closed)
    srt_blocks = [
        f"{rec['index']}\n{_ms_to_srt_tc(int(rec['start_ms']))} --> {_ms_to_srt_tc(int(rec['end_ms']))}\n{rec['text']}\n"
        for rec in line_records
    ]
    srt_content = "\n".join(srt_blocks)

    timing_sources_summary: dict[str, int] = {}
    timing_granularity_summary: dict[str, int] = {}
    needs_timing_review: list[dict[str, Any]] = []
    for rec in line_records:
        ts = rec["timing_source"]
        tg = rec["granularity"]
        timing_sources_summary[ts] = timing_sources_summary.get(ts, 0) + 1
        timing_granularity_summary[tg] = timing_granularity_summary.get(tg, 0) + 1
        unique_reasons = list(dict.fromkeys(rec["reasons"]))
        if unique_reasons:
            needs_timing_review.append(
                {
                    "index": rec["index"],
                    "timecode": f"{_ms_to_srt_tc(int(rec['start_ms']))} --> {_ms_to_srt_tc(int(rec['end_ms']))}",
                    "text": rec["text"],
                    "timing_source": ts,
                    "granularity": tg,
                    "matched_ratio": rec["matched_ratio"],
                    "reasons": unique_reasons,
                }
            )

    avg_match_ratio = round(
        sum(float(r["matched_ratio"]) for r in line_records) / max(1, len(line_records)), 4
    )

    srt_lint = None
    if lint_after:
        srt_lint = _lint_subtitle_content(
            srt_content,
            input_path=out_srt,
            eff_fmt="srt",
            max_chars=max_chars,
            width_mode=width_mode,
            min_cue_ms=min_cue_ms,
            max_cue_ms=max_cue_ms,
            max_cps=max_cps,
        )
        if not srt_lint["verdict"]["passed"]:
            return {
                "txt_path": str(txt_src),
                "out_srt": out_srt,
                "out_srt_written": False,
                "line_count": len(line_records),
                "timing_sources_summary": timing_sources_summary,
                "timing_granularity_summary": timing_granularity_summary,
                "avg_match_ratio": avg_match_ratio,
                "needs_timing_review_count": len(needs_timing_review),
                "needs_timing_review": needs_timing_review,
                "txt_lint": txt_lint["verdict"] if txt_lint else None,
                "srt_lint": srt_lint["verdict"],
                "srt_blocking_count": srt_lint["stats"]["blocking_count"],
                "srt_blocking_violations": srt_lint["blocking_violations"],
                "srt_warning_count": srt_lint["stats"]["warning_count"],
                "parenthetical_line_count": srt_lint["stats"]["parenthetical_line_count"],
                "parenthetical_items": srt_lint["parenthetical_items"],
                "latin_token_line_count": srt_lint["stats"]["latin_token_line_count"],
                "latin_tokens_audit": srt_lint["latin_tokens_audit"],
                "de_di_de_review_count": srt_lint["stats"]["de_di_de_review_count"],
                "de_di_de_review_list": srt_lint["de_di_de_review_list"],
                "srt_warnings": srt_lint["warnings"],
                "passed": False,
            }

    dst = Path(out_srt)
    result: dict[str, Any] = {
        "txt_path": str(txt_src),
        "projected_path": projected_path,
        "base_srt_path": base_srt_path,
        "out_srt": str(dst),
        "out_srt_written": True,
        "line_count": len(line_records),
        "timing_sources_summary": timing_sources_summary,
        "timing_granularity_summary": timing_granularity_summary,
        "avg_match_ratio": avg_match_ratio,
        "needs_timing_review_count": len(needs_timing_review),
        "needs_timing_review": needs_timing_review,
        "passed": True,
    }
    if lint_after and srt_lint is not None:
        result["txt_lint"] = txt_lint["verdict"] if txt_lint else None
        result["srt_lint"] = srt_lint["verdict"]
        result["srt_blocking_count"] = srt_lint["stats"]["blocking_count"]
        result["srt_warning_count"] = srt_lint["stats"]["warning_count"]
        result["parenthetical_line_count"] = srt_lint["stats"]["parenthetical_line_count"]
        result["parenthetical_items"] = srt_lint["parenthetical_items"]
        result["latin_token_line_count"] = srt_lint["stats"]["latin_token_line_count"]
        result["latin_tokens_audit"] = srt_lint["latin_tokens_audit"]
        result["de_di_de_review_count"] = srt_lint["stats"]["de_di_de_review_count"]
        result["de_di_de_review_list"] = srt_lint["de_di_de_review_list"]
        result["srt_warnings"] = srt_lint["warnings"]
        result["passed"] = bool(
            (txt_lint["verdict"]["passed"] if txt_lint else True) and srt_lint["verdict"]["passed"]
        )

    if dst.is_dir():
        raise IsADirectoryError(f"--out-srt path points to an existing directory: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".subtitle_qc_srt_", suffix=".tmp", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(srt_content)
        report_written = _publish_staged_artifact_and_optional_report(
            tmp_path, dst, result, report_output_path
        )
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if report_written:
        result["_report_written"] = True
    return result


def _resolve_speech_lanes(
    tl: ParsedTimeline,
    lanes: list[int] | None,
    *,
    exact_lanes: bool = False,
) -> tuple[list[int], str, list[int] | None]:
    """Select speech lanes automatically or explicitly.

    - Explicit `lanes` list:
      - `exact_lanes=True`: matches raw lane numbers only.
      - `exact_lanes=False`: matches raw lane numbers plus canonical track equivalents
        (e.g. --lanes 6,7 covers both legacy 6,7 and Resolve 21+ SecSpine -1,-2).
    - `lanes=None` (`--lanes auto`):
      1. If any audible clip exists on legacy lanes 6 or 7: selects audible clips on canonical
         A2+A3 tracks (covering 6, 7, -1, -2 while stripping 8/9/10 and -3..-5 BGM/SFX).
      2. Else if Resolve 21+ Tail-Gap SecSpine layout is present (zero-duration primary-spine <gap>
         hosting negative audio <spine lane="-k">): selects audible canonical A2+A3 (-1,-2 / 6,7);
         if none exist on A2+A3, falls back to [0] if embedded A1 is audible, else fails closed [].
      3. Else (ordinary Roughcut/FCP exports, including connected clips or ordinary FCP negative
         secondary storylines like <spine lane="-3">): selects all audible lanes <= 0, else fails closed [].
    """
    audible_clips = [c for c in tl.audio_clips if is_clip_effectively_audible(c)]
    audible_lanes = {c.lane for c in audible_clips}

    if lanes is not None:
        lane_set = set(lanes)
        if exact_lanes:
            matched = sorted(ln for ln in audible_lanes if ln in lane_set)
            return matched, "explicit_exact", None
        canonical_targets = sorted(
            {
                idx
                for ln in lane_set
                for idx in (canonical_audio_track_index(ln),)
                if idx is not None
            }
        )
        canon_set = set(canonical_targets)
        matched = sorted(
            ln
            for ln in audible_lanes
            if ln in lane_set or (canon_set and canonical_audio_track_index(ln) in canon_set)
        )
        return matched, "explicit", (canonical_targets or None)

    has_legacy_6t_speech = any(c.lane in (6, 7) for c in audible_clips)
    if has_legacy_6t_speech:
        matched = sorted(ln for ln in audible_lanes if canonical_audio_track_index(ln) in (2, 3))
        return matched, "auto_6track_a2_a3", [2, 3]

    if tl.has_tail_gap_secspine_audio:
        sec_speech = sorted(ln for ln in audible_lanes if canonical_audio_track_index(ln) in (2, 3))
        if sec_speech:
            return sec_speech, "auto_6track_a2_a3", [2, 3]
        if 0 in audible_lanes:
            return [0], "auto_standard_embedded", None
        return [], "auto_no_speech_lanes", None

    standard_speech = sorted(ln for ln in audible_lanes if ln <= 0)
    if standard_speech:
        return standard_speech, "auto_standard_embedded", None
    return [], "auto_no_speech_lanes", None


def run_extract_speech_stem(
    *,
    fcpxml_path: str,
    out_wav: str,
    lanes: list[int] | None,
    sample_rate: int,
    path_maps: list[tuple[str, str]],
    strict_missing: bool,
    exact_lanes: bool = False,
    report_output_path: str | None = None,
) -> dict[str, Any]:
    """Render a clean 48kHz speech stem WAV from Info.fcpxml for external/cloud ASR.

    Fails closed without creating or clobbering --out-wav if no speech tracks match, if any
    speech media file is missing on disk, if any audible speech clip is nonlinear/retimed/compound,
    or if writing --output JSON report fails.
    """
    tl = parse_fcpxml(fcpxml_path)

    # Guard against overwriting ANY FCPXML-referenced source media file (both raw/original and --path-map remapped)
    referenced_media_paths: set[str] = set()
    for clip in (*tl.audio_clips, *tl.video_clips):
        if clip.media_path:
            referenced_media_paths.add(clip.media_path)
            referenced_media_paths.add(_resolve_fcpxml_media_path(clip.media_path, fcpxml_path, []))
            referenced_media_paths.add(_resolve_fcpxml_media_path(clip.media_path, fcpxml_path, path_maps))
            mapped = apply_path_maps(clip.media_path, path_maps)
            if mapped:
                referenced_media_paths.add(mapped)
    for asset in tl.assets.values():
        src = asset.get("src") or ""
        if src:
            referenced_media_paths.add(src)
            referenced_media_paths.add(_resolve_fcpxml_media_path(src, fcpxml_path, []))
            referenced_media_paths.add(_resolve_fcpxml_media_path(src, fcpxml_path, path_maps))
            mapped = apply_path_maps(src, path_maps)
            if mapped:
                referenced_media_paths.add(mapped)

    for src_p in sorted(referenced_media_paths):
        if _paths_refer_to_same_file(out_wav, src_p):
            raise ValueError(f"--out-wav must not refer to an FCPXML source media file: {src_p}")
        if report_output_path and _paths_refer_to_same_file(report_output_path, src_p):
            raise ValueError(f"--output must not refer to an FCPXML source media file: {src_p}")

    selected_lanes, lanes_mode, canonical_targets = _resolve_speech_lanes(
        tl, lanes, exact_lanes=exact_lanes
    )
    win_end_sec = float(tl.duration_sec)
    out_path = Path(out_wav)
    requested_lanes = sorted(set(lanes)) if lanes is not None else None

    if not selected_lanes:
        msg = (
            "No audible speech clips found in auto-detected lanes (6,7 / Tail-Gap SecSpine -1,-2 / standard <=0); "
            "pass --lanes explicitly."
            if lanes is None
            else f"No audible speech clips found on requested lanes {requested_lanes}."
        )
        return {
            "fcpxml_path": fcpxml_path,
            "timeline_name": tl.sequence_name,
            "lanes_mode": lanes_mode,
            "speech_lanes_requested": requested_lanes,
            "speech_canonical_tracks": canonical_targets,
            "speech_lanes_included": [],
            "out_wav": str(out_path),
            "out_wav_written": False,
            "duration_sec": round(win_end_sec, 4),
            "sample_rate": sample_rate,
            "total_samples": 0,
            "speech_clips_rendered": 0,
            "missing_clips_count": 0,
            "missing_clips": [],
            "unverified_nonlinear_clips_count": 0,
            "unverified_nonlinear_clips": [],
            "blocking_issues": [f"zero_speech_clips_rendered: {msg}"],
            "error": msg,
            "passed": False,
        }

    lane_set = set(selected_lanes)
    filtered_audio = tuple(c for c in tl.audio_clips if c.lane in lane_set)
    speech_tl = dataclasses.replace(tl, audio_clips=filtered_audio)

    total_samples = max(1, int(round(win_end_sec * sample_rate)))
    active, missing, unverified_nonlinear = _collect_window_clips(
        speech_tl, 0.0, win_end_sec, path_maps
    )

    if strict_missing and missing:
        raise FileNotFoundError(
            f"{len(missing)} audio media file(s) missing on disk; first missing: {missing[0]['resolved_path']}"
        )

    blocking_issues: list[str] = []
    if missing:
        blocking_issues.append(f"missing_speech_clips: {len(missing)} file(s) missing on disk")
    if unverified_nonlinear:
        blocking_issues.append(
            f"unverified_nonlinear_speech_clips: {len(unverified_nonlinear)} audible compound/multicam/retimed "
            "speech clip(s) cannot be linearly mixed by FFmpeg; export a clean speech WAV directly from your NLE "
            "to avoid missing captions"
        )
    if not active and not unverified_nonlinear:
        blocking_issues.append("zero_speech_clips_rendered: no audible clips found on selected speech tracks")

    if blocking_issues:
        return {
            "fcpxml_path": fcpxml_path,
            "timeline_name": tl.sequence_name,
            "lanes_mode": lanes_mode,
            "speech_lanes_requested": requested_lanes,
            "speech_canonical_tracks": canonical_targets,
            "speech_lanes_included": selected_lanes,
            "out_wav": str(out_path),
            "out_wav_written": False,
            "duration_sec": round(win_end_sec, 4),
            "sample_rate": sample_rate,
            "total_samples": 0,
            "speech_clips_rendered": 0,
            "missing_clips_count": len(missing),
            "missing_clips": missing,
            "unverified_nonlinear_clips_count": len(unverified_nonlinear),
            "unverified_nonlinear_clips": unverified_nonlinear,
            "blocking_issues": blocking_issues,
            "passed": False,
        }

    if out_path.is_dir():
        raise IsADirectoryError(f"--out-wav path points to an existing directory: {out_path}")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_wav_name = tempfile.mkstemp(prefix=".subtitle_qc_stem_", suffix=".wav", dir=str(out_path.parent))
    os.close(fd)
    tmp_wav_path = Path(tmp_wav_name)

    result: dict[str, Any] = {
        "fcpxml_path": fcpxml_path,
        "timeline_name": tl.sequence_name,
        "lanes_mode": lanes_mode,
        "speech_lanes_requested": requested_lanes,
        "speech_canonical_tracks": canonical_targets,
        "speech_lanes_included": selected_lanes,
        "out_wav": str(out_path),
        "out_wav_written": True,
        "duration_sec": round(win_end_sec, 4),
        "sample_rate": sample_rate,
        "total_samples": total_samples,
        "speech_clips_rendered": len(active),
        "missing_clips_count": 0,
        "missing_clips": [],
        "unverified_nonlinear_clips_count": 0,
        "unverified_nonlinear_clips": [],
        "blocking_issues": [],
        "passed": True,
    }

    try:
        _render_active_clips_to_wav(
            active,
            total_samples=total_samples,
            sample_rate=sample_rate,
            out_wav=tmp_wav_path,
        )
        report_written = _publish_staged_artifact_and_optional_report(
            tmp_wav_path, out_path, result, report_output_path
        )
    except Exception:
        try:
            tmp_wav_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    if report_written:
        result["_report_written"] = True
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Standalone broadcast TV subtitle linter, Roughcut projector, bidirectional TXT<->SRT syncer, "
            "and clean speech stem extractor."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_lint = sub.add_parser(
        "lint",
        help="Validate broadcast caption .txt or .srt against 13-char width, punctuation whitelist, de/di/de audit, and timecode rules.",
    )
    p_lint.add_argument("--input", required=True, help="Path to .txt or .srt caption file")
    p_lint.add_argument("--output", required=True, help="Output JSON report path")
    p_lint.add_argument("--format", choices=["auto", "txt", "srt"], default="auto", help="Input format (default: auto)")
    p_lint.add_argument("--max-chars", type=float, default=13.0, help="Max character width per line (default: 13)")
    p_lint.add_argument(
        "--width-mode",
        choices=["display", "chars"],
        default="display",
        help="display (CJK/《》“”（）=1.0, ASCII=0.5) or chars (non-space char=1.0); default: display",
    )
    p_lint.add_argument(
        "--orphan-max-chars",
        type=float,
        default=2.0,
        help="Warn when a line width is <= this value (default: 2.0)",
    )
    p_lint.add_argument(
        "--min-cue-ms",
        type=int,
        default=400,
        help="Minimum SRT cue duration in ms before warning (default: 400)",
    )
    p_lint.add_argument(
        "--max-cue-ms",
        type=int,
        default=7000,
        help="Maximum SRT cue duration in ms before warning (default: 7000; 0 to disable)",
    )
    p_lint.add_argument(
        "--max-cps",
        type=float,
        default=10.0,
        help="Maximum SRT reading speed in width-mode chars/sec before warning (default: 10.0; 0 to disable)",
    )
    p_lint.add_argument(
        "--allow-multiline",
        action="store_true",
        help="Allow multi-line SRT cues (broadcast TV sync caption default is single-line)",
    )
    p_lint.add_argument(
        "--fail-on-issues",
        action="store_true",
        help="Exit with code 1 if any blocking violations are detected",
    )

    p_conv = sub.add_parser(
        "srt-to-txt",
        help="Derive pure line-by-line broadcast .txt directly from a verified .srt file.",
    )
    p_conv.add_argument("--srt", required=True, help="Input .srt path")
    p_conv.add_argument("--out-txt", required=True, help="Output pure .txt path")
    p_conv.add_argument("--output", required=True, help="Output JSON report path")
    p_conv.add_argument("--lint", action="store_true", help="Also lint both .srt and generated .txt")
    p_conv.add_argument("--max-chars", type=float, default=13.0, help="Max character width for --lint (default: 13)")
    p_conv.add_argument("--width-mode", choices=["display", "chars"], default="display")
    p_conv.add_argument("--max-cue-ms", type=int, default=7000, help="Max cue duration warning threshold in ms (default: 7000)")
    p_conv.add_argument("--max-cps", type=float, default=10.0, help="Max reading speed warning threshold in chars/s (default: 10.0)")

    p_proj = sub.add_parser(
        "project-roughcut",
        help="Project upstream Roughcut word-level transcripts onto final FCPXML cut windows (zero re-ASR for matched clips).",
    )
    p_proj.add_argument("--fcpxml", required=True, help="Path to final Info.fcpxml")
    p_proj.add_argument("--roughcut-dir", required=True, help="Path to upstream roughcut-project directory containing project.json")
    p_proj.add_argument("--output", required=True, help="Output JSON projection report path")
    p_proj.add_argument("--vo-lane", type=int, default=7, help="FCPXML audio lane for narration/VO (default: 7 = A3; also matches SecSpine -2)")
    p_proj.add_argument("--dialogue-lane", type=int, default=6, help="FCPXML audio lane for sync dialogue (default: 6 = A2; also matches SecSpine -1)")
    p_proj.add_argument(
        "--source-mode",
        choices=["auto", "a2", "v1"],
        default="auto",
        help="Dialogue projection mode: 'auto' (dedicated A2 unless 0 A2 clips & audible V1), 'a2' (strict A2), or 'v1' (legacy V1 embedded audio)",
    )
    p_proj.add_argument(
        "--boundary-margin-ms",
        type=int,
        default=120,
        help="Flag leading/trailing projected words within this many ms of an audio cut edge (default: 120; 0 to disable)",
    )

    p_sync = sub.add_parser(
        "sync-txt-to-srt",
        help="Monotonically align a clean/edited broadcast .txt back to timed .srt cues via projected.json and/or base .srt.",
    )
    p_sync.add_argument("--txt", required=True, help="Input clean/edited pure broadcast .txt path")
    p_sync.add_argument("--out-srt", required=True, help="Output aligned .srt path")
    p_sync.add_argument("--output", required=True, help="Output JSON report path")
    p_sync.add_argument("--projected", default=None, help="Optional projected Roughcut JSON from project-roughcut")
    p_sync.add_argument("--base-srt", default=None, help="Optional existing/base .srt for VO anchors, standalone mode, or garbled ASR fallback")
    p_sync.add_argument("--lint", action="store_true", help="Lint TXT before alignment and generated SRT before writing --out-srt")
    p_sync.add_argument("--max-chars", type=float, default=13.0, help="Max character width for --lint (default: 13)")
    p_sync.add_argument("--width-mode", choices=["display", "chars"], default="display")
    p_sync.add_argument("--min-cue-ms", type=int, default=400, help="Minimum readable cue duration in ms (default: 400)")
    p_sync.add_argument("--max-cue-ms", type=int, default=7000, help="Max cue duration warning threshold in ms (default: 7000)")
    p_sync.add_argument("--max-cps", type=float, default=10.0, help="Max reading speed warning threshold in chars/s (default: 10.0)")
    p_sync.add_argument(
        "--max-internal-gap-ms",
        type=int,
        default=4000,
        help="Guard threshold in ms to prevent a single cue spanning across a large silent gap (default: 4000)",
    )

    p_stem = sub.add_parser(
        "extract-speech-stem",
        help="Render a clean 48kHz speech WAV from Info.fcpxml for external/cloud ASR.",
    )
    p_stem.add_argument("--fcpxml", required=True, help="Path to final Info.fcpxml")
    p_stem.add_argument("--out-wav", required=True, help="Output clean speech WAV path")
    p_stem.add_argument("--output", required=True, help="Output JSON report path")
    p_stem.add_argument(
        "--lanes",
        default="auto",
        help=(
            "FCPXML audio lanes to include: 'auto' (prefers canonical A2+A3 on 6-track mixes including legacy 6,7 "
            "and Tail-Gap SecSpine -1,-2, else standard <=0) or comma-separated integers like '6,7', '-1,-2', or '0' (default: auto)"
        ),
    )
    p_stem.add_argument(
        "--exact-lanes",
        action="store_true",
        help="When explicit --lanes integers are supplied, match only raw lane numbers without positive/negative canonical equivalence",
    )
    p_stem.add_argument("--sample-rate", type=int, default=48000, help="Sample rate (default: 48000)")
    p_stem.add_argument("--path-map", action="append", default=[], help="Optional repeatable prefix remap FROM=TO")
    p_stem.add_argument("--strict-missing", action="store_true", help="Fail immediately with error if any speech clip file is missing")

    return parser


def _normalize_negative_lane_argv(argv: list[str]) -> list[str]:
    """Allow negative lane lists like `--lanes -1,-2` without requiring `--lanes=-1,-2`."""
    normalized: list[str] = []
    i = 0
    while i < len(argv):
        tok = argv[i]
        if (
            tok in ("--lanes", "--vo-lane", "--dialogue-lane")
            and i + 1 < len(argv)
            and re.fullmatch(r"-\d+(?:,-?\d+)*", argv[i + 1].strip())
        ):
            normalized.append(f"{tok}={argv[i + 1].strip()}")
            i += 2
        else:
            normalized.append(tok)
            i += 1
    return normalized


def main() -> None:
    parser = build_parser()
    args = parser.parse_args(_normalize_negative_lane_argv(sys.argv[1:]))
    try:
        if args.command == "lint":
            if _paths_refer_to_same_file(args.output, args.input):
                fail("--output JSON report path must not refer to the same file as --input")
            report = lint_subtitles(
                args.input,
                fmt=args.format,
                max_chars=args.max_chars,
                width_mode=args.width_mode,
                orphan_max_chars=args.orphan_max_chars,
                min_cue_ms=args.min_cue_ms,
                max_cue_ms=args.max_cue_ms,
                max_cps=args.max_cps,
                allow_multiline=bool(args.allow_multiline),
            )
            write_json_output(report, args.output)
            if args.fail_on_issues and not report["verdict"]["passed"]:
                sys.exit(1)
        elif args.command == "srt-to-txt":
            if _paths_refer_to_same_file(args.output, args.out_txt):
                fail("--output JSON report path must not refer to the same file as --out-txt")
            if _paths_refer_to_same_file(args.output, args.srt):
                fail("--output JSON report path must not refer to the same file as --srt")
            if _paths_refer_to_same_file(args.out_txt, args.srt):
                fail("--out-txt path must not refer to the same file as --srt")
            report = run_srt_to_txt(
                srt_path=args.srt,
                out_txt=args.out_txt,
                lint_after=bool(args.lint),
                max_chars=args.max_chars,
                width_mode=args.width_mode,
                max_cue_ms=args.max_cue_ms,
                max_cps=args.max_cps,
                report_output_path=args.output,
            )
            already_written = bool(report.pop("_report_written", False))
            if not already_written:
                write_json_output(report, args.output)
            if args.lint and not report.get("passed"):
                sys.exit(1)
        elif args.command == "project-roughcut":
            if _paths_refer_to_same_file(args.output, args.fcpxml):
                fail("--output JSON report path must not refer to the same file as --fcpxml")
            if _path_is_inside_dir(args.output, args.roughcut_dir):
                fail(
                    "--output JSON report path must not be inside read-only --roughcut-dir "
                    "(protects project.json and transcripts/ from accidental overwrite)"
                )
            report = run_project_roughcut(
                fcpxml_path=args.fcpxml,
                roughcut_dir=args.roughcut_dir,
                vo_lane=args.vo_lane,
                dialogue_lane=args.dialogue_lane,
                source_mode=args.source_mode,
                boundary_margin_ms=args.boundary_margin_ms,
                report_output_path=args.output,
            )
            write_json_output(report, args.output)
        elif args.command == "sync-txt-to-srt":
            if not args.projected and not args.base_srt:
                fail("sync-txt-to-srt requires at least one timing source (--projected and/or --base-srt)")
            checked_pairs: list[tuple[str, str, str, str]] = [
                ("--output", args.output, "--out-srt", args.out_srt),
                ("--output", args.output, "--txt", args.txt),
                ("--out-srt", args.out_srt, "--txt", args.txt),
            ]
            if args.projected:
                checked_pairs.append(("--output", args.output, "--projected", args.projected))
                checked_pairs.append(("--out-srt", args.out_srt, "--projected", args.projected))
            if args.base_srt:
                checked_pairs.append(("--output", args.output, "--base-srt", args.base_srt))
                checked_pairs.append(("--out-srt", args.out_srt, "--base-srt", args.base_srt))
            for label_a, path_a, label_b, path_b in checked_pairs:
                if _paths_refer_to_same_file(path_a, path_b):
                    fail(f"{label_a} path must not refer to the same file as {label_b}")
            report = run_sync_txt_to_srt(
                txt_path=args.txt,
                out_srt=args.out_srt,
                projected_path=args.projected,
                base_srt_path=args.base_srt,
                lint_after=bool(args.lint),
                max_chars=args.max_chars,
                width_mode=args.width_mode,
                min_cue_ms=args.min_cue_ms,
                max_cue_ms=args.max_cue_ms,
                max_cps=args.max_cps,
                max_internal_gap_ms=args.max_internal_gap_ms,
                report_output_path=args.output,
            )
            already_written = bool(report.pop("_report_written", False))
            if not already_written:
                write_json_output(report, args.output)
            if not report.get("passed"):
                sys.exit(1)
        elif args.command == "extract-speech-stem":
            if _paths_refer_to_same_file(args.output, args.out_wav):
                fail("--output JSON report path must not refer to the same file as --out-wav")
            if _paths_refer_to_same_file(args.output, args.fcpxml):
                fail("--output JSON report path must not refer to the same file as --fcpxml")
            if _paths_refer_to_same_file(args.out_wav, args.fcpxml):
                fail("--out-wav path must not refer to the same file as --fcpxml")
            raw_lanes = (args.lanes or "").strip().lower()
            if raw_lanes == "auto":
                parsed_lanes: list[int] | None = None
            else:
                parsed_lanes = [int(x.strip()) for x in args.lanes.split(",") if x.strip()]
                if not parsed_lanes:
                    fail("--lanes must be 'auto' or contain at least one integer lane")
            report = run_extract_speech_stem(
                fcpxml_path=args.fcpxml,
                out_wav=args.out_wav,
                lanes=parsed_lanes,
                sample_rate=args.sample_rate,
                path_maps=parse_path_map_args(args.path_map),
                strict_missing=bool(args.strict_missing),
                exact_lanes=bool(args.exact_lanes),
                report_output_path=args.output,
            )
            already_written = bool(report.pop("_report_written", False))
            if not already_written:
                write_json_output(report, args.output)
            if not report.get("passed"):
                sys.exit(1)
        else:
            fail(f"Unknown command: {args.command}")
    except Exception as exc:
        fail(str(exc))


if __name__ == "__main__":
    main()
