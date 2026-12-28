"""Jinja2 HTML rendering, CJK font verification, and high-DPI Playwright PNG screenshot."""

from __future__ import annotations

import logging
import os
import platform
import shutil
import subprocess
from datetime import date, datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape
from playwright.sync_api import sync_playwright

from src.models import DailyBriefing

logger = logging.getLogger(__name__)

POSTER_WIDTH = 1080
POSTER_HEIGHT = 1440
DEVICE_SCALE_FACTOR = 2

WEEKDAY_CN = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]


def check_cjk_fonts() -> tuple[bool, list[str]]:
    """Inspect OS CJK font availability to prevent tofu/garbled Chinese rendering."""
    system = platform.system()

    if system == "Darwin":
        logger.info("字体检查 [macOS]: 将优先使用系统内置 PingFang SC / Hiragino Sans GB。")
        return True, ["PingFang SC", "Hiragino Sans GB"]

    if system == "Windows":
        logger.info("字体检查 [Windows]: 将优先使用系统内置 Microsoft YaHei。")
        return True, ["Microsoft YaHei"]

    # Linux: inspect fontconfig for installed Simplified Chinese fonts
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
    """Compute a magazine-style issue string (e.g., NO.028) from POSTER_START_DATE."""
    start_str = os.getenv("POSTER_START_DATE", "2026-12-01").strip()
    try:
        start_date = date.fromisoformat(start_str)
        delta = (target_date.date() - start_date).days + 1
        issue_num = delta if delta >= 1 else target_date.timetuple().tm_yday
    except ValueError:
        issue_num = target_date.timetuple().tm_yday
    return f"NO.{issue_num:03d}"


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
