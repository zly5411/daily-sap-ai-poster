"""Automated 9:16 vertical short-video generator (Playwright slides + TTS + FFmpeg).

Default TTS uses free Microsoft Edge Neural TTS (`edge-tts`, 0 Gemini API quota).
Optionally switches to Gemini 3.8 TTS (`gemini-3.8-flash-lite-tts` / `gemini-3.8-flash-tts`)
by setting `TTS_PROVIDER=gemini` or passing `--tts-provider gemini`.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

import edge_tts
from google import genai
from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import sync_playwright

from src.models import BriefingItem, DailyBriefing
from src.renderer import (
    WEEKDAY_CN,
    _extract_closing_question,
    check_cjk_fonts,
    compute_issue_number,
)

logger = logging.getLogger(__name__)

VIDEO_WIDTH = 1080
VIDEO_HEIGHT = 1920
VIDEO_FPS = 24

DEFAULT_EDGE_VOICE = "zh-CN-YunyangNeural"
FALLBACK_EDGE_VOICE = "zh-CN-XiaoxiaoNeural"
DEFAULT_EDGE_RATE = "+10%"

DEFAULT_GEMINI_TTS_MODEL = "gemini-3.8-flash-lite-tts"
DEFAULT_GEMINI_TTS_VOICE = "Kore"

LEAD_SILENCE_SEC = 0.25
TAIL_SILENCE_SEC = 0.40

# Raised to ~23% from bottom (440 / 1920) to stay cleanly above Xiaohongshu & WeChat Channels bottom UI
ASS_SUBTITLE_MARGIN_V = 440

DEFAULT_PRONUNCIATION_MAP_PATH = (
    Path(__file__).resolve().parent.parent / "config" / "pronunciation_map.json"
)
DEFAULT_BGM_PATH = Path(__file__).resolve().parent.parent / "assets" / "bgm.mp3"
BGM_VOLUME_DB = "-26dB"
BGM_FADE_IN_SEC = 0.8
BGM_FADE_OUT_SEC = 2.0
STAGE_XFADE_SEC = 0.35
VALID_VIDEO_MODES = ("short", "deep")

DEFAULT_TTS_TEST_SENTENCE = (
    "先看sap-btp-rs与HANA和CAP，2611版接入Joule、SAC、Claude与亚历山大·王：主线很清晰。"
)

_CN_DIGIT_MAP = str.maketrans("0123456789", "零一二三四五六七八九")
_VERSION_4DIGIT_RE = re.compile(
    r"(?<!\d)(?!19\d\d|20\d\d)(\d{4})(?=\s*(?:版本|版|更新|release))",
    flags=re.IGNORECASE,
)


@dataclass
class VideoSlide:
    """Single storyboard slide and its narration script."""

    kind: str  # "intro" | "mid_break" | "sap" | "ai" | "outro"
    theme_class: str
    narration: str
    label: str = ""
    section_code: str = ""
    section_title: str = ""
    section_en: str = ""
    item_num: str = ""
    source_domain: str = ""
    item: BriefingItem | None = None
    preview_items: list[tuple[str, BriefingItem]] = field(default_factory=list)
    closing_question: str = ""


def load_pronunciation_map(map_path: Path | None = None) -> dict[str, str]:
    """Load TTS-only pronunciation overrides from config/pronunciation_map.json."""
    target = map_path or DEFAULT_PRONUNCIATION_MAP_PATH
    if not target.exists():
        logger.warning("未找到发音词典文件 (%s)，将直接使用原始文本合成语音。", target)
        return {}
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k).strip(): str(v).strip() for k, v in raw.items() if str(k).strip()}
    except (json.JSONDecodeError, OSError) as exc:
        logger.warning("读取发音词典失败 (%s)，已忽略: %s", target, exc)
    return {}


def apply_pronunciation_map(text: str, mapping: dict[str, str]) -> str:
    """Normalize TTS-only narration text: version numbers, interpuncts, SAP/AI terms, and colon pauses.

    IMPORTANT: Never uses `\\b` because Python treats CJK characters as `\\w`, which would
    break mixed CJK+ASCII text like "使用SAP" or "扛住HANA大文件流". Uses single-pass
    longest-key-first matching with ASCII negative lookaround assertions.
    """
    if not text:
        return text

    # 1. Convert non-year 4-digit version numbers (e.g. 2611版 / 2508版) to digit-by-digit Chinese
    result = _VERSION_4DIGIT_RE.sub(lambda m: m.group(1).translate(_CN_DIGIT_MAP), text)

    # 2. Smooth foreign-name interpuncts (e.g. 亚历山大·王 -> 亚历山大 王) for natural TTS phrasing
    result = re.sub(r"(?<=[\u4e00-\u9fffA-Za-z])[·•・](?=[\u4e00-\u9fffA-Za-z])", " ", result)

    # 3. Apply longest-key-first pronunciation dictionary overrides with ASCII boundaries
    if mapping:
        sorted_keys = sorted(mapping.keys(), key=len, reverse=True)
        lookup = {k.lower(): mapping[k] for k in sorted_keys}
        alternation = "|".join(re.escape(k) for k in sorted_keys)
        pattern = re.compile(
            rf"(?<![A-Za-z0-9])(?:{alternation})(?![A-Za-z0-9])",
            flags=re.IGNORECASE,
        )
        result = pattern.sub(lambda m: lookup[m.group(0).lower()], result)

    # 4. Ensure natural breath pauses after colons/semicolons (skip ratios/times like 2.35:1 or 10:30)
    result = re.sub(r"[：；]", "，", result)
    result = re.sub(r"(?<!\d)[:;](?!\d)", "，", result)
    result = re.sub(r"，{2,}", "，", result)
    return result


def _extract_domain(url: str) -> str:
    if not url:
        return ""
    host = urlparse(url.strip()).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _require_ffmpeg() -> tuple[str, str]:
    ffmpeg_bin = shutil.which("ffmpeg")
    ffprobe_bin = shutil.which("ffprobe")
    if not ffmpeg_bin or not ffprobe_bin:
        raise RuntimeError(
            "未检测到 ffmpeg / ffprobe，无法合成短视频。\n"
            "请先安装 FFmpeg：\n"
            "  Ubuntu/Debian: sudo apt-get update && sudo apt-get install -y ffmpeg\n"
            "  macOS:         brew install ffmpeg"
        )
    return ffmpeg_bin, ffprobe_bin


def _run_cmd(cmd: list[str], *, desc: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err_tail = (proc.stderr or proc.stdout or "").strip()[-800:]
        raise RuntimeError(f"{desc} 失败 (exit={proc.returncode}): {err_tail}")
    return proc


def _probe_duration(ffprobe_bin: str, media_path: Path) -> float:
    proc = _run_cmd(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(media_path),
        ],
        desc=f"探测音频时长 ({media_path.name})",
    )
    try:
        return max(0.5, float(proc.stdout.strip()))
    except ValueError as exc:
        raise RuntimeError(f"无法解析音频时长: {proc.stdout!r}") from exc


def _ensure_end_punct(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        return ""
    return cleaned if cleaned.endswith(("。", "！", "？", "!", "?")) else f"{cleaned}。"


def _build_short_item_narration(item: BriefingItem, idx: int) -> str:
    """Build crisp ~90s-mode narration directly from briefing fields (0 extra API calls)."""
    summary = _ensure_end_punct(item.summary or item.title)
    if item.is_deep_dive:
        action = _ensure_end_punct(item.actionable_takeaway or item.impact)
        return f"{summary}{action}"
    return summary


def _build_short_outro_narration(briefing: DailyBriefing) -> str:
    """Build crisp closing narration for ~90s short mode."""
    insight = _ensure_end_punct(briefing.daily_insight)
    return f"{insight}评论区聊聊你们最先落地的场景。"


def _build_slides(briefing: DailyBriefing, *, video_mode: str = "deep") -> list[VideoSlide]:
    """Build ordered 9:16 storyboard slides: Intro -> Deep Dives -> Mid-Break Card -> Quick Stories -> Outro."""
    mode = video_mode if video_mode in VALID_VIDEO_MODES else "deep"
    slides: list[VideoSlide] = []

    tagged_items: list[tuple[str, BriefingItem]] = [
        ("sap", item) for item in briefing.sap_items
    ] + [
        ("ai", item) for item in briefing.ai_items
    ]
    deep_pairs = [pair for pair in tagged_items if pair[1].is_deep_dive]
    quick_pairs = [pair for pair in tagged_items if not pair[1].is_deep_dive]
    ordered_items = deep_pairs + quick_pairs

    # 1. Cover / Intro slide (shows metric/keyword preview cards instead of duplicating hook prose)
    intro_narration = (briefing.video_hook or briefing.headline).strip()
    slides.append(
        VideoSlide(
            kind="intro",
            theme_class="intro dark",
            narration=intro_narration,
            label="Hook开场",
            preview_items=ordered_items[:3],
        )
    )

    mid_rehook = (briefing.mid_rehook or "").strip()
    ai_section_code = "02" if briefing.sap_items else "01"
    sap_counter = 0
    ai_counter = 0
    deep_count = len(deep_pairs)
    mid_inserted = False

    for global_idx, (cat, item) in enumerate(ordered_items, start=1):
        # 2. Insert dedicated Mid-Break Chapter Interstitial Slide before the first quick story
        if not mid_inserted and deep_count > 0 and global_idx == deep_count + 1 and mid_rehook and quick_pairs:
            slides.append(
                VideoSlide(
                    kind="mid_break",
                    theme_class="mid-break dark",
                    narration=mid_rehook,
                    label="中段过场",
                    section_title=f"下半场 · {len(quick_pairs)} 条高能快讯",
                    preview_items=quick_pairs,
                )
            )
            mid_inserted = True

        if mode == "short":
            narration = _build_short_item_narration(item, global_idx)
        else:
            fallback_parts = [item.title, item.summary]
            if item.impact:
                fallback_parts.append(item.impact)
            narration = item.spoken_script.strip() or "。".join(p.strip("。") for p in fallback_parts if p)

        if cat == "sap":
            sap_counter += 1
            sec_code = "01"
            sec_title = "SAP × AI 深度拆解" if item.is_deep_dive else "SAP × AI 快讯"
            sec_en = "SAP BUSINESS AI"
            item_num = f"{sap_counter:02d}"
            theme = "story light sap-theme"
        else:
            ai_counter += 1
            sec_code = ai_section_code
            sec_title = "全球 AI 深度拆解" if item.is_deep_dive else "全球 AI 快讯"
            sec_en = "GLOBAL AI DISPATCH"
            item_num = f"{ai_counter:02d}"
            theme = "story light ai-theme"

        role_tag = f"深挖#{global_idx}" if item.is_deep_dive else f"快讯#{global_idx}"
        slides.append(
            VideoSlide(
                kind=cat,
                theme_class=theme,
                narration=narration,
                label=f"{role_tag}({item.tag})",
                section_code=sec_code,
                section_title=sec_title,
                section_en=sec_en,
                item_num=item_num,
                source_domain=_extract_domain(item.url),
                item=item,
            )
        )

    if mode == "short":
        outro_narration = _build_short_outro_narration(briefing)
    else:
        outro_narration = briefing.video_outro.strip() if briefing.video_outro else (
            f"{briefing.daily_insight.strip().rstrip('。')}。"
            "关注我，明天继续拆解一线动态。"
        )
    slides.append(
        VideoSlide(
            kind="outro",
            theme_class="outro dark",
            narration=outro_narration,
            label="Outro收尾",
            closing_question=_extract_closing_question(briefing),
        )
    )

    return slides


async def _synthesize_edge_tts_async(text: str, out_path: Path, voice: str, rate: str) -> None:
    communicate = edge_tts.Communicate(text=text, voice=voice, rate=rate)
    await communicate.save(str(out_path))


def _synthesize_edge_tts(text: str, out_mp3: Path) -> Path:
    voice = os.getenv("EDGE_TTS_VOICE", DEFAULT_EDGE_VOICE).strip() or DEFAULT_EDGE_VOICE
    rate = os.getenv("EDGE_TTS_RATE", DEFAULT_EDGE_RATE).strip() or DEFAULT_EDGE_RATE

    voices_to_try = [voice]
    if voice != FALLBACK_EDGE_VOICE:
        voices_to_try.append(FALLBACK_EDGE_VOICE)

    last_exc: Exception | None = None
    for candidate_voice in voices_to_try:
        try:
            asyncio.run(_synthesize_edge_tts_async(text, out_mp3, candidate_voice, rate))
            if out_mp3.exists() and out_mp3.stat().st_size > 100:
                return out_mp3
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            logger.warning("edge-tts 音色 '%s' 合成失败，尝试回退: %s", candidate_voice, exc)

    raise RuntimeError(f"edge-tts 语音合成失败: {last_exc}")


def _synthesize_gemini_tts(text: str, out_wav: Path) -> Path:
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError("使用 TTS_PROVIDER=gemini 需要配置 GEMINI_API_KEY 环境变量。")

    model_name = (
        os.getenv("GEMINI_TTS_MODEL", DEFAULT_GEMINI_TTS_MODEL).strip() or DEFAULT_GEMINI_TTS_MODEL
    )
    voice_name = (
        os.getenv("GEMINI_TTS_VOICE", DEFAULT_GEMINI_TTS_VOICE).strip() or DEFAULT_GEMINI_TTS_VOICE
    )

    client = genai.Client(api_key=api_key, http_options={"api_version": "v1beta"})
    interaction = client.interactions.create(
        model=model_name,
        input=[
            {
                "type": "user_input",
                "content": [
                    {
                        "type": "text",
                        "text": text,
                        "annotations": [
                            {
                                "type": "speech_metadata",
                                "style": "clear, professional Mandarin Chinese technology news anchor, crisp brisk pacing",
                            }
                        ],
                    }
                ],
            }
        ],
        response_format={"type": "audio"},
        generation_config={
            "speech_config": [{"voice": voice_name}],
        },
        store=False,
    )

    if not interaction.output_audio or not interaction.output_audio.data:
        raise RuntimeError(f"Gemini TTS ({model_name}) 未返回音频数据。")

    out_wav.write_bytes(base64.b64decode(interaction.output_audio.data))
    return out_wav


def _synthesize_silent(ffmpeg_bin: str, text: str, out_wav: Path) -> Path:
    """Generate silent audio matching estimated reading duration for offline testing."""
    est_sec = max(2.2, min(12.0, len(text) / 5.2))
    _run_cmd(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "anullsrc=r=44100:cl=stereo",
            "-t",
            f"{est_sec:.2f}",
            str(out_wav),
        ],
        desc="生成静音测试音轨",
    )
    return out_wav


def _synthesize_scene_audio(
    ffmpeg_bin: str,
    ffprobe_bin: str,
    text: str,
    work_dir: Path,
    index: int,
    provider: str,
    pronunciation_map: dict[str, str] | None = None,
) -> tuple[Path, float, float]:
    """Synthesize and normalize one scene's audio clip.

    Pronunciation overrides are applied ONLY to the text passed into TTS;
    on-screen slides and ASS subtitles retain the original terminology verbatim.

    Returns (normalized_wav_path, raw_speech_duration_sec, padded_total_duration_sec).
    """
    raw_mp3 = work_dir / f"raw_{index:02d}.mp3"
    raw_wav = work_dir / f"raw_{index:02d}.wav"
    norm_wav = work_dir / f"scene_{index:02d}.wav"

    tts_text = apply_pronunciation_map(text, pronunciation_map or {})
    if tts_text != text:
        logger.debug("分镜 %02d TTS 发音替换:\n  原句: %s\n  读音: %s", index, text, tts_text)

    chosen_raw: Path
    if provider == "silent":
        chosen_raw = _synthesize_silent(ffmpeg_bin, tts_text, raw_wav)
    elif provider == "gemini":
        try:
            chosen_raw = _synthesize_gemini_tts(tts_text, raw_wav)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Gemini TTS 合成失败（可能超出配额或网络波动），自动回退到免费 edge-tts: %s",
                exc,
            )
            chosen_raw = _synthesize_edge_tts(tts_text, raw_mp3)
    else:
        chosen_raw = _synthesize_edge_tts(tts_text, raw_mp3)

    speech_dur = _probe_duration(ffprobe_bin, chosen_raw)
    lead_ms = int(LEAD_SILENCE_SEC * 1000)

    _run_cmd(
        [
            ffmpeg_bin,
            "-y",
            "-i",
            str(chosen_raw),
            "-af",
            f"adelay={lead_ms}|{lead_ms},apad=pad_dur={TAIL_SILENCE_SEC:.2f}",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-c:a",
            "pcm_s16le",
            str(norm_wav),
        ],
        desc=f"标准化分镜 {index} 音频",
    )
    total_dur = _probe_duration(ffprobe_bin, norm_wav)
    return norm_wav, speech_dur, total_dur


def run_tts_pronunciation_test(
    *,
    output_path: Path,
    text: str | None = None,
    tts_provider: str | None = None,
    pronunciation_map_path: Path | None = None,
) -> tuple[Path, str, str, float | None]:
    """Synthesize a ~5s audio clip to quickly audition TTS pronunciation overrides."""
    original_text = (text or DEFAULT_TTS_TEST_SENTENCE).strip()
    pron_map = load_pronunciation_map(pronunciation_map_path)
    mapped_text = apply_pronunciation_map(original_text, pron_map)

    provider = (tts_provider or os.getenv("TTS_PROVIDER") or "edge").strip().lower()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if provider == "gemini":
        out_file = output_path.with_suffix(".wav")
        _synthesize_gemini_tts(mapped_text, out_file)
    elif provider == "silent":
        ffmpeg_bin, _ = _require_ffmpeg()
        out_file = output_path.with_suffix(".wav")
        _synthesize_silent(ffmpeg_bin, mapped_text, out_file)
    else:
        out_file = output_path.with_suffix(".mp3")
        _synthesize_edge_tts(mapped_text, out_file)

    duration_sec: float | None = None
    ffprobe_bin = shutil.which("ffprobe")
    if ffprobe_bin:
        try:
            duration_sec = _probe_duration(ffprobe_bin, out_file)
        except RuntimeError:
            duration_sec = None

    return out_file, original_text, mapped_text, duration_sec


def _visual_len(text: str) -> float:
    return sum(0.55 if ch.isascii() else 1.0 for ch in text)


_ATOMIC_ZH_TERMS = (
    "多智能体|智能体|大模型|财务单据|供应链|主数据|提示词|闭门会|发布会|评论区|"
    "上线前|上线后|发布前|发布后|升级前|升级后|迁移前|迁移后|上半年|下半年|"
    "工作流|性价比|准确率|签长约|副驾驶|审批链|成本中心|托管版|预编译|环境变量|"
    "怎么防|怎么回滚|为什么|是什么"
)
_SUBTITLE_TOKEN_RE = re.compile(
    rf"[\u4e00-\u9fffA-Za-z0-9]+(?:[·•・][\u4e00-\u9fffA-Za-z0-9]+)+"  # Foreign names like 亚历山大·王
    rf"|(?:{_ATOMIC_ZH_TERMS})"                                        # High-frequency domain compounds
    rf"|[A-Za-z0-9][A-Za-z0-9/._+-]*\s*"                               # ASCII words / decimals / sap-btp-rs
    rf"|\s+|."
)
_NO_BREAK_BEFORE_CHARS = frozenset("·•・前后中内上下里外的了着过们版率倍亿万次项家人者化性度等吗呢吧啊呀》」』”’）)")
_CLAUSE_SPLIT_RE = re.compile(r"(?<=[。！？；，、：:,!?;])|(?<!\d)\.(?!\d)")


def _tokenize_word_safe(text: str) -> list[str]:
    """Tokenize mixed CJK/ASCII text so foreign names (亚历山大·王), ASCII tokens, and short compounds never split."""
    return _SUBTITLE_TOKEN_RE.findall(text)


def _is_orphan_tail(chunk: str) -> bool:
    """Return True if a chunk is an awkward short orphan (pure Chinese <= 3 chars or tiny fragment)."""
    stripped = re.sub(r"[\s，、,：:。；;！!？?\"'“”‘’（）()]+", "", chunk)
    if not stripped:
        return True
    cjk_count = sum(1 for ch in stripped if "\u4e00" <= ch <= "\u9fff")
    ascii_alnum = sum(1 for ch in stripped if ch.isascii() and ch.isalnum())
    if ascii_alnum == 0 and cjk_count <= 3:
        return True
    return _visual_len(stripped) <= 3.2


def _bisect_cleanly(text: str) -> tuple[str, str]:
    """Evenly split text into two balanced word-safe halves, never breaking before `·` or trailing particles."""
    tokens = _tokenize_word_safe(text)
    if len(tokens) <= 1:
        return text.strip(), ""

    token_units = [_visual_len(t) for t in tokens]
    total = sum(token_units)
    half = total / 2.0

    best_idx = 1
    best_score = float("inf")
    cum = 0.0

    for idx in range(1, len(tokens)):
        cum += token_units[idx - 1]
        left_raw = "".join(tokens[:idx]).strip("，、,：: ")
        right_raw = "".join(tokens[idx:]).strip("，、,：: ")
        if not left_raw or not right_raw:
            continue

        score = abs(cum - half)
        # Prefer natural punctuation or space boundary near midpoint
        prev_tok = tokens[idx - 1].strip()
        next_tok = tokens[idx].lstrip()
        if prev_tok in ("，", "、", "；", "：", ",", ";", ":"):
            score -= 2.2
        elif tokens[idx - 1].endswith(" "):
            score -= 0.4

        # Strongly forbid starting right half with interpunct `·` or inseparable Chinese suffix/particle
        if next_tok and next_tok[0] in _NO_BREAK_BEFORE_CHARS:
            score += 14.0 if next_tok[0] in "·•・" else 6.5

        # Heavily penalize leaving an orphan on either side
        if _is_orphan_tail(left_raw) or _is_orphan_tail(right_raw):
            score += 10.0

        if score < best_score:
            best_score = score
            best_idx = idx

    left = "".join(tokens[:best_idx]).strip("，、,：:。；; ")
    right = "".join(tokens[best_idx:]).strip("，、,：:。；; ")
    return left, right


def _split_long_clause(clause: str, max_visual_units: float = 18.5) -> list[str]:
    """Split a long clause without breaking ASCII words, interpunct names, or leaving short Chinese orphans."""
    if _visual_len(clause) <= max_visual_units:
        return [clause]

    # Fits cleanly in 2 balanced lines -> bisect immediately instead of greedy overflow
    if _visual_len(clause) <= max_visual_units * 1.95:
        left, right = _bisect_cleanly(clause)
        return [p for p in (left, right) if p]

    tokens = _tokenize_word_safe(clause)
    pieces: list[str] = []
    cur = ""
    cur_units = 0.0

    for tok in tokens:
        tok_units = _visual_len(tok)
        starts_inseparable = bool(tok.lstrip()) and tok.lstrip()[0] in _NO_BREAK_BEFORE_CHARS
        if cur and cur_units + tok_units > max_visual_units and not starts_inseparable:
            pieces.append(cur.strip())
            cur = tok.lstrip()
            cur_units = _visual_len(cur)
        else:
            cur += tok
            cur_units += tok_units

    if cur.strip():
        pieces.append(cur.strip())

    # Rebalance last pair if tail piece is an orphan
    if len(pieces) >= 2 and _is_orphan_tail(pieces[-1]):
        merged = f"{pieces[-2]}{pieces[-1]}"
        left, right = _bisect_cleanly(merged)
        pieces = pieces[:-2] + [p for p in (left, right) if p]

    return pieces


def _join_chunks(left: str, right: str, *, same_clause: bool) -> str:
    if not left:
        return right
    if not right:
        return left
    if same_clause:
        sep = " " if left[-1].isascii() and right[0].isascii() else ""
    else:
        sep = " " if left[-1].isascii() and right[0].isascii() else "，"
    return f"{left}{sep}{right}"


def _split_subtitle_chunks(text: str, max_visual_units: float = 18.5) -> list[str]:
    """Split Chinese/English narration into crisp, word-safe, interpunct-safe, orphan-free subtitle chunks."""
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return []

    clauses = [c.strip() for c in _CLAUSE_SPLIT_RE.split(cleaned) if c.strip()]
    # Track (chunk_text, from_same_clause_as_prev)
    chunks: list[tuple[str, bool]] = []
    buffer = ""

    for clause in clauses:
        clean_clause = clause.strip("，、,：:。；;！! ")
        if not clean_clause:
            continue

        if _visual_len(clean_clause) > max_visual_units:
            if buffer:
                chunks.append((buffer, False))
                buffer = ""
            sub_pieces = _split_long_clause(clean_clause, max_visual_units=max_visual_units)
            for idx, piece in enumerate(sub_pieces):
                chunks.append((piece, idx > 0))
            continue

        if buffer and _visual_len(buffer) + _visual_len(clean_clause) + 0.6 <= max_visual_units:
            buffer = _join_chunks(buffer, clean_clause, same_clause=False)
        else:
            if buffer:
                chunks.append((buffer, False))
            buffer = clean_clause

    if buffer:
        chunks.append((buffer, False))

    # Clean punctuation
    cleaned_chunks = [
        (c.strip("，、,：:。；; "), same_clause)
        for c, same_clause in chunks
        if c.strip("，、,：:。；; ")
    ]

    # Rebalance any short orphan chunks (especially tail <= 3 Chinese chars)
    idx = 0
    while idx < len(cleaned_chunks):
        chunk_text, same_clause = cleaned_chunks[idx]
        if _is_orphan_tail(chunk_text) and len(cleaned_chunks) >= 2:
            if idx > 0:
                prev_text, prev_same = cleaned_chunks[idx - 1]
                merged = _join_chunks(prev_text, chunk_text, same_clause=same_clause)
                if _visual_len(merged) <= max_visual_units + 1.5:
                    cleaned_chunks[idx - 1 : idx + 1] = [(merged, prev_same)]
                    continue
                left, right = _bisect_cleanly(merged)
                if left and right and not _is_orphan_tail(right):
                    cleaned_chunks[idx - 1 : idx + 1] = [(left, prev_same), (right, True)]
                    idx += 1
                    continue
            elif idx + 1 < len(cleaned_chunks):
                next_text, next_same = cleaned_chunks[idx + 1]
                merged = _join_chunks(chunk_text, next_text, same_clause=next_same)
                if _visual_len(merged) <= max_visual_units + 1.5:
                    cleaned_chunks[idx : idx + 2] = [(merged, same_clause)]
                    continue
                left, right = _bisect_cleanly(merged)
                if left and right and not _is_orphan_tail(left):
                    cleaned_chunks[idx : idx + 2] = [(left, same_clause), (right, True)]
                    idx += 1
                    continue
        idx += 1

    return [text_part for text_part, _ in cleaned_chunks]


def _format_ass_time(seconds: float) -> str:
    seconds = max(0.0, seconds)
    hours = int(seconds // 3600)
    minutes = int((seconds % 3600) // 60)
    secs = int(seconds % 60)
    centis = int(round((seconds - int(seconds)) * 100))
    if centis >= 100:
        centis = 99
    return f"{hours}:{minutes:02d}:{secs:02d}.{centis:02d}"


def _escape_ass_text(text: str) -> str:
    return text.replace("\\", r"\\").replace("{", r"\{").replace("}", r"\}").replace("\n", r"\N")


def _select_ass_font() -> str:
    _, fonts = check_cjk_fonts()
    for preferred in ("Noto Sans CJK SC", "PingFang SC", "Microsoft YaHei", "WenQuanYi Zen Hei"):
        if any(preferred in f for f in fonts):
            return preferred
    return fonts[0] if fonts else "Noto Sans CJK SC"


def _write_ass_subtitles(
    timeline: list[tuple[float, float, str]],
    ass_path: Path,
    font_name: str,
) -> Path:
    """Write broadcast-styled ASS subtitle file positioned in the safe zone (MarginV=440)."""
    # Note: ASS colors use &HAABBGGRR (BGR order): #183254 slate-navy -> &H00543218
    header = f"""[Script Info]
Title: Daily SAP x AI Video Subtitles
ScriptType: v4.00+
PlayResX: {VIDEO_WIDTH}
PlayResY: {VIDEO_HEIGHT}
WrapStyle: 1
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_name},44,&H00FFFFFF,&H0082CAE8,&H00543218,&H4025150A,-1,0,0,0,100,100,1,0,3,18,0,2,72,72,{ASS_SUBTITLE_MARGIN_V},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    for speech_start, speech_dur, text in timeline:
        chunks = _split_subtitle_chunks(text)
        if not chunks:
            continue
        weights = [max(2.0, _visual_len(c)) for c in chunks]
        total_weight = sum(weights)
        cursor = speech_start
        for chunk, weight in zip(chunks, weights):
            chunk_dur = speech_dur * (weight / total_weight)
            end_ts = cursor + max(0.35, chunk_dur)
            events.append(
                f"Dialogue: 0,{_format_ass_time(cursor)},{_format_ass_time(end_ts)},"
                f"Default,,0,0,0,,{_escape_ass_text(chunk)}"
            )
            cursor = end_ts

    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    return ass_path


def _compute_stage_durations(
    narration: str,
    *,
    lead_sec: float,
    speech_dur: float,
    total_dur: float,
    num_stages: int = 3,
) -> list[float]:
    """Align progressive state-frame switch points to natural narration sentence boundaries.

    Returns a list of `num_stages` positive durations summing strictly to `total_dur`.
    """
    if num_stages <= 1:
        return [total_dur]

    min_stage = min(1.0, total_dur / (num_stages + 0.5))
    if total_dur < min_stage * num_stages + 0.2:
        even = total_dur / num_stages
        return [even] * num_stages

    # Prefer natural sentence boundaries; fall back to subtitle chunks for single-sentence scripts
    sentences = [s.strip() for s in re.split(r"(?<=[。！？!?])", narration.strip()) if s.strip()]
    units = sentences if len(sentences) >= num_stages else _split_subtitle_chunks(narration)
    if len(units) < num_stages:
        # Clean proportional fallback (34% / 34% / 32%)
        d1 = round(total_dur * 0.34, 3)
        d2 = round(total_dur * 0.34, 3)
        d3 = round(total_dur - d1 - d2, 3)
        return [d1, d2, d3]

    weights = [max(2.0, _visual_len(u)) for u in units]
    total_weight = sum(weights)
    cum_ratios: list[float] = []
    running = 0.0
    for w in weights[:-1]:
        running += w
        cum_ratios.append(running / total_weight)

    # Pick natural sentence end-points nearest to 34% and 68% of speech duration
    target_t1_ratio = 0.34
    target_t2_ratio = 0.68

    r1 = min(cum_ratios, key=lambda r: abs(r - target_t1_ratio))
    candidates_r2 = [r for r in cum_ratios if r > r1 + 0.14]
    r2 = (
        min(candidates_r2, key=lambda r: abs(r - target_t2_ratio))
        if candidates_r2
        else max(r1 + 0.25, target_t2_ratio)
    )

    t1 = lead_sec + speech_dur * r1
    t2 = lead_sec + speech_dur * r2

    # Enforce safe minimum durations per stage so xfade never overlaps or clips
    t1 = max(min_stage, min(t1, total_dur - 2 * min_stage))
    t2 = max(t1 + min_stage, min(t2, total_dur - min_stage))

    d1 = round(t1, 3)
    d2 = round(t2 - t1, 3)
    d3 = round(total_dur - d1 - d2, 3)
    return [d1, d2, d3]


def _render_slide_images(
    briefing: DailyBriefing,
    slides: list[VideoSlide],
    *,
    templates_dir: Path,
    work_dir: Path,
    target_date: datetime,
    video_mode: str = "deep",
) -> list[list[Path]]:
    """Render 9:16 vertical slides via Playwright (1 frame for intro/outro, 3 progressive state frames per story)."""
    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = env.get_template("video_slide.html")

    weekday_label = WEEKDAY_CN[target_date.weekday()]
    issue_no = compute_issue_number(target_date)
    total_slides = len(slides)

    slide_frame_groups: list[list[Path]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT},
                device_scale_factor=1,
            )
            page = context.new_page()

            for idx, slide in enumerate(slides):
                is_story = slide.kind in ("sap", "ai") and slide.item is not None
                stages: list[tuple[int, int]] = (
                    [(1, 33), (2, 66), (3, 100)] if is_story else [(0, 100)]
                )
                frame_paths: list[Path] = []

                for stage_num, pct in stages:
                    html_str = template.render(
                        briefing=briefing,
                        slide=slide,
                        slide_index=idx,
                        total_slides=total_slides,
                        issue_no=issue_no,
                        weekday_cn=weekday_label,
                        stage=stage_num,
                        stage_progress_pct=pct,
                        video_mode=video_mode,
                    )
                    suffix = f"_s{stage_num}" if stage_num else ""
                    slide_html = work_dir / f"slide_{idx:02d}{suffix}.html"
                    slide_png = work_dir / f"slide_{idx:02d}{suffix}.png"
                    slide_html.write_text(html_str, encoding="utf-8")

                    page.goto(slide_html.resolve().as_uri(), wait_until="networkidle")
                    page.evaluate("() => document.fonts.ready")

                    if is_story and stage_num == 3:
                        impact_bottom = page.evaluate(
                            """() => {
                                const el = document.querySelector('.impact-bar') || document.querySelector('.story-card');
                                return el ? Math.round(el.getBoundingClientRect().bottom) : 0;
                            }"""
                        )
                        if impact_bottom and impact_bottom > 1390:
                            logger.warning(
                                "分镜 %02d 底部卡片位置偏低 (bottom=%dpx)，可能接近 MarginV=%d 字幕区。",
                                idx,
                                impact_bottom,
                                ASS_SUBTITLE_MARGIN_V,
                            )

                    page.screenshot(
                        path=str(slide_png),
                        clip={"x": 0, "y": 0, "width": VIDEO_WIDTH, "height": VIDEO_HEIGHT},
                        type="png",
                    )
                    frame_paths.append(slide_png)

                slide_frame_groups.append(frame_paths)
        finally:
            browser.close()

    return slide_frame_groups


def _encode_scene_segment(
    ffmpeg_bin: str,
    *,
    frame_paths: list[Path],
    norm_wav: Path,
    seg_ass_filter: str,
    seg_mp4: Path,
    narration: str,
    speech_dur: float,
    total_dur: float,
    scene_desc: str,
) -> list[float]:
    """Encode one video scene segment, applying smooth FFmpeg xfade across 3 progressive state frames."""
    fade_out_start = max(0.0, total_dur - 0.25)

    if len(frame_paths) == 3:
        stage_durs = _compute_stage_durations(
            narration,
            lead_sec=LEAD_SILENCE_SEC,
            speech_dur=speech_dur,
            total_dur=total_dur,
            num_stages=3,
        )
        d1, d2, d3 = stage_durs
        xf = round(min(STAGE_XFADE_SEC, min(d1, d2, d3) * 0.38), 3)
        offset1 = d1
        offset2 = d1 + d2

        filter_complex = (
            f"[0:v]format=yuv420p,setsar=1[v0];"
            f"[1:v]format=yuv420p,setsar=1[v1];"
            f"[2:v]format=yuv420p,setsar=1[v2];"
            f"[v0][v1]xfade=transition=fade:duration={xf:.3f}:offset={offset1:.3f}[v01];"
            f"[v01][v2]xfade=transition=fade:duration={xf:.3f}:offset={offset2:.3f},"
            f"ass='{seg_ass_filter}',"
            f"fade=t=in:st=0:d=0.22,"
            f"fade=t=out:st={fade_out_start:.3f}:d=0.22[vout]"
        )

        _run_cmd(
            [
                ffmpeg_bin,
                "-y",
                "-loop",
                "1",
                "-framerate",
                str(VIDEO_FPS),
                "-t",
                f"{d1 + xf:.3f}",
                "-i",
                str(frame_paths[0]),
                "-loop",
                "1",
                "-framerate",
                str(VIDEO_FPS),
                "-t",
                f"{d2 + xf:.3f}",
                "-i",
                str(frame_paths[1]),
                "-loop",
                "1",
                "-framerate",
                str(VIDEO_FPS),
                "-t",
                f"{d3:.3f}",
                "-i",
                str(frame_paths[2]),
                "-i",
                str(norm_wav),
                "-filter_complex",
                filter_complex,
                "-map",
                "[vout]",
                "-map",
                "3:a",
                "-t",
                f"{total_dur:.3f}",
                "-c:v",
                "libx264",
                "-tune",
                "stillimage",
                "-preset",
                "superfast",
                "-crf",
                "22",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-b:a",
                "160k",
                "-shortest",
                str(seg_mp4),
            ],
            desc=scene_desc,
        )
        return stage_durs

    # Single-frame scene (intro / outro)
    vf = (
        f"ass='{seg_ass_filter}',"
        f"fade=t=in:st=0:d=0.22,"
        f"fade=t=out:st={fade_out_start:.3f}:d=0.22"
    )
    _run_cmd(
        [
            ffmpeg_bin,
            "-y",
            "-loop",
            "1",
            "-framerate",
            str(VIDEO_FPS),
            "-i",
            str(frame_paths[0]),
            "-i",
            str(norm_wav),
            "-vf",
            vf,
            "-t",
            f"{total_dur:.3f}",
            "-c:v",
            "libx264",
            "-tune",
            "stillimage",
            "-preset",
            "superfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-shortest",
            str(seg_mp4),
        ],
        desc=scene_desc,
    )
    return [total_dur]


def _mix_optional_bgm(
    ffmpeg_bin: str,
    ffprobe_bin: str,
    *,
    concat_mp4: Path,
    final_mp4: Path,
    bgm_path: Path | None,
) -> bool:
    """Optionally mix looping subtle BGM (-26dB, 2s outro fade-out) with lossless video stream copy."""
    if not bgm_path or not bgm_path.exists() or bgm_path.stat().st_size < 1024:
        shutil.move(str(concat_mp4), str(final_mp4))
        logger.info("未检测到有效 BGM 文件 (%s)，保持纯人声干净口播。", bgm_path or DEFAULT_BGM_PATH)
        return False

    total_dur = _probe_duration(ffprobe_bin, concat_mp4)
    fade_out_dur = min(BGM_FADE_OUT_SEC, max(0.5, total_dur * 0.25))
    fade_out_start = max(0.0, total_dur - fade_out_dur)
    fade_in_dur = min(BGM_FADE_IN_SEC, max(0.2, total_dur * 0.1))

    filter_complex = (
        f"[1:a]aformat=sample_fmts=fltp:sample_rates=44100:channel_layouts=stereo,"
        f"volume={BGM_VOLUME_DB},"
        f"afade=t=in:st=0:d={fade_in_dur:.2f},"
        f"atrim=0:{total_dur:.3f},"
        f"afade=t=out:st={fade_out_start:.3f}:d={fade_out_dur:.2f}[bgm];"
        f"[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[aout]"
    )

    _run_cmd(
        [
            ffmpeg_bin,
            "-y",
            "-i",
            str(concat_mp4),
            "-stream_loop",
            "-1",
            "-i",
            str(bgm_path),
            "-filter_complex",
            filter_complex,
            "-map",
            "0:v",
            "-map",
            "[aout]",
            "-c:v",
            "copy",
            "-c:a",
            "aac",
            "-b:a",
            "160k",
            "-movflags",
            "+faststart",
            str(final_mp4),
        ],
        desc="混入轻 BGM 并导出高清 MP4",
    )
    logger.info(
        "已混入轻 BGM: %s（循环铺底，音量 %s，结尾 %.1fs 淡出）",
        bgm_path,
        BGM_VOLUME_DB,
        fade_out_dur,
    )
    return True


def generate_video(
    briefing: DailyBriefing,
    *,
    templates_dir: Path,
    output_dir: Path,
    target_date: datetime,
    tts_provider: str | None = None,
    video_mode: str | None = None,
    pronunciation_map_path: Path | None = None,
    bgm_path: Path | None = None,
) -> tuple[Path, Path]:
    """Generate a 1080x1920 vertical Chinese news short video with 3-stage highlights and timed subtitles.

    Supports `video_mode="deep"` (~3 min, default) or `video_mode="short"` (~90s),
    plus optional subtle looping BGM from `assets/bgm.mp3` (-26dB, 2s fade-out).

    Returns (mp4_path, ass_subtitle_path).
    """
    ffmpeg_bin, ffprobe_bin = _require_ffmpeg()
    provider = (tts_provider or os.getenv("TTS_PROVIDER") or "edge").strip().lower()
    if provider not in ("edge", "gemini", "silent"):
        logger.warning("未知 TTS_PROVIDER='%s'，自动回退使用免费 edge-tts。", provider)
        provider = "edge"

    mode = (video_mode or os.getenv("VIDEO_MODE") or "deep").strip().lower()
    if mode not in VALID_VIDEO_MODES:
        logger.warning("未知 VIDEO_MODE='%s'，自动回退使用 deep 模式。", mode)
        mode = "deep"

    resolved_bgm = bgm_path
    if resolved_bgm is None:
        env_bgm = os.getenv("BGM_PATH", "").strip()
        resolved_bgm = Path(env_bgm) if env_bgm else DEFAULT_BGM_PATH

    pron_map = load_pronunciation_map(pronunciation_map_path)
    output_dir.mkdir(parents=True, exist_ok=True)
    mp4_path = output_dir / "daily_video.mp4"
    ass_path = output_dir / "daily_video.ass"

    slides = _build_slides(briefing, video_mode=mode)
    font_name = _select_ass_font()
    logger.info(
        "开始生成 9:16 短视频（模式: %s | 共 %d 个分镜 | 配音: %s | 发音词条: %d | 字幕: %s MarginV=%d）...",
        mode,
        len(slides),
        provider,
        len(pron_map),
        font_name,
        ASS_SUBTITLE_MARGIN_V,
    )

    with tempfile.TemporaryDirectory(prefix="sap_ai_video_") as tmp_name:
        work_dir = Path(tmp_name)

        # 1. Render 9:16 progressive state PNGs (1 frame for intro/outro, 3 frames per story)
        slide_frame_groups = _render_slide_images(
            briefing,
            slides,
            templates_dir=templates_dir,
            work_dir=work_dir,
            target_date=target_date,
            video_mode=mode,
        )
        total_pngs = sum(len(g) for g in slide_frame_groups)
        logger.info("已渲染 %d 张 1080×1920 竖屏状态帧画面（含每条新闻 3 阶段高亮）。", total_pngs)

        # 2. Synthesize per-scene audio and single-pass encode with xfade + burned ASS subtitles
        segment_paths: list[Path] = []
        subtitle_timeline: list[tuple[float, float, str]] = []
        segment_stats: list[tuple[str, int, float, list[float]]] = []
        elapsed = 0.0

        for idx, (slide, frame_paths) in enumerate(zip(slides, slide_frame_groups)):
            norm_wav, speech_dur, total_dur = _synthesize_scene_audio(
                ffmpeg_bin,
                ffprobe_bin,
                slide.narration,
                work_dir,
                idx,
                provider,
                pronunciation_map=pron_map,
            )
            char_count = len(re.sub(r"\s+", "", slide.narration))

            # Subtitles always use the original unmapped slide.narration
            subtitle_timeline.append((elapsed + LEAD_SILENCE_SEC, speech_dur, slide.narration))

            seg_ass = work_dir / f"seg_{idx:02d}.ass"
            _write_ass_subtitles([(LEAD_SILENCE_SEC, speech_dur, slide.narration)], seg_ass, font_name)
            seg_ass_filter = (
                str(seg_ass.resolve())
                .replace("\\", "/")
                .replace(":", "\\:")
                .replace("'", "\\'")
            )

            seg_mp4 = work_dir / f"seg_{idx:02d}.mp4"
            stage_durs = _encode_scene_segment(
                ffmpeg_bin,
                frame_paths=frame_paths,
                norm_wav=norm_wav,
                seg_ass_filter=seg_ass_filter,
                seg_mp4=seg_mp4,
                narration=slide.narration,
                speech_dur=speech_dur,
                total_dur=total_dur,
                scene_desc=f"合成视频分镜 {idx + 1}/{len(slides)}",
            )
            segment_stats.append((slide.label or f"分镜#{idx}", char_count, total_dur, stage_durs))
            segment_paths.append(seg_mp4)
            elapsed += total_dur

        # 3. Write full combined ASS subtitle file for archival / external players
        _write_ass_subtitles(subtitle_timeline, ass_path, font_name)

        # 4. Losslessly concatenate all segments, then optionally mix subtle looping BGM (-26dB + 2s fade-out)
        concat_file = work_dir / "concat.txt"
        concat_lines = [f"file '{seg.resolve().as_posix()}'" for seg in segment_paths]
        concat_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

        concat_mp4 = work_dir / "concat_raw.mp4"
        _run_cmd(
            [
                ffmpeg_bin,
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(concat_file),
                "-c",
                "copy",
                "-movflags",
                "+faststart",
                str(concat_mp4),
            ],
            desc="无损拼接视频分镜",
        )

        bgm_applied = _mix_optional_bgm(
            ffmpeg_bin,
            ffprobe_bin,
            concat_mp4=concat_mp4,
            final_mp4=mp4_path,
            bgm_path=resolved_bgm,
        )

    final_dur = _probe_duration(ffprobe_bin, mp4_path)
    size_mb = mp4_path.stat().st_size / (1024 * 1024)
    total_chars = sum(c for _, c, _, _ in segment_stats)
    mid_chars = len(re.sub(r"\s+", "", briefing.mid_rehook or ""))
    mins, secs = divmod(int(round(final_dur)), 60)

    if mode == "short":
        lo, hi = 75.0, 105.0
    else:
        lo, hi = 170.0, 200.0
    in_target = (
        f"达标({int(lo)}~{int(hi)}s)"
        if lo <= final_dur <= hi
        else f"偏离{int(lo)}~{int(hi)}s区间"
    )

    logger.info("=== 短视频分段口播字数、状态帧切分与时长统计 [mode=%s | BGM=%s] ===", mode, "已混入(-26dB)" if bgm_applied else "无")
    for label, chars, dur, st_durs in segment_stats:
        if len(st_durs) == 3:
            st_info = f" | 3帧({st_durs[0]:.1f}s→{st_durs[1]:.1f}s→{st_durs[2]:.1f}s)"
        else:
            st_info = ""
        logger.info("  - %-18s : %3d 字 | %.1fs%s", label, chars, dur, st_info)
    logger.info(
        "  => 总口播字数: %d 字 | 实测 MP4 时长: %.1fs (%d分%02d秒) [%s] | 体积: %.2f MB",
        total_chars,
        final_dur,
        mins,
        secs,
        in_target,
        size_mb,
    )
    logger.info("9:16 口播短视频已生成: %s", mp4_path)
    return mp4_path, ass_path
