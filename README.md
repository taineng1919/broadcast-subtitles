# broadcast-subtitles

Self-contained **Agent Skill** & **deterministic Python CLI** for producing **broadcast-TV Chinese documentary subtitle text deliverables** (dual `.srt` + pure line-by-line `.txt`, covering sync dialogue and narration/VO — text only, not NLE burn-in styling).

Designed for **Roughcut** users (zero duplicate ASR via A2-driven word-level projection onto any final FCPXML, including DaVinci Resolve 21+ Tail-Gap SecSpine and standard Roughcut/FCP exports) as well as **standalone editors** working with any external transcript (Tingwu, Feishu Minutes, Jianying, Whisper) or editing `.txt` and syncing back to `.srt`.

---

## Key Capabilities

1. **Three Universal Input Routes (Zero Local ASR Dependency)**
   - **Route A — A2-Driven Roughcut Projection (`project-roughcut`)**: Projects upstream `roughcut-project/` word-level timestamps directly onto the final timeline's exact `Info.fcpxml` audio cut windows (`--source-mode auto|a2|v1`, supporting legacy `lane=6/7`, Resolve 21+ Tail-Gap SecSpine `lane=-1/-2`, and automatic `legacy_v1_embedded` fallback on single-track exports). Includes cross-platform Windows/POSIX duplicate-basename disambiguation, strict A2 window clipping, trimmed segment-only protection (`partial_segment_without_fine_units`), `granularity` tags, and cut-boundary word audit (`boundary_words_audit`).
   - **Route B — Any External Transcript & Bidirectional Sync (`sync-txt-to-srt`)**: Reads any transcript exported from Tingwu, Feishu Minutes, Jianying, or Whisper (`.srt`, `.vtt`, `.json`, or `.txt`), rewrites it into broadcast-compliant `.srt` and `.txt`, and monotonically aligns clean or director-edited `.txt` back to timed `.srt` via boundary-aware short DP + `O(S log M)` Fenwick weighted anchor chaining (works standalone with `--base-srt` alone or hybrid with `--projected` + `--base-srt`, eliminating proportional drift; enforces a strict timeless-`.txt` gate that never fabricates fake timestamps).
   - **Route C — Clean Speech Stem (`extract-speech-stem`)**: Extracts a clean 48kHz speech WAV from `Info.fcpxml` (`--lanes auto` selects canonical A2+A3 on 6-track mixes — both legacy `6,7` and Resolve 21+ Tail-Gap SecSpine `-1,-2` — to strip BGM/SFX, or falls back to `lane <= 0` on ordinary Roughcut/FCP exports). Fails closed without clobbering existing WAVs when speech clips are missing or nonlinear/retimed (`<ref-clip>`, `<mc-clip>`, `<timeMap>`).
2. **Broadcast-TV Chinese Editorial Discipline**
   - **Punctuation-Restoration Model (标点还原法)**: Restore canonical written `、` / `：` / `，` / `。` before laying out captions — split dual clauses at `，`, replace restored `、` / `：` with 1 ASCII space (`紧张 害怕`, `爸爸 妈妈`, `喊 救命`), and keep comma-free 10–13 char single clauses intact.
   - **Zero-Wordlist `的 / 地 / 得` Syntactic Review (`de_di_de_review_list`)**: Deterministically extracts every structural particle candidate (skipping only `的时候`/`的话`/`觉得` and clean sentence-final modal `的`, with zero cross-word-boundary noun blacklists) for dedicated syntactic audit.
   - **Three-Tier Spoken Editing Boundaries**: Mandatory fixes (Tier 1: `的/地/得`, typos, spoken slips/inversions, orphaned leading `对 `, stacked `就`/`就是`, repetitive `然后`), tolerant documentary preservation (Tier 2: single clear `然后`, Cover-Word-Test modal particles `呀/啊/呢`, standard domain acronyms `CBA`/`NBA`/`AI`/`5G`/`GDP`/`U18`), and a single consolidated confirmation table (Tier 3: unresolved ASR doubts, restrained user-approved `（）`, muffled ambient chants).
   - `<= 13` character display-width ceiling (NFC-normalized: CJK & `《》“”（）` = `1.0`, ASCII alnum / `:` / space = `0.5`), strict speaker-turn isolation, strict punctuation whitelist (paired `《》`, emphasis-only `“”`, user-approved `（）`, single-colon ASCII sports scores `15:13`, single ASCII space), and reading-speed/duration alerts (`--max-cps 10.0`, `--max-cue-ms 7000`).
3. **Deterministic Verification CLI (`scripts/subtitle_qc.py`)**
   - 100% stdlib Python 3.10+ single-file script bundled directly inside `skills/broadcast-subtitles/scripts/` (`ffmpeg` needed only for `extract-speech-stem`).
   - Fail-closed atomic writes across `srt-to-txt`, `sync-txt-to-srt`, and `extract-speech-stem`: validates before touching deliverables, refuses input/output path collisions (including symlinks, `..`, and macOS/Windows case aliases), protects read-only Roughcut project directories and FCPXML source media, and guarantees 100% `.srt` / `.txt` text parity.

---

## Installation

### Option 1: Install Script (Antigravity / Codex / Claude Code / Custom)

```bash
git clone https://github.com/taineng1919/broadcast-subtitles.git
cd broadcast-subtitles

# Default: Antigravity (~/.gemini/config/skills/)
./install_skills.sh

# Or target multiple agent CLIs
./install_skills.sh --antigravity --codex --claude

# Or copy the self-contained skill folder (no symlinks)
./install_skills.sh --copy --dir /path/to/your/skills
```

### Option 2: Direct Copy (Zero Dependencies)

Copy the single self-contained folder `skills/broadcast-subtitles/` into your agent's `skills/` directory (e.g., `~/.gemini/config/skills/`, `~/.claude/skills/`, or `~/.agents/skills/`).

---

## Quick CLI Examples

```bash
SCRIPT="skills/broadcast-subtitles/scripts/subtitle_qc.py"

# 1. Project Roughcut word-level ASR onto a final FCPXML timeline (A2-driven, zero re-ASR)
uv run "$SCRIPT" project-roughcut \
  --fcpxml path/to/final.fcpxml/Info.fcpxml \
  --roughcut-dir path/to/roughcut-project \
  --boundary-margin-ms 120 \
  --output /tmp/projected.json

# 2. Extract clean speech stem WAV (auto-detects 6-track A2+A3 / SecSpine -1,-2 or standard lane<=0)
uv run "$SCRIPT" extract-speech-stem \
  --fcpxml path/to/final.fcpxml/Info.fcpxml \
  --lanes auto \
  --out-wav /tmp/clean_speech.wav \
  --output /tmp/stem.json

# 3. Lint captions (.txt or .srt) against broadcast rules + emit de_di_de_review_list
uv run "$SCRIPT" lint \
  --input path/to/subtitles.srt \
  --max-chars 13 --max-cps 10.0 --max-cue-ms 7000 \
  --fail-on-issues \
  --output /tmp/lint_report.json

# 4. Sync edited broadcast .txt back to zero-drift .srt (standalone --base-srt or hybrid --projected + --base-srt)
uv run "$SCRIPT" sync-txt-to-srt \
  --txt path/to/edited_captions.txt \
  --base-srt path/to/previous_subtitles.srt \
  --out-srt path/to/synced_subtitles.srt \
  --lint --max-chars 13 --max-cps 10.0 --max-cue-ms 7000 \
  --output /tmp/sync_report.json

# 5. Validate .srt and derive 1:1 pure broadcast .txt
uv run "$SCRIPT" srt-to-txt \
  --srt path/to/synced_subtitles.srt \
  --out-txt path/to/captions.txt \
  --lint --max-chars 13 --max-cps 10.0 --max-cue-ms 7000 \
  --output /tmp/srt_to_txt.json
```

---

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```
