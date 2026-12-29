"""Gemini API summarization with strict Pydantic Structured Outputs and mock data support."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Literal

from google import genai

from src.models import BriefingItem, DailyBriefing, NewsArticle

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-helium"
DEPRECATED_MODEL_PREFIXES = ("gemini-2.5-", "gemini-2.0-", "gemini-1.5-")

SYSTEM_INSTRUCTION = """你是一位资深的企业级数字化与全球 AI 科技总编，专注于 SAP 生态（SAP BTP、S/4HANA、Joule、RISE with SAP、Datasphere、Clean Core）以及全球前沿人工智能产业动态。

你的任务是从提供的候选资讯中，筛选出当天最具信息增量和行业价值的条目，提炼并输出一份面向企业 CIO、SAP 顾问与科技从业者的简体中文每日简报。

严格遵循以下编辑规范：
1. 语言要求：全部使用专业、克制、凝练的简体中文；技术与产品专有名词保留英文原文（例如 SAP BTP、S/4HANA、Joule、Clean Core、LLM、AI Agent、RAG、GPU 等）。
2. 主标题（headline）：12~18 字，信息密度高，概括当日核心脉络，杜绝震惊体或空洞标题党。
3. SAP 焦点（sap_items）：严格精选 2~3 条最具价值的 SAP 动态。每条包含：
   - tag：2~10 字符短标签（如 BTP、Joule、S/4HANA、Datasphere、Clean Core、生态合作）
   - title：18 字以内精炼中文标题
   - summary：45 字以内，直接讲清“发生了什么变化 + 对企业/开发者的核心影响”
   - source：原始信息来源名称
   - url：必须原样复制对应候选资讯提供的“链接”完整 URL（严禁编造、截断或修改）
   - spoken_script：一句 28~42 字自然流畅的中文主播口播台词（供短视频配音使用，读起来顺口、有节奏感）
4. 全球 AI 速递（ai_items）：严格精选 3 条最具影响力的全球 AI 动态，结构与字数要求同上（同样必须原样保留每条的 url 链接并填写 spoken_script）。
5. 每日观察（daily_insight）：一句 50 字以内的深度点评，尽量把全球 AI 技术趋势与企业级落地视角（如 ERP、流程自动化、数据治理）串联起来。
6. 短视频口播开场（video_hook）：一句 30 字以内自然流畅、有节奏感的口播开场白，用于后续短视频自动合成。
7. 事实约束：严格基于输入候选资讯提炼，不编造未出现的数据、日期或产品发布；若某条候选资讯信息重复，请合并或选择信源更权威的一条。
"""


def _format_articles_for_prompt(
    label: str,
    articles: list[NewsArticle],
) -> str:
    if not articles:
        return f"### {label}\n（当日暂无新抓取条目）\n"

    lines = [f"### {label}（共 {len(articles)} 条候选）"]
    for idx, article in enumerate(articles, start=1):
        pub_str = article.published_at.strftime("%Y-%m-%d %H:%M UTC") if article.published_at else "未知时间"
        lines.append(
            f"{idx}. [{article.source} | {pub_str}] {article.title}\n"
            f"   摘要: {article.summary or '无详细摘要'}\n"
            f"   链接: {article.url}"
        )
    return "\n".join(lines)


def resolve_gemini_model(model_override: str | None = None) -> str:
    """Resolve Gemini model name, defaulting to gemini-helium and warning on deprecated models."""
    model = (model_override or os.getenv("GEMINI_MODEL") or DEFAULT_GEMINI_MODEL).strip()
    if any(model.startswith(prefix) for prefix in DEPRECATED_MODEL_PREFIXES):
        logger.warning(
            "检测到旧版已废弃模型 '%s'，已自动切换为官方推荐默认模型 '%s'。",
            model,
            DEFAULT_GEMINI_MODEL,
        )
        return DEFAULT_GEMINI_MODEL
    return model


def summarize_news(
    candidates: dict[Literal["sap", "ai"], list[NewsArticle]],
    *,
    target_date: datetime,
    model: str | None = None,
) -> DailyBriefing:
    """Call Gemini Interactions API with Pydantic JSON Schema to generate DailyBriefing."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "未检测到 GEMINI_API_KEY 环境变量。请在项目根目录创建 .env 并填入有效的 API Key，"
            "或先使用 `python main.py --mock` 测试海报排版。"
        )

    model_name = resolve_gemini_model(model)
    date_dot = target_date.strftime("%Y.%m.%d")

    user_prompt = (
        f"请基于以下候选资讯，生成日期为 `{date_dot}` 的《SAP × 全球 AI 每日简报》。\n"
        f"请确保 `date_str` 严格填写为 `{date_dot}`，并严格遵守各项字数限制与 JSON Schema。\n\n"
        f"{_format_articles_for_prompt('SAP 侧候选资讯', candidates.get('sap', []))}\n\n"
        f"{_format_articles_for_prompt('全球 AI 侧候选资讯', candidates.get('ai', []))}\n"
    )

    logger.info("正在调用 Gemini API（模型: %s）提炼结构化中文简报...", model_name)
    client = genai.Client(api_key=api_key)
    interaction = client.interactions.create(
        model=model_name,
        system_instruction=SYSTEM_INSTRUCTION,
        input=user_prompt,
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": DailyBriefing.model_json_schema(),
        },
        store=False,
    )

    raw_json = interaction.output_text
    if not raw_json:
        raise RuntimeError("Gemini API 未返回有效的文本内容，请检查模型配额或请求日志。")

    briefing = DailyBriefing.model_validate_json(raw_json)
    # Normalize date_str to match the requested run date
    briefing.date_str = date_dot
    return briefing


def save_briefing(briefing: DailyBriefing, output_dir: Path) -> Path:
    """Persist structured briefing JSON to output/YYYY-MM-DD/briefing.json."""
    output_dir.mkdir(parents=True, exist_ok=True)
    briefing_path = output_dir / "briefing.json"
    briefing_path.write_text(
        json.dumps(briefing.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    logger.info("结构化简报已保存至: %s", briefing_path)
    return briefing_path


def get_mock_briefing(target_date: datetime) -> DailyBriefing:
    """Return high-quality Chinese editorial sample data for `--mock` layout testing."""
    date_dot = target_date.strftime("%Y.%m.%d")
    return DailyBriefing(
        date_str=date_dot,
        headline="Joule 多智能体协同升级，企业 AI 步入执行时代",
        sap_items=[
            BriefingItem(
                tag="Joule",
                title="SAP Joule 扩展跨模块多智能体编排能力",
                summary="新增财务对账与供应链异常处置 Agent，可在 S/4HANA 与第三方系统间自动完成审批闭环。",
                source="SAP News Center",
                url="https://news.sap.com/",
                spoken_script="先看 SAP 动态。Joule 正在向跨模块多智能体协同升级，新增财务对账和供应链异常处理能力，能跨系统自动跑通审批闭环。",
            ),
            BriefingItem(
                tag="SAP BTP",
                title="SAP BTP AI Core 强化模型治理与成本观测",
                summary="推出统一提示词版本审计与 Token 预算配额控制，帮助企业合规接入多家主流 LLM。",
                source="SAP Community",
                url="https://community.sap.com/",
                spoken_script="第二条来自 SAP BTP。AI Core 强化了提示词审计与 Token 预算控制，让企业在接入多家大模型时更合规、也更省钱。",
            ),
            BriefingItem(
                tag="Clean Core",
                title="S/4HANA Cloud 发布自动化代码迁移评估工具",
                summary="利用代码大模型识别传统 ABAP 客制化依赖，缩短 RISE with SAP 升级评估周期。",
                source="SAP Developers",
                url="https://developers.sap.com/",
                spoken_script="在 Clean Core 方向，S/4HANA Cloud 推出了代码大模型评估工具，自动梳理老旧 ABAP 客制化，显著加快升级节奏。",
            ),
        ],
        ai_items=[
            BriefingItem(
                tag="AI Agent",
                title="主流大模型厂商加速推进长程自主任务协议",
                summary="多步骤工具调用与沙箱执行趋于标准化，企业复杂工作流的端到端自动化门槛显著降低。",
                source="TechCrunch AI",
                url="https://techcrunch.com/category/artificial-intelligence/",
                spoken_script="再看全球 AI 速递。主流大模型厂商正加速统一长程自主任务协议，复杂企业流程的端到端自动化门槛正在大幅降低。",
            ),
            BriefingItem(
                tag="LLM",
                title="新一代轻量化推理模型刷新性价比基准",
                summary="在代码生成与结构化数据抽取任务中保持高精度，同时将推理延迟和调用成本压低一半。",
                source="The Verge AI",
                url="https://www.theverge.com/ai-artificial-intelligence",
                spoken_script="同时，新一代轻量化推理模型在代码与结构化抽取上保持高精度，延迟和成本却直接砍半，更适合日常高频生产。",
            ),
            BriefingItem(
                tag="Enterprise AI",
                title="全球企业 AI 采购重心转向可量化 ROI 场景",
                summary="调研显示超六成 CIO 优先投资客服、财务与 ERP 流程自动化，减少通用对话试点支出。",
                source="Google AI Blog",
                url="https://blog.google/technology/ai/",
                spoken_script="此外最新调研显示，超六成企业 CIO 已把预算集中投向财务、客服和 ERP 自动化，不再为泛泛的聊天试点买单。",
            ),
        ],
        daily_insight="前沿大模型正从“问答助手”演进为“业务执行体”，谁能先把 Clean Core 数据底座与 Agent 权限治理跑通，谁就能率先兑现企业级 AI 红利。",
        video_hook="今天两分钟看懂：SAP Joule 为什么押注多智能体，企业 AI 落地拐点来了吗？",
    )
