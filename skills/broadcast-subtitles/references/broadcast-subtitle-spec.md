# Broadcast-TV Chinese Documentary Subtitle Text Specification

Scope: **Text deliverables only** (`.txt` pure broadcast caption script + `.srt` timecoded captions covering both sync dialogue and VO narration). Visual styling, font selection, and burn-in belong to the downstream TV graphics/captioning desk.

## 1. Character Width, Speaker Turns & Line-Length Standard
- **Hard ceiling (NOT a fill target) & anti-over-splitting**: `13` full-width character units per line (`--max-chars 13`; configurable per TV channel/program). Split naturally into breathable 6–11 char lines at real pauses or clause boundaries rather than cramming two clauses to 12–13 chars — **conversely, keep a continuous, pause-free 10–13 char single clause intact on one line** instead of artificially chopping it into choppy fragments or `<500ms` stub lead-ins.
- **Width accounting (`--width-mode display`, default, NFC-normalized)**:
  - Each CJK ideograph and each allowed full-width mark (`《`, `》`, `“`, `”`, `（`, `）`) = `1.0`.
  - Each ASCII digit, ASCII letter, ASCII score colon (`:`), and single ASCII separator space (` `) = `0.5`.
- **Single-line per cue**: Standard horizontal 16:9 TV sync captions display **one single centered line per cue**.
- **Rule #1 — Strict speaker-turn isolation**: Different speakers MUST NEVER share one cue/line. Independent single-character replies (`对`, `好`, `想`) always stand on their own cue; never merge them into another speaker's line to eliminate short-line warnings.
- **Same-speaker anti-orphan balancing**: Within a single speaker's continuous sentence, avoid stranding 1–2 trailing characters (`13 + 1` -> `7 + 7` or `8 + 6` at a clean semantic boundary).

## 2. Semantic Line-Breaking Rules (Continuous Meaning Intact)
1. **Never split atomic units across lines**:
   - Person names, place names, team/organization names, event names.
   - Idioms, fixed four-character phrases, compound terms (`总决赛`, `实验室`, `纪录片`), and tight verb-complement phrases (`原来是可以让我很安心`).
   - Number + unit / date / score groups (`2025年`, `180厘米`, `16岁`, `15:13`).
2. **Never strand dangling modifiers/function words at line end**:
   - Keep `的、地、得、在、把、被、和、与、跟、因为、但是、所以、如果、非常、这个、一个` attached to the phrase that follows on the next line.
3. **Natural break priority**:
   - Speaker change (mandatory) -> natural speech breath / quotative boundary (`然后我就说` / `去啊 为什么不去`; `我当时就觉得` / `这件事一定能成`) -> clause pause -> subject-predicate boundary.
   - Each single line should read as an immediately intelligible thought unit.

## 3. Punctuation Whitelist, Quotes, Parentheses & Scores
| Category | Rule | Examples |
|---|---|---|
| **Allowed book/work marks** | Paired `《》` | `《远行》` |
| **Allowed emphasis quotes** | Paired `“”` **strictly for emphasized/special-meaning terms or nicknames — NEVER wrap direct speech / quoted dialogue** | Good: `“老班长”` / `她说 我才不放弃呢`<br>Bad: `她说“我才不放弃呢”` |
| **Allowed parentheses** | Paired full-width `（）` **ONLY for user-approved omitted-context clarifications** (default 0 autonomous insertions; strictly restrained; half-width `()` forbidden) | `他（小李）一直守在工地`, `做（完）了就能验收`, `（队里）唯一一台` |
| **Allowed score colon** | ASCII half-width `:` **strictly inside single-colon numeric scores** (`^[0-9]+:[0-9]+$`) | Good: `15:13`, `2:1`, `7:8`<br>Bad: `15：13`, `15:13:11`, `我说:好` |
| **Intra-line pause** | Replace `，` / `,` / `、` inside a single line with **1 ASCII space** (including parallel words and light pauses) | `春夏 秋冬`, `刮风 下雨`, `大家都很努力` |
| **Forbidden marks** | Delete ALL: `？` `?` `！` `!` `。` `，` `、` `；` `：` (and non-score/chained `:`) `……` `——` `()` `""` `''` | Never put punctuation at line end |
| **Whitespace hygiene** | Zero leading/trailing spaces, zero double spaces, zero full-width `\u3000` or tabs | Verified by `subtitle_qc.py lint` |

## 4. Spoken Fidelity, Modal Particles, English/Acronyms & Ambient Speech
- **Zero silent word deletion**: Strip ONLY pure verbal stutters/fillers (`嗯、啊、呃、那个那个`) and meaningless drag particles. **NEVER** delete real content words, adverbs, pronouns, or structural particles (`自己的`, `真的是`, `更多的`, `她`, `说`) to compress width — split into two lines instead.
- **Modal particle Cover-Word Test (`呀 / 啊 / 呢`)**:
  - **Delete** intra-sentence padding or trailing drag particles when covering the character leaves meaning & emotion unchanged (`好难[呀]`, `一直到现在[呢]`, `不能松懈[啊]`).
  - **Keep** sentence-final particles that carry genuine exclamation, defiance, warmth, or relaxed tone (`哇 好美呀`, `好好吃呀`, `去啊 为什么不去`, `我才不放弃呢`, `练嘛`, `是吧`).
- **Casual English greetings**: Default **do NOT caption** casual English interjections (`hello`, `hi`, `ok`, `bye`); keep standard Chinese (`拜拜`) when narratively meaningful.
- **Standard English/Latin abbreviations**:
  - Preserve standard domain acronyms and abbreviations in canonical casing as spoken (e.g., `CBA`, `NBA`, `AI`, `5G`, `GDP`, `U18`); do **NOT** force Chinese full-name replacement or automatic parentheses when context is clear.
  - `subtitle_qc.py lint` records Latin tokens in `latin_tokens_audit` strictly as an informational spelling/casing inventory (emitting **no** warnings on standard acronyms, while `casual_english_greeting` continues flagging `hello`/`hi`/`ok`/`bye`).
  - Only propose a restrained, user-approved `（）` in the confirmation table when an obscure standalone abbreviation lacks surrounding context and would genuinely confuse general viewers.
- **Ambient / crowd chants clarity gate**: Caption clear, complete narrative chants (`大家齐心协力加油`); default-skip muffled, fragmented, repetitive background shouts as ambient sound and note briefly in the confirmation table.
- **Number conventions**:
  - Exact years, ages, scores, heights, measurements -> Arabic numerals (`2025年`, `180厘米`, `16岁`, `15:13`).
  - Approximate or idiomatic numbers -> Chinese numerals (`两三年`, `十几岁`, `三五天`).
  - Do not insert extra spaces between digits/English and Chinese characters (reserve single ASCII space strictly for pauses/parallel splits).
- **Confirmation Gate (Ask, Never Guess)**:
  - Cross-check proper nouns against available project scripts, notes, or user glossaries; spot-listen to audio on garbled or grammatically broken ASR segments.
  - Consolidate ALL unresolved ASR doubts, restrained `（）` clarification proposals (max 3 triggers: missing core verb/object, abrupt cross-cut pronoun ambiguity, ultra-short contextless fragment or genuinely obscure standalone abbreviation), and default-skipped ambient chants into one concise confirmation table before finalizing `.srt` and `.txt`.

## 5. Dual Deliverable Parity
Deliver BOTH whenever real timing evidence is available (never fabricate `.srt` timestamps from timeless `.txt`-only input — deliver verified `.txt` and pause `.srt` until audio/video or timecoded ASR is provided):
1. **`<项目>_成片字幕.srt`**: Monotonic, non-overlapping timecodes (`00..59` min/sec) aligned to real speech (`duration >= 400ms` where speech allows), one line per cue.
2. **`<项目>_成片唱词.txt`**: Pure line-by-line text derived directly via `subtitle_qc.py srt-to-txt --lint` (validates `.srt` before writing `.txt`; refuses `--output`/`--out-txt`/`--srt` path collisions; one cue per non-empty line, zero blank lines, zero timestamps, 100% text-identical to `.srt`).
