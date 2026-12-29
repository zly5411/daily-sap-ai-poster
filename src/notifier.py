"""Notification senders for Personal WeChat (PushPlus / ServerChan) and WeCom Bot."""

from __future__ import annotations

import base64
import hashlib
import html
import logging
import os
from pathlib import Path

import httpx

from src.models import DailyBriefing

logger = logging.getLogger(__name__)

WECOM_IMAGE_MAX_BYTES = 2 * 1024 * 1024  # 2MB limit for WeCom webhook image payload


def _safe_http_url(url: str | None) -> str | None:
    """Return stripped URL only if it uses http/https scheme."""
    if not url:
        return None
    cleaned = url.strip()
    if cleaned.startswith(("https://", "http://")):
        return cleaned
    return None


def _build_pushplus_html(
    briefing: DailyBriefing,
    poster_url: str | None,
    video_url: str | None = None,
) -> str:
    """Build clean HTML content optimized for WeChat PushPlus viewing."""
    parts: list[str] = []

    safe_poster = _safe_http_url(poster_url)
    if safe_poster:
        escaped_poster = html.escape(safe_poster, quote=True)
        parts.append(
            f'<p style="text-align:center;margin:0 0 12px 0;">'
            f'<a href="{escaped_poster}" target="_blank">'
            f'<img src="{escaped_poster}" alt="SAP x AI 每日海报" '
            f'style="max-width:100%;border-radius:6px;border:1px solid #e2ddd2;" />'
            f"</a></p>"
            f'<p style="text-align:center;font-size:12px;color:#666;margin:0 0 12px 0;">'
            f'长按图片或<a href="{escaped_poster}" style="color:#0A6ED1;">点击查看 2x 高清原图</a></p>'
        )

    safe_video = _safe_http_url(video_url)
    if safe_video:
        escaped_video = html.escape(safe_video, quote=True)
        parts.append(
            f'<div style="text-align:center;margin:0 0 16px 0;">'
            f'<a href="{escaped_video}" target="_blank" '
            f'style="display:inline-block;background:#0F2038;color:#E7C87E;'
            f'padding:9px 18px;border-radius:6px;text-decoration:none;'
            f'font-size:13px;font-weight:bold;border:1px solid #C89B3C;">'
            f"▶ 下载今日 9:16 口播短视频 (MP4)</a></div>"
        )

    parts.append(
        f'<h2 style="color:#0F2038;margin:0 0 12px 0;font-size:18px;">'
        f"{html.escape(briefing.headline)}</h2>"
    )

    def _append_items(section_title: str, accent_color: str, border_color: str, items: list) -> None:
        parts.append(
            f'<h3 style="color:{accent_color};border-bottom:1px solid {border_color};'
            f'padding-bottom:4px;font-size:15px;margin-top:14px;">{section_title}</h3>'
        )
        for item in items:
            safe_link = _safe_http_url(getattr(item, "url", ""))
            title_escaped = html.escape(item.title)
            if safe_link:
                escaped_link = html.escape(safe_link, quote=True)
                title_html = (
                    f'<a href="{escaped_link}" target="_blank" '
                    f'style="color:#141C27;text-decoration:none;border-bottom:1px dashed {accent_color};">'
                    f"<b>{title_escaped}</b></a>"
                )
                link_badge = (
                    f' <a href="{escaped_link}" target="_blank" '
                    f'style="color:{accent_color};text-decoration:none;font-size:12px;font-weight:bold;">'
                    f"查看原文 ↗</a>"
                )
            else:
                title_html = f"<b>{title_escaped}</b>"
                link_badge = ""

            parts.append(
                f'<p style="margin:10px 0;line-height:1.65;font-size:14px;">'
                f'<b style="color:{accent_color};">[{html.escape(item.tag)}]</b> '
                f"{title_html}<br/>"
                f'<span style="color:#444;">{html.escape(item.summary)}</span><br/>'
                f'<span style="color:#888;font-size:12px;">来源：{html.escape(item.source)}</span>'
                f"{link_badge}</p>"
            )

    _append_items("01 · SAP 焦点", "#0A6ED1", "#d9e6f5", briefing.sap_items)
    _append_items("02 · 全球 AI 速递", "#0F2038", "#dcdcdc", briefing.ai_items)

    parts.append(
        f'<div style="background:#0F2038;color:#fff;padding:12px 14px;border-left:4px solid #C89B3C;'
        f'margin-top:14px;border-radius:4px;font-size:14px;line-height:1.6;">'
        f'<div style="color:#E7C87E;font-weight:bold;font-size:12px;margin-bottom:4px;">每日观察</div>'
        f"{html.escape(briefing.daily_insight)}</div>"
    )

    parts.append(
        f'<p style="margin-top:12px;font-size:13px;color:#555;">'
        f"<b>短视频口播开场：</b>{html.escape(briefing.video_hook)}</p>"
    )

    return "".join(parts)


def _build_markdown(
    briefing: DailyBriefing,
    poster_url: str | None,
    video_url: str | None = None,
) -> str:
    """Build concise Markdown summary for ServerChan or WeCom text cards."""
    lines = [
        f"## {briefing.headline}",
        f"> 日期：{briefing.date_str}",
        "",
    ]
    safe_poster = _safe_http_url(poster_url)
    if safe_poster:
        lines.extend([f"![每日高清海报]({safe_poster})", f"[点击保存 2x 高清原图]({safe_poster})"])

    safe_video = _safe_http_url(video_url)
    if safe_video:
        lines.append(f"[▶ 下载今日 9:16 口播短视频 (MP4)]({safe_video})")

    if safe_poster or safe_video:
        lines.append("")

    def _format_item(item) -> str:
        safe_link = _safe_http_url(getattr(item, "url", ""))
        if safe_link:
            return f"- **[{item.tag}] [{item.title}]({safe_link})**：{item.summary}（{item.source} · [原文]({safe_link})）"
        return f"- **[{item.tag}] {item.title}**：{item.summary}（{item.source}）"

    lines.append("### 01 · SAP 焦点")
    for item in briefing.sap_items:
        lines.append(_format_item(item))

    lines.append("")
    lines.append("### 02 · 全球 AI 速递")
    for item in briefing.ai_items:
        lines.append(_format_item(item))

    lines.extend(
        [
            "",
            f"### 每日观察\n> {briefing.daily_insight}",
            "",
            f"**短视频口播开场**：{briefing.video_hook}",
        ]
    )
    return "\n".join(lines)


def send_pushplus(
    token: str,
    briefing: DailyBriefing,
    poster_url: str | None = None,
    video_url: str | None = None,
) -> bool:
    """Send daily briefing + poster preview + video link to Personal WeChat via PushPlus."""
    title = f"SAP×AI日报 {briefing.date_str} | {briefing.headline}"
    payload = {
        "token": token,
        "title": title[:100],
        "content": _build_pushplus_html(briefing, poster_url, video_url),
        "template": "html",
    }
    try:
        resp = httpx.post("https://www.pushplus.plus/send", json=payload, timeout=20.0)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") == 200:
            logger.info("PushPlus 个人微信推送成功！")
            return True
        logger.warning("PushPlus 推送返回异常: %s", data)
        return False
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("PushPlus 推送失败: %s", exc)
        return False


def send_serverchan(
    sendkey: str,
    briefing: DailyBriefing,
    poster_url: str | None = None,
    video_url: str | None = None,
) -> bool:
    """Send daily briefing + poster/video links to Personal WeChat via ServerChan."""
    title = f"SAP×AI日报 {briefing.date_str} | {briefing.headline}"
    url = f"https://sctapi.ftqq.com/{sendkey}.send"
    payload = {
        "title": title[:32],
        "desp": _build_markdown(briefing, poster_url, video_url),
    }
    try:
        resp = httpx.post(url, data=payload, timeout=20.0)
        resp.raise_for_status()
        data = resp.json()
        if data.get("code") == 0:
            logger.info("Server酱 个人微信推送成功！")
            return True
        logger.warning("Server酱 推送返回异常: %s", data)
        return False
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Server酱 推送失败: %s", exc)
        return False


def send_wecom_webhook(
    webhook_url: str,
    briefing: DailyBriefing,
    png_path: Path,
    poster_url: str | None = None,
    video_url: str | None = None,
) -> bool:
    """Send both high-res PNG image (raw upload) and Markdown summary via WeCom Webhook."""
    ok = True
    try:
        md_resp = httpx.post(
            webhook_url,
            json={
                "msgtype": "markdown",
                "markdown": {"content": _build_markdown(briefing, poster_url, video_url)},
            },
            timeout=20.0,
        )
        md_resp.raise_for_status()
        md_data = md_resp.json()
        if md_data.get("errcode") != 0:
            logger.warning("企业微信 Markdown 推送异常: %s", md_data)
            ok = False

        if png_path.exists():
            raw_bytes = png_path.read_bytes()
            if len(raw_bytes) <= WECOM_IMAGE_MAX_BYTES:
                img_payload = {
                    "msgtype": "image",
                    "image": {
                        "base64": base64.b64encode(raw_bytes).decode("ascii"),
                        "md5": hashlib.md5(raw_bytes).hexdigest(),
                    },
                }
                img_resp = httpx.post(webhook_url, json=img_payload, timeout=30.0)
                img_resp.raise_for_status()
                img_data = img_resp.json()
                if img_data.get("errcode") != 0:
                    logger.warning("企业微信图片推送异常: %s", img_data)
                    ok = False
            else:
                logger.warning("海报图片超过企业微信 2MB 限制（%d bytes），跳过原图直发。", len(raw_bytes))

        if ok:
            logger.info("企业微信机器人推送成功（含高清原图）！")
        return ok
    except (httpx.HTTPError, ValueError, OSError) as exc:
        logger.warning("企业微信机器人推送失败: %s", exc)
        return False


def dispatch_notifications(
    briefing: DailyBriefing,
    png_path: Path,
    poster_url: str | None = None,
    video_url: str | None = None,
) -> int:
    """Dispatch notifications to all configured WeChat/WeCom channels.

    Returns the number of channels that succeeded.
    """
    resolved_poster = (poster_url or os.getenv("POSTER_PUBLIC_URL", "")).strip() or None
    resolved_video = (video_url or os.getenv("VIDEO_PUBLIC_URL", "")).strip() or None
    pushplus_token = os.getenv("PUSHPLUS_TOKEN", "").strip()
    serverchan_key = os.getenv("SERVERCHAN_SENDKEY", "").strip()
    wecom_webhook = os.getenv("WECOM_WEBHOOK_URL", "").strip()

    configured = any([pushplus_token, serverchan_key, wecom_webhook])
    if not configured:
        logger.info("未配置微信推送密钥（PUSHPLUS_TOKEN / SERVERCHAN_SENDKEY / WECOM_WEBHOOK_URL），跳过推送。")
        return 0

    sent_count = 0
    if pushplus_token and send_pushplus(pushplus_token, briefing, resolved_poster, resolved_video):
        sent_count += 1
    if serverchan_key and send_serverchan(serverchan_key, briefing, resolved_poster, resolved_video):
        sent_count += 1
    if wecom_webhook and send_wecom_webhook(
        wecom_webhook, briefing, png_path, resolved_poster, resolved_video
    ):
        sent_count += 1

    return sent_count
