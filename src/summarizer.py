"""Gemini API summarization with strict Pydantic Structured Outputs and deep 2.5-min mock data."""

from __future__ import annotations

import json
import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Literal

from google import genai

from src.fetcher import is_sap_ai_related
from src.models import BriefingItem, DailyBriefing, NewsArticle

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-helium"
DEPRECATED_MODEL_PREFIXES = ("gemini-2.5-", "gemini-2.0-", "gemini-1.5-")

SYSTEM_INSTRUCTION = """你是一位资深的企业级数字化（SAP 生态）与全球人工智能产业深度主编，同时也是科技播客与短视频主笔。

你的任务是从提供的候选资讯中，筛选并深度解读当天最具信息增量和行业价值的 **6 条动态**，输出一份既能渲染 3:4 精炼日报海报、又能直接驱动 **2 分半钟（约 150 秒）深度口播短视频**、并附带 **小红书成品文案** 的结构化简体中文简报。

请严格遵守以下选题与深度编辑规范：
1. **核心选题策略（SAP × AI 优先 + 全球 AI 自动补位）**：
   - `sap_items`（0~4 条）：**严格优先挑选“SAP 与 AI 结合”的深度话题**（如 SAP Joule、SAP Business AI、SAP BTP AI Core / Generative AI Hub、S/4HANA AI Agent、Datasphere 与 AI 数据底座、SAP AI 生态合作、AI 辅助 Clean Core 迁移等）。
   - **宁缺毋滥**：不要用与 AI 完全无关的常规 SAP 财报、普通合规或纯活动通稿去硬凑 `sap_items`！如果当天 SAP 侧与 AI 相关的高质量动态只有 1~2 条（甚至 0 条），就只放真正相关的条目。
   - `ai_items`（2~6 条）：用全球 AI 领域最具影响力的热点突破（前沿模型、AI Agent、企业级落地、算力、安全治理等）补齐，确保 **`len(sap_items) + len(ai_items)` 总数严格等于 6 条**（例如 3+3、4+2、2+4、1+5）。
2. **语言风格**：全部使用专业、有洞察力、不空洞的简体中文；技术与产品专有名词保留英文原文（如 SAP BTP、S/4HANA、Joule、Clean Core、LLM、AI Agent、RAG、MCP 等）。
3. **3:4 海报精炼字段（防撑破版面）**：
   - `headline`：12~18 字主标题，高度概括当日核心主线。
   - 每条 `title`：18 字以内；`summary`：45 字以内。
   - `daily_insight`：55 字以内，串联前沿 AI 与企业级落地视角。
4. **2 分半钟深度短视频字段（精准控时长！）**：
   - 目标整支视频时长严格控制在 **2 分 15 秒 ~ 2 分 40 秒（约 150 秒）**，因此全篇口播总字数应控制在 **580~650 字**：
   - `video_hook`：30~45 字深度开场白，抛出现象或矛盾、预告今日主线。
   - 每条 `key_points`：2~3 条提炼自原文细节的核心看点/架构变化/关键数据（每条 14~26 字）。
   - 每条 `impact`：24~42 字一句话深度落点，讲透对企业 CIO、SAP 顾问或开发者的真实影响。
   - 每条 `spoken_script`：**严格控制在 75~95 字**（不要超过 100 字，也不要少于 70 字），切忌干复述标题，要按“核心变化 → 关键细节 → 企业/行业影响”凝练讲透。
   - `video_outro`：55~75 字深度收尾口播，把今天 6 条新闻串成一条行业判断，自然收束。
5. **原文链接与事实底线**：
   - 每条 `url` **必须原样复制**对应候选资讯中的完整链接，严禁编造、改写或截断。
   - 所有事实、产品名、数字必须严格来自输入素材，不得凭空杜撰。
6. **小红书成品文案（可直接复制发布）**：
   - `xhs_title`：20 字以内，有信息量和点击欲，不低俗。
   - `xhs_content`：180~320 字，用清晰分段和适量 Emoji 提炼今日重点，结尾附一句轻互动问题和 5~6 个话题标签（如 `#SAP #BusinessAI #AI前沿 #企业数字化 #大模型落地`）。**严禁在 `xhs_title` 和 `xhs_content` 中出现任何 http/https 链接或站外引流字样！**
"""


def _format_articles_for_prompt(
    label: str,
    articles: list[NewsArticle],
    *,
    mark_sap_ai: bool = False,
) -> str:
    if not articles:
        return f"### {label}\n（当日暂无新抓取条目）\n"

    lines = [f"### {label}（共 {len(articles)} 条候选）"]
    for idx, article in enumerate(articles, start=1):
        pub_str = article.published_at.strftime("%Y-%m-%d %H:%M UTC") if article.published_at else "未知时间"
        ai_flag = " | SAP×AI高相关" if (mark_sap_ai and is_sap_ai_related(article)) else ""
        lines.append(
            f"{idx}. [{article.source} | {pub_str}{ai_flag}] {article.title}\n"
            f"   详细内容: {article.summary or '无详细摘要'}\n"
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
            "或先使用 `python main.py --mock` 测试海报与短视频排版。"
        )

    model_name = resolve_gemini_model(model)
    date_dot = target_date.strftime("%Y.%m.%d")

    user_prompt = (
        f"请基于以下候选资讯，生成日期为 `{date_dot}` 的《SAP × 全球 AI 深度每日简报》。\n"
        f"关键要求：\n"
        f"1. `date_str` 严格填写为 `{date_dot}`；\n"
        f"2. `sap_items` 只选真正与 AI 相关的 SAP 话题，若不足 3 条请用 `ai_items` 全球 AI 热点补足，保证总共恰好 6 条；\n"
        f"3. 每条 `spoken_script` 严格控制在 75~95 字，让整支短视频时长精准落在 2 分半（约 150 秒）左右；\n"
        f"4. 每条 `url` 原样复制自下方候选链接，`xhs_content` 严禁带任何网址。\n\n"
        f"{_format_articles_for_prompt('SAP 侧候选资讯（优先选带 SAP×AI高相关 的条目）', candidates.get('sap', []), mark_sap_ai=True)}\n\n"
        f"{_format_articles_for_prompt('全球 AI 侧候选资讯（用于热点精选与补位）', candidates.get('ai', []))}\n"
    )

    logger.info("正在调用 Gemini API（模型: %s）提炼深度结构化中文简报...", model_name)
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
    """Return deep editorial Chinese sample data (~2.5 min video script + XHS copy) for --mock."""
    date_dot = target_date.strftime("%Y.%m.%d")
    return DailyBriefing(
        date_str=date_dot,
        headline="Joule 多智能体进阶，企业 AI 迈向执行闭环",
        sap_items=[
            BriefingItem(
                tag="Joule",
                title="SAP Joule 扩展跨模块多智能体编排能力",
                summary="新增财务对账与供应链异常处置 Agent，可在 S/4HANA 与第三方系统间自动完成审批闭环。",
                source="SAP News Center",
                url="https://news.sap.com/topics/artificial-intelligence/",
                key_points=[
                    "财务与供应链多 Agent 协同处理跨系统异常工单",
                    "内置人工审批护栏与完整业务上下文审计追踪",
                    "直接打通 S/4HANA 与第三方 ERP 外部接口",
                ],
                impact="企业 AI 正从单一问答助手转向可执行、可追责的端到端业务代理。",
                spoken_script="先看 SAP 动态。Joule 正在向跨模块多智能体编排升级，重点覆盖财务对账与供应链异常处置。新版 Agent 可读取 S/4HANA 业务语境，自动联动外部系统并保留人工审批与审计，推动企业 AI 迈入执行闭环。",
            ),
            BriefingItem(
                tag="SAP BTP",
                title="SAP BTP AI Core 强化模型治理与成本观测",
                summary="推出统一提示词版本审计与 Token 预算配额控制，帮助企业合规接入多家主流 LLM。",
                source="SAP Community - AI",
                url="https://community.sap.com/t5/artificial-intelligence/ct-p/artificial-intelligence",
                key_points=[
                    "Generative AI Hub 支持多模型统一路由与版本管理",
                    "新增部门级 Token 预算上限与实时调用成本看板",
                    "默认数据脱敏与零留存策略满足欧盟与大型企业合规",
                ],
                impact="解决 CIO 最头疼的影子 AI 与成本失控难题，降低多模型架构落地阻力。",
                spoken_script="第二条来自 SAP BTP。AI Core 强化了多模型统一治理，新增提示词审计、敏感数据脱敏和部门级 Token 预算配额。企业无需为每家模型重复搭建风控网关，既防数据外泄，也能把推理开销精确管到每个业务线。",
            ),
            BriefingItem(
                tag="Clean Core",
                title="AI 代码助手加速 S/4HANA Cloud 迁移评估",
                summary="利用代码大模型识别传统 ABAP 客制化依赖，显著缩短 RISE with SAP 升级评估周期。",
                source="SAP Community - Technology",
                url="https://community.sap.com/t5/technology-blog-posts-by-sap/bg-p/technology-blog-sap",
                key_points=[
                    "自动扫描老旧 Z 程序并识别高风险标准对象修改",
                    "一键给出 BTP 旁路扩展与标准 API 替代重构建议",
                    "将传统数周人工盘点周期压缩至数天级别",
                ],
                impact="直接击中老 SAP 客户升级 S/4HANA Cloud 的最大历史包袱。",
                spoken_script="第三条看 Clean Core 迁移。很多老 ECC 客户迟迟不敢上云，核心卡点是海量历史自定义 ABAP 代码。新发布的 AI 代码评估工具可自动扫描依赖并推荐 BTP 旁路重构方案，把数周人工盘点压缩到几天。",
            ),
        ],
        ai_items=[
            BriefingItem(
                tag="AI Agent",
                title="全球大模型厂商加速统一长程任务协议",
                summary="多步骤工具调用与沙箱执行趋于标准化，企业复杂工作流的端到端自动化门槛显著降低。",
                source="TechCrunch AI",
                url="https://techcrunch.com/category/artificial-intelligence/",
                key_points=[
                    "跨平台工具调用协议（MCP 等）成为主流基础设施共识",
                    "云端独立沙箱让 Agent 能安全写代码、跑脚本、验结果",
                    "长程多步任务失败回滚与状态持久化能力显著增强",
                ],
                impact="企业搭建跨 SaaS 与 ERP 的自主工作流不再被单一模型厂商深度锁定。",
                spoken_script="再看全球 AI 热点。头部实验室正加速统一长程自主任务协议与沙箱执行标准。借助标准化工具接口和隔离沙箱，Agent 可安全执行多步查询、跑脚本验算并支持异常回滚，大幅降低企业跨系统集成的门槛。",
            ),
            BriefingItem(
                tag="LLM 效率",
                title="新一代轻量化推理模型刷新性价比基准",
                summary="在代码生成与结构化数据抽取任务中保持高精度，同时将推理延迟和调用成本压低一半。",
                source="The Verge AI",
                url="https://www.theverge.com/ai-artificial-intelligence",
                key_points=[
                    "稀疏激活架构大幅压低单次推理延迟与显存占用",
                    "在 JSON 结构化抽取与工具调用基准逼近旗舰大模型",
                    "单百万 Token 成本下探，高频批处理场景全面具备经济性",
                ],
                impact="让高并发单据审核、报表解析等重度企业任务真正算得过来账。",
                spoken_script="第五条关注成本拐点。新一代轻量化推理模型在结构化抽取和代码任务上逼近旗舰水准，但延迟与 API 单价直接砍半。对每天要处理数万张发票和订单的企业来说，这让重度 AI 批处理终于算得过来投入产出比。",
            ),
            BriefingItem(
                tag="企业安全",
                title="全球 CIO 预算转向可量化 ROI 与安全防线",
                summary="最新调研显示超六成 CIO 优先投资财务、ERP 自动化及 AI 安全治理，收缩泛对话试点。",
                source="VentureBeat AI",
                url="https://venturebeat.com/category/ai/",
                key_points=[
                    "超六成受访企业削减通用聊天试点，聚焦可衡量的流程提效",
                    "权限隔离、防提示词注入与自动化红队评测成为采购必选项",
                    "具备干净主数据与清晰业务流程的团队落地回报最高",
                ],
                impact="懂业务流程又懂 AI 治理的复合型 SAP 顾问将进入需求爆发期。",
                spoken_script="最后看一项全球 CIO 调研。超六成决策者正收缩泛泛的聊天机器人试点，把预算集中投向财务与 ERP 自动化，同时将权限隔离、防注入和评测列为上线硬门槛。企业 AI 下半场，拼的就是流程与安全闭环。",
            ),
        ],
        daily_insight="AI 正从对话助手迈向业务执行体，企业唯有同步夯实 Clean Core 数据底座与 Agent 权限防线，才能真正兑现落地红利。",
        video_hook="今天两分半深度拆解：SAP Joule 迈向多智能体执行，企业 AI 的真正分水岭在哪里？",
        video_outro="总结今天六条动态：无论是 SAP 在 Joule、BTP 与 Clean Core 上的加码，还是全球 AI 在协议统一和降本增效上的突破，企业 AI 都已进入拼数据底座与真实回报的深水区。感谢收看，我们明天见。",
        xhs_title="SAP Joule 多智能体进阶！企业 AI 进入执行闭环",
        xhs_content=(
            "两分半带你吃透今天 SAP × 全球 AI 最核心的 6 个行业信号👇\n\n"
            "🔷 SAP × AI 焦点\n"
            "1️⃣ Joule 升级跨模块多智能体编排：覆盖财务对账与供应链异常闭环，带完整人工审批与审计护栏\n"
            "2️⃣ BTP AI Core 强化模型治理：统一提示词审计 + 部门级 Token 预算控制，专治企业影子 AI\n"
            "3️⃣ AI 代码评估工具加速 S/4HANA 迁移：自动扫描老旧 ABAP 客制化，把 Clean Core 变成可执行清单\n\n"
            "🌐 全球 AI 补位热点\n"
            "4️⃣ 长程自主任务协议与沙箱执行加速统一，跨系统 Agent 集成门槛骤降\n"
            "5️⃣ 轻量化推理模型成本砍半，高频单据抽取与报表审核终于算得过来 ROI\n"
            "6️⃣ 超六成 CIO 砍掉泛对话试点，预算全面聚焦 ERP 流程自动化与 AI 安全治理\n\n"
            "💡 今日观察：企业 AI 下半场拼的不是谁先接上大模型，而是谁先把干净数据底座和权限闭环跑通。\n\n"
            "你们公司目前在 SAP 或日常业务里，最先落地的是哪个 AI 场景？评论区聊聊～\n\n"
            "#SAP #BusinessAI #SAPBTP #AI前沿 #企业数字化 #大模型落地"
        ),
    )
