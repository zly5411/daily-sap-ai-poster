"""CLI entry point for daily-sap-ai-poster.

Usage:
    python main.py --mock                 # Render mock poster (no API cost)
    python main.py --mock --with-video    # Render mock poster + 9:16 vertical short video (edge-tts)
    python main.py --no-dedup             # Fetch live RSS without historical URL deduplication
    python main.py --with-video           # Full pipeline: fetch -> Gemini -> poster -> video -> notify
    python main.py --notify-only          # Send WeChat/WeCom notifications for already generated output
"""

from __future__ import annotations

import argparse
import logging
import shutil
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

from src.fetcher import NewsFetcher
from src.models import DailyBriefing
from src.notifier import dispatch_notifications
from src.renderer import render_poster
from src.summarizer import get_mock_briefing, save_briefing, summarize_news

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
        description="Daily SAP & Global AI Chinese News Poster & Short-Video Generator",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="不调用 Gemini API 和 RSS，直接使用内置高质量中文样例渲染测试海报（和可选短视频）。",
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
        "--video-optional",
        action="store_true",
        help="短视频合成如遇网络/TTS 异常则仅记录警告并继续主流程，不阻断每日海报与微信推送。",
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
        help="快速试听 TTS 发音替换效果（1 句涵盖 SAP/ABAP/BTP/ERP/Joule/Claude/Etched/Kimi-K3 生成约 5 秒 MP3）。",
    )
    parser.add_argument(
        "--test-tts-text",
        type=str,
        default=None,
        help="配合 --test-tts 使用，自定义要试听的中文/中英混排测试台词。",
    )
    parser.add_argument(
        "--sync-latest",
        action="store_true",
        help="同步将当日生成的 briefing.json 与 poster.png 复制到 latest/ 目录（供 GitHub Actions / CDN 展示）。",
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
        raise SystemExit(f"日期格式无效: '{date_arg}'，请使用 YYYY-MM-DD（例如 2026-12-28）。") from exc


def sync_to_latest(briefing_path: Path, png_path: Path) -> None:
    """Copy latest daily poster artifacts into latest/ for stable CDN/GitHub preview links."""
    LATEST_DIR.mkdir(parents=True, exist_ok=True)
    shutil.copy2(briefing_path, LATEST_DIR / "briefing.json")
    shutil.copy2(png_path, LATEST_DIR / "poster.png")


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
        )
        logger.info("通知阶段完成，成功推送渠道数: %d", sent)
        return 0

    if args.mock:
        logger.info("运行模式: --mock（跳过 RSS 抓取与 Gemini API 调用）")
        briefing = get_mock_briefing(target_date)
    else:
        logger.info(
            "运行模式: 完整流程（去重: %s）",
            "已关闭 --no-dedup" if args.no_dedup else "已开启",
        )
        fetcher = NewsFetcher(
            sources_path=CONFIG_PATH,
            seen_urls_path=SEEN_URLS_PATH,
        )
        candidates = fetcher.fetch_candidates(no_dedup=args.no_dedup)
        all_candidates = candidates["sap"] + candidates["ai"]
        if not all_candidates:
            logger.error("未抓取到任何可用资讯，请检查网络连接或 config/sources.json 配置。")
            return 1

        briefing = summarize_news(
            candidates,
            target_date=target_date,
            model=args.model,
        )

        if not args.no_dedup:
            fetcher.mark_processed(all_candidates)
            logger.info("已将 %d 条候选 URL 写入去重记录: %s", len(all_candidates), SEEN_URLS_PATH)

    briefing_path = save_briefing(briefing, output_dir)
    html_path, png_path = render_poster(
        briefing,
        templates_dir=TEMPLATES_DIR,
        output_dir=output_dir,
        target_date=target_date,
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
                pronunciation_map_path=PRONUNCIATION_MAP_PATH,
            )
        except Exception as exc:  # noqa: BLE001
            if args.video_optional:
                logger.warning("短视频合成失败（已启用 --video-optional，跳过视频继续推送海报）: %s", exc)
            else:
                raise

    if args.sync_latest:
        sync_to_latest(briefing_path, png_path)
        logger.info("已同步最新海报产物至: %s", LATEST_DIR)

    if not args.skip_notify and not args.mock:
        dispatch_notifications(
            briefing,
            png_path,
            poster_url=args.poster_url,
            video_url=args.video_url,
        )

    logger.info("全部完成！")
    print("\n=== 生成产物 ===")
    print(f"JSON 简报: {briefing_path}")
    print(f"HTML 模板: {html_path}")
    print(f"高清海报 : {png_path}")
    if video_path:
        print(f"口播视频 : {video_path}")
    print(f"口播开场 : {briefing.video_hook}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
