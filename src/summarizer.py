"""Gemini API summarization with strict Pydantic Structured Outputs and multi-platform mock data."""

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

SYSTEM_INSTRUCTION = """你是一位资深的企业级数字化（SAP 生态）与全球人工智能产业深度主编，同时精通短视频完播率节奏、小红书图文爆款逻辑与微信公众号深度编辑。

你的任务是从提供的候选资讯中，筛选并深度解读当天最具信息增量和行业价值的 **6 条动态**，在**单次输出**中生成一套可一源多发至【3:4 日报海报 + 9:16 竖屏短视频 + 小红书（图文/视频）+ 视频号 + 微信公众号】的结构化简体中文简报。

请严格遵守以下选题与流量型编辑规范：
1. **核心选题策略（SAP × AI 优先 + 全球 AI 自动补位）**：
   - `sap_items`（0~4 条）：**严格优先挑选“SAP 与 AI 结合”的深度话题**（如 SAP Joule、SAP Business AI、SAP BTP AI Core / Generative AI Hub、S/4HANA AI Agent、Datasphere 与 AI 数据底座、SAP AI 生态合作、AI 辅助 Clean Core 迁移等）。
   - **宁缺毋滥**：不要用与 AI 完全无关的常规 SAP 财报、普通合规或纯活动通稿去硬凑 `sap_items`！如果当天 SAP 侧与 AI 相关的高质量动态只有 1~2 条（甚至 0 条），就只放真正相关的条目。
   - `ai_items`（2~6 条）：用全球 AI 领域最具影响力的热点突破（前沿模型、AI Agent、企业级落地、算力、安全治理等）补齐，确保 **`len(sap_items) + len(ai_items)` 总数严格等于 6 条**（例如 3+3、4+2、2+4、1+5）。
2. **语言风格**：全部使用专业、克制、有信息密度的简体中文；技术与产品专有名词保留英文原文（如 SAP BTP、S/4HANA、Joule、Clean Core、ABAP、ERP、LLM、AI Agent、RAG、MCP 等）。
3. **3:4 海报与单条核心指标**：
   - `headline`：12~18 字主标题，高度概括当日核心主线。
   - 每条 `title`：18 字以内；`summary`：45 字以内。
   - 每条 `metric_highlight`：提炼原文中最吸睛的 **1 个短数字或强冲击核心词**（2~8 字符，如 `90%`、`153次`、`成本砍半`、`60%+`、`数天迁移`），优先使用真实数字，禁止空洞形容词。
   - `daily_insight`：55 字以内，串联前沿 AI 与企业级落地视角。
4. **高完播短视频口播规范（核心重点！）**：
   - **`video_hook`（25~42 字）**：**严禁出现“欢迎收看”、“大家好”、“X月X日日报/简报”、“今天带你看看”等传统播音腔！**前 15 字必须直接抛反差数据、核心冲突或一线痛点（例如“60% CIO 正在砍掉聊天机器人，SAP 却反手加码多智能体？”）。
   - 每条 `key_points`：2~3 条提炼自原文细节的核心看点/架构变化/关键数据（每条 14~26 字）。
   - 每条 `impact`：24~42 字一句话深度落点，讲透对企业 CIO、SAP 顾问或开发者的真实影响。
   - 每条 `spoken_script`：**严格控制在 55~75 字**（不要超过 80 字，也不要少于 50 字），高信息密度、去水词、直奔主题：用 2~3 句短句讲清“核心变化 → 关键细节/数据 → 企业影响”，配合较快语速实现高完播率。
   - `video_outro`：45~65 字深度收尾口播，串起今日趋势并自然引导关注或评论。
5. **一源多发平台专属文案**：
   - `xhs_titles`：固定生成 **3 个严格 ≤20 字**的小红书备选标题，突出反差数据或 SAP/数字化从业者痛点（不低俗标题党，不含网址）；同时把首选标题填入 `xhs_title`。
   - `xhs_content`：180~320 字，清晰分段 + 适量 Emoji 提炼重点 + 互动提问 + 5~6 个中文话题标签（如 `#SAP #BusinessAI #AI前沿 #企业数字化 #大模型落地`）。**严禁在任何小红书字段中出现 http/https 链接或站外引流字样！**
   - `channels_caption`：60~100 字视频号导语，提炼痛点看点并自然引导观众点击下方公众号链接/主页查看完整深度图文与参考信源，附 3~5 个话题标签，不含外链。
   - `wechat_title`（18~28 字）与 `wechat_summary`（45~75 字）：面向公众号读者的深度标题与核心提炼导语。
6. **原文链接与事实底线**：
   - 每条 `url` **必须原样复制**对应候选资讯中的完整链接，严禁编造、改写或截断。
   - 所有事实、产品名、数字必须严格来自输入素材，不得凭空杜撰。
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
        f"请基于以下候选资讯，生成日期为 `{date_dot}` 的《SAP × 全球 AI 一源多发深度简报》。\n"
        f"关键要求：\n"
        f"1. `date_str` 严格填写为 `{date_dot}`；\n"
        f"2. `sap_items` 只选真正与 AI 相关的 SAP 话题，若不足 3 条请用 `ai_items` 全球 AI 热点补足，保证总共恰好 6 条；\n"
        f"3. `video_hook` 严禁“欢迎收看/X月X日日报”播音腔，前 15 字必须抛反差数据或痛点；每条 `spoken_script` 严格控制在 55~75 字，保证短视频利落高完播；\n"
        f"4. 每条务必填写 `metric_highlight`，并完整输出 `xhs_titles`（固定 3 个且每个严格 ≤20 字）、`channels_caption`、`wechat_title`、`wechat_summary`；\n"
        f"5. 每条 `url` 原样复制自下方候选链接，`xhs_titles`、`xhs_content`、`channels_caption` 严禁带任何网址。\n\n"
        f"{_format_articles_for_prompt('SAP 侧候选资讯（优先选带 SAP×AI高相关 的条目）', candidates.get('sap', []), mark_sap_ai=True)}\n\n"
        f"{_format_articles_for_prompt('全球 AI 侧候选资讯（用于热点精选与补位）', candidates.get('ai', []))}\n"
    )

    logger.info("正在调用 Gemini API（模型: %s）提炼一源多发结构化中文简报...", model_name)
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

    # Keep xhs_titles (<=20 chars each) and legacy xhs_title cleanly synchronized
    cleaned_titles = [t.strip()[:20] for t in briefing.xhs_titles if t and t.strip()]
    if cleaned_titles:
        briefing.xhs_titles = cleaned_titles[:3]
        if not briefing.xhs_title.strip():
            briefing.xhs_title = briefing.xhs_titles[0]
    elif briefing.xhs_title.strip():
        briefing.xhs_title = briefing.xhs_title.strip()[:20]
        briefing.xhs_titles = [briefing.xhs_title]

    if not briefing.wechat_title.strip():
        briefing.wechat_title = briefing.headline
    if not briefing.wechat_summary.strip():
        briefing.wechat_summary = briefing.daily_insight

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
    """Return high-retention multi-platform Chinese sample data for --mock."""
    date_dot = target_date.strftime("%Y.%m.%d")
    return DailyBriefing(
        date_str=date_dot,
        headline="Joule 多智能体进阶，企业 AI 迈向执行闭环",
        sap_items=[
            BriefingItem(
                tag="Joule",
                title="SAP Joule 扩展跨模块多智能体编排能力",
                metric_highlight="跨系统闭环",
                summary="新增财务对账与供应链异常处置 Agent，可在 S/4HANA 与第三方系统间自动完成审批闭环。",
                source="SAP News Center",
                url="https://news.sap.com/topics/artificial-intelligence/",
                key_points=[
                    "财务与供应链多 Agent 协同处理跨系统异常工单",
                    "内置人工审批护栏与完整业务上下文审计追踪",
                    "直接打通 S/4HANA 与第三方 ERP 外部接口",
                ],
                impact="企业 AI 正从单一问答助手转向可执行、可追责的端到端业务代理。",
                spoken_script="先看SAP动态。Joule升级跨模块多智能体编排，打通财务对账与供应链异常处置，能读取S/4HANA语境并自动联动外部ERP审批，推动企业AI进入执行闭环。",
            ),
            BriefingItem(
                tag="SAP BTP",
                title="SAP BTP AI Core 强化模型治理与成本观测",
                metric_highlight="部门级配额",
                summary="推出统一提示词版本审计与 Token 预算配额控制，帮助企业合规接入多家主流 LLM。",
                source="SAP Community - AI",
                url="https://community.sap.com/t5/artificial-intelligence/ct-p/artificial-intelligence",
                key_points=[
                    "Generative AI Hub 支持多模型统一路由与版本管理",
                    "新增部门级 Token 预算上限与实时调用成本看板",
                    "默认数据脱敏与零留存策略满足欧盟与大型企业合规",
                ],
                impact="解决 CIO 最头疼的影子 AI 与成本失控难题，降低多模型架构落地阻力。",
                spoken_script="再看SAP BTP。AI Core强化多模型治理，新增提示词审计、敏感数据脱敏与部门级Token配额。企业可安全接入Claude等主流LLM，防止财务数据外泄和账单失控。",
            ),
            BriefingItem(
                tag="Clean Core",
                title="AI 代码助手加速 S/4HANA Cloud 迁移评估",
                metric_highlight="周级缩至数天",
                summary="利用代码大模型识别传统 ABAP 客制化依赖，显著缩短 RISE with SAP 升级评估周期。",
                source="SAP Community - Technology",
                url="https://community.sap.com/t5/technology-blog-posts-by-sap/bg-p/technology-blog-sap",
                key_points=[
                    "自动扫描老旧 Z 程序并识别高风险标准对象修改",
                    "一键给出 BTP 旁路扩展与标准 API 替代重构建议",
                    "将传统数周人工盘点周期压缩至数天级别",
                ],
                impact="直接击中老 SAP 客户升级 S/4HANA Cloud 的最大历史包袱。",
                spoken_script="老ERP上云最大卡点就是海量老旧ABAP代码。SAP新代码助手可自动扫描客制化依赖并生成BTP旁路重构清单，把数周人工盘点压缩到几天，让Clean Core真正可落地。",
            ),
        ],
        ai_items=[
            BriefingItem(
                tag="AI Agent",
                title="全球大模型厂商加速统一长程任务协议",
                metric_highlight="MCP 普及",
                summary="多步骤工具调用与沙箱执行趋于标准化，企业复杂工作流的端到端自动化门槛显著降低。",
                source="TechCrunch AI",
                url="https://techcrunch.com/category/artificial-intelligence/",
                key_points=[
                    "跨平台工具调用协议（MCP 等）成为主流基础设施共识",
                    "云端独立沙箱让 Agent 能安全写代码、跑脚本、验结果",
                    "长程多步任务失败回滚与状态持久化能力显著增强",
                ],
                impact="企业搭建跨 SaaS 与 ERP 的自主工作流不再被单一模型厂商深度锁定。",
                spoken_script="全球AI侧，头部厂商正加速统一MCP工具协议与沙箱执行标准。Agent可安全完成多步查询、脚本验算与失败回滚，企业跨系统搭建自主工作流的集成门槛大幅下降。",
            ),
            BriefingItem(
                tag="LLM 效率",
                title="新一代轻量化推理模型刷新性价比基准",
                metric_highlight="成本砍半",
                summary="在代码生成与结构化数据抽取任务中保持高精度，同时将推理延迟和调用成本压低一半。",
                source="The Verge AI",
                url="https://www.theverge.com/ai-artificial-intelligence",
                key_points=[
                    "稀疏激活架构大幅压低单次推理延迟与显存占用",
                    "在 JSON 结构化抽取与工具调用基准逼近旗舰大模型",
                    "单百万 Token 成本下探，高频批处理场景全面具备经济性",
                ],
                impact="让高并发单据审核、报表解析等重度企业任务真正算得过来账。",
                spoken_script="算力与成本迎来拐点。包括Kimi-K3轻量化架构与Etched专用推理方案在内，新模型在结构化抽取上逼近旗舰，延迟和成本却直接砍半，高频单据批处理终于算得过ROI。",
            ),
            BriefingItem(
                tag="企业安全",
                title="全球 CIO 预算转向可量化 ROI 与安全防线",
                metric_highlight="60%+ CIO",
                summary="最新调研显示超六成 CIO 优先投资财务、ERP 自动化及 AI 安全治理，收缩泛对话试点。",
                source="VentureBeat AI",
                url="https://venturebeat.com/category/ai/",
                key_points=[
                    "超六成受访企业削减通用聊天试点，聚焦可衡量的流程提效",
                    "权限隔离、防提示词注入与自动化红队评测成为采购必选项",
                    "具备干净主数据与清晰业务流程的团队落地回报最高",
                ],
                impact="懂业务流程又懂 AI 治理的复合型 SAP 顾问将进入需求爆发期。",
                spoken_script="最新调研显示超六成CIO正收缩泛对话试点，把预算集中投向财务与ERP自动化，并将权限隔离与防注入列为上线硬门槛。企业AI下半场，拼的就是流程与安全闭环。",
            ),
        ],
        daily_insight="AI 正从对话助手迈向业务执行体，企业唯有同步夯实 Clean Core 数据底座与 Agent 权限防线，才能真正兑现落地红利。",
        video_hook="60% CIO 正在砍掉聊天机器人，SAP 却反手加码多智能体？企业 AI 的真正分水岭来了。",
        video_outro="从SAP Joule、BTP治理到全球MCP协议统一与成本砍半，企业AI已告别尝鲜期，进入拼数据底座与真实ROI的深水区。关注我，明天继续拆解一线动态。",
        xhs_title="60% CIO砍聊天！SAP加码智能体",
        xhs_titles=[
            "60% CIO砍聊天！SAP加码智能体",
            "ABAP迁移缩至数天！SAP×AI必看",
            "大模型成本砍半，ERP终于算过ROI",
        ],
        xhs_content=(
            "超六成 CIO 正在砍掉泛对话试点，企业 AI 真正能出钱的战场已经变了👇\n\n"
            "🔷 SAP × AI 焦点\n"
            "1️⃣ Joule 升级跨模块多智能体：覆盖财务对账与供应链异常闭环，带人工审批护栏\n"
            "2️⃣ BTP AI Core 强化模型治理：提示词审计 + 部门级 Token 配额，专治企业影子 AI\n"
            "3️⃣ AI 代码评估加速 S/4HANA 迁移：自动扫老旧 ABAP 依赖，数周人工盘点缩至数天\n\n"
            "🌐 全球 AI 补位热点\n"
            "4️⃣ MCP 长程任务协议与沙箱执行趋于统一，跨系统 Agent 集成门槛骤降\n"
            "5️⃣ 轻量化推理与专用芯片把成本砍半，高频单据抽取终于算得过来 ROI\n"
            "6️⃣ 60%+ CIO 把预算转向财务与 ERP 自动化，权限隔离成上线硬门槛\n\n"
            "💡 一句话总结：企业 AI 下半场拼的不是谁先接上模型，而是谁先把干净数据与权限闭环跑通。\n\n"
            "你们公司目前在 SAP 或业务里，最先落地的是哪个 AI 场景？评论区聊聊～\n\n"
            "#SAP #BusinessAI #SAPBTP #AI前沿 #企业数字化 #大模型落地"
        ),
        channels_caption=(
            "60% CIO 正在收缩聊天机器人试点，SAP 却反向加码 Joule 多智能体与 BTP 治理！"
            "90 秒拆解今日 6 个 SAP×AI 硬核信号；想看完整深度拆解与原文参考清单，点下方公众号即可直达。"
            "#SAP #BusinessAI #企业数字化 #AI智能体"
        ),
        wechat_title="60% CIO 砍掉泛对话试点后，SAP Joule 与全球 AI 正在押注什么？",
        wechat_summary=(
            "企业 AI 正式走出尝鲜期：SAP 围绕 Joule 跨系统执行、BTP 多模型治理与 ABAP 迁移评估补齐闭环，"
            "叠加全球 MCP 协议统一与推理成本砍半，ERP 自动化正迈过 ROI 临界点。"
        ),
    )
