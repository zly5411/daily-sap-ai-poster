"""Jinja2 HTML rendering, CJK font checks, 2x poster/XHS slides Playwright screenshots, and WeChat inline HTML."""

from __future__ import annotations

import logging
import os
import platform
import re
import shutil
import subprocess
import tempfile
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import sync_playwright

from src.models import BriefingItem, DailyBriefing

logger = logging.getLogger(__name__)

POSTER_WIDTH = 1080
POSTER_HEIGHT = 1440
DEVICE_SCALE_FACTOR = 2

WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
DEFAULT_POSTER_PUBLIC_URL = (
    "https://cdn.jsdelivr.net/gh/zly5411/daily-sap-ai-poster@main/latest/poster.png"
)


@dataclass
class XHSSlide:
    """Data descriptor for one 3:4 Xiaohongshu carousel card."""

    kind: str  # "cover" | "item" | "outro"
    filename: str
    cover_title: str = ""
    category: str = ""
    item_order: int = 0
    item: BriefingItem | None = None
    preview_items: list[tuple[str, BriefingItem]] = field(default_factory=list)
    all_items: list[tuple[str, BriefingItem]] = field(default_factory=list)
    closing_question: str = ""


def check_cjk_fonts() -> tuple[bool, list[str]]:
    """Inspect OS CJK font availability to prevent tofu/garbled Chinese rendering."""
    system = platform.system()

    if system == "Darwin":
        logger.info("字体检查 [macOS]: 将优先使用系统内置 PingFang SC / Hiragino Sans GB。")
        return True, ["PingFang SC", "Hiragino Sans GB"]

    if system == "Windows":
        logger.info("字体检查 [Windows]: 将优先使用系统内置 Microsoft YaHei。")
        return True, ["Microsoft YaHei"]

    if shutil.which("fc-list") is None:
        logger.warning(
            "字体检查 [Linux]: 未找到 `fc-list` 命令，无法自动验证中文字体。"
            "若生成海报出现中文方块乱码，请安装 Noto CJK 字体："
            "`sudo apt-get update && sudo apt-get install -y fonts-noto-cjk`"
        )
        return False, []

    try:
        proc = subprocess.run(
            ["fc-list", ":lang=zh", "family"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        families = sorted({line.split(",")[0].strip() for line in proc.stdout.splitlines() if line.strip()})
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("字体检查 [Linux] 执行失败: %s", exc)
        return False, []

    preferred = [
        f
        for f in families
        if any(
            key in f
            for key in ("Noto Sans CJK SC", "Noto Serif CJK SC", "Source Han Sans", "WenQuanYi", "PingFang")
        )
    ]

    if preferred:
        logger.info("字体检查 [Linux]: 检测到可用中文字体 -> %s", ", ".join(preferred[:5]))
        return True, preferred

    if families:
        logger.info("字体检查 [Linux]: 检测到中文字体 -> %s", ", ".join(families[:5]))
        return True, families

    logger.warning(
        "字体检查 [Linux]: 未检测到中文字体！渲染中文海报可能出现方块乱码。\n"
        "请运行以下命令安装推荐字体后重试：\n"
        "  Ubuntu/Debian: sudo apt-get update && sudo apt-get install -y fonts-noto-cjk\n"
        "  CentOS/RHEL:   sudo dnf install -y google-noto-sans-cjk-sc-fonts"
    )
    return False, []


def compute_issue_number(target_date: datetime) -> str:
    """Compute a magazine-style issue string (e.g., NO.029) from POSTER_START_DATE."""
    start_str = os.getenv("POSTER_START_DATE", "2026-12-01").strip()
    try:
        start_date = date.fromisoformat(start_str)
        delta = (target_date.date() - start_date).days + 1
        issue_num = delta if delta >= 1 else target_date.timetuple().tm_yday
    except ValueError:
        issue_num = target_date.timetuple().tm_yday
    return f"NO.{issue_num:03d}"


def order_items_for_editorial(
    briefing: DailyBriefing,
) -> tuple[list[tuple[str, BriefingItem]], list[tuple[str, BriefingItem]], list[tuple[str, BriefingItem]]]:
    """Partition briefing items into (deep_items, quick_items, all_ordered_items)."""
    tagged: list[tuple[str, BriefingItem]] = [
        ("sap", item) for item in briefing.sap_items
    ] + [
        ("ai", item) for item in briefing.ai_items
    ]
    deep_items = [pair for pair in tagged if pair[1].is_deep_dive]
    quick_items = [pair for pair in tagged if not pair[1].is_deep_dive]
    return deep_items, quick_items, deep_items + quick_items


def _extract_closing_question(briefing: DailyBriefing) -> str:
    """Extract a concrete peer-discussion question for the XHS outro slide."""
    for source_text in (briefing.video_outro, briefing.xhs_content):
        if not source_text:
            continue
        for sent in re.split(r"(?<=[。！？!?])\s*|\n+", source_text):
            cleaned = sent.strip()
            if ("？" in cleaned or "?" in cleaned) and len(cleaned) >= 10:
                return cleaned.lstrip("💬 ")
    return "你们团队在 SAP 或企业 AI 落地中，最先准备跑通的是哪一个核心场景？评论区聊聊。"


def render_poster(
    briefing: DailyBriefing,
    *,
    templates_dir: Path,
    output_dir: Path,
    target_date: datetime,
    template_name: str = "poster.html",
) -> tuple[Path, Path]:
    """Render Jinja2 poster HTML and capture a 2x high-resolution PNG via Playwright."""
    check_cjk_fonts()

    output_dir.mkdir(parents=True, exist_ok=True)
    html_path = output_dir / "poster.html"
    png_path = output_dir / "poster.png"

    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = env.get_template(template_name)

    weekday_label = WEEKDAY_CN[target_date.weekday()]
    issue_no = compute_issue_number(target_date)

    rendered_html = template.render(
        briefing=briefing,
        issue_no=issue_no,
        weekday_cn=weekday_label,
        generated_at=target_date.strftime("%Y-%m-%d"),
    )
    html_path.write_text(rendered_html, encoding="utf-8")
    logger.info("海报 HTML 已保存至: %s", html_path)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                viewport={"width": POSTER_WIDTH, "height": POSTER_HEIGHT},
                device_scale_factor=DEVICE_SCALE_FACTOR,
            )
            page = context.new_page()
            page.goto(html_path.resolve().as_uri(), wait_until="networkidle")
            page.evaluate("() => document.fonts.ready")

            overflow_px = page.evaluate(
                """() => {
                    const el = document.querySelector('.poster');
                    if (!el) return 0;
                    return Math.max(0, el.scrollHeight - el.clientHeight);
                }"""
            )
            if overflow_px and overflow_px > 2:
                logger.warning(
                    "检测到海报内容轻微超出固定画布高度 (%dpx)，请检查模板间距或文案字数。",
                    overflow_px,
                )

            page.screenshot(
                path=str(png_path),
                clip={"x": 0, "y": 0, "width": POSTER_WIDTH, "height": POSTER_HEIGHT},
                type="png",
            )
        finally:
            browser.close()

    logger.info(
        "高清海报 PNG 已保存至: %s (%dx%d @ %dx)",
        png_path,
        POSTER_WIDTH * DEVICE_SCALE_FACTOR,
        POSTER_HEIGHT * DEVICE_SCALE_FACTOR,
        DEVICE_SCALE_FACTOR,
    )
    return html_path, png_path


def render_wechat_article(
    briefing: DailyBriefing,
    *,
    templates_dir: Path,
    output_dir: Path,
    target_date: datetime,
    poster_public_url: str | None = None,
    template_name: str = "wechat_article.html",
) -> Path:
    """Render inline-CSS WeChat Official Account HTML with one-click copy preview toolbar.

    Poster image src MUST be a public HTTPS URL (jsDelivr CDN) so pasting into WeChat MP
    automatically transfers and renders the image without broken relative/base64 sources.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    wechat_path = output_dir / "wechat.html"

    resolved_poster_url = (
        (poster_public_url or os.getenv("POSTER_PUBLIC_URL") or "").strip()
    )
    if not resolved_poster_url.startswith("https://"):
        logger.info(
            "未指定公网 HTTPS 海报链接，公众号模板将默认使用仓库 jsDelivr 外链: %s",
            DEFAULT_POSTER_PUBLIC_URL,
        )
        resolved_poster_url = DEFAULT_POSTER_PUBLIC_URL

    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = env.get_template(template_name)

    deep_items, quick_items, all_items = order_items_for_editorial(briefing)
    rendered_html = template.render(
        briefing=briefing,
        deep_items=deep_items,
        quick_items=quick_items,
        all_items=all_items,
        poster_public_url=resolved_poster_url,
        issue_no=compute_issue_number(target_date),
        weekday_cn=WEEKDAY_CN[target_date.weekday()],
    )
    wechat_path.write_text(rendered_html, encoding="utf-8")
    logger.info("公众号一键复制排版页已保存至: %s（海报外链: %s）", wechat_path, resolved_poster_url)
    return wechat_path


def render_xhs_slides(
    briefing: DailyBriefing,
    *,
    templates_dir: Path,
    output_dir: Path,
    target_date: datetime,
    template_name: str = "xhs_slide.html",
) -> tuple[Path, list[Path]]:
    """Render 8 high-DPI (2160x2880 @ 2x) 3:4 Xiaohongshu carousel PNG slides."""
    check_cjk_fonts()

    slides_dir = output_dir / "xhs_slides"
    slides_dir.mkdir(parents=True, exist_ok=True)

    _, _, ordered_items = order_items_for_editorial(briefing)
    cover_title = (
        briefing.xhs_titles[0]
        if briefing.xhs_titles
        else (briefing.xhs_title or briefing.headline)
    )

    slides: list[XHSSlide] = [
        XHSSlide(
            kind="cover",
            filename="01_cover.png",
            cover_title=cover_title,
            preview_items=ordered_items[:3],
        )
    ]

    for idx, (cat, item) in enumerate(ordered_items, start=1):
        slides.append(
            XHSSlide(
                kind="item",
                filename=f"{idx + 1:02d}_item.png",
                category=cat,
                item_order=idx,
                item=item,
            )
        )

    slides.append(
        XHSSlide(
            kind="outro",
            filename=f"{len(slides) + 1:02d}_outro.png",
            all_items=ordered_items,
            closing_question=_extract_closing_question(briefing),
        )
    )

    env = Environment(
        loader=FileSystemLoader(str(templates_dir)),
        autoescape=select_autoescape(["html", "xml"]),
    )
    template = env.get_template(template_name)

    weekday_label = WEEKDAY_CN[target_date.weekday()]
    issue_no = compute_issue_number(target_date)
    total_slides = len(slides)
    rendered_paths: list[Path] = []

    with tempfile.TemporaryDirectory(prefix="xhs_slides_html_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            try:
                context = browser.new_context(
                    viewport={"width": POSTER_WIDTH, "height": POSTER_HEIGHT},
                    device_scale_factor=DEVICE_SCALE_FACTOR,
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
                    html_file = tmp_path / f"xhs_{idx:02d}.html"
                    html_file.write_text(html_str, encoding="utf-8")

                    page.goto(html_file.resolve().as_uri(), wait_until="networkidle")
                    page.evaluate("() => document.fonts.ready")

                    overflow_px = page.evaluate(
                        """() => {
                            const el = document.querySelector('.slide');
                            if (!el) return 0;
                            return Math.max(0, el.scrollHeight - el.clientHeight);
                        }"""
                    )
                    if overflow_px and overflow_px > 2:
                        logger.warning(
                            "小红书卡片 %s 内容超出画布高度 (%dpx)，建议检查文案长度。",
                            slide.filename,
                            overflow_px,
                        )

                    out_png = slides_dir / slide.filename
                    page.screenshot(
                        path=str(out_png),
                        clip={"x": 0, "y": 0, "width": POSTER_WIDTH, "height": POSTER_HEIGHT},
                        type="png",
                    )
                    rendered_paths.append(out_png)
            finally:
                browser.close()

    logger.info(
        "小红书 3:4 多图轮播已生成: %s（共 %d 张，%dx%d @ %dx）",
        slides_dir,
        len(rendered_paths),
        POSTER_WIDTH * DEVICE_SCALE_FACTOR,
        POSTER_HEIGHT * DEVICE_SCALE_FACTOR,
        DEVICE_SCALE_FACTOR,
    )
    return slides_dir, rendered_paths


def package_xhs_slides_zip(slides_dir: Path, zip_path: Path) -> Path:
    """Package all rendered XHS carousel PNGs into a clean downloadable ZIP archive."""
    png_files = sorted(slides_dir.glob("*.png"))
    if not png_files:
        raise RuntimeError(f"目录 {slides_dir} 中未找到小红书轮播 PNG，无法打包 ZIP。")

    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        for png in png_files:
            zf.write(png, arcname=png.name)

    size_mb = zip_path.stat().st_size / (1024 * 1024)
    logger.info("小红书轮播图包已打包: %s（%d 张，%.2f MB）", zip_path, len(png_files), size_mb)
    return zip_path
