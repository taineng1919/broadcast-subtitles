# broadcast-subtitles

Self-contained **Agent Skill** & **deterministic Python CLI** for producing **broadcast-TV Chinese documentary subtitle text deliverables** (dual `.srt` + pure line-by-line `.txt`, covering sync dialogue and narration/VO — text only, not NLE burn-in styling).

Designed for **Roughcut** users (zero duplicate ASR via word-level projection onto any final FCPXML) as well as **standalone editors** working with any external transcript (Tingwu, Feishu Minutes, Jianying, Whisper) or NLE timeline.

---

## Key Capabilities

1. **Three Universal Input Routes (Zero Local ASR Dependency)**
   - **Route A — Roughcut Projection (`project-roughcut`)**: Projects upstream `roughcut-project/` word-level timestamps directly onto the final timeline's exact `Info.fcpxml` cut windows (milliseconds), automatically excluding deleted roughcut lines with **zero duplicate ASR**.
   - **Route B — Any External Transcript**: During agent execution, reads any transcript exported from Tingwu, Feishu Minutes, Jianying, or Whisper (`.srt`, `.vtt`, `.json`, or `.txt`), rewrites it into broadcast-compliant `.srt` and `.txt`, and verifies those `.srt`/`.txt` deliverables via `subtitle_qc.py` (with a strict timeless-`.txt` gate that never fabricates fake timestamps).
   - **Route C — Clean Speech Stem (`extract-speech-stem`)**: Extracts a clean 48kHz speech WAV from `Info.fcpxml` (`--lanes auto` automatically selects dialogue/VO lanes `6,7` on 6-track mixes to strip BGM/SFX, or falls back to `lane <= 0` on standard Roughcut/FCP timelines) for your preferred cloud/external ASR tool.
2. **Broadcast-TV Chinese Editorial Discipline**
   - `<= 13` character display-width ceiling (NFC-normalized: CJK & `《》“”（）` = `1.0`, ASCII alnum / `:` / space = `0.5`).
   - Strict speaker-turn isolation (never merge different speakers into one cue) + balanced line-breaking (avoid both crammed 2-clause lines and over-splitting clean 10–13 char single sentences).
   - Strict spoken fidelity (zero silent deletion of real spoken words; modal particle `呀/啊/呢` Cover-Word Test; clarity gate for ambient chants).
   - Strict punctuation whitelist: paired `《》`, emphasis-only `“”` (never around direct speech), user-approved-only `（）`, ASCII single-colon sports scores (`15:13`), and single ASCII space for intra-line pauses.
   - Preserves standard domain acronyms (`CBA`, `NBA`, `AI`, `5G`, `GDP`, `U18`) in canonical casing while dropping casual English greetings (`hello`, `hi`, `ok`, `bye`).
3. **Deterministic Verification CLI (`scripts/subtitle_qc.py`)**
   - 100% stdlib Python 3.10+ single-file script bundled directly inside `skills/broadcast-subtitles/scripts/` (`ffmpeg` needed only for `extract-speech-stem`).
   - Non-destructive `srt-to-txt --lint`: validates `.srt` before writing `.txt`, refuses `--output`/`--out-txt`/`--srt` path collisions (including symlinks and case aliases), and guarantees 100% `.srt` / `.txt` text parity.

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

# 1. Project Roughcut word-level ASR onto a final FCPXML timeline (zero re-ASR)
uv run "$SCRIPT" project-roughcut \
  --fcpxml path/to/final.fcpxml/Info.fcpxml \
  --roughcut-dir path/to/roughcut-project \
  --output /tmp/projected.json

# 2. Extract clean speech stem WAV (auto-detects 6-track A2+A3 or standard lane<=0 audio)
uv run "$SCRIPT" extract-speech-stem \
  --fcpxml path/to/final.fcpxml/Info.fcpxml \
  --lanes auto \
  --out-wav /tmp/clean_speech.wav \
  --output /tmp/stem.json

# 3. Lint captions (.txt or .srt) against broadcast rules
uv run "$SCRIPT" lint \
  --input path/to/subtitles.srt \
  --max-chars 13 \
  --fail-on-issues \
  --output /tmp/lint_report.json

# 4. Validate .srt and derive 1:1 pure broadcast .txt
uv run "$SCRIPT" srt-to-txt \
  --srt path/to/subtitles.srt \
  --out-txt path/to/captions.txt \
  --lint --max-chars 13 \
  --output /tmp/srt_to_txt.json
```

---

## Running Tests

```bash
uv run -m unittest discover -s tests -v
```
