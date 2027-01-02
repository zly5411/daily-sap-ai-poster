"""Pydantic data models for news fetching, 3-min structured briefing, and multi-platform copy."""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field


class NewsArticle(BaseModel):
    """Normalized news article fetched from RSS, Hacker News, or external search providers."""

    title: str
    url: str
    source: str
    category: Literal["sap", "ai"]
    summary: str = ""
    published_at: Optional[datetime] = None
    corroborated_by: list[str] = Field(default_factory=list)
    signal_score: int = 0
    community_points: int = 0


class BriefingItem(BaseModel):
    """Single curated news item displayed on poster, XHS slides, WeChat article, and 9:16 video."""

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
        description="该条资讯最吸睛的 1 个短数字或强冲击核心词（2~8字符，如 90%、153次、成本砍半、60%+、数天迁移），优先提取原文真实量化指标。",
    )
    is_deep_dive: bool = Field(
        default=False,
        description="是否为今日重点深挖条目（全篇 6 条中恰好选 2 条含硬数字、架构演进、降本突破、安全事件或大企实战的最硬核新闻设为 True，其余 4 条设为 False）。",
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
        description="供短视频卡片、小红书轮播与公众号拆解展示的 2~3 条核心看点/技术细节，每条 14~28 字，必须提炼原文里的具体机制、版本、动作或数据。",
    )
    impact: str = Field(
        default="",
        description="一句话讲透业务边界、代价、风险或对企业架构的真实影响（24~44字），拒绝空洞公关话术。",
    )
    actionable_takeaway: str = Field(
        default="",
        description="给 SAP/IT 一线从业者的一句话实操启示（20~42字）：明确告诉同行该学什么、查什么、测什么或避什么坑。",
    )
    article_body: str = Field(
        default="",
        description="供微信公众号正文阅读的书面杂志风背景与事实简述（深挖条目 80~120 字，快讯条目 50~80 字）：严禁出现“先看/再看/第一条/最后看条”等视频口播词，且不要在末尾提前复读下方的 key_points 和 actionable_takeaway。",
    )
    spoken_script: str = Field(
        default="",
        description="供 3 分钟短视频朗读的自然大白话深度口播词：is_deep_dive=True 的 Top 2 条严格控制在 150~175 字/条；其余快讯严格控制在 85~105 字/条。",
    )


class DailyBriefing(BaseModel):
    """Structured Chinese daily briefing rendered to poster, 3-min video, WeChat, Channels, and XHS."""

    date_str: str = Field(
        ...,
        description="日期字符串，格式为 YYYY.MM.DD（例如 2026.12.30）。",
    )
    headline: str = Field(
        ...,
        description="当日主标题，严格控制在 12~14 字简体中文（防封面单字折行），专业克制、概括当日 SAP 与 AI 核心主线。",
    )
    sap_items: list[BriefingItem] = Field(
        ...,
        min_length=0,
        max_length=4,
        description="严格聚焦“SAP 与 AI 结合”主题（如 Joule、SAP BTP AI Core、Business AI、S/4HANA AI Agent 等）的精选动态（0~4条，宁缺毋滥，不要用与 AI 无关的常规 SAP 新闻或近期已报道旧闻凑数）。",
    )
    ai_items: list[BriefingItem] = Field(
        ...,
        min_length=1,
        max_length=6,
        description="精选全球前沿 AI 热点动态（1~6条），用于配合 sap_items 使当日总条目数达到 6 条；若排重后高质量新源不足 6 条，宁缺毋滥（允许 4~5 条），严禁拿旧闻凑数。",
    )
    daily_insight: str = Field(
        ...,
        description="供海报底部展示的一句 55 字以内深度观察，串联全球 AI 技术趋势与企业级落地视角。",
    )
    video_hook: str = Field(
        ...,
        description="供 3 分钟短视频开场直接切入的 55~70 字高密度开场白：严禁播音腔，前 15 字抛反差数据/翻车点/痛点，并点明今天最值得听的两条硬核深挖干货。",
    )
    mid_rehook: str = Field(
        default="",
        description="中段防划走过门词（严格 20~30 字），放在第 2 条深挖与第 3 条快讯之间，抛一个小悬念拉高下半场留存。",
    )
    video_outro: str = Field(
        default="",
        description="供短视频结尾“每日观察”页朗读的 65~80 字深度收尾口播，串联今日 1 条底层主线，并抛出 1 个能引发 SAP/IT 同行评论的具体问题。",
    )
    xhs_title: str = Field(
        default="",
        description="小红书主推标题（严格 20 字以内，向下兼容字段，默认与 xhs_titles 第一条保持一致）。",
    )
    xhs_titles: list[str] = Field(
        default_factory=list,
        description="固定生成 3 个严格 ≤20 字的小红书备选标题，统一采用“反差事实/具体数字 + 利益/风险绑定”公式，禁止震惊/炸裂等廉价词、不含外链。",
    )
    xhs_content: str = Field(
        default="",
        description="可直接复制发布的小红书正文（180~320字）：包含简短开场、分点梳理今日重点、一句具体同行互动提问及 5~6 个中文话题标签。严禁包含任何 http/https 网址外链！",
    )
    channels_caption: str = Field(
        default="",
        description="视频号短导语（60~100字）：精炼抛出当日反差看点，自然引导观众点击下方公众号卡片或主页查看完整深度图文与参考信源，附 3~5 个话题标签，不含外链。",
    )
    wechat_title: str = Field(
        default="",
        description="微信公众号推送主标题（18~28字），兼具专业深度与打开率，突出 SAP 与前沿 AI 落地冲突或关键变化。",
    )
    wechat_summary: str = Field(
        default="",
        description="微信公众号摘要及正文“今日核心提炼”（45~75字），用 1~2 句话提纲挈领概括今日 6 条动态的共同信号。",
    )
