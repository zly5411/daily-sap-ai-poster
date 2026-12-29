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
    """Build rich HTML content optimized for WeChat PushPlus viewing."""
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
            f'长按图片保存封面，或<a href="{escaped_poster}" style="color:#0A6ED1;">点击查看 2x 高清原图</a></p>'
        )

    safe_video = _safe_http_url(video_url)
    if safe_video:
        escaped_video = html.escape(safe_video, quote=True)
        parts.append(
            f'<div style="text-align:center;margin:0 0 16px 0;">'
            f'<a href="{escaped_video}" target="_blank" '
            f'style="display:inline-block;background:#0F2038;color:#E7C87E;'
            f'padding:10px 20px;border-radius:6px;text-decoration:none;'
            f'font-size:13px;font-weight:bold;border:1px solid #C89B3C;">'
            f"▶ 下载今日 9:16 深度口播短视频 (MP4)</a></div>"
        )

    parts.append(
        f'<h2 style="color:#0F2038;margin:0 0 12px 0;font-size:18px;">'
        f"{html.escape(briefing.headline)}</h2>"
    )

    def _append_items(section_title: str, accent_color: str, border_color: str, items: list) -> None:
        if not items:
            return
        parts.append(
            f'<h3 style="color:{accent_color};border-bottom:1px solid {border_color};'
            f'padding-bottom:4px;font-size:15px;margin-top:16px;">{section_title}</h3>'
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

            kp_html = ""
            key_points = getattr(item, "key_points", None) or []
            if key_points:
                kp_rows = "".join(
                    f'<li style="margin:2px 0;color:#444;">{html.escape(kp)}</li>'
                    for kp in key_points[:3]
                )
                kp_html = f'<ul style="margin:5px 0 5px 18px;padding:0;font-size:13px;line-height:1.55;">{kp_rows}</ul>'

            impact_text = getattr(item, "impact", "") or ""
            impact_html = ""
            if impact_text:
                impact_html = (
                    f'<div style="font-size:12.5px;color:#0F2038;background:#F5F2EB;'
                    f'border-left:3px solid #C89B3C;padding:5px 9px;margin:6px 0;border-radius:2px;">'
                    f'<b>影响：</b>{html.escape(impact_text)}</div>'
                )

            parts.append(
                f'<div style="margin:12px 0;padding-bottom:10px;border-bottom:1px dashed #ece8de;font-size:14px;line-height:1.6;">'
                f'<b style="color:{accent_color};">[{html.escape(item.tag)}]</b> {title_html}<br/>'
                f'<span style="color:#444;">{html.escape(item.summary)}</span>'
                f"{kp_html}{impact_html}"
                f'<div style="margin-top:4px;font-size:12px;color:#888;">'
                f"来源：{html.escape(item.source)}{link_badge}</div>"
                f"</div>"
            )

    if briefing.sap_items:
        _append_items("01 · SAP × AI 焦点", "#0A6ED1", "#d9e6f5", briefing.sap_items)
        _append_items("02 · 全球 AI 热点速递", "#0F2038", "#dcdcdc", briefing.ai_items)
    else:
        _append_items("01 · 全球 AI 热点速递", "#0F2038", "#dcdcdc", briefing.ai_items)

    parts.append(
        f'<div style="background:#0F2038;color:#fff;padding:12px 14px;border-left:4px solid #C89B3C;'
        f'margin-top:14px;border-radius:4px;font-size:14px;line-height:1.6;">'
        f'<div style="color:#E7C87E;font-weight:bold;font-size:12px;margin-bottom:4px;">每日深度观察</div>'
        f"{html.escape(briefing.daily_insight)}</div>"
    )

    # Ready-to-copy Xiaohongshu caption block (strictly no external links)
    if briefing.xhs_title or briefing.xhs_content:
        xhs_body_html = html.escape(briefing.xhs_content).replace("\n", "<br/>")
        parts.append(
            f'<div style="margin-top:16px;background:#FFF7F7;border:1px solid #F3D1D1;'
            f'border-left:4px solid #FF2442;padding:12px 14px;border-radius:4px;font-size:13px;line-height:1.65;">'
            f'<div style="color:#FF2442;font-weight:bold;font-size:13px;margin-bottom:6px;">'
            f"📕 小红书成品文案（长按复制 · 已去外链防限流）</div>"
            f'<div style="font-weight:bold;color:#141C27;margin-bottom:6px;">'
            f"标题：{html.escape(briefing.xhs_title or briefing.headline)}</div>"
            f'<div style="color:#333;">{xhs_body_html}</div>'
            f"</div>"
        )

    # Explicit readable + copyable URL summary block for deep reading in mobile browser
    all_items = list(briefing.sap_items) + list(briefing.ai_items)
    url_rows: list[str] = []
    for idx, item in enumerate(all_items, start=1):
        safe_link = _safe_http_url(getattr(item, "url", ""))
        if safe_link:
            escaped_link = html.escape(safe_link, quote=True)
            url_rows.append(
                f'<p style="margin:6px 0;font-size:12px;line-height:1.5;word-break:break-all;">'
                f'<b>{idx}. {html.escape(item.title)}</b><br/>'
                f'<a href="{escaped_link}" target="_blank" style="color:#0A6ED1;">{html.escape(safe_link)}</a></p>'
            )

    if url_rows:
        parts.append(
            f'<div style="margin-top:16px;background:#F7F7F7;border:1px solid #E2E2E2;'
            f'padding:12px 14px;border-radius:4px;">'
            f'<div style="font-weight:bold;font-size:13px;color:#0F2038;margin-bottom:6px;">'
            f"🔗 今日新闻原文 URL 汇总（点击或长按复制到浏览器打开）</div>"
            f"{''.join(url_rows)}</div>"
        )

    return "".join(parts)


def _build_markdown(
    briefing: DailyBriefing,
    poster_url: str | None,
    video_url: str | None = None,
) -> str:
    """Build rich Markdown summary for ServerChan or WeCom text cards."""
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
        lines.append(f"[▶ 下载今日 9:16 深度口播短视频 (MP4)]({safe_video})")

    if safe_poster or safe_video:
        lines.append("")

    def _format_item(item) -> list[str]:
        safe_link = _safe_http_url(getattr(item, "url", ""))
        item_lines = []
        if safe_link:
            item_lines.append(f"- **[{item.tag}] [{item.title}]({safe_link})**：{item.summary}（{item.source}）")
        else:
            item_lines.append(f"- **[{item.tag}] {item.title}**：{item.summary}（{item.source}）")
        for kp in (getattr(item, "key_points", None) or [])[:3]:
            item_lines.append(f"  - {kp}")
        impact_text = getattr(item, "impact", "") or ""
        if impact_text:
            item_lines.append(f"  - **影响**：{impact_text}")
        return item_lines

    if briefing.sap_items:
        lines.append("### 01 · SAP × AI 焦点")
        for item in briefing.sap_items:
            lines.extend(_format_item(item))
        lines.append("")
        lines.append("### 02 · 全球 AI 热点速递")
    else:
        lines.append("### 01 · 全球 AI 热点速递")

    for item in briefing.ai_items:
        lines.extend(_format_item(item))

    lines.extend(["", f"### 每日深度观察\n> {briefing.daily_insight}"])

    if briefing.xhs_title or briefing.xhs_content:
        lines.extend(
            [
                "",
                "### 📕 小红书成品文案（可直接复制 · 无外链）",
                f"**标题**：{briefing.xhs_title or briefing.headline}",
                "",
                briefing.xhs_content,
            ]
        )

    all_items = list(briefing.sap_items) + list(briefing.ai_items)
    url_lines = [
        f"{idx}. {item.title}：{_safe_http_url(item.url)}"
        for idx, item in enumerate(all_items, start=1)
        if _safe_http_url(getattr(item, "url", ""))
    ]
    if url_lines:
        lines.extend(["", "### 🔗 今日新闻原文 URL 汇总", *url_lines])

    return "\n".join(lines)


def send_pushplus(
    token: str,
    briefing: DailyBriefing,
    poster_url: str | None = None,
    video_url: str | None = None,
) -> bool:
    """Send daily briefing + poster + video link + XHS copy + raw URLs to WeChat via PushPlus."""
    title = f"SAP×AI深度日报 {briefing.date_str} | {briefing.headline}"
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
