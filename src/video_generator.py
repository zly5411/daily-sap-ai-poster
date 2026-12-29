"""Automated 9:16 vertical short-video generator (Playwright slides + TTS + FFmpeg).

Default TTS uses free Microsoft Edge Neural TTS (`edge-tts`, 0 Gemini API quota).
Optionally switches to Gemini 3.8 TTS (`gemini-3.8-flash-lite-tts` / `gemini-3.8-flash-tts`)
by setting `TTS_PROVIDER=gemini` or passing `--tts-provider gemini`.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import edge_tts
from google import genai
from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import sync_playwright

from src.models import BriefingItem, DailyBriefing
from src.renderer import WEEKDAY_CN, check_cjk_fonts, compute_issue_number

logger = logging.getLogger(__name__)

VIDEO_WIDTH = 1080
VIDEO_HEIGHT = 1920
VIDEO_FPS = 24

DEFAULT_EDGE_VOICE = "zh-CN-YunyangNeural"
FALLBACK_EDGE_VOICE = "zh-CN-XiaoxiaoNeural"
DEFAULT_EDGE_RATE = "+6%"

DEFAULT_GEMINI_TTS_MODEL = "gemini-3.8-flash-lite-tts"
DEFAULT_GEMINI_TTS_VOICE = "Kore"

LEAD_SILENCE_SEC = 0.28
TAIL_SILENCE_SEC = 0.45


@dataclass
class VideoSlide:
    """Single storyboard slide and its narration script."""

    kind: str  # "intro" | "sap" | "ai" | "outro"
    theme_class: str
    narration: str
    section_code: str = ""
    section_title: str = ""
    section_en: str = ""
    item_num: str = ""
    source_domain: str = ""
    item: BriefingItem | None = None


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


def _build_slides(briefing: DailyBriefing) -> list[VideoSlide]:
    """Build ordered 9:16 storyboard slides from DailyBriefing."""
    slides: list[VideoSlide] = []

    hook_clean = (briefing.video_hook or briefing.headline).strip()
    parts = briefing.date_str.split(".")
    if len(parts) == 3:
        spoken_date = f"{int(parts[1])}月{int(parts[2])}日"
        intro_narration = (
            f"欢迎收看{spoken_date} SAP 与全球 AI 深度简报。"
            f"{hook_clean}"
        )
    else:
        intro_narration = hook_clean

    slides.append(
        VideoSlide(
            kind="intro",
            theme_class="intro dark",
            narration=intro_narration,
        )
    )

    for idx, item in enumerate(briefing.sap_items, start=1):
        fallback_parts = [item.title, item.summary]
        if item.impact:
            fallback_parts.append(item.impact)
        narration = item.spoken_script.strip() or "。".join(p.strip("。") for p in fallback_parts if p)
        slides.append(
            VideoSlide(
                kind="sap",
                theme_class="story light sap-theme",
                narration=narration,
                section_code="01",
                section_title="SAP × AI 焦点",
                section_en="SAP BUSINESS AI",
                item_num=f"{idx:02d}",
                source_domain=_extract_domain(item.url),
                item=item,
            )
        )

    ai_section_code = "02" if briefing.sap_items else "01"
    for idx, item in enumerate(briefing.ai_items, start=1):
        fallback_parts = [item.title, item.summary]
        if item.impact:
            fallback_parts.append(item.impact)
        narration = item.spoken_script.strip() or "。".join(p.strip("。") for p in fallback_parts if p)
        slides.append(
            VideoSlide(
                kind="ai",
                theme_class="story light ai-theme",
                narration=narration,
                section_code=ai_section_code,
                section_title="全球 AI 热点",
                section_en="GLOBAL AI DISPATCH",
                item_num=f"{idx:02d}",
                source_domain=_extract_domain(item.url),
                item=item,
            )
        )

    outro_narration = briefing.video_outro.strip() if briefing.video_outro else (
        f"最后是今日深度观察。{briefing.daily_insight.strip().rstrip('。')}。"
        "感谢收看今天的简报，欢迎点赞收藏，我们明天见。"
    )
    slides.append(
        VideoSlide(
            kind="outro",
            theme_class="outro dark",
            narration=outro_narration,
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
                                "style": "clear, professional Mandarin Chinese technology news anchor, crisp natural pacing",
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
) -> tuple[Path, float, float]:
    """Synthesize and normalize one scene's audio clip.

    Returns (normalized_wav_path, raw_speech_duration_sec, padded_total_duration_sec).
    """
    raw_mp3 = work_dir / f"raw_{index:02d}.mp3"
    raw_wav = work_dir / f"raw_{index:02d}.wav"
    norm_wav = work_dir / f"scene_{index:02d}.wav"

    chosen_raw: Path
    if provider == "silent":
        chosen_raw = _synthesize_silent(ffmpeg_bin, text, raw_wav)
    elif provider == "gemini":
        try:
            chosen_raw = _synthesize_gemini_tts(text, raw_wav)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Gemini TTS 合成失败（可能超出配额或网络波动），自动回退到免费 edge-tts: %s",
                exc,
            )
            chosen_raw = _synthesize_edge_tts(text, raw_mp3)
    else:
        chosen_raw = _synthesize_edge_tts(text, raw_mp3)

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


def _split_long_clause(clause: str, max_visual_units: float = 19.0) -> list[str]:
    """Split a long clause without ever breaking an ASCII/alphanumeric word in half."""
    tokens = re.findall(r"[A-Za-z0-9][A-Za-z0-9/._+-]*\s*|\s+|.", clause)
    pieces: list[str] = []
    cur = ""
    cur_units = 0.0

    for tok in tokens:
        tok_units = sum(0.55 if ch.isascii() else 1.0 for ch in tok)
        if cur and cur_units + tok_units > max_visual_units:
            pieces.append(cur.strip())
            cur = tok.lstrip()
            cur_units = sum(0.55 if ch.isascii() else 1.0 for ch in cur)
        else:
            cur += tok
            cur_units += tok_units

    if cur.strip():
        pieces.append(cur.strip())
    return pieces


def _visual_len(text: str) -> float:
    return sum(0.55 if ch.isascii() else 1.0 for ch in text)


def _split_subtitle_chunks(text: str, max_visual_units: float = 19.0) -> list[str]:
    """Split Chinese/English narration into crisp, word-safe subtitle chunks."""
    cleaned = re.sub(r"\s+", " ", text).strip()
    if not cleaned:
        return []

    clauses = [c.strip() for c in re.split(r"(?<=[。！？；，、：:,.!?;])", cleaned) if c.strip()]
    chunks: list[str] = []
    buffer = ""

    for clause in clauses:
        clean_clause = clause.strip("，、,：:。；;！! ")
        if not clean_clause:
            continue

        if _visual_len(clean_clause) > max_visual_units:
            if buffer:
                chunks.append(buffer)
                buffer = ""
            chunks.extend(_split_long_clause(clean_clause, max_visual_units=max_visual_units))
            continue

        if buffer and _visual_len(buffer) + _visual_len(clean_clause) + 0.6 <= max_visual_units:
            sep = " " if buffer[-1].isascii() and clean_clause[0].isascii() else "，"
            buffer = f"{buffer}{sep}{clean_clause}"
        else:
            if buffer:
                chunks.append(buffer)
            buffer = clean_clause

    if buffer:
        chunks.append(buffer)

    return [c.strip("，、,：:。；; ") for c in chunks if c.strip("，、,：:。；; ")]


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
    """Write broadcast-styled ASS subtitle file synced to each scene's speech window."""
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
Style: Default,{font_name},44,&H00FFFFFF,&H0082CAE8,&H00543218,&H4025150A,-1,0,0,0,100,100,1,0,3,18,0,2,72,72,185,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    for speech_start, speech_dur, text in timeline:
        chunks = _split_subtitle_chunks(text)
        if not chunks:
            continue
        weights = [max(2, len(c)) for c in chunks]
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


def _render_slide_images(
    briefing: DailyBriefing,
    slides: list[VideoSlide],
    *,
    templates_dir: Path,
    work_dir: Path,
    target_date: datetime,
) -> list[Path]:
    """Render all 9:16 vertical video slides via Playwright in a single browser session."""
    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = env.get_template("video_slide.html")

    weekday_label = WEEKDAY_CN[target_date.weekday()]
    issue_no = compute_issue_number(target_date)
    total_slides = len(slides)

    image_paths: list[Path] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                viewport={"width": VIDEO_WIDTH, "height": VIDEO_HEIGHT},
                device_scale_factor=1,
            )
            page = context.new_page()

            for idx, slide in enumerate(slides):
                html_str = template.render(
                    briefing=briefing,
                    slide=slide,
                    slide_index=idx,
                    total_slides=total_slides,
                    issue_no=issue_no,
                    weekday_cn=weekday_label,
                )
                slide_html = work_dir / f"slide_{idx:02d}.html"
                slide_png = work_dir / f"slide_{idx:02d}.png"
                slide_html.write_text(html_str, encoding="utf-8")

                page.goto(slide_html.resolve().as_uri(), wait_until="networkidle")
                page.evaluate("() => document.fonts.ready")
                page.screenshot(
                    path=str(slide_png),
                    clip={"x": 0, "y": 0, "width": VIDEO_WIDTH, "height": VIDEO_HEIGHT},
                    type="png",
                )
                image_paths.append(slide_png)
        finally:
            browser.close()

    return image_paths


def generate_video(
    briefing: DailyBriefing,
    *,
    templates_dir: Path,
    output_dir: Path,
    target_date: datetime,
    tts_provider: str | None = None,
) -> tuple[Path, Path]:
    """Generate a 1080x1920 vertical Chinese news short video with timed subtitles.

    Returns (mp4_path, ass_subtitle_path).
    """
    ffmpeg_bin, ffprobe_bin = _require_ffmpeg()
    provider = (tts_provider or os.getenv("TTS_PROVIDER") or "edge").strip().lower()
    if provider not in ("edge", "gemini", "silent"):
        logger.warning("未知 TTS_PROVIDER='%s'，自动回退使用免费 edge-tts。", provider)
        provider = "edge"

    output_dir.mkdir(parents=True, exist_ok=True)
    mp4_path = output_dir / "daily_video.mp4"
    ass_path = output_dir / "daily_video.ass"

    slides = _build_slides(briefing)
    font_name = _select_ass_font()
    logger.info(
        "开始生成 9:16 短视频（共 %d 个分镜 | 配音引擎: %s | 字幕字体: %s）...",
        len(slides),
        provider,
        font_name,
    )

    with tempfile.TemporaryDirectory(prefix="sap_ai_video_") as tmp_name:
        work_dir = Path(tmp_name)

        # 1. Render 9:16 slide PNGs
        slide_pngs = _render_slide_images(
            briefing,
            slides,
            templates_dir=templates_dir,
            work_dir=work_dir,
            target_date=target_date,
        )
        logger.info("已渲染 %d 张 1080×1920 竖屏分镜画面。", len(slide_pngs))

        # 2. Synthesize per-scene audio and single-pass encode each segment with burned subtitles
        segment_paths: list[Path] = []
        subtitle_timeline: list[tuple[float, float, str]] = []
        elapsed = 0.0

        for idx, (slide, png_path) in enumerate(zip(slides, slide_pngs)):
            norm_wav, speech_dur, total_dur = _synthesize_scene_audio(
                ffmpeg_bin,
                ffprobe_bin,
                slide.narration,
                work_dir,
                idx,
                provider,
            )
            subtitle_timeline.append((elapsed + LEAD_SILENCE_SEC, speech_dur, slide.narration))

            seg_ass = work_dir / f"seg_{idx:02d}.ass"
            _write_ass_subtitles([(LEAD_SILENCE_SEC, speech_dur, slide.narration)], seg_ass, font_name)
            seg_ass_filter = (
                str(seg_ass.resolve())
                .replace("\\", "/")
                .replace(":", "\\:")
                .replace("'", "\\'")
            )

            fade_out_start = max(0.0, total_dur - 0.25)
            seg_mp4 = work_dir / f"seg_{idx:02d}.mp4"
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
                    str(png_path),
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
                desc=f"合成视频分镜 {idx + 1}/{len(slides)}",
            )
            segment_paths.append(seg_mp4)
            elapsed += total_dur

        # 3. Write full combined ASS subtitle file for archival / external players
        _write_ass_subtitles(subtitle_timeline, ass_path, font_name)

        # 4. Losslessly concatenate all segments into final faststart MP4
        concat_file = work_dir / "concat.txt"
        concat_lines = [f"file '{seg.resolve().as_posix()}'" for seg in segment_paths]
        concat_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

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
                str(mp4_path),
            ],
            desc="无损拼接并导出高清 MP4",
        )

    final_dur = _probe_duration(ffprobe_bin, mp4_path)
    size_mb = mp4_path.stat().st_size / (1024 * 1024)
    logger.info(
        "9:16 口播短视频已生成: %s（时长 %.1fs，大小 %.2f MB）",
        mp4_path,
        final_dur,
        size_mb,
    )
    return mp4_path, ass_path
