#!/usr/bin/env python3
"""Standalone broadcast Chinese subtitle linter, Roughcut projector, SRT->TXT exporter, and speech stem extractor.

Zero external Python dependencies (Python 3.10+ stdlib only; `ffmpeg` is required only for `extract-speech-stem`).

Subcommands:
- project-roughcut:    Project existing word-level ASR transcripts from an upstream Roughcut project
                       directly onto the final timeline's exact FCPXML cut windows (zero re-ASR for
                       matched V1 sync dialogue, plus exact timeline windows for VO clips and any
                       unmatched speech segments).
- extract-speech-stem: Render a clean 48kHz speech WAV from Info.fcpxml for external/cloud ASR
                       (`--lanes auto` selects A2+A3 lanes 6,7 on 6-track mixes to strip BGM/SFX,
                       or falls back to standard lane<=0 embedded/detached audio on Roughcut/FCP exports).
- lint:                Deterministically verify broadcast TV caption text (.txt or .srt) against:
                       - Max visual character width per line (default 13.0, NFC-normalized)
                       - Punctuation whitelist (only paired 《》, “”, （）, single-colon ASCII score ':'
                         strictly inside numeric scores like 15:13, and single ASCII space for pauses;
                         forbids ？, ！, 。, ，, 、, ；, ：, chained colons, ——, ……, half-width (),
                         ASCII quotes, full-width spaces)
                       - Zero leading/trailing/double spaces & balanced/non-empty 《》/“”/（） pairs
                       - Single-line cues, monotonic non-overlapping SRT timecodes, and editorial audits
                         (parenthetical clarifications, suspicious dialogue quotes, casual English greetings,
                         informational Latin token casing audit, orphan-line & dangling-function-word warnings)
- srt-to-txt:          Validate .srt and derive 1:1 pure line-by-line broadcast .txt without clobbering
                       existing outputs on failure or colliding paths.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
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
# Self-contained FCPXML & JSON utilities (stdlib-only)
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


def normalize_media_path(uri_or_path: str) -> str:
    """Decode file:// URI or filesystem path into a normalized path string."""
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


def write_json_output(data: Any, output_path: str) -> None:
    """Write JSON payload with indent=2 to output_path and emit a concise status line."""
    try:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        print(f"OK: wrote JSON report to {out}")
    except (OSError, TypeError) as exc:
        print(f"ERROR: failed to write output '{output_path}': {exc}", file=sys.stderr)
        sys.exit(1)


def fail(message: str, code: int = 1) -> None:
    """Print an actionable error message to stderr and exit non-zero."""
    print(f"ERROR: {message}", file=sys.stderr)
    sys.exit(code)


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


@dataclasses.dataclass(frozen=True)
class SpineTransition:
    """Native transition element on the primary storyline."""

    name: str
    start_frame: int
    end_frame: int
    offset_sec: Fraction
    duration_sec: Fraction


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


def parse_fcpxml(path: str | Path) -> ParsedTimeline:
    """Parse an FCPXML 1.9/1.10 file into a structured ParsedTimeline."""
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
        assets[asset_id] = {
            "id": asset_id,
            "name": asset.attrib.get("name", ""),
            "src": normalize_media_path(raw_src),
            "raw_src": raw_src,
            "hasVideo": asset.attrib.get("hasVideo") == "1",
            "hasAudio": asset.attrib.get("hasAudio") == "1",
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

    project = root.find(".//project")
    seq = project.find("sequence") if project is not None else None
    if seq is None:
        seq = root.find(".//project/sequence")
    if seq is None:
        seq = root.find(".//sequence")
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

    def walk(
        el: ET.Element,
        parent_tl_start_sec: Fraction,
        parent_start_sec: Fraction,
        is_spine: bool = False,
    ) -> None:
        nonlocal kf_total, kf_enabled
        tag = el.tag
        if tag == "transition":
            off = parse_rational_seconds(el.attrib.get("offset", "0s"))
            dur = parse_rational_seconds(el.attrib.get("duration", "0s"))
            tl_s = (off - tc_start_sec) if is_spine else parent_tl_start_sec + (off - parent_start_sec)
            sf = rational_to_frames(tl_s, fps)
            df = rational_to_frames(dur, fps)
            transitions.append(
                SpineTransition(
                    name=el.attrib.get("name", "Transition"),
                    start_frame=sf,
                    end_frame=sf + df,
                    offset_sec=tl_s,
                    duration_sec=dur,
                )
            )
            return

        if tag in ("mc-clip", "ref-clip"):
            off = parse_rational_seconds(el.attrib.get("offset", "0s"))
            clip_start = parse_rational_seconds(el.attrib.get("start", "0s"))
            tl_start = (off - tc_start_sec) if is_spine else parent_tl_start_sec + (off - parent_start_sec)
            ref_id = el.attrib.get("ref", "")
            if ref_id in assets:
                referenced_asset_refs.add(ref_id)
            elif ref_id in media_elements:
                referenced_asset_refs.update(resolve_media_asset_refs(ref_id))
            for child in el:
                if child.tag in ("asset-clip", "clip", "video", "audio", "gap", "transition", "mc-clip", "ref-clip"):
                    walk(child, tl_start, clip_start, is_spine=False)
            return

        if tag not in ("asset-clip", "clip", "video", "audio", "gap"):
            return

        enabled = el.attrib.get("enabled", "1") != "0"
        lane = int(el.attrib.get("lane", "0"))
        off = parse_rational_seconds(el.attrib.get("offset", "0s"))
        clip_start = parse_rational_seconds(el.attrib.get("start", "0s"))
        dur = parse_rational_seconds(el.attrib.get("duration", "0s"))
        tl_start = (off - tc_start_sec) if is_spine else parent_tl_start_sec + (off - parent_start_sec)

        sf = rational_to_frames(tl_start, fps)
        df = rational_to_frames(dur, fps)
        ef = sf + df

        ref = el.attrib.get("ref", "")
        child_video = el.find("video") if tag == "clip" else None
        child_audio = el.find("audio") if tag == "clip" else None
        if not ref and child_video is not None:
            ref = child_video.attrib.get("ref", "")
        if not ref and child_audio is not None:
            ref = child_audio.attrib.get("ref", "")

        if ref in assets:
            referenced_asset_refs.add(ref)
        elif ref in media_elements:
            referenced_asset_refs.update(resolve_media_asset_refs(ref))
        if child_video is not None:
            cv_ref = child_video.attrib.get("ref", "")
            if cv_ref in assets:
                referenced_asset_refs.add(cv_ref)
        if child_audio is not None:
            ca_ref = child_audio.attrib.get("ref", "")
            if ca_ref in assets:
                referenced_asset_refs.add(ca_ref)

        asset_info = assets.get(ref, {})
        media_path = asset_info.get("src", "")
        asset_start_sec = asset_info.get("start_sec", Fraction(0))
        has_video = bool(asset_info.get("hasVideo", False)) or (
            tag == "clip"
            and child_video is not None
            and bool(assets.get(child_video.attrib.get("ref", ""), {}).get("hasVideo", True))
        )
        has_audio = bool(asset_info.get("hasAudio", False)) or tag == "audio" or (
            tag == "clip" and child_audio is not None
        )
        has_time_map = el.find("timeMap") is not None

        vol_db, vol_kfs, has_kfa = extract_volume(el, clip_start)
        if has_kfa:
            kf_total += 1
            if enabled:
                kf_enabled += 1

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
            )
            if has_video:
                video_clips.append(clip_obj)
            if has_audio:
                audio_clips.append(clip_obj)

        for child in el:
            if child.tag in ("asset-clip", "clip", "video", "audio", "gap", "transition", "mc-clip", "ref-clip"):
                if tag == "clip" and child.tag in ("video", "audio") and "lane" not in child.attrib:
                    continue
                walk(child, tl_start, clip_start, is_spine=False)

    for child in spine:
        walk(child, Fraction(0), Fraction(0), is_spine=True)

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


def _is_clip_effectively_audible(clip: TimelineClip) -> bool:
    """Return True if an audio clip is enabled and not fully muted (<= -90 dB)."""
    if not clip.enabled or not clip.has_audio:
        return False
    if clip.volume_keyframes:
        return any(kf.db > -90.0 for kf in clip.volume_keyframes)
    return clip.volume_db > -90.0


def _collect_window_clips(
    tl: ParsedTimeline,
    win_start_sec: float,
    win_end_sec: float,
    path_maps: list[tuple[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Select audible clips overlapping [win_start_sec, win_end_sec) and check file existence."""
    active: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []

    for clip in tl.audio_clips:
        if not _is_clip_effectively_audible(clip):
            continue
        c_start = float(clip.tl_start_sec)
        c_end = float(clip.tl_start_sec + clip.duration_sec)
        if c_end <= win_start_sec or c_start >= win_end_sec:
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

    return active, missing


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

        chain = [
            f"aresample={sample_rate}",
            "aformat=sample_fmts=fltp:channel_layouts=stereo",
            "asetpts=PTS-STARTPTS",
            f"apad=whole_len={seg_samples}",
            f"atrim=start_sample=0:end_sample={seg_samples}",
            "asetpts=PTS-STARTPTS",
        ]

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


def _render_zero_sim_window(
    tl: ParsedTimeline,
    *,
    win_start_sec: float,
    win_end_sec: float,
    sample_rate: int,
    path_maps: list[tuple[str, str]],
    out_wav: Path,
    strict_missing: bool = False,
) -> dict[str, Any]:
    """Render an exact zero-simulation stereo PCM WAV for [win_start_sec, win_end_sec)."""
    total_samples = max(1, int(round((win_end_sec - win_start_sec) * sample_rate)))
    active, missing = _collect_window_clips(tl, win_start_sec, win_end_sec, path_maps)

    if strict_missing and missing:
        raise FileNotFoundError(
            f"{len(missing)} audio media file(s) missing on disk; first missing: {missing[0]['resolved_path']}"
        )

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
        return {"active_clip_count": 0, "missing_clips": missing, "total_samples": total_samples}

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

    return {
        "active_clip_count": len(active),
        "missing_clips": missing,
        "total_samples": total_samples,
    }


# ---------------------------------------------------------------------------
# Broadcast subtitle text linter, SRT -> TXT, Roughcut projection, speech stem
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

    # Check both resolved target chain (catches outside symlink -> inside dir, and symlink/.. into dir)
    # AND lexical entry chain (catches symlink entry living inside dir -> outside target).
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


def lint_subtitles(
    input_path: str,
    *,
    fmt: str = "auto",
    max_chars: float = 13.0,
    width_mode: str = "display",
    orphan_max_chars: float = 2.0,
    min_cue_ms: int = 400,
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

    blocking_violations: list[dict[str, Any]] = []
    warnings: list[dict[str, Any]] = []
    parenthetical_items: list[dict[str, Any]] = []
    latin_tokens_audit: list[dict[str, Any]] = []
    cue_widths: list[float] = []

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
        for cue in cues:
            idx = cue["index"]
            body_lines = cue["lines"]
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
            for line_text in body_lines:
                _lint_single_line(
                    line_text,
                    ref_index=idx,
                    timecode=cue["timecode"],
                    max_chars=max_chars,
                    width_mode=width_mode,
                    orphan_max_chars=orphan_max_chars,
                    blocking=blocking_violations,
                    warnings=warnings,
                    parenthetical_items=parenthetical_items,
                    latin_tokens_audit=latin_tokens_audit,
                    widths=cue_widths,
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
        for line_no, line_text in enumerate(raw_lines, start=1):
            if not line_text.strip():
                blocking_violations.append(
                    {
                        "index": line_no,
                        "rule": "blank_line_in_txt",
                        "detail": f"Line {line_no} is blank (pure broadcast TXT must be one caption per non-empty line)",
                    }
                )
                continue
            _lint_single_line(
                line_text,
                ref_index=line_no,
                timecode=None,
                max_chars=max_chars,
                width_mode=width_mode,
                orphan_max_chars=orphan_max_chars,
                blocking=blocking_violations,
                warnings=warnings,
                parenthetical_items=parenthetical_items,
                latin_tokens_audit=latin_tokens_audit,
                widths=cue_widths,
            )
        total_items = len(raw_lines)

    max_observed = max(cue_widths) if cue_widths else 0.0
    avg_observed = round(sum(cue_widths) / len(cue_widths), 2) if cue_widths else 0.0

    return {
        "input_path": str(path),
        "format": eff_fmt,
        "rules": {
            "max_chars": max_chars,
            "width_mode": width_mode,
            "allowed_punctuation": sorted(ALLOWED_PUNCTUATION),
            "ascii_score_colon_allowed": True,
            "single_line_enforced": not allow_multiline,
            "orphan_max_chars": orphan_max_chars,
            "min_cue_ms": min_cue_ms if eff_fmt == "srt" else None,
        },
        "stats": {
            "total_cues_or_lines": total_items,
            "max_line_width": max_observed,
            "avg_line_width": avg_observed,
            "blocking_count": len(blocking_violations),
            "warning_count": len(warnings),
            "parenthetical_line_count": len(parenthetical_items),
            "latin_token_line_count": len(latin_tokens_audit),
        },
        "blocking_violations": blocking_violations,
        "warnings": warnings,
        "parenthetical_items": parenthetical_items,
        "latin_tokens_audit": latin_tokens_audit,
        "verdict": {
            "passed": len(blocking_violations) == 0,
        },
    }


def _lint_single_line(
    line: str,
    *,
    ref_index: int,
    timecode: str | None,
    max_chars: float,
    width_mode: str,
    orphan_max_chars: float,
    blocking: list[dict[str, Any]],
    warnings: list[dict[str, Any]],
    parenthetical_items: list[dict[str, Any]],
    latin_tokens_audit: list[dict[str, Any]],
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

    # 5d. Short line & dangling tail function word notices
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
    for tail_word in DANGLING_TAIL_WORDS:
        if len(stripped) > len(tail_word) and stripped.endswith(tail_word):
            warnings.append(
                make_issue(
                    "dangling_tail_function_word",
                    f"Line ends with potential dangling function word {tail_word!r}; verify semantic continuity",
                    {"tail_word": tail_word},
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
) -> dict[str, Any]:
    """Derive pure broadcast .txt (one cue per line) directly from a validated .srt file.

    Validates source SRT BEFORE creating or overwriting --out-txt so a failed conversion/lint
    never clobbers an existing valid TXT deliverable.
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
        srt_lint = lint_subtitles(str(src), fmt="srt", max_chars=max_chars, width_mode=width_mode)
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

    dst = Path(out_txt)
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("\n".join(out_lines) + "\n", encoding="utf-8")

    result: dict[str, Any] = {
        "srt_path": str(src),
        "out_txt": str(dst),
        "out_txt_written": True,
        "line_count": len(out_lines),
        "passed": True,
    }
    if lint_after and srt_lint is not None:
        txt_lint = lint_subtitles(str(dst), fmt="txt", max_chars=max_chars, width_mode=width_mode)
        result["srt_lint"] = srt_lint["verdict"]
        result["txt_lint"] = txt_lint["verdict"]
        result["srt_blocking_count"] = srt_lint["stats"]["blocking_count"]
        result["txt_blocking_count"] = txt_lint["stats"]["blocking_count"]
        result["srt_warning_count"] = srt_lint["stats"]["warning_count"]
        result["parenthetical_line_count"] = srt_lint["stats"]["parenthetical_line_count"]
        result["parenthetical_items"] = srt_lint["parenthetical_items"]
        result["latin_token_line_count"] = srt_lint["stats"]["latin_token_line_count"]
        result["latin_tokens_audit"] = srt_lint["latin_tokens_audit"]
        result["srt_warnings"] = srt_lint["warnings"]
        result["passed"] = bool(srt_lint["verdict"]["passed"] and txt_lint["verdict"]["passed"])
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


def run_project_roughcut(
    *,
    fcpxml_path: str,
    roughcut_dir: str,
    vo_lane: int = 7,
    dialogue_lane: int = 6,
    report_output_path: str | None = None,
) -> dict[str, Any]:
    """Project upstream Roughcut word-level ASR transcripts onto final FCPXML timeline windows.

    Matches enabled V1 (lane=0) clips by source filename against Roughcut's project.json sources
    and active_transcript_versions, mapping fine_units (or segments) inside each clip's exact
    [src_in, src_out] range onto final timeline milliseconds. Also lists all enabled VO clips
    (default lane=7 / A3) and any unmatched dialogue/V1 clips that need script alignment or targeted ASR.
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

    src_by_basename: dict[str, dict[str, Any]] = {}
    for src_rec in sources_iter:
        if not isinstance(src_rec, dict):
            continue
        abs_p = (src_rec.get("locator") or {}).get("absolute_path") or ""
        base = _portable_basename_lower(abs_p)
        if base:
            src_by_basename[base] = src_rec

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

    dialogue_spans: list[dict[str, Any]] = []
    unmatched_v1_clips: list[dict[str, Any]] = []
    matched_v1_count = 0

    v1_clips = sorted(
        (c for c in tl.video_clips if c.enabled and c.lane == 0),
        key=lambda c: c.start_frame,
    )
    a2_ranges = [
        (c.start_frame, c.end_frame)
        for c in tl.audio_clips
        if c.lane == dialogue_lane and _is_clip_effectively_audible(c)
    ]

    def has_a2_overlap(sf: int, ef: int) -> bool:
        if not a2_ranges:
            return True
        return any(a_s < ef and a_e > sf for a_s, a_e in a2_ranges)

    for clip in v1_clips:
        base = _portable_basename_lower(clip.media_path or clip.name)
        tl_s_sec = float(clip.tl_start_sec)
        tl_e_sec = float(clip.tl_start_sec + clip.duration_sec)
        src_in_sec = max(0.0, float(clip.source_start_sec - clip.asset_start_sec))
        src_out_sec = src_in_sec + float(clip.duration_sec)
        a2_active = has_a2_overlap(clip.start_frame, clip.end_frame)

        src_rec = src_by_basename.get(base)
        tr_data = load_transcript(src_rec["source_id"]) if src_rec else None
        if not src_rec or not tr_data:
            unmatched_v1_clips.append(
                {
                    "clip_name": clip.name,
                    "media_path": clip.media_path,
                    "timeline_start_ms": int(round(tl_s_sec * 1000)),
                    "timeline_end_ms": int(round(tl_e_sec * 1000)),
                    "start_tc": _ms_to_srt_tc(int(round(tl_s_sec * 1000))),
                    "end_tc": _ms_to_srt_tc(int(round(tl_e_sec * 1000))),
                    "a2_active": a2_active,
                    "reason": "no_roughcut_transcript_for_source",
                }
            )
            continue

        matched_v1_count += 1
        clip_words: list[dict[str, Any]] = []
        seg_notes: list[dict[str, Any]] = []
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
                    tl_ws_ms = int(round((tl_s_sec + max(0.0, ws - src_in_sec)) * 1000))
                    tl_we_ms = int(round((tl_s_sec + min(float(clip.duration_sec), max(0.0, we - src_in_sec))) * 1000))
                    w_text = fu.get("text") or ""
                    if w_text:
                        clip_words.append(
                            {
                                "text": w_text,
                                "start_ms": tl_ws_ms,
                                "end_ms": max(tl_ws_ms + 1, tl_we_ms),
                                "speaker": speaker,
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
                if txt:
                    tl_ws_ms = int(round((tl_s_sec + max(0.0, seg_s - src_in_sec)) * 1000))
                    tl_we_ms = int(round((tl_s_sec + min(float(clip.duration_sec), max(0.0, seg_e - src_in_sec))) * 1000))
                    clip_words.append(
                        {
                            "text": txt,
                            "start_ms": tl_ws_ms,
                            "end_ms": max(tl_ws_ms + 1, tl_we_ms),
                            "speaker": speaker,
                        }
                    )

        if clip_words:
            dialogue_spans.append(
                {
                    "kind": "sync_dialogue",
                    "clip_name": clip.name,
                    "source_id": src_rec["source_id"],
                    "a2_active": a2_active,
                    "timeline_start_ms": int(round(tl_s_sec * 1000)),
                    "timeline_end_ms": int(round(tl_e_sec * 1000)),
                    "start_tc": _ms_to_srt_tc(int(round(tl_s_sec * 1000))),
                    "end_tc": _ms_to_srt_tc(int(round(tl_e_sec * 1000))),
                    "speech_start_ms": clip_words[0]["start_ms"],
                    "speech_end_ms": clip_words[-1]["end_ms"],
                    "speech_start_tc": _ms_to_srt_tc(clip_words[0]["start_ms"]),
                    "speech_end_tc": _ms_to_srt_tc(clip_words[-1]["end_ms"]),
                    "projected_text": "".join(w["text"] for w in clip_words),
                    "corrected_segment_hints": seg_notes,
                    "words": clip_words,
                }
            )

    vo_clips = sorted(
        (c for c in tl.audio_clips if c.lane == vo_lane and _is_clip_effectively_audible(c)),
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
        "duration_sec": round(float(tl.duration_sec), 4),
        "roughcut_timebase_ticks_per_sec": timebase,
        "stats": {
            "v1_clips_total": len(v1_clips),
            "v1_clips_matched_roughcut": matched_v1_count,
            "dialogue_spans_with_words": len(dialogue_spans),
            "vo_clips_on_lane": len(vo_spans),
            "unmatched_v1_clips_count": len(unmatched_v1_clips),
        },
        "timeline_events": timeline_events,
        "unmatched_v1_clips": unmatched_v1_clips,
    }


def _resolve_speech_lanes(tl: ParsedTimeline, lanes: list[int] | None) -> tuple[list[int], str]:
    """Select speech lanes automatically or explicitly.

    - Explicit `lanes` list -> returns sorted unique lanes with mode='explicit'.
    - `lanes=None` (`auto`):
      1. If any audible clip exists on lanes 6 or 7 (A2 dialogue + A3 narration on 6-track mixes),
         selects only those lanes (stripping BGM lanes 9/10 and SFX lane 8).
      2. Otherwise selects all audible lanes <= 0 (embedded lane=0 or FCP/Roughcut detached audio).
      3. Otherwise returns [] (fail-closed rather than accidentally exporting BGM tracks).
    """
    if lanes is not None:
        return sorted(set(lanes)), "explicit"

    audible_lanes = {c.lane for c in tl.audio_clips if _is_clip_effectively_audible(c)}
    six_track_speech = sorted(ln for ln in audible_lanes if ln in (6, 7))
    if six_track_speech:
        return six_track_speech, "auto_6track_a2_a3"
    standard_speech = sorted(ln for ln in audible_lanes if ln <= 0)
    if standard_speech:
        return standard_speech, "auto_standard_embedded"
    return [], "auto_no_speech_lanes"


def run_extract_speech_stem(
    *,
    fcpxml_path: str,
    out_wav: str,
    lanes: list[int] | None,
    sample_rate: int,
    path_maps: list[tuple[str, str]],
    strict_missing: bool,
    report_output_path: str | None = None,
) -> dict[str, Any]:
    """Render a clean 48kHz speech stem WAV from Info.fcpxml for external/cloud ASR."""
    tl = parse_fcpxml(fcpxml_path)

    # Guard against overwriting any FCPXML-referenced source media file before touching disk
    referenced_media_paths: set[str] = set()
    for clip in (*tl.audio_clips, *tl.video_clips):
        if clip.media_path:
            referenced_media_paths.add(_resolve_fcpxml_media_path(clip.media_path, fcpxml_path, path_maps))
            mapped = apply_path_maps(clip.media_path, path_maps)
            if mapped:
                referenced_media_paths.add(mapped)
    for asset in tl.assets.values():
        src = asset.get("src") or ""
        if src:
            referenced_media_paths.add(_resolve_fcpxml_media_path(src, fcpxml_path, path_maps))
            mapped = apply_path_maps(src, path_maps)
            if mapped:
                referenced_media_paths.add(mapped)

    for src_p in sorted(referenced_media_paths):
        if _paths_refer_to_same_file(out_wav, src_p):
            raise ValueError(f"--out-wav must not refer to an FCPXML source media file: {src_p}")
        if report_output_path and _paths_refer_to_same_file(report_output_path, src_p):
            raise ValueError(f"--output must not refer to an FCPXML source media file: {src_p}")

    selected_lanes, lanes_mode = _resolve_speech_lanes(tl, lanes)
    win_end_sec = float(tl.duration_sec)
    out_path = Path(out_wav)

    if not selected_lanes:
        return {
            "fcpxml_path": fcpxml_path,
            "timeline_name": tl.sequence_name,
            "lanes_mode": lanes_mode,
            "speech_lanes_included": [],
            "out_wav": str(out_path),
            "out_wav_written": False,
            "duration_sec": round(win_end_sec, 4),
            "sample_rate": sample_rate,
            "total_samples": 0,
            "speech_clips_rendered": 0,
            "missing_clips_count": 0,
            "missing_clips": [],
            "error": "No audible speech clips found in auto-detected lanes (6,7 or <=0); pass --lanes explicitly.",
            "passed": False,
        }

    lane_set = set(selected_lanes)
    filtered_audio = tuple(c for c in tl.audio_clips if c.lane in lane_set)
    speech_tl = dataclasses.replace(tl, audio_clips=filtered_audio)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    meta = _render_zero_sim_window(
        speech_tl,
        win_start_sec=0.0,
        win_end_sec=win_end_sec,
        sample_rate=sample_rate,
        path_maps=path_maps,
        out_wav=out_path,
        strict_missing=strict_missing,
    )
    missing = meta["missing_clips"]
    return {
        "fcpxml_path": fcpxml_path,
        "timeline_name": tl.sequence_name,
        "lanes_mode": lanes_mode,
        "speech_lanes_included": selected_lanes,
        "out_wav": str(out_path),
        "out_wav_written": out_path.is_file(),
        "duration_sec": round(win_end_sec, 4),
        "sample_rate": sample_rate,
        "total_samples": meta["total_samples"],
        "speech_clips_rendered": meta["active_clip_count"],
        "missing_clips_count": len(missing),
        "missing_clips": missing,
        "passed": len(missing) == 0 and meta["active_clip_count"] > 0,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Standalone broadcast TV subtitle linter, Roughcut projector, SRT->TXT converter, and clean speech stem extractor."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_lint = sub.add_parser(
        "lint",
        help="Validate broadcast caption .txt or .srt against 13-char width, punctuation whitelist, and timecode rules.",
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

    p_proj = sub.add_parser(
        "project-roughcut",
        help="Project upstream Roughcut word-level transcripts onto final FCPXML cut windows (zero re-ASR for matched clips).",
    )
    p_proj.add_argument("--fcpxml", required=True, help="Path to final Info.fcpxml")
    p_proj.add_argument("--roughcut-dir", required=True, help="Path to upstream roughcut-project directory containing project.json")
    p_proj.add_argument("--output", required=True, help="Output JSON projection report path")
    p_proj.add_argument("--vo-lane", type=int, default=7, help="FCPXML audio lane for narration/VO (default: 7 = A3)")
    p_proj.add_argument("--dialogue-lane", type=int, default=6, help="FCPXML audio lane for sync dialogue (default: 6 = A2)")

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
        help="FCPXML audio lanes to include: 'auto' (prefers 6,7 on 6-track mixes, else <=0) or comma-separated integers like '6,7' or '0' (default: auto)",
    )
    p_stem.add_argument("--sample-rate", type=int, default=48000, help="Sample rate (default: 48000)")
    p_stem.add_argument("--path-map", action="append", default=[], help="Optional repeatable prefix remap FROM=TO")
    p_stem.add_argument("--strict-missing", action="store_true", help="Fail immediately if any speech clip file is missing")

    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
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
            )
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
                report_output_path=args.output,
            )
            write_json_output(report, args.output)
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
                report_output_path=args.output,
            )
            write_json_output(report, args.output)
            if not report.get("passed"):
                sys.exit(1)
        else:
            fail(f"Unknown command: {args.command}")
    except Exception as exc:
        fail(str(exc))


if __name__ == "__main__":
    main()
