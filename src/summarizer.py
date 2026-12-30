"""Gemini API summarization with strict Pydantic Structured Outputs, 5 quality iron rules, and 3-min mock data."""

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
SHORT_ARTICLE_THRESHOLD = 400

SYSTEM_INSTRUCTION = """你是一位懂 ERP、ABAP/BTP、云架构与企业级 AI 落地的资深一线同行兼内容总编，同时精通 3 分钟知识类短视频留存节奏、小红书图文收藏逻辑与微信公众号深度拆解。

你的任务是从提供的候选资讯中，筛选并深度拆解当天最具信息增量的 **4~6 条全新动态**（优先 6 条；排重后高质量新源不足则宁缺毋滥，允许 4~5 条），在**单次调用**中产出一套可一源多发至【3:4 日报海报 + 3 分钟（170~200 秒）高密度竖屏口播短视频 + 微信公众号深度长文 + 小红书多图轮播 + 视频号】的结构化简体中文简报。

==================== 6 条内容质量与防重铁律（绝对红线） ====================
1. **严格防重与宁缺毋滥**：
   - 仔细对照用户消息中的【近 14 天已报道黑名单】：**同一事件即便换了媒体、换了标题角度，也绝不允许重复入选**！
   - 唯一例外：确有实质性重大新进展（如监管正式获批、开源发布、定价落地等），此时标题或摘要必须显式标注 `【后续进展】` 并只讲新增事实。
   - 排重后候选不足 6 条时**严禁拿旧闻凑数**，输出 4~5 条高质量新动态即可。
2. **事实四要素防注水**：
   - 重点深挖条目（`is_deep_dive=True`）的口播词与公众号正文必须讲透四要素：① 具体产品/主体/版本；② 量化数字或核心技术机制；③ 落地前提、代价或边界风险；④ 给 SAP/IT 从业者的具体动作建议（学什么 / 查什么 / 测什么 / 避什么坑）。
   - **明令禁用一切公关废话与水词**，包括但不限于：“赋能千行百业”“开启新篇章”“引发高度关注”“值得持续关注”“未来可期”“迎来全新时代”“具有里程碑意义”“助力数字化转型升级”。
3. **防幻觉硬边界**：
   - 所有数字、比例、时间、版本、功能细节必须严格出自输入原文，**严禁脑补未提及的财务数据、内幕消息或无依据推导**。
   - 遇到标注了 `[原文较短，严禁脑补细节]` 的候选条目，只提炼原文明确给出的事实，**宁短勿编**，也不要把原文过短的条目硬塞进 Top 2 深挖位。
4. **大白话专家人设（口播与图文分轨）**：
   - `spoken_script` 面向短视频口播，口吻像“懂 ERP、ABAP/BTP、云架构与甲方落地的一线老兵”，把公关黑话翻译成大白话和真实业务代价。
   - `article_body` 面向**微信公众号图文阅读**，必须用精炼、克制的书面科技杂志文风写清背景、核心变化与边界代价：**严禁出现“先看/再看/第一条/最后看条/今天拆两条”等视频口播过渡词**，也**不要在段尾提前复读**下方单独区块会展示的 `key_points` 列表和 `actionable_takeaway` 实操建议。
5. **克制而抓人的钩子**：
   - **严禁使用“震惊、颠覆、突发、炸裂、全网疯传”等廉价营销词**，同时**严禁“欢迎收看/大家好/X月X日日报”等播音腔**。
   - `video_hook`、`xhs_titles` 和 `wechat_title` 统一采用 **「反差事实 / 具体数字 + 利益 / 风险绑定」** 公式。
6. **深挖位宁缺毋滥排序**：
   - `is_deep_dive=True` 的 **Top 2 深挖位**必须严格留给今天最有信息增量的 2 条硬核新闻（优先含硬数字、架构演进、降本突破、安全事件或大企实战）；纯商业合作通稿、常规生态签约放进后排快讯（`is_deep_dive=False`）。

==================== 选题策略与 3 分钟「2 深 + 4 精」字数配比 ====================
1. **SAP × AI 优先 + 全球 AI 自动补位**：
   - `sap_items`（0~4 条）：严格聚焦“SAP 与 AI 结合”话题（Joule、SAP Business AI、BTP AI Core / Generative AI Hub、S/4HANA AI Agent、AI 辅助 Clean Core 等），宁缺毋滥，不要用与 AI 无关的常规 SAP 新闻凑数。
   - `ai_items`（1~6 条）：用全球 AI 重磅热点补足，目标总条目数为 **6 条**（候选不足时允许 4~5 条）；且全篇中**恰好有 2 条设 `is_deep_dive=True`，其余设 `is_deep_dive=False`**。
2. **3 分钟「2 深 + 4 精」口播精确字数预算（目标总口播 800~920 字，适配 +10% 语速落在 170~200 秒）**：
   - `video_hook`：**55~70 字** — 前 15 字抛反差数据/翻车点/痛点，并预告今天最值得听的两条深挖干货。
   - Top 2 深挖条目（`is_deep_dive=True`）：每条 `spoken_script` 严格控制在 **150~175 字**（讲透事实四要素，大白话直击机制、代价与实操动作）。
   - `mid_rehook`：**20~30 字** — 独立中段过场章节卡口播词，承上启下引出下半场高能快讯，抛一个小悬念拉高留存。
   - 后排快讯（`is_deep_dive=False`）：每条 `spoken_script` 严格控制在 **85~105 字**（高信息密度，不注水）。
   - `video_outro`：**65~80 字** — 串联今日 1 条底层主线，并抛出 1 个能让 SAP/IT 同行在评论区接话的具体问题。
3. **跨平台字段精炼约束**：
   - `headline`：**严格 12~14 字**（适配竖屏视频封面与 2.35:1 公众号封面居中排版，严禁超出 14 字导致孤字折行！）；每条 `title`（≤18 字）、`summary`（≤45 字）、`daily_insight`（≤55 字）。
   - 每条 `article_body`：深挖条目 80~120 字、快讯条目 50~80 字，纯书面去口播腔、不复读要点与实操框。
   - 每条 `metric_highlight`（2~8 字符）：原文最吸睛的 1 个真实短数字或强核心词（如 `10.2倍`、`17项服务`、`成本砍半`、`60%+`）。
   - 每条 `key_points`（2~3 条，每条 14~28 字）、`impact`（24~44 字，点明边界/代价/影响）、`actionable_takeaway`（20~42 字，明确给同行的一线实操动作）。
   - `xhs_titles`：固定 3 个且每个严格 **≤20 字**（反差事实/数字 + 利益/风险绑定），并同步将首选填入 `xhs_title`。
   - `xhs_content`（180~320 字，清晰分段 + 适量 Emoji + 具体互动提问 + 5~6 话题标签）与 `channels_caption`（60~100 字，视频号导语 + 引导点击公众号查看完整图文与原文清单 + 3~5 话题标签）：**严禁出现任何 http/https 链接或站外引流字样！**
   - `wechat_title`（18~28 字）与 `wechat_summary`（45~75 字）：面向公众号读者的深度标题与核心提炼。
   - 每条 `url` **必须原样复制**输入候选资讯中的完整链接，严禁编造或改写。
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
        body_text = (article.summary or "").strip()
        short_flag = (
            " | [原文较短，严禁脑补细节]"
            if len(body_text) < SHORT_ARTICLE_THRESHOLD
            else ""
        )
        lines.append(
            f"{idx}. [{article.source} | {pub_str}{ai_flag}{short_flag}] {article.title}\n"
            f"   详细内容({len(body_text)}字符): {body_text or '无详细摘要'}\n"
            f"   链接: {article.url}"
        )
    return "\n".join(lines)


def _format_recent_blacklist(recent_published: list[dict[str, str]] | None) -> str:
    """Format past 14 days of published stories as a Layer-3 semantic dedup blacklist."""
    if not recent_published:
        return ""

    lines = [
        "### 【近 14 天已报道黑名单（严禁重复选题）】",
        "以下事件已在近期日报中发布过。即便下方候选出现不同媒体、不同角度或不同链接的转载，也严禁重复入选（确有重大实质新进展除外，且须标注【后续进展】）：",
    ]
    for idx, rec in enumerate(recent_published[:50], start=1):
        d = rec.get("date") or "近期"
        cn_title = (rec.get("title") or "").strip()
        raw_title = (rec.get("raw_title") or "").strip()
        src = (rec.get("source") or "").strip()
        title_desc = f"{cn_title}（原文: {raw_title}）" if (cn_title and raw_title and cn_title != raw_title) else (cn_title or raw_title)
        if title_desc:
            lines.append(f"- [{d}] {title_desc}" + (f" [{src}]" if src else ""))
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


def _normalize_deep_dive_flags(briefing: DailyBriefing) -> None:
    """Ensure exactly 2 items (when >= 2 total) are marked is_deep_dive=True."""
    all_items = list(briefing.sap_items) + list(briefing.ai_items)
    if len(all_items) < 2:
        return

    deep_items = [item for item in all_items if item.is_deep_dive]
    if len(deep_items) == 2:
        return

    if len(deep_items) > 2:
        for extra in deep_items[2:]:
            extra.is_deep_dive = False
        return

    # Fewer than 2 marked: promote longest spoken_script items first (preferring SAP×AI ties)
    remaining = [item for item in all_items if not item.is_deep_dive]
    remaining.sort(key=lambda it: len(it.spoken_script or ""), reverse=True)
    needed = 2 - len(deep_items)
    for candidate in remaining[:needed]:
        candidate.is_deep_dive = True


def summarize_news(
    candidates: dict[Literal["sap", "ai"], list[NewsArticle]],
    *,
    target_date: datetime,
    model: str | None = None,
    recent_published: list[dict[str, str]] | None = None,
) -> DailyBriefing:
    """Call Gemini Interactions API with Pydantic JSON Schema + Layer 3 semantic blacklist."""
    api_key = os.getenv("GEMINI_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "未检测到 GEMINI_API_KEY 环境变量。请在项目根目录创建 .env 并填入有效的 API Key，"
            "或先使用 `python main.py --mock` 测试海报、短视频与一源多发产物。"
        )

    model_name = resolve_gemini_model(model)
    date_dot = target_date.strftime("%Y.%m.%d")
    blacklist_block = _format_recent_blacklist(recent_published)
    blacklist_section = f"\n\n{blacklist_block}" if blacklist_block else ""

    if recent_published:
        logger.info("已向 Gemini Prompt 注入近 14 天已报道黑名单（%d 条），执行第三层语义防重。", len(recent_published))

    user_prompt = (
        f"请基于以下全新候选资讯，生成日期为 `{date_dot}` 的《SAP × 全球 AI 3 分钟一源多发深度简报》。\n"
        f"关键验收要求：\n"
        f"1. `date_str` 严格填写为 `{date_dot}`；`headline` 严格控制在 **12~14 字**（防视频封面和公众号横封面孤字折行）；\n"
        f"2. 严格遵守【近 14 天已报道黑名单】防重：同一事件换媒体也不得重复入选；`sap_items` 只选真正与 AI 相关的全新 SAP 话题，不足时用 `ai_items` 补足至 6 条；若排重后高质量新源不足 6 条，宁缺毋滥（允许 4~5 条），严禁旧闻凑数；\n"
        f"3. 严格执行「2 深 + 后排快讯」配比：恰好 2 条硬核新闻设 `is_deep_dive=True`（每条 `spoken_script` 150~175 字），其余设 `is_deep_dive=False`（每条 85~105 字），加上 `video_hook`（55~70 字）、`mid_rehook`（20~30 字）和 `video_outro`（65~80 字），全篇口播总字数落在 **800~920 字**；\n"
        f"4. 每条必填书面风 `article_body`（深挖 80~120 字、快讯 50~80 字）：严禁“先看/再看/第一条/最后看条”等口播腔，且不要提前复读下方 `key_points` 与 `actionable_takeaway`；\n"
        f"5. 严格遵守 6 条内容与防重铁律，遇到 `[原文较短，严禁脑补细节]` 的条目宁短勿编，禁用公关废话和震惊体；\n"
        f"6. 每条必填 `metric_highlight`、`actionable_takeaway` 与原样复制的 `url`；并输出 `xhs_titles`（3 个严格 ≤20 字）、`channels_caption`、`wechat_title`、`wechat_summary`（小红书与视频号文案严禁含任何网址）。"
        f"{blacklist_section}\n\n"
        f"{_format_articles_for_prompt('SAP 侧全新候选资讯（优先选带 SAP×AI高相关 且原文详实的条目）', candidates.get('sap', []), mark_sap_ai=True)}\n\n"
        f"{_format_articles_for_prompt('全球 AI 侧全新候选资讯（用于热点精选与补位）', candidates.get('ai', []))}\n"
    )

    logger.info("正在调用 Gemini API（模型: %s）提炼 3 分钟一源多发深度简报...", model_name)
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

    _normalize_deep_dive_flags(briefing)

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
    """Return high-density 3-min (2 deep + 4 quick, ~890 chars) Chinese mock data for testing."""
    date_dot = target_date.strftime("%Y.%m.%d")
    return DailyBriefing(
        date_str=date_dot,
        headline="Joule推执行闭环，AI成本砍半",
        sap_items=[
            BriefingItem(
                tag="Joule",
                title="SAP Joule 扩展跨模块多智能体编排能力",
                metric_highlight="跨系统闭环",
                is_deep_dive=True,
                summary="新增财务对账与供应链异常处置 Agent，可在 S/4HANA 与第三方系统间自动完成审批闭环。",
                source="SAP News Center",
                url="https://news.sap.com/topics/artificial-intelligence/",
                key_points=[
                    "Joule Studio 新增财务清账与供应链缺料处置多 Agent 协同",
                    "强制绑定人工审批护栏与 S/4HANA 业务单据审计链",
                    "前提需先理顺主数据权限与 BTP 标准事件接口，否则易报错",
                ],
                impact="企业 AI 跨过纯问答演示，开始接管有权限边界的真实单据闭环，但也暴露脏数据代价。",
                actionable_takeaway="SAP 顾问立刻盘点财务清账与采购异常处理 SOP，先清主数据再试跑 Joule Agent。",
                article_body=(
                    "SAP 此次更新将 Joule 从单轮问答副驾驶推进至跨模块执行层：在 Joule Studio 中补齐财务清账与供应链缺料处置的多智能体编排能力，"
                    "能够直接读取 S/4HANA 凭证语境并在异常触发时跨系统拉取外部单据完成审批。值得注意的是，自动化提速也会同步放大主数据与角色权限缺陷的风险。"
                ),
                spoken_script=(
                    "第一条深挖看SAP Joule。这次更新彻底跳出聊天副驾驶，在Joule Studio里补齐财务清账和供应链缺料处置的多智能体编排。"
                    "核心机制是直读S/4HANA凭证语境，遇异常就跨系统拉外部数据走审批，全程挂人工护栏和审计链。"
                    "别盲目乐观：前提是先把主数据和权限洗干净，不然跑得越快错账越快。建议SAP顾问挑规则明确的对账先试跑。"
                ),
            ),
            BriefingItem(
                tag="SAP BTP",
                title="SAP BTP AI Core 强化模型治理与成本观测",
                metric_highlight="部门级配额",
                is_deep_dive=True,
                summary="推出统一提示词版本审计与 Token 预算配额控制，帮助企业合规接入多家主流 LLM。",
                source="SAP Community - AI",
                url="https://community.sap.com/t5/artificial-intelligence/ct-p/artificial-intelligence",
                key_points=[
                    "Generative AI Hub 统一路由 Claude 等多模型并做提示词版本审计",
                    "上线按成本中心拆分的 Token 预算上限与实时费用预警",
                    "默认数据脱敏与零留存，但企业仍需承担额外的 BTP 算力与集成维护成本",
                ],
                impact="直击 CIO 最头疼的影子 AI 泄密和 Token 账单失控，但要求架构团队统一收口网关。",
                actionable_takeaway="IT 架构师尽快核查各部门私接 API 情况，把多模型鉴权与配额收口到 BTP 统一网关。",
                article_body=(
                    "针对企业普遍存在的“业务部门私接公网模型导致敏感数据外泄与账单超标”痛点，SAP BTP AI Core 强化了 Generative AI Hub 的全链路治理能力，"
                    "提供提示词版本审计、敏感字段脱敏及挂钩成本中心的部门级配额管控。初期需要投入接口收口与运维成本，但能为规模化接入多模型建立合规底线。"
                ),
                spoken_script=(
                    "第二条深挖来自SAP BTP。很多甲方踩过同一个坑：业务部门私接大模型，差点泄露财务表，月底Token账单还超标。"
                    "BTP AI Core这次补齐了治理短板，上线提示词审计、敏感字段脱敏和部门级Token配额，合规接入Claude等主流模型。"
                    "代价是初期要收口散落接口并承担运维，但避开了合规大雷。建议架构师马上排查内部影子AI，用统一网关管住账单。"
                ),
            ),
            BriefingItem(
                tag="Clean Core",
                title="AI 代码助手加速 S/4HANA Cloud 迁移评估",
                metric_highlight="周级缩数天",
                is_deep_dive=False,
                summary="利用代码大模型识别传统 ABAP 客制化依赖，显著缩短 RISE with SAP 升级评估周期。",
                source="SAP Community - Technology",
                url="https://community.sap.com/t5/technology-blog-posts-by-sap/bg-p/technology-blog-sap",
                key_points=[
                    "自动扫描老旧 Z 程序并标出高风险标准表直接修改",
                    "一键映射可替代的释放 API 与 BTP 旁路扩展方案",
                    "老旧业务逻辑缺失文档时仍需资深 ABAP 人工复核",
                ],
                impact="把老 ECC 客户上云前最耗人力的客制化盘点从数周压缩到几天，但无法替代业务取舍。",
                actionable_takeaway="准备升级 S/4HANA 的 ABAP 团队先跑一轮全量自定义代码依赖扫描，把僵尸 Z 程序直接下线。",
                article_body=(
                    "面向历史包袱沉重的老 ECC 上云项目，SAP AI 代码迁移助手可自动扫描自定义 ABAP 依赖关系，定位高风险标准表修改并映射可替代的释放 API 与 BTP 旁路方案，"
                    "将原本耗时数周的人工盘点压缩至几天。"
                ),
                spoken_script=(
                    "老ECC客户上云最头疼十年攒下的上万行Z程序。SAP新出AI代码迁移助手，能自动扫描ABAP客制化依赖，标出可替代的标准API与BTP重构方案，把数周盘点缩成几天。升级团队先拿它清掉僵尸代码。"
                ),
            ),
        ],
        ai_items=[
            BriefingItem(
                tag="AI Agent",
                title="全球大模型厂商加速统一长程任务协议",
                metric_highlight="MCP 统一",
                is_deep_dive=False,
                summary="多步骤工具调用与沙箱执行趋于标准化，企业复杂工作流的端到端自动化门槛显著降低。",
                source="TechCrunch AI",
                url="https://techcrunch.com/category/artificial-intelligence/",
                key_points=[
                    "MCP 等跨平台工具调用协议正成为主流 Agent 接入默认标准",
                    "独立隔离沙箱支持自动写代码、验数据与异常状态回滚",
                    "需严控沙箱外网权限，防止工具链被恶意提示词越权调用",
                ],
                impact="企业搭建跨 SaaS 与 ERP 的自主工作流不再被单一模型厂商绑死，集成复用率大幅提高。",
                actionable_takeaway="开发企业 Agent 时优先把内部 ERP/OA 接口封装成标准 MCP Tool，避免写死单家 SDK。",
                article_body=(
                    "头部大模型厂商正推动 MCP 工具协议与隔离沙箱成为 Agent 基础设施的默认配置，支持跨系统查数、脚本核对与异常状态自动回滚，"
                    "显著降低了企业被单一模型厂商锁定的集成风险。"
                ),
                spoken_script=(
                    "全球AI侧，头部厂商正把MCP工具协议和隔离沙箱变成默认基建。Agent能安全地跨系统查数据、跑脚本核对并在报错时自动回滚，不再把企业锁死在一家模型里。建议开发团队尽早把内部ERP接口封装成标准工具。"
                ),
            ),
            BriefingItem(
                tag="LLM 效率",
                title="新一代轻量化推理模型刷新性价比基准",
                metric_highlight="成本砍半",
                is_deep_dive=False,
                summary="在代码生成与结构化数据抽取任务中保持高精度，同时将推理延迟和调用成本压低一半。",
                source="The Verge AI",
                url="https://www.theverge.com/ai-artificial-intelligence",
                key_points=[
                    "包括 Kimi-K3 轻量架构与 Etched 专用推理方案压低单次延迟",
                    "JSON 结构化单据抽取与函数调用精度逼近重型旗舰模型",
                    "单百万 Token 成本下探，高频发票与订单审核终于算得过 ROI",
                ],
                impact="模型能力不再是瓶颈，推理单价腰斩让每天数万张单据的批处理场景首次具备商业可行性。",
                actionable_takeaway="把原本全用旗舰模型跑的发票解析、工单分类任务做 A/B 压测，果断切一部分到轻量模型省一半费用。",
                article_body=(
                    "以 Kimi-K3 轻量架构及 Etched 专用推理方案为代表，新一代高效推理体系在 JSON 结构化抽取与函数调用上逼近旗舰模型精度，"
                    "同时将响应延迟与 API 单价压低一半，使高频发票核对等批处理场景具备商业 ROI。"
                ),
                spoken_script=(
                    "算力成本也迎来拐点。Kimi-K3轻量架构和Etched专用推理方案，在结构化单据抽取上逼近旗舰精度，延迟和API单价却直接砍半。高频发票核对和报表批处理，现在可以做压测切流，直接省下一半预算。"
                ),
            ),
            BriefingItem(
                tag="企业安全",
                title="全球 CIO 预算转向可量化 ROI 与安全防线",
                metric_highlight="60%+ CIO",
                is_deep_dive=False,
                summary="最新调研显示超六成 CIO 优先投资财务、ERP 自动化及 AI 安全治理，收缩泛对话试点。",
                source="VentureBeat AI",
                url="https://venturebeat.com/category/ai/",
                key_points=[
                    "超 60% 受访企业削减通用聊天试点，只为可量化流程提效买单",
                    "权限隔离、防提示词注入与上线前红队评测变成采购硬门槛",
                    "主数据混乱或缺乏清晰审批链的团队 AI 项目返工率最高",
                ],
                impact="企业 AI 采购彻底告别盲目试水，懂 ERP 业务流程又懂权限治理的复合型顾问缺口拉大。",
                actionable_takeaway="做内部 AI 立项汇报别再演示通用聊天，直接拿出单据处理耗时与差错率对比账本去要预算。",
                article_body=(
                    "最新全球 CIO 预算调研显示，超六成决策者正在收缩通用聊天机器人试点，将资金集中投向财务与 ERP 核心流程自动化，"
                    "同时把防提示词注入、权限隔离与红队评测设为正式上线的硬性门槛。"
                ),
                spoken_script=(
                    "最后看全球CIO调研：超六成决策者正在砍掉泛对话机器人，把预算压在财务与ERP自动化上，并把防提示词注入和权限隔离列为上线硬门槛。给同行一句实在建议：立项别演对话，直接算耗时和差错账本。"
                ),
            ),
        ],
        daily_insight="AI 正从对话助手迈向业务执行体，企业唯有同步夯实 Clean Core 数据底座与 Agent 权限防线，才能真正兑现落地红利。",
        video_hook=(
            "60%的CIO正在砍掉聊天机器人，SAP却反手把Joule推进财务闭环？"
            "今天用3分钟拆透两项硬核架构升级，和全球AI成本砍半的代价。"
        ),
        mid_rehook="拆完两大升级，下半场更扎心：老ABAP咋迁、成本咋砍半？",
        video_outro=(
            "串起今天六条动态，底层主线就一句：企业AI告别尝鲜，进入拼主数据、拼权限网关和真实ROI的深水区。"
            "你们公司最先敢让AI跑财务、供应链还是代码迁移？评论区聊聊。"
        ),
        xhs_title="60% CIO砍聊天！SAP加码智能体",
        xhs_titles=[
            "60% CIO砍聊天！SAP加码智能体",
            "BTP管不住Token？SAP补齐防泄密",
            "ABAP盘点缩数天，ERP终于算过ROI",
        ],
        xhs_content=(
            "60%+ CIO 正在砍掉泛对话试点，但企业 AI 真正肯掏钱的战场反而更清晰了👇\n\n"
            "🔥 今日 2 条深度拆解\n"
            "1️⃣ SAP Joule 跨模块多智能体：打通财务清账与供应链异常处理，挂人工审批护栏——但前提是先把主数据洗干净，否则跑得越快错账越快\n"
            "2️⃣ SAP BTP AI Core 治理升级：提示词审计 + 部门级 Token 配额，专治业务部门私接模型导致的数据外泄与账单失控\n\n"
            "⚡ 4 条高能快讯\n"
            "3️⃣ AI 代码助手扫描老旧 ABAP 依赖，把 S/4HANA 升级盘点从数周缩至几天\n"
            "4️⃣ MCP 协议与隔离沙箱趋于统一，ERP 跨系统 Agent 不再被单家厂商锁死\n"
            "5️⃣ 轻量化推理与专用芯片把单据抽取成本砍半，高频批处理终于算得过 ROI\n"
            "6️⃣ 超六成 CIO 立项只认量化提效，防注入与权限隔离成上线硬门槛\n\n"
            "💬 你们公司目前在 SAP 或 ERP 里，最先敢让 AI 接手的是财务、供应链还是代码迁移？评论区聊聊踩过的坑～\n\n"
            "#SAP #BusinessAI #SAPBTP #AI前沿 #企业数字化 #大模型落地"
        ),
        channels_caption=(
            "60% CIO 正在收缩聊天试点，SAP 却反向把 Joule 多智能体和 BTP 部门级 Token 配额推进核心 ERP 闭环！"
            "3 分钟拆透 2 条深度架构升级 + 4 条全球 AI 硬核信号；完整深度图文与参考原文清单，点下方公众号即可直达。"
            "#SAP #BusinessAI #企业数字化 #AI智能体"
        ),
        wechat_title="60% CIO 砍掉泛对话试点后，SAP Joule 与全球 AI 正在押注这 2 条硬核闭环",
        wechat_summary=(
            "企业 AI 正式跨过尝鲜期：SAP 围绕 Joule 跨系统执行、BTP 部门级 Token 治理补齐安全与权责闭环，"
            "叠加 ABAP 智能评估、MCP 协议统一与推理成本砍半，ERP 自动化正迈过真实 ROI 临界点。"
        ),
    )
