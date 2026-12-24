---
name: broadcast-subtitles
description: >-
  Broadcast-TV Chinese documentary subtitle text production (sync dialogue + narration/VO,
  text-only deliverables, NOT NLE burn-in styling): supports 3 universal input routes (A2-driven
  upstream Roughcut word-level ASR projection with Resolve 21+ SecSpine support, cross-platform
  duplicate-basename disambiguation, cut-boundary word audit & zero re-ASR; ingesting any
  user-supplied transcript or director-edited TXT with zero local ASR dependency; or exporting a
  clean speech stem WAV with --lanes auto & nonlinear fail-closed protection), zero-wordlist
  de/di/de syntactic review (de_di_de_review_list), Punctuation-Restoration Model for line-breaking
  & spacing, 3-tier spoken editing boundaries, <=13 chars ceiling with speaker-turn isolation &
  strict punctuation whitelist via self-contained subtitle_qc.py, bidirectional sync-txt-to-srt
  monotonic word-level alignment (eliminating proportional drift and supporting TXT edits -> SRT),
  optional 1-round independent semantic review (e.g. advisor or cross-model review), and dual
  .txt + .srt deliverables. Use when the user says "做字幕", "同期声字幕", "唱词", "唱词文本",
  "导出字幕", "洗字幕", "生成SRT", "TXT转SRT", or "字幕校对".
---

# Broadcast Subtitles — Chinese Documentary Caption Text & ASR Cleanup

## Overview

`broadcast-subtitles` produces **broadcast-ready Chinese subtitle text deliverables** (both pure line-by-line `.txt` for TV captioning desks and timecoded `.srt`) covering **all spoken dialogue (同期声) and narration/VO (解说词)** in a finished documentary. It strictly outputs clean caption text — it does **not** style or burn subtitles into an NLE timeline.

> **Picture & Runtime Lock Best Practice**: Confirm picture edit and final runtime are locked before finalizing timecoded `.srt` deliverables so late trims or duration changes do not invalidate subtitle timecodes. If an early text preview is requested before picture lock, label it clearly as a draft script and re-project/re-sync after lock.

It is **100% self-contained and zero-local-ASR-dependency**:
- **Roughcut users** reuse existing word-level ASR from `roughcut-project/` projected directly onto any final FCPXML (DaVinci Resolve 21+ Tail-Gap SecSpine, legacy 6-track mixes, Final Cut Pro, or Roughcut's own export) with **zero duplicate transcription**.
- **Standalone users** can feed any external transcript (Tingwu, Feishu Minutes, Jianying, Whisper), extract a clean speech WAV for their preferred ASR service, and sync director-edited `.txt` back to `.srt` via `sync-txt-to-srt` without installing local ASR models.

## Script Resolution

Resolve this skill's directory dynamically from the real path of this `SKILL.md` (portable across macOS & Linux; works for symlinks, clones, or copied folders):

```bash
SKILL_DIR="$(python3 -c 'import os,sys; print(os.path.dirname(os.path.realpath(sys.argv[1])))' "<path-to-SKILL.md>")"
SUBTITLE_QC="$SKILL_DIR/scripts/subtitle_qc.py"
```

Use `uv run "$SUBTITLE_QC"` (or `python3 "$SUBTITLE_QC"` — stdlib-only Python 3.10+; `ffmpeg` is required only for `extract-speech-stem`).

## Quick Start

```bash
# Route A (Roughcut project — A2-driven zero duplicate ASR + cut-boundary word audit)
uv run "$SUBTITLE_QC" project-roughcut \
  --fcpxml "<ProjectRoot>/exports/final.fcpxml/Info.fcpxml" \
  --roughcut-dir "<path-to-roughcut-project>" \
  --boundary-margin-ms 120 \
  --output "work/projected_subtitles.json"

# Route C (optional, when no upstream ASR or external transcript exists): export clean speech WAV
uv run "$SUBTITLE_QC" extract-speech-stem \
  --fcpxml "<ProjectRoot>/exports/final.fcpxml/Info.fcpxml" \
  --lanes auto \
  --out-wav "work/clean_speech.wav" \
  --output "work/speech_stem.json"

# Bidirectional sync: align clean or director-edited .txt -> zero-drift .srt
# (works standalone with --base-srt alone, or hybrid with --projected + --base-srt)
uv run "$SUBTITLE_QC" sync-txt-to-srt \
  --txt "<OutDir>/成片唱词.txt" \
  --projected "work/projected_subtitles.json" \
  --base-srt "work/previous_or_vo_anchors.srt" \
  --out-srt "<OutDir>/成片字幕.srt" \
  --lint --max-chars 13 --max-cps 10.0 --max-cue-ms 7000 \
  --output "work/sync_txt_to_srt.json"

# Deterministic lint + non-destructive SRT -> TXT parity export
uv run "$SUBTITLE_QC" srt-to-txt \
  --srt "<OutDir>/成片字幕.srt" \
  --out-txt "<OutDir>/成片唱词.txt" \
  --lint --max-chars 13 --max-cps 10.0 --max-cue-ms 7000 \
  --output "work/srt_to_txt.json"
```

## Utility Script (`scripts/subtitle_qc.py`)

- **`subtitle_qc.py project-roughcut`**:
  - Drives projection from **actual audible `A2` clips** by default (`--source-mode auto|a2|v1`), supporting legacy `lane=6/7`, Resolve 21+ Tail-Gap SecSpine `lane=-1/-2`, and automatic fallback to `legacy_v1_embedded` when zero A2 clips exist and `lane=0` audio is audible (never resurrecting muted `-96 dB` V1 dialogue when A2 is cleared).
  - Resolves `<clip>` `<video>` and `<audio>` streams independently, disambiguates duplicate basenames across camera cards via cross-platform trailing path suffixes (`>=2` segments), strictly clips `v1_inferred_by_a2_overlap` words to active A2 windows, routes partially trimmed segment-only transcripts (without `fine_units`) to `unmatched_a2_clips`/`unmatched_v1_clips` (`partial_segment_without_fine_units`) rather than leaking deleted text, tags each token's `granularity` (`word` vs `segment`), and emits **`boundary_words_audit`** within `--boundary-margin-ms` (default `120ms`) of true audio cut edges.
- **`subtitle_qc.py extract-speech-stem`**:
  - Mixes ONLY speech lanes (`--lanes auto` selects canonical `A2+A3` on 6-track mixes — both legacy `6,7` and Resolve 21+ Tail-Gap SecSpine `-1,-2` — stripping BGM/SFX, or falls back to `lane <= 0` on ordinary Roughcut/FCP exports; explicit `--lanes` supports canonical positive/negative equivalence unless `--exact-lanes` is set).
  - **Fails closed without clobbering `--out-wav`** if any audible speech clip is missing on disk, compound/multicam/retimed (`<ref-clip>`/`<mc-clip>`/`<timeMap>`), or if report output fails — export a clean speech WAV directly from your NLE when nonlinear speech is present.
- **`subtitle_qc.py lint`**:
  - Hard-checks every line/cue for `<= max_chars` (default `13`, `display` width with NFC normalization: CJK & `《》“”（）` = `1.0`, ASCII alnum / `:` / space = `0.5`), punctuation whitelist (ONLY paired `《》`, `“”`, `（）`, single-colon ASCII score `:` strictly between digits like `15:13`, and single ASCII space; rejects `？`/`！`/`。`/`，`/`、`/`；`/`：`/chained colons/half-width `()`/ASCII quotes/full-width spaces/empty pairs), zero edge/double spaces, single-line cues, and valid `00..59` monotonic non-overlapping `.srt` timecodes.
  - Emits **`de_di_de_review_list`** (zero-wordlist deterministic extractor of all mid-line `的/地/得`, all line-final `地/得`, and dangling line-final `的`, skipping only `的时候`/`的话`/`觉得` and clean sentence-final modal `的`), informational audits (`parenthetical_items`, `latin_tokens_audit`), and non-blocking spot-check warnings: de-noised `dangling_tail_function_word`, `stacked_inline_filler`, `repeated_ranhou_filler`, `dangling_leading_dui`, `suspicious_dialogue_quotes`, `casual_english_greeting`, `orphan_short_line`, `srt_fast_speech_rate` (`--max-cps`, default `10.0`), and `srt_long_cue_duration` (`--max-cue-ms`, default `7000`).
- **`subtitle_qc.py sync-txt-to-srt`**:
  - Globally optimal boundary-aware short DP + `O(S log M)` Fenwick weighted monotonic anchor chaining aligning clean or director-edited `.txt` back to timed `.srt` using `--projected` (word-level when `fine_units` exist) and/or `--base-srt` (standalone cue-level re-timing, VO anchors, or garbled-ASR fallback).
  - Handles cross-source overlap trimming, zero-gap 40% excess borrowing, timeline-end upper-bound clamping, conservative weakest-link `timing_granularity_summary`, and `needs_timing_review` reporting. Fails closed without clobbering `--out-srt` on path collisions, zero anchors, unplaceable lines, `--lint` failure, or report write failure.
- **`subtitle_qc.py srt-to-txt`**:
  - Validates `.srt` FIRST when `--lint` is set (never clobbering an existing `.txt` on failure, refusing path collisions, and propagating `de_di_de_review_list`, `parenthetical_items`, `latin_tokens_audit`, and all warnings on both fail and pass), rejects empty cues unconditionally, and derives pure line-by-line broadcast `.txt` 1:1 from `.srt`.

## Workflow

Read `references/broadcast-subtitle-spec.md` for the complete Punctuation-Restoration Model, `的/地/得` syntactic rules, three-tier spoken boundaries, and edge-case rules.

### 1. Select Input Route (3 Universal Routes — Never Require Local ASR)
- **Route A (Roughcut project — preferred whenever `roughcut-project/` exists)**:
  1. Run `subtitle_qc.py project-roughcut --fcpxml <final Info.fcpxml> --roughcut-dir <roughcut-project> --boundary-margin-ms 120 --output work/projected.json`.
  2. Review `projection_mode`, `v1_inferred_by_a2_overlap` stems, `unmatched_a2_clips` / `unmatched_v1_clips` (including any `partial_segment_without_fine_units` windows), `narration_vo` windows, and **`boundary_words_audit`** (spot-listen to cut-edge words to catch half-clipped ghost chars).
- **Route B (User-supplied transcript or director-edited `.txt` — fully standalone, zero local ASR required)**:
  - Accept any `.srt`, `.vtt`, `.json`, or `.txt` exported from Tingwu, Feishu Minutes, Jianying, Whisper, or other tools. When the user edits `.txt` directly after listening to the cut, run **`subtitle_qc.py sync-txt-to-srt`** with `--base-srt` (standalone) and/or `--projected` (hybrid) to regenerate a zero-drift, 1:1 parity `.srt`.
  - **Timeless `.txt` Gate (NEVER fabricate timecodes)**: If supplied ONLY timeless `.txt` with no `--projected`, no `--base-srt`, and no audio/video/`Info.fcpxml`, deliver verified broadcast `.txt` immediately and pause `.srt` until real timing evidence is provided.
- **Route C (Final `Info.fcpxml` exists, NO upstream ASR and NO user transcript)**:
  - Run `subtitle_qc.py extract-speech-stem --lanes auto` to render a clean 48kHz speech WAV (if nonlinear/retimed speech clips trigger fail-closed, export a clean speech-only WAV directly from your NLE). Hand the clean WAV to the user's preferred ASR tool, then resume via Route B.

### 2. Three-Tier Spoken Cleanup, Dedicated `的/地/得` Pass & Confirmation Gate
1. Cross-check proper nouns against any available final script, project notes, or user glossary; spot-listen to audio slices on garbled ASR segments and `boundary_words_audit` edge clips.
2. **Apply Three-Tier Spoken Editing Boundaries** (NEVER silently delete real content words merely to fit `<=13` chars — split into two lines instead):
   - **Tier 1 (Mandatory Fix)**: Fix `的/地/得`, ASR homophones/typos, obvious spoken slips/inversions/dialect mis-words (`帮它`->`把它`, `需要有帮助的人`->`需要帮助的人`, `06年`->`2006年`), orphaned leading `对 ` after cut questions (`dangling_leading_dui`), same-clause stacked fillers (`就一直就`, `就是过来就是`; `stacked_inline_filler`), and intra-line or `>=3`-line / fast-mumbled `然后` spam (`repeated_ranhou_filler`).
   - **Tier 2 (Tolerant Preserve)**: Keep single clear `然后`, natural modal particles (`呀/啊/呢` passing the Cover-Word Test), occasional colloquialisms (`然后后来`, `超过40岁以上`), and standard domain acronyms (`CBA`, `NBA`, `AI`, `5G`, `GDP`, `U18`) in canonical casing.
   - **Tier 3 (Confirmation Table)**: Consolidate unresolved ASR doubts, restrained `（）` clarifications (default ZERO autonomous insertions — max 3 concrete triggers), default-skipped casual English greetings (`hello`/`hi`/`ok`/`bye`) or muffled background chants, and a brief summary of Tier-1 slip/inversion fixes into **one single concise confirmation table** before finalizing.
3. **Mandatory Dedicated `的/地/得` Syntactic Pass**: Run `subtitle_qc.py lint` and audit **every entry** in `de_di_de_review_list` in isolation (定语+的+名词/名词化成分 vs 状语+地+动词/形容词谓语 vs 动词/形容词+得+补语 — paying close attention to colloquial `特别地/非常地/百分之百地/莫名地 + 形容词/动词`).

### 3. Punctuation-Restoration Line-Breaking, Speaker Isolation & Whitelist Hygiene
1. **Speaker-turn isolation (Rule #1 — NEVER merge two speakers)**: Independent short replies (`对`, `好`, `嗯`, `行`) always get their own cue.
2. **Punctuation-Restoration Model (NEVER cram two clauses under 13 chars)**:
   - Mentally restore canonical written `、` / `：` / `，` / `。` first.
   - **Split at restored commas `，`** separating two independent clauses (even if combined length is 11–13 chars).
   - **Restore omitted `、` and `：`** (parallel words like `紧张 害怕`, `爸爸 妈妈`; quotatives like `喊 救命`, `我说 那就直接写一下吧`) as **1 ASCII space** on the same line — never glue with zero spacing.
   - Keep **comma-free continuous single clauses (10–13 chars)** intact on one line; never strand the next clause's subject or dangling modifiers (`的/地/得/在/把/被/因为/但是/非常/这个/那个`) at line end.
3. **Strict punctuation whitelist**: Keep ONLY paired `《》`, paired `“”` (emphasized terms/nicknames only — NEVER direct spoken dialogue), paired full-width `（）` (user-approved only), single-colon ASCII `:` strictly between digits for scores (`15:13`), and single ASCII space for restored `、` / `：` / light intra-line pauses. Delete ALL other punctuation (`？`/`！`/`。`/`；`/non-score or chained `:`/half-width `()`/straight quotes).

### 4. Three-Layer Quality Gate & Bidirectional Deliverable Export
1. **Layer 1 — Deterministic Alignment & Machine Lint (Mandatory)**:
   - Align/sync `.srt` via `subtitle_qc.py sync-txt-to-srt --lint` (never hand-roll proportional character-ratio scripts across multi-clip groups!) and verify `srt-to-txt --lint` parity (`passed == true`, `srt_blocking_count == 0`, `txt_blocking_count == 0`; standalone `lint` reports `stats.blocking_count == 0`).
   - Inspect `de_di_de_review_list`, `needs_timing_review`, `parenthetical_items`, `latin_tokens_audit`, and all editorial/timing warnings (`dangling_leading_dui`, `stacked_inline_filler`, `repeated_ranhou_filler`, `suspicious_dialogue_quotes`, `casual_english_greeting`, `srt_fast_speech_rate`, `srt_long_cue_duration`).
2. **Layer 2 — Optional 1-Round Independent Semantic & Syntactic Review**:
   - If an independent read-only review skill (such as `advisor`) or cross-model reviewer is available, run **1 focused read-only review round** auditing every item in `de_di_de_review_list`, Punctuation-Restoration breaking & spacing, 3-tier spoken boundaries, speaker-turn isolation, quote/parenthesis/acronym/score hygiene, and completeness against the source transcript. Fix genuine issues and re-run `sync-txt-to-srt --lint` / `srt-to-txt --lint`.
3. **Layer 3 — Final Human Broadcast Sign-Off & Default Output Location**:
   - Save BOTH `.srt` and `.txt` inside the project's existing delivery/exports directory (e.g., `<ProjectRoot>/exports/subtitles/` or `<ProjectRoot>/subtitles/` alongside the source FCPXML or transcript). Do NOT write to Desktop unless explicitly requested.
   - If the director edits `.txt` during sign-off, run `sync-txt-to-srt --lint` to regenerate a 100% synchronized `.srt`.

## Common Mistakes

- **Skipping the dedicated `de_di_de_review_list` syntactic pass**: Multi-task drafting routinely misses `特别的/非常的/百分之百的/莫名的 + 形容词/动词` (`地`); always audit `de_di_de_review_list` in isolation.
- **Cramming two comma-separated clauses onto one 11–13 char line or gluing omitted `、`/`：`**: Restore canonical punctuation first — split dual clauses at `，`, and convert omitted `、`/`：` to a single ASCII space (`紧张 害怕`, `爸爸 妈妈`, `喊 救命`).
- **Hand-rolling proportional character-ratio timestamp scripts across multi-clip groups**: Removing fillers or bridging pauses causes 0.5–1.7s drift; always use `subtitle_qc.py sync-txt-to-srt` and review `needs_timing_review`.
- **Ignoring `boundary_words_audit` or `extract-speech-stem` fail-closed**: Unchecked cut edges leave half-clipped ghost lead-in chars, and ignoring fail-closed nonlinear speech drops entire retimed interview sections.
- **Silently deleting real spoken words to fit under 13 chars, or merging different speakers into one cue**: Split into two lines instead, and keep every speaker turn (including standalone `对`/`好`/`行`) isolated.
- **Wrapping quoted dialogue in `“”`, inserting unapproved `（）`, or rewriting standard acronyms (`CBA`/`AI`/`5G`)**: Direct speech never uses `“”`; `（）` requires explicit user approval; preserve standard acronyms in canonical casing and drop casual `hello`/`hi`/`ok`.
