"""Pydantic data models for news fetching, structured briefing, short video, and multi-platform copy."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


class NewsArticle(BaseModel):
    """Normalized news article fetched from RSS or external search providers."""

    title: str
    url: str
    source: str
    category: Literal["sap", "ai"]
    summary: str = ""
    published_at: Optional[datetime] = None


class BriefingItem(BaseModel):
    """Single curated news item displayed on the daily poster, XHS slides, and 9:16 video."""

    tag: str = Field(
        ...,
        description="简短主题标签（如 Joule、SAP BTP、Business AI、AI Agent、LLM、模型安全），保留英文专有名词。",
    )
    title: str = Field(
        ...,
        description="简体中文精炼标题，18字以内，信息密度高、不标题党。",
    )
    metric_highlight: str = Field(
        default="",
        description="该条资讯最吸睛的 1 个短数字或强冲击核心词（2~8字符，如 90%、153次、成本砍半、60%+、3天迁移），优先提取原文真实量化指标。",
    )
    summary: str = Field(
        ...,
        description="供 3:4 海报展示的简体中文精炼摘要，45字以内，讲清核心变化或影响。",
    )
    source: str = Field(
        ...,
        description="原始信息来源名称，例如 SAP News Center、TechCrunch AI。",
    )
    url: str = Field(
        default="",
        description="该条资讯对应的原始新闻完整 URL，必须原样复制自输入候选资讯的链接字段，严禁编造或改写。",
    )
    key_points: list[str] = Field(
        default_factory=list,
        description="供 9:16 短视频分镜卡片展示的 2~3 条核心看点/技术细节，每条 14~26 字，提炼原文里的具体动作、能力或数据。",
    )
    impact: str = Field(
        default="",
        description="供短视频卡片高亮展示的一句话深度点评（24~42字），讲透对企业、SAP 顾问或 AI 落地的实际影响。",
    )
    spoken_script: str = Field(
        default="",
        description="供短视频主播朗读的精炼口语化简体中文深度解说词（严格控制在 55~75 字），按“核心变化 → 关键细节/数据 → 对企业的影响”直奔主题、高信息密度、利于完播。",
    )


class DailyBriefing(BaseModel):
    """Structured Chinese daily briefing rendered to poster, short video, WeChat, Channels, and XHS."""

    date_str: str = Field(
        ...,
        description="日期字符串，格式为 YYYY.MM.DD（例如 2026.12.29）。",
    )
    headline: str = Field(
        ...,
        description="当日主标题，12~18字简体中文，专业克制、概括当日 SAP 与 AI 核心主线。",
    )
    sap_items: list[BriefingItem] = Field(
        ...,
        min_length=0,
        max_length=4,
        description="严格聚焦“SAP 与 AI 结合”主题（如 Joule、SAP BTP AI Core、Business AI、S/4HANA AI Agent 等）的精选动态（0~4条，宁缺毋滥，不要用与 AI 无关的常规 SAP 新闻凑数）。",
    )
    ai_items: list[BriefingItem] = Field(
        ...,
        min_length=2,
        max_length=6,
        description="精选全球前沿 AI 热点动态（2~6条），用于配合 sap_items 使当日总条目数恰好为 6 条（若当日 SAP×AI 话题较少，则用全球 AI 重磅热点自动补足至总共 6 条）。",
    )
    daily_insight: str = Field(
        ...,
        description="供海报底部展示的一句 55 字以内深度观察，串联全球 AI 技术趋势与企业级落地视角。",
    )
    video_hook: str = Field(
        ...,
        description="供短视频开场直接切入的 25~42 字爆点开场白：严禁出现“欢迎收看/X月X日日报/大家好”等播音腔，前 15 字必须抛出反差数据、核心冲突或一线真实痛点！",
    )
    video_outro: str = Field(
        default="",
        description="供短视频结尾“每日观察”页朗读的 45~65 字深度收尾口播，串起当日企业 AI 趋势主线，并自然引导关注与评论。",
    )
    xhs_title: str = Field(
        default="",
        description="小红书主推标题（严格 20 字以内，向下兼容字段，默认与 xhs_titles 第一条保持一致）。",
    )
    xhs_titles: list[str] = Field(
        default_factory=list,
        description="固定生成 3 个严格 ≤20 字的小红书备选标题，聚焦反差数据或企业数字化/SAP 从业者痛点，不低俗标题党、不含外链。",
    )
    xhs_content: str = Field(
        default="",
        description="可直接复制发布的小红书正文（180~320字）：包含简短开场、分点梳理今日重点、一句互动提问及 5~6 个中文话题标签（如 #SAP #BusinessAI #AI前沿 #企业数字化 #大模型落地）。严禁包含任何 http/https 网址外链！",
    )
    channels_caption: str = Field(
        default="",
        description="视频号短导语（60~100字）：精炼抛出当日看点，自然引导观众点击下方公众号卡片或主页查看完整图文与参考信源，附 3~5 个话题标签，不含外链。",
    )
    wechat_title: str = Field(
        default="",
        description="微信公众号推送主标题（18~28字），兼具专业深度与打开率，突出 SAP 与前沿 AI 落地冲突或关键变化。",
    )
    wechat_summary: str = Field(
        default="",
        description="微信公众号摘要及正文“今日核心提炼”（45~75字），用 1~2 句话提纲挈领概括今日 6 条动态的共同信号。",
    )
