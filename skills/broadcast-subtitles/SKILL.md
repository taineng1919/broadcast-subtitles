---
name: broadcast-subtitles
description: >-
  Broadcast-TV Chinese documentary subtitle text production (sync dialogue + narration/VO,
  text-only deliverables, NOT NLE burn-in styling): supports 3 universal input routes (projecting
  upstream Roughcut word-level ASR onto any final FCPXML with zero re-ASR, ingesting any
  user-supplied transcript with zero local ASR dependency, or exporting a clean speech stem for
  external ASR), strict spoken fidelity (no silent deletion of real words, modal particle
  cover-word test, user-approved-only parenthetical clarifications, preserving standard English
  acronyms while dropping casual English greetings, clarity gate for ambient chants), <=13 chars
  ceiling with speaker-turn isolation, anti-over-splitting & strict punctuation whitelist via
  self-contained subtitle_qc.py, optional 1-round independent semantic review, and dual .txt + .srt
  deliverables. Use when the user says "做字幕", "同期声字幕", "唱词", "唱词文本", "导出字幕",
  "洗字幕", "生成SRT", or "字幕校对".
---

# Broadcast Subtitles — Chinese Documentary Caption Text & ASR Cleanup

## Overview

`broadcast-subtitles` produces **broadcast-ready Chinese subtitle text deliverables** (both pure line-by-line `.txt` for TV captioning desks and timecoded `.srt`) covering **all spoken dialogue (同期声) and narration/VO (解说词)** in a finished documentary. It strictly outputs clean caption text — it does **not** style or burn subtitles into an NLE timeline.

It is **100% self-contained and zero-local-ASR-dependency**:
- **Roughcut users** reuse existing word-level ASR from `roughcut-project/` projected onto any final FCPXML (DaVinci Resolve, Final Cut Pro, or Roughcut's own export) with **zero duplicate transcription**.
- **Standalone users** can feed any external transcript (Tingwu, Feishu Minutes, Jianying, Whisper) or extract a clean speech WAV for their preferred ASR service without installing local ASR models.

## Script Resolution

Resolve this skill's directory dynamically from the real path of this `SKILL.md` (portable across macOS & Linux; works for symlinks, clones, or copied folders):

```bash
SKILL_DIR="$(python3 -c 'import os,sys; print(os.path.dirname(os.path.realpath(sys.argv[1])))' "<path-to-SKILL.md>")"
SUBTITLE_QC="$SKILL_DIR/scripts/subtitle_qc.py"
```

Use `uv run "$SUBTITLE_QC"` (or `python3 "$SUBTITLE_QC"` — stdlib-only Python 3.10+; `ffmpeg` is required only for `extract-speech-stem`).

## Quick Start

```bash
# Route A (Roughcut project — zero duplicate ASR): project existing word-level ASR onto final FCPXML
uv run "$SUBTITLE_QC" project-roughcut \
  --fcpxml "<ProjectRoot>/exports/final.fcpxml/Info.fcpxml" \
  --roughcut-dir "<path-to-roughcut-project>" \
  --output "work/projected_subtitles.json"

# Route C (optional, when no upstream ASR or external transcript exists): export clean speech WAV for user's ASR tool
uv run "$SUBTITLE_QC" extract-speech-stem \
  --fcpxml "<ProjectRoot>/exports/final.fcpxml/Info.fcpxml" \
  --lanes auto \
  --out-wav "work/clean_speech.wav" \
  --output "work/speech_stem.json"

# Deterministic lint + non-destructive SRT -> TXT parity export
uv run "$SUBTITLE_QC" srt-to-txt \
  --srt "<OutDir>/成片字幕.srt" \
  --out-txt "<OutDir>/成片唱词.txt" \
  --lint --max-chars 13 \
  --output "work/srt_to_txt.json"
```

## Utility Script (`scripts/subtitle_qc.py`)

- **`subtitle_qc.py project-roughcut`**: Deterministically projects upstream `roughcut-project/` word-level `fine_units` onto the final `Info.fcpxml`'s exact `V1` cut windows (milliseconds), lists every enabled VO clip window (`--vo-lane`, default `7` = `A3`), and flags any unmatched `V1` clips that lack upstream ASR. Works on both Roughcut/FCP single-track exports and 6-track fine-cut timelines.
- **`subtitle_qc.py extract-speech-stem`**: Mixes ONLY speech lanes (`--lanes auto` automatically selects lanes `6,7` = `A2+A3` on 6-track mixes to strip BGM/SFX, or falls back to `lane <= 0` on standard Roughcut/FCP timelines; pass explicit `--lanes` to override) so the user can upload clean speech to their preferred cloud/external ASR service.
- **`subtitle_qc.py lint`**: Hard-checks every line/cue for `<= max_chars` (default `13`, `display` width with NFC normalization: CJK & `《》“”（）` = `1.0`, ASCII alnum / `:` / space = `0.5`), punctuation whitelist (ONLY paired `《》`, `“”`, `（）`, single-colon ASCII score `:` strictly between digits like `15:13`, and single ASCII space; rejects `？`/`！`/`。`/`，`/`、`/`；`/`：`/chained colons/half-width `()`/ASCII quotes/full-width spaces/empty pairs), zero edge/double spaces, single-line cues, valid `00..59` monotonic non-overlapping `.srt` timecodes; and emits structured editorial audits for every `（）` clarification (`parenthetical_items`), suspicious dialogue quotes (`suspicious_dialogue_quotes`), casual English greetings (`casual_english_greeting`), informational Latin token casing audit (`latin_tokens_audit`, without warning on standard acronyms), short lines, and dangling tail function words.
- **`subtitle_qc.py srt-to-txt`**: Validates `.srt` FIRST when `--lint` is set (never clobbering an existing `.txt` on failure, preserving editorial audits on both fail and pass, and refusing `--output`/`--out-txt`/`--srt` path collisions including symlinks and case aliases), rejects empty cues unconditionally, and derives pure line-by-line broadcast `.txt` 1:1 from `.srt`.

## Workflow

Read `references/broadcast-subtitle-spec.md` for complete line-breaking, number formatting, and edge-case rules.

### 1. Select Input Route (3 Universal Routes — Never Require Local ASR)
Check what speech/transcript evidence exists and pick the highest-fidelity route:
- **Route A (Roughcut project — preferred whenever `roughcut-project/` exists)**:
  1. Run `subtitle_qc.py project-roughcut --fcpxml <final Info.fcpxml> --roughcut-dir <roughcut-project> --output work/projected.json`.
  2. Sync dialogue (`V1`) gets exact millisecond word timestamps directly from Roughcut with **zero duplicate ASR** and automatic exclusion of deleted roughcut lines.
  3. Match VO windows (`narration_vo`) against the approved VO script text (and split/align by real audio duration or targeted audio check for split VO clips).
  4. Inspect `unmatched_v1_clips` (e.g., new verite soundbites added after roughcut) — align via targeted audio check or ask the user.
- **Route B (User-supplied transcript — fully standalone, zero local ASR required)**:
  - The agent reads any transcript exported from Tingwu, Feishu Minutes, Jianying, Whisper, or other tools (`.srt`, `.vtt`, `.json`, or `.txt`), cleans/segments it into normalized broadcast `.srt` (and/or `.txt`), and then validates those `.srt`/`.txt` outputs with `subtitle_qc.py lint` / `srt-to-txt` (note: the deterministic CLI lints `.srt` and `.txt` deliverables, not raw vendor `.vtt`/`.json` exports directly).
  - **Timeless `.txt` Gate (NEVER fabricate timecodes)**: If the user supplies ONLY a timeless `.txt` with no audio/video/`Info.fcpxml`, clean/segment/lint and deliver the pure broadcast **`.txt`** immediately, and **pause `.srt`** until the user supplies a timecoded transcript or audio/video for real alignment.
- **Route C (Final `Info.fcpxml` exists, but NO upstream ASR and NO user transcript)**:
  - Run `subtitle_qc.py extract-speech-stem --lanes auto` to render a clean speech WAV.
  - Do **not** assume or force a local ASR model: hand the clean WAV to the user's preferred transcription tool (e.g., Tingwu / cloud ASR, or optional local ASR only if already available and approved), then resume via Route B.

### 2. Spoken Fidelity, ASR Cleanup & Confirmation Gate (Ask, Never Guess!)
1. **Cross-check against trusted project references first**: Load any available final script, project notes/ledger, or user glossary to fix homophone typos in proper nouns (people, places, teams, competitions, terminology). For obviously garbled, grammatically broken, or context-contradicting ASR segments, spot-listen to the corresponding audio slice before asking the user.
2. **Strict Spoken Fidelity (NEVER silently drop real words)**:
   - Remove ONLY meaningless stutters/verbal fillers (`嗯、啊、呃、那个那个`) and redundant trailing drag particles (`呀/啊/呢` via the **Cover-Word Test**: if covering `呀/啊/呢` leaves meaning and emotion unchanged — e.g. intra-sentence padding `好难[呀]`, `一直到现在[呢]`, `不能松懈[啊]` — delete it; if deleting it flattens genuine exclamation/defiance/warmth — e.g. `哇 好美呀`, `我才不放弃呢`, `去啊`, `好好吃呀` — keep it).
   - **Hard redline**: NEVER delete real content words, adverbs, pronouns, or structural particles (`自己的`, `真的是`, `更多的`, `她`, `说`) just to save characters or squeeze a line under 13 chars — split into two lines instead!
   - **Standard acronyms vs casual English greetings & ambient chants**:
     - **Preserve standard domain acronyms/abbreviations in canonical casing as spoken** (e.g., `CBA`, `NBA`, `AI`, `5G`, `GDP`, `U18`) — do **NOT** replace them with Chinese full names or automatically add `（）` when context is clear. Only propose a restrained, user-approved `（）` if an obscure standalone abbreviation lacks context and would genuinely confuse viewers.
     - **Default-skip casual English greetings** (`hello`, `hi`, `ok`, `bye`); keep standard Chinese (`拜拜`) when narratively meaningful.
     - **Ambient chants clarity gate**: Keep clear, complete narrative chants, and default-skip muffled, fragmented, repetitive background shouts as ambience.
3. **Mandatory Confirmation Table (ASR Doubts + Restrained `（）` Proposals + Ambient Skips)**:
   Before writing final deliverables, compile **one single concise confirmation table** covering:
   - **Unresolved ASR doubts** (`timecode | raw ASR | context | candidate guesses`) — never guess unclear names or words silently.
   - **Restrained parenthetical clarifications `（）` (DEFAULT ZERO autonomous insertions!)**: NEVER insert `（）` into final captions without user approval. Propose candidates ONLY with extreme restraint for 3 concrete needs (citing in-film evidence):
     1. Missing core verb/object causing broken grammar (e.g., `按师傅的（建议）改图纸`, `做（完）了就能验收`);
     2. Abrupt cross-cut pronoun ambiguity that would confuse viewers (e.g., `他（小李）一直守在工地`);
     3. Ultra-short contextless fragment or genuinely obscure standalone abbreviation whose meaning cannot be inferred from context (do NOT add `（）` to self-explanatory standard acronyms).
   - **Ambiguous ambient chants** (briefly report any muffled/fragmented shouts skipped by default so the user can override if desired).

### 3. Speaker-Turn Isolation, Balanced Line Segmentation & Punctuation Hygiene
Apply strictly to every dialogue and narration line:
1. **Speaker-turn isolation (Rule #1 — NEVER merge two speakers)**: Different speakers MUST NEVER share one cue/line. Even single-character responses (`对`, `好`, `行`) get their own standalone cue — NEVER merge them onto another speaker's line to avoid short-line warnings.
2. **Hard `<= 13` ceiling (NOT a fill target) — Balanced against over-splitting**:
   - `13` character units (`--max-chars 13`) is a **hard ceiling**, NOT a target to cram full. When a sentence has a natural vocal pause or quotative boundary (`然后我就说` / `去啊 为什么不去`; `我当时就觉得` / `这件事一定能成`), split cleanly into comfortable 6–11 char lines rather than cramming two clauses into 12–13 chars.
   - **Do NOT over-split clean single sentences**: Conversely, if a continuous, self-contained **10–13 char single clause/sentence** has no natural internal pause and fits cleanly on one line (e.g., `欢迎大家来到我们的新工作室`), keep it intact as ONE line — do not chop it into fragmented short lines or `<500ms` stub lead-ins (such as stranding `特别是` alone).
   - Single line per screen; rebalance same-speaker orphan lines (1–2 trailing chars left over from the same sentence) cleanly without merging different speakers.
3. **Preserve semantic integrity (never split continuous phrases)**:
   - Never break proper nouns, idioms, four-character phrases, tight verb-complement phrases (`原来是可以让我很安心`), or number+unit / score pairs (`2025年`, `180厘米`, `15:13`) across lines.
   - Do not strand modifiers or function words (`的、了、在、把、被、和、因为、但是、非常`) as the last character of a line; move them to the start of the next line with their head word.
4. **Strict punctuation whitelist**:
   - **Keep ONLY**: paired `《》` (book/show/work titles), paired `“”` (**strictly for emphasized/special-meaning terms or nicknames — NEVER around direct spoken dialogue/quoted speech**; write `她说 我才不放弃呢`, NOT `她说“我才不放弃呢”`), paired full-width `（）` (**user-approved clarifications only**), and **ASCII half-width colon `:` strictly inside single-colon numeric scores** (`15:13`, `2:1`, `7:8`).
   - **Intra-line pauses**: Replace commas (`，`/`,`) and enumeration pauses (`、`) inside a single line with **one single ASCII space** (` `) — including parallel pairs (`春夏 秋冬`, `刮风 下雨`) and brief vocal pauses. Zero double spaces, zero full-width spaces, zero leading/trailing spaces.
   - **Delete ALL other punctuation**: Delete `？`, `?`, `！`, `!`, `。`, `；`, full-width `：`, non-score or chained `:`, `……`, `——`, half-width `()`, straight ASCII quotes, and end-of-line punctuation.

### 4. Three-Layer Quality Gate & Dual Deliverable Export
Broadcast TV always includes a final human broadcast check, so combine deterministic gating with focused independent review across 3 complementary layers:
1. **Layer 1 — Deterministic Machine Lint (Mandatory, Free)**:
   - Write the timecoded **`.srt`** (when timing evidence exists) and run `subtitle_qc.py srt-to-txt --srt <out.srt> --out-txt <out.txt> --lint --max-chars <N> --output <report.json>` (or `lint --fail-on-issues` on `.txt`-only).
   - Require `blocking_count == 0`, inspect every entry in `parenthetical_items` (confirm 100% user-approved & restrained) and `latin_tokens_audit` (confirm zero casual English greetings and consistent canonical casing for preserved acronyms), and clear all `suspicious_dialogue_quotes` warnings.
2. **Layer 2 — Independent Read-Only Semantic Review (Recommended 1 Round)**:
   - If an independent read-only review skill (such as `advisor`) or cross-model review is available, dispatch **1 focused read-only review round** checking these 6 concrete semantic items against the projected/source transcript:
     1. **Spoken fidelity**: Zero silent deletion of real spoken words (`自己的`/`真的是`/`更多的`/`她`/`说`) compared to raw projected transcript;
     2. **Speaker-turn isolation & balanced line-breaking**: Zero merged cross-speaker cues; zero split continuous phrases or stranded tail function words; zero artificial over-splitting of clean 10–13 char single sentences;
     3. **Broken grammar / missing words / unflagged ASR absurdities**: Surface any nonsensical or missing-object phrasing;
     4. **Quote, parenthesis & English hygiene**: Zero `“”` around quoted speech; `（）` strictly restrained and user-approved; zero casual English (`hello`/`hi`); standard domain acronyms preserved as spoken with consistent casing (do NOT force Chinese full-name replacements);
     5. **Score format & modal particle discipline**: ASCII `:` scores (`15:13`) and clean cover-word `呀/啊/呢` treatment;
     6. **Completeness**: Zero dropped sentences, duplicate cues, or stray deleted roughcut lines.
   - Fix real findings and re-run `subtitle_qc.py srt-to-txt --lint` so `.srt` and `.txt` stay 100% compliant and synchronized.
3. **Layer 3 — Final Human Broadcast Sign-Off & Default Output Location**:
   - **Default output directory (no need for user to specify)**: Save deliverables inside the project's existing delivery/exports directory (e.g., `<ProjectRoot>/exports/subtitles/` or `<ProjectRoot>/subtitles/` alongside the source FCPXML or transcript, or into the project's established delivery/subtitles folder if one already exists). Do NOT write to Desktop unless explicitly requested.
   - Deliver BOTH `.txt` and `.srt` paths plus a concise summary (cue count, max width, resolved ASR corrections, approved `（）` decisions, Layer 2 review verdict if run, and any items flagged for human ear check).

## Common Mistakes

- **Silently deleting real spoken words to stay under 13 chars**: Dropping real content words, pronouns, or adverbs creates audible mismatch against the audio; split into two clean lines instead.
- **Artificially over-splitting clean 10–13 char single sentences**: Keep a continuous, pause-free single sentence under 13 chars intact on one line rather than chopping it into choppy fragments.
- **Merging two different speakers into one cue to avoid short-line warnings**: Different speakers must always get separate cues, even for single-word replies (`对`/`好`/`行`).
- **Wrapping quoted dialogue in `“”` or inserting unapproved `（）` everywhere**: Direct speech never uses `“”`; `（）` requires explicit user approval and strict restraint.
- **Forcing standard acronyms (`CBA`/`NBA`/`AI`/`5G`) into Chinese full names, or keeping casual `hello`**: Preserve standard acronyms in canonical casing as spoken, and drop casual English greetings (`hello`/`hi`/`ok`).
- **Re-running full-film ASR when `roughcut-project/` already has word-level transcripts**: Wastes time and adds ASR noise; always run `subtitle_qc.py project-roughcut` first.
- **Trusting LLM character counting without `subtitle_qc.py lint`**: LLMs routinely miscount 13-char lines or leave stray `？`/`！`/`，`/`：`; always enforce `--fail-on-issues`.
