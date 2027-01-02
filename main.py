"""CLI entry point for daily-sap-ai-poster.

Usage:
    python main.py --test-tts                            # Quick ~6s TTS pronunciation check
    python main.py --mock --with-video                   # Full mock render: poster + 3-min video + WeChat HTML + XHS 8 slides
    python main.py --no-dedup                            # Fetch live RSS without historical URL deduplication
    python main.py --with-video --with-wechat --with-xhs-slides  # Full multi-platform pipeline
    python main.py --render-wechat-only --poster-url ... # Re-render WeChat HTML with finalized CDN URL
    python main.py --notify-only                         # Send WeChat/WeCom notifications for already generated output
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from src.fetcher import NewsFetcher, fetch_single_article
from src.models import DailyBriefing
from src.notifier import dispatch_notifications
from src.renderer import (
    package_xhs_slides_zip,
    render_poster,
    render_wechat_article,
    render_wechat_cover,
    render_xhs_preview,
    render_xhs_slides,
)
from src.summarizer import (
    audit_briefing_quality,
    get_mock_briefing,
    save_briefing,
    summarize_news,
    summarize_single_article,
)

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config" / "sources.json"
PRONUNCIATION_MAP_PATH = BASE_DIR / "config" / "pronunciation_map.json"
SEEN_URLS_PATH = BASE_DIR / "data" / "seen_urls.json"
TEMPLATES_DIR = BASE_DIR / "templates"
OUTPUT_ROOT = BASE_DIR / "output"
LATEST_DIR = BASE_DIR / "latest"


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(message)s",
        datefmt="%H:%M:%S",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Daily SAP & Global AI Multi-Platform Briefing Generator (Poster / Video / WeChat / XHS)",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="不调用 Gemini API 和 RSS，直接使用内置高质量中文样例渲染测试产物。",
    )
    parser.add_argument(
        "--no-dedup",
        action="store_true",
        help="忽略 data/seen_urls.json 历史去重记录，便于同一天反复测试完整流程。",
    )
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="指定输出日期（格式 YYYY-MM-DD，默认当天）。",
    )
    parser.add_argument(
        "--model",
        type=str,
        default=None,
        help="临时覆盖 GEMINI_MODEL（默认读取 .env 或使用 gemini-helium）。",
    )
    parser.add_argument(
        "--with-video",
        action="store_true",
        help="同步合成 9:16 竖屏口播短视频（output/YYYY-MM-DD/daily_video.mp4）。",
    )
    parser.add_argument(
        "--video-mode",
        type=str,
        choices=["short", "deep"],
        default=None,
        help="短视频时长模式：deep（默认，约 3 分钟深度版）或 short（约 90 秒速览版，共用同一份简报、0 额外 API）。",
    )
    parser.add_argument(
        "--video-optional",
        action="store_true",
        help="短视频合成如遇网络/TTS 异常则仅记录警告并继续主流程，不阻断每日海报与微信推送。",
    )
    parser.add_argument(
        "--with-wechat",
        action="store_true",
        help="同步渲染微信公众号纯内联样式排版页（output/YYYY-MM-DD/wechat.html）。",
    )
    parser.add_argument(
        "--with-xhs-slides",
        action="store_true",
        help="同步渲染小红书 3:4 八图轮播卡片、打包 ZIP 并生成手机端预览页（output/YYYY-MM-DD/xhs.html）。",
    )
    parser.add_argument(
        "--render-wechat-only",
        action="store_true",
        help="仅基于当日已生成的 briefing.json 与指定 --poster-url 重新渲染 wechat.html（配合 --sync-latest 同步至 latest/wechat.html）。",
    )
    parser.add_argument(
        "--render-xhs-preview-only",
        action="store_true",
        help="仅基于当日已生成的 briefing.json 与 --xhs-slides-base-url 重新渲染小红书手机端 8 图预览页（配合 --sync-latest 同步至 latest/xhs.html）。",
    )
    parser.add_argument(
        "--tts-provider",
        type=str,
        choices=["edge", "gemini", "silent"],
        default=None,
        help="配音引擎：edge（默认，免费零额度）、gemini（Gemini 3.8 TTS，走 API 额度）、silent（静音调试）。",
    )
    parser.add_argument(
        "--test-tts",
        action="store_true",
        help="快速试听 TTS 发音替换效果（1 句涵盖 SAP/ABAP/BTP/ERP/Joule/Claude/Etched/Kimi-K3 生成短音频）。",
    )
    parser.add_argument(
        "--test-tts-text",
        type=str,
        default=None,
        help="配合 --test-tts 使用，自定义要试听的中文/中英混排测试台词。",
    )
    parser.add_argument(
        "--test-url",
        type=str,
        default=None,
        help="单篇文章抽取回归测试：抓取指定 URL（优先命中 RSS 全文）并调用 Gemini 按 V2 铁律输出单条 JSON。",
    )
    parser.add_argument(
        "--sync-latest",
        action="store_true",
        help="同步将当日生成的 briefing.json、poster.png、wechat.html 及 xhs.html 复制到 latest/ 目录。",
    )
    parser.add_argument(
        "--skip-notify",
        action="store_true",
        help="跳过微信/企业微信消息推送（适合本地调试或配合 --notify-only 两步推送）。",
    )
    parser.add_argument(
        "--notify-only",
        action="store_true",
        help="仅针对当日已生成的 briefing.json 和 poster.png 触发微信/企业微信推送。",
    )
    parser.add_argument(
        "--poster-url",
        type=str,
        default=None,
        help="指定海报公网图片链接（优先于 POSTER_PUBLIC_URL 环境变量）。",
    )
    parser.add_argument(
        "--video-url",
        type=str,
        default=None,
        help="指定短视频公网下载链接（优先于 VIDEO_PUBLIC_URL 环境变量）。",
    )
    parser.add_argument(
        "--wechat-url",
        type=str,
        default=None,
        help="指定公众号一键复制排版页公网链接（优先于 WECHAT_ARTICLE_URL 环境变量）。",
    )
    parser.add_argument(
        "--wechat-cover-url",
        type=str,
        default=None,
        help="指定公众号 2.35:1 横封面公网链接（优先于 WECHAT_COVER_URL 环境变量）。",
    )
    parser.add_argument(
        "--xhs-preview-url",
        type=str,
        default=None,
        help="指定小红书多图手机预览页公网链接（优先于 XHS_PREVIEW_URL 环境变量）。",
    )
    parser.add_argument(
        "--xhs-slides-base-url",
        type=str,
        default=None,
        help="指定小红书独立 PNG 所在的公网基础路径（例如 GitHub Release 直链目录，用于生成 xhs.html）。",
    )
    parser.add_argument(
        "--xhs-zip-url",
        type=str,
        default=None,
        help="指定小红书多图轮播 ZIP 公网下载链接（优先于 XHS_ZIP_URL 环境变量）。",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出更详细的调试日志。",
    )
    return parser.parse_args()


def resolve_target_date(date_arg: str | None) -> datetime:
    if not date_arg:
        return datetime.now()
    try:
        return datetime.strptime(date_arg, "%Y-%m-%d")
    except ValueError as exc:
        raise SystemExit(f"日期格式无效: '{date_arg}'，请使用 YYYY-MM-DD（例如 2026-12-30）。") from exc


def sync_to_latest(
    briefing_path: Path | None = None,
    png_path: Path | None = None,
    wechat_path: Path | None = None,
    xhs_preview_path: Path | None = None,
    wechat_cover_path: Path | None = None,
) -> None:
    """Copy latest daily artifacts into latest/ for stable CDN and GitHub Pages links."""
    LATEST_DIR.mkdir(parents=True, exist_ok=True)
    if briefing_path and briefing_path.exists():
        shutil.copy2(briefing_path, LATEST_DIR / "briefing.json")
    if png_path and png_path.exists():
        shutil.copy2(png_path, LATEST_DIR / "poster.png")
    if wechat_cover_path and wechat_cover_path.exists():
        shutil.copy2(wechat_cover_path, LATEST_DIR / "wechat_cover.png")
    if wechat_path and wechat_path.exists():
        shutil.copy2(wechat_path, LATEST_DIR / "wechat.html")
    if xhs_preview_path and xhs_preview_path.exists():
        shutil.copy2(xhs_preview_path, LATEST_DIR / "xhs.html")


def main() -> int:
    load_dotenv(BASE_DIR / ".env")
    args = parse_args()
    setup_logging(verbose=args.verbose)
    logger = logging.getLogger("main")

    if args.test_tts:
        from src.video_generator import run_tts_pronunciation_test

        logger.info("运行模式: --test-tts（快速试听 TTS 发音替换效果）")
        out_audio, orig_text, mapped_text, dur_sec = run_tts_pronunciation_test(
            output_path=OUTPUT_ROOT / "tts_test.mp3",
            text=args.test_tts_text,
            tts_provider=args.tts_provider,
            pronunciation_map_path=PRONUNCIATION_MAP_PATH,
        )
        print("\n=== TTS 发音试听测试 ===")
        print(f"字幕原文 : {orig_text}")
        print(f"TTS 读音 : {mapped_text}")
        print(f"音频文件 : {out_audio}")
        if dur_sec is not None:
            print(f"音频时长 : {dur_sec:.2f}s")
        return 0

    target_date = resolve_target_date(args.date)
    date_folder = target_date.strftime("%Y-%m-%d")
    output_dir = OUTPUT_ROOT / date_folder

    if args.test_url:
        logger.info("运行模式: --test-url（单篇文章 V2 精度抽取回归测试）")
        article = fetch_single_article(args.test_url, sources_path=CONFIG_PATH)
        print("\n=== 抓取原文信息 ===")
        print(f"标题     : {article.title}")
        print(f"来源     : {article.source}")
        print(f"清洗长度 : {len(article.summary)} 字符")
        print(f"链接     : {article.url}")
        item = summarize_single_article(
            article,
            target_date=target_date,
            model=args.model,
            is_deep_dive=True,
        )
        print("\n=== V2 单篇抽取 JSON 结果 ===")
        print(json.dumps(item.model_dump(mode="json"), ensure_ascii=False, indent=2))
        return 0

    if args.render_wechat_only:
        briefing_path = output_dir / "briefing.json"
        if not briefing_path.exists():
            logger.error("未找到简报文件: %s，无法执行 --render-wechat-only。", briefing_path)
            return 1
        briefing = DailyBriefing.model_validate_json(briefing_path.read_text(encoding="utf-8"))
        wechat_path = render_wechat_article(
            briefing,
            templates_dir=TEMPLATES_DIR,
            output_dir=output_dir,
            target_date=target_date,
            poster_public_url=args.poster_url,
            wechat_cover_url=args.wechat_cover_url,
        )
        if args.sync_latest:
            sync_to_latest(wechat_path=wechat_path)
            logger.info("已同步最新公众号排版页至: %s", LATEST_DIR / "wechat.html")
        return 0

    if args.render_xhs_preview_only:
        briefing_path = output_dir / "briefing.json"
        if not briefing_path.exists():
            logger.error("未找到简报文件: %s，无法执行 --render-xhs-preview-only。", briefing_path)
            return 1
        briefing = DailyBriefing.model_validate_json(briefing_path.read_text(encoding="utf-8"))
        xhs_preview_path = render_xhs_preview(
            briefing,
            templates_dir=TEMPLATES_DIR,
            output_dir=output_dir,
            target_date=target_date,
            slides_base_url=args.xhs_slides_base_url,
            xhs_zip_url=args.xhs_zip_url,
        )
        if args.sync_latest:
            sync_to_latest(xhs_preview_path=xhs_preview_path)
            logger.info("已同步最新小红书手机预览页至: %s", LATEST_DIR / "xhs.html")
        return 0

    if args.notify_only:
        briefing_path = output_dir / "briefing.json"
        png_path = output_dir / "poster.png"
        if not briefing_path.exists():
            logger.error("未找到简报文件: %s，无法执行 --notify-only。", briefing_path)
            return 1
        briefing = DailyBriefing.model_validate_json(briefing_path.read_text(encoding="utf-8"))
        sent = dispatch_notifications(
            briefing,
            png_path,
            poster_url=args.poster_url,
            video_url=args.video_url,
            wechat_url=args.wechat_url,
            xhs_preview_url=args.xhs_preview_url,
            xhs_zip_url=args.xhs_zip_url,
        )
        logger.info("通知阶段完成，成功推送渠道数: %d", sent)
        return 0

    if args.mock:
        logger.info("运行模式: --mock（跳过 RSS 抓取与 Gemini API 调用）")
        briefing = get_mock_briefing(target_date)
        audit_briefing_quality(briefing)
    else:
        logger.info(
            "运行模式: 完整流程（三层防重: %s）",
            "已关闭 --no-dedup" if args.no_dedup else "已开启",
        )
        fetcher = NewsFetcher(
            sources_path=CONFIG_PATH,
            seen_urls_path=SEEN_URLS_PATH,
        )
        candidates = fetcher.fetch_candidates(no_dedup=args.no_dedup)
        all_candidates = candidates["sap"] + candidates["ai"]
        if not all_candidates:
            logger.error("三层防重后今日无可用全新资讯（严禁拿旧闻凑数），本次流程提前安全结束。")
            return 1

        recent_published = [] if args.no_dedup else fetcher.get_recent_published(days=14)
        briefing = summarize_news(
            candidates,
            target_date=target_date,
            model=args.model,
            recent_published=recent_published,
        )

        if not args.no_dedup:
            final_items = list(briefing.sap_items) + list(briefing.ai_items)
            fetcher.mark_published_briefing(
                final_items,
                candidates=all_candidates,
                target_date=target_date,
            )

    briefing_path = save_briefing(briefing, output_dir)
    html_path, png_path = render_poster(
        briefing,
        templates_dir=TEMPLATES_DIR,
        output_dir=output_dir,
        target_date=target_date,
    )
    wechat_cover_path = render_wechat_cover(
        briefing,
        templates_dir=TEMPLATES_DIR,
        output_dir=output_dir,
        target_date=target_date,
    )

    wechat_path: Path | None = None
    if args.with_wechat or args.mock:
        wechat_path = render_wechat_article(
            briefing,
            templates_dir=TEMPLATES_DIR,
            output_dir=output_dir,
            target_date=target_date,
            poster_public_url=args.poster_url,
            wechat_cover_url=args.wechat_cover_url,
        )

    xhs_slides_dir: Path | None = None
    xhs_zip_path: Path | None = None
    xhs_preview_path: Path | None = None
    if args.with_xhs_slides or args.mock:
        xhs_slides_dir, _ = render_xhs_slides(
            briefing,
            templates_dir=TEMPLATES_DIR,
            output_dir=output_dir,
            target_date=target_date,
        )
        xhs_zip_path = package_xhs_slides_zip(
            xhs_slides_dir,
            output_dir / f"xhs-slides-{date_folder}.zip",
        )
        xhs_preview_path = render_xhs_preview(
            briefing,
            templates_dir=TEMPLATES_DIR,
            output_dir=output_dir,
            target_date=target_date,
            slides_base_url=args.xhs_slides_base_url,
            xhs_zip_url=args.xhs_zip_url,
        )

    video_path: Path | None = None
    if args.with_video:
        from src.video_generator import generate_video

        try:
            video_path, _ = generate_video(
                briefing,
                templates_dir=TEMPLATES_DIR,
                output_dir=output_dir,
                target_date=target_date,
                tts_provider=args.tts_provider,
                video_mode=args.video_mode,
                pronunciation_map_path=PRONUNCIATION_MAP_PATH,
            )
        except Exception as exc:  # noqa: BLE001
            if args.video_optional:
                logger.warning("短视频合成失败（已启用 --video-optional，跳过视频继续推送海报）: %s", exc)
            else:
                raise

    if args.sync_latest:
        sync_to_latest(
            briefing_path=briefing_path,
            png_path=png_path,
            wechat_path=wechat_path,
            xhs_preview_path=xhs_preview_path,
            wechat_cover_path=wechat_cover_path,
        )
        logger.info("已同步最新产物至: %s", LATEST_DIR)

    if not args.skip_notify and not args.mock:
        dispatch_notifications(
            briefing,
            png_path,
            poster_url=args.poster_url,
            video_url=args.video_url,
            wechat_url=args.wechat_url,
            xhs_preview_url=args.xhs_preview_url,
            xhs_zip_url=args.xhs_zip_url,
        )

    logger.info("全部完成！")
    print("\n=== 生成产物 ===")
    print(f"JSON 简报  : {briefing_path}")
    print(f"海报 HTML  : {html_path}")
    print(f"高清海报   : {png_path}")
    print(f"公众号封面 : {wechat_cover_path}")
    if wechat_path:
        print(f"公众号排版 : {wechat_path}")
    if xhs_slides_dir:
        print(f"小红书多图 : {xhs_slides_dir}")
    if xhs_preview_path:
        print(f"小红书预览 : {xhs_preview_path}")
    if xhs_zip_path:
        print(f"小红书ZIP  : {xhs_zip_path}")
    if video_path:
        print(f"口播视频   : {video_path}")
    print(f"口播开场   : {briefing.video_hook}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
