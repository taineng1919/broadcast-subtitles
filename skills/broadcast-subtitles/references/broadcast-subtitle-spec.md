# Broadcast-TV Chinese Documentary Subtitle Text Specification

Scope: **Text deliverables only** (`.txt` pure broadcast caption script + `.srt` timecoded captions covering both sync dialogue and VO narration). Visual styling, font selection, and burn-in belong to the downstream TV graphics/captioning desk.

> **Runtime Lock Recommendation**: Confirm final picture edit and broadcast runtime are locked before finalizing timecoded `.srt` and `.txt` sync deliverables so late trims or duration changes never invalidate timecodes.

## 1. Punctuation-Restoration Model (Unified Line-Breaking & Spacing Rule)

Do **NOT** treat `<= 13` chars as a fill target ("cramming everything under 13 chars onto one line" is wrong!). Instead, apply the **two-step Punctuation-Restoration Model (标点还原法)**:

1. **Step A — Restore canonical written Chinese punctuation first** (even when raw ASR omits commas, enumeration commas `、`, or colons `：`):
   - Parallel words require enumeration commas `、` (`紧张、害怕`, `爸爸、妈妈`, `拌凉皮、凉面、娃娃鱼`, `腰酸、背疼`).
   - Quotative/callout intros require colons `：` (`班长说：献血能救人`, `我说：那就直接写一下吧`, `有人喊：救命`).
   - Independent clauses, topic fronts, or full clause pauses require commas `，` (`不是特别了解，也没怎么关注`; `我就想了一夜，我都没睡着`; `就是养一段时间，他会养回来的`; `这个事情，他也没有和我讲过`).
2. **Step B — Map restored punctuation to broadcast subtitle layout**:
   - **Comma `，` between two independent clauses -> SPLIT into two lines by default**, even when the combined length is 11–13 chars (e.g. `不是特别了解` / `也没怎么关注`; `我就想了一夜` / `我都没睡着`; `我选择休息几天` / `闭店几天吧`; `就是养一段时间` / `他会养回来的`).
   - **Enumeration comma `、` or quotative colon `：` -> KEEP on one line and replace with 1 ASCII space** — NEVER drop the punctuation and glue words with zero spacing (`紧张 害怕`, `爸爸 妈妈`, `喊 救命`, `我说 那就直接写一下吧`).
   - **Tightly paired parallel couplets or light 2–3 char side-clauses** (where splitting would cause an overly brief flash) may stay on one line separated by 1 ASCII space (`钱可以再挣 店可以再开`, `献出一份善意 传递一份温暖`, `说实话 只是想告诉顾客`, `第一天打完针 还好`, `打开 扫码`, `当时还下着小雨 天冷`).
   - **Comma-free continuous single clauses (10–13 chars)** -> keep intact on one line (`一家刚开业二十多天的小吃店`, `一般捐献后20天左右就能恢复`); anti-over-splitting applies **strictly to comma-free single clauses**, NEVER to two-clause sentences.

### Width, Speaker Turns & Reading Speed
- **Hard ceiling**: `13` full-width character units per line (`--max-chars 13`; configurable per channel/program).
  - `--width-mode display` (default, NFC-normalized): CJK ideographs & allowed full-width marks (`《`, `》`, `“`, `”`, `（`, `）`) = `1.0`; ASCII digits, ASCII letters, ASCII score colon (`:`), and single ASCII space (` `) = `0.5`.
- **Single-line per cue**: Standard horizontal 16:9 TV sync captions display **one single centered line per cue**.
- **Rule #1 — Strict speaker-turn isolation**: Different speakers MUST NEVER share one cue/line. Independent single-character replies (`对`, `好`, `嗯`, `行`) always stand on their own cue; never merge them into another speaker's line.
- **Same-speaker anti-orphan balancing**: Within a single speaker's continuous sentence, avoid stranding 1–2 trailing characters (`13 + 1` -> `7 + 7` or `8 + 6` at a clean semantic boundary).
- **Reading-speed & duration checks (`subtitle_qc.py lint`)**: Inspect `srt_short_cue_duration` (`< 400ms`, `--min-cue-ms`), `srt_fast_speech_rate` (`> 10.0 chars/s`, `--max-cps`), and `srt_long_cue_duration` (`> 7000ms`, `--max-cue-ms`).

## 2. Semantic Line-Breaking Integrity
1. **Never split atomic units across lines**:
   - Person names, place names, team/organization names, event names.
   - Idioms, fixed four-character phrases, compound terms (`造血干细胞`, `红十字会`, `纪录片`), and tight verb-complement / serial-verb phrases (`安排我来做一下全身体检`).
   - Number + unit / date / score groups (`2026年8月`, `180厘米`, `16岁`, `15:13`).
2. **Never strand the next clause's subject or dangling modifiers at line end**:
   - Bad: `我相信这世界上好人` / `还是会多一点` -> Good: `我相信这世界上` / `好人还是会多一点`.
   - Bad: `这次来是红十字会安排我` / `来做一下全身体检` -> Good: `这次来是红十字会` / `安排我来做一下全身体检`.
   - Bad: `然后就是收到了患者给的那个` / `感谢信` -> Good: `然后就是收到了患者给的` / `感谢信`.
   - Keep `的、地、得、在、把、被、和、与、跟、因为、但是、所以、如果、非常、这个、一个、那个` attached to the phrase that follows on the next line (sentence-final modal `的` like `挺伟大的`, `是一样的` is valid).
3. **Natural break priority**:
   - Speaker change (mandatory) -> restored sentence/comma boundary -> quotative boundary -> subject-predicate boundary.

## 3. Punctuation Whitelist, Quotes, Parentheses & Scores
| Category | Rule | Examples |
|---|---|---|
| **Allowed book/work marks** | Paired `《》` | `《远行》` |
| **Allowed emphasis quotes** | Paired `“”` **strictly for emphasized/special-meaning terms or nicknames — NEVER wrap direct speech / quoted dialogue** | Good: `“老班长”` / `她说 我才不放弃呢`<br>Bad: `她说“我才不放弃呢”` |
| **Allowed parentheses** | Paired full-width `（）` **ONLY for user-approved omitted-context clarifications** (default 0 autonomous insertions; strictly restrained; half-width `()` forbidden) | `之前对（捐献）造血干细胞`, `他（小李）一直守在工地`, `做（完）了就能验收` |
| **Allowed score colon** | ASCII half-width `:` **strictly inside single-colon numeric scores** (`^[0-9]+:[0-9]+$`) | Good: `15:13`, `2:1`, `7:8`<br>Bad: `15：13`, `15:13:11`, `15::13`, `我说:好` |
| **Restored intra-line space** | Restore omitted `、` / `：` (and light intra-line pauses) as **1 ASCII space** — NEVER glue parallel words or quotative intros with zero space | `紧张 害怕`, `爸爸 妈妈`, `喊 救命`, `说实话 只是想告诉顾客` |
| **Forbidden marks** | Delete ALL: `？` `?` `！` `!` `。` `，` `、` `；` `：` (and non-score/chained `:`) `……` `——` `()` `""` `''` | Never leave punctuation at line end |
| **Whitespace hygiene** | Zero leading/trailing spaces, zero double spaces, zero full-width `\u3000` or tabs | Verified by `subtitle_qc.py lint` |

## 4. Dedicated `的 / 地 / 得` Syntactic Review & Three-Tier Spoken Editing Boundary

### 4.1 Mandatory Dedicated `的 / 地 / 得` Syntactic Pass (Zero Wordlist)
Broadcast TV desks treat `的 / 地 / 得` errors as hard editorial mistakes, yet raw ASR defaults to colloquial `的` and multi-task drafting routinely misses `状语 + 地` errors (`特别的伟大`, `非常的敬佩`, `百分之百的符合`, `莫名的紧张`).
- **Mechanism (zero brittle adverb wordlists)**: Run `subtitle_qc.py lint` and perform a **dedicated, zero-distraction syntactic pass** over every item in `de_di_de_review_list` (which deterministically extracts all mid-line `的 / 地 / 得`, all line-final `地 / 得`, and dangling line-final `的`, skipping only `的时候` / `的话` / `觉得` and clean sentence-final modal `的`, with zero cross-word-boundary noun substring blacklists). Both the drafter and any optional independent semantic review pass MUST audit this list.
- **Universal 3-part syntactic rule**:
  1. **定语 + `的` + 名词 / 名词化成分**（可带数量词或作宾语）：`小小的请假条`、`基本的检查`、`一份特别的感动`、`一种莫名的紧张感`、`这个项目的负责人`。
  2. **状语 + `地` + 动词 / 形容词谓语**（回答“怎样/多么地”；只要实听原声发出了 `de` 音并保留在字幕里，就写 `地`，绝不能随口语习惯写 `的`）：`特别地伟大`、`非常地敬佩`、`非常地感动`、`百分之百地符合`、`百分之百地配型上了`、`莫名地紧张 害怕`、`诚挚地呼吁`、`认真地面对`、`小心地下楼`。
  3. **动词 / 形容词 + `得` + 补语**（回答“……得怎么样”）：`等得不耐烦了`、`恢复得还挺好的`、`靠得住`、`做得体面`。

### 4.2 Three-Tier Spoken Editing Boundary (Pragmatic Broadcast Balance)
NEVER delete real content words merely to squeeze under 13 chars (split into two lines instead). Distinguish three clear tiers so captions read cleanly on TV without scrubbing away documentary authenticity:

| Tier | Policy | Concrete Scope |
|---|---|---|
| **Tier 1 · Mandatory Fix** (Hard errors & clear visual blemishes) | Fix directly and summarize notable slip/inversion fixes briefly in the confirmation note | 1. **`的/地/得` errors** and ASR homophones/typos.<br>2. **Obvious spoken slips, syntactic inversions, dialect mis-words, or factual contradictions** that look like TV typos on screen (`帮它给贴出来`->`把它给贴出来`, `我带个孩子 几个孩子`->`我带着孩子`, `需要有帮助的人`->`需要帮助的人`, `把他绳子绑起来`->`把绳子绑起来`, `给他一个安排 / 全面体检`->`给他 / 安排一个全面体检`, `06年`->`2006年`).<br>3. **Edit-induced orphans**: Leading `对 ` after cutting the interviewer's question (`对 当了5年`->`当了5年`, `对 我们是6月初`->`我们是6月初`; flagged by `dangling_leading_dui`), and half-clipped cut-boundary ghost chars (checked via `boundary_words_audit`).<br>4. **Visually disruptive stacked/spammed fillers**: Same-clause stacked `就…就` / `就是…就是` (`stacked_inline_filler`), and **intra-line or >=3 consecutive-line / fast-mumbled `然后` spam** (`repeated_ranhou_filler`). |
| **Tier 2 · Tolerant Preserve** (Documentary authenticity) | Preserve natural spoken warmth; do NOT over-rewrite into stiff written prose | Single natural fillers (`啊/嘛/吧/呢` passing the Cover-Word Test, single clear `然后`), occasional colloquial transitions (`然后后来`), everyday colloquial expressions (`超过40岁以上`), and non-conflicting numeral styles. |
| **Tier 3 · Confirmation Table** (Ask director/user) | Consolidate into one concise table before finalizing | Restrained `（）` omitted-context clarifications (`之前对（捐献）造血干细胞`, max 3 concrete triggers), unresolved ASR doubts, and borderline muffled background remarks/chants. |

### 4.3 Modal Particles, English/Acronyms, Ambient Chants & Numbers
- **Modal particle Cover-Word Test (`呀 / 啊 / 呢`)**: Delete intra-sentence padding or trailing drag particles when covering the character leaves meaning & emotion unchanged; keep sentence-final particles carrying genuine warmth, exclamation, or tone (`你都会呀`, `去啊 为什么不去`, `我才不放弃呢`, `是吧`).
- **Casual English greetings vs standard acronyms**: Default-skip casual English greetings (`hello`, `hi`, `ok`, `bye`); preserve standard domain acronyms in canonical casing (`CBA`, `NBA`, `AI`, `5G`, `GDP`, `U18`) recorded in `latin_tokens_audit` with zero warnings.
- **Ambient / crowd chants**: Caption clear, complete narrative chants; default-skip muffled, fragmented background remarks/shouts and note briefly in the confirmation table.
- **Number conventions**: Exact years (prefer 4-digit broadcast years like `2006年` over `06年`), ages, scores, measurements -> Arabic numerals (`2026年8月`, `180厘米`, `15:13`); approximate/idiomatic numbers -> Chinese numerals (`两三年`, `二十多天`, `十几岁`). Do not add extra spaces between digits/Latin and Chinese characters.

## 5. Dual Deliverable Parity, Source-Exact Projection & Bidirectional Sync
- **Source-Exact Roughcut Projection (`project-roughcut`)**: Drives projection from audible `A2` clips (`--source-mode auto`, supporting legacy `lane=6/7`, Resolve 21+ Tail-Gap SecSpine `lane=-1/-2`, and automatic fallback to `legacy_v1_embedded` on standard Roughcut/FCP exports). Inspect `unmatched_a2_clips` / `unmatched_v1_clips` (including `partial_segment_without_fine_units` trimmed segment-only windows), `v1_inferred_by_a2_overlap` stems, and **`boundary_words_audit`** (leading/trailing words within `<=120ms` of an actual audio cut edge — spot-listen to prevent half-clipped ghost lead-in chars).
- **NEVER hand-roll proportional character-ratio timestamp allocation across multi-clip groups**: Removing fillers or bridging pauses causes 0.5–1.7s cue drift. Use **`subtitle_qc.py sync-txt-to-srt`** instead.
- **Bidirectional Sync & Honest Timing Granularity**:
  1. **`<项目>_成片字幕.srt`**: Generated/re-synced via `subtitle_qc.py sync-txt-to-srt --txt <clean.txt> [--projected <projected.json>] [--base-srt <prev.srt>] --out-srt <out.srt> --lint --output <report.json>`.
     - Word-level precision when backed by `fine_units` (`granularity: word_level`); segment-level (`segment_level`), legacy unspecified (`legacy_unspecified`), or base-SRT cue-level (`base_srt_cue_level`) estimates are reported honestly in `timing_granularity_summary`, and every ambiguous repeat, trimmed overlap, coarse estimate, or interpolated slot is surfaced in `needs_timing_review`.
     - **Timeless `.txt` Gate (NEVER fabricate timecodes)**: Requires `--projected` and/or `--base-srt` with usable anchors; fails closed on zero anchors or unplaceable lines without clobbering existing deliverables.
  2. **`<项目>_成片唱词.txt`**: Pure line-by-line broadcast `.txt` derived via `subtitle_qc.py srt-to-txt --lint` (or serving as the director's human-edited source of truth that syncs back to `.srt` via `sync-txt-to-srt`), guaranteeing 100% 1:1 text parity.
