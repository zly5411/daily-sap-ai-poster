# daily-sap-ai-poster

每日 **SAP × 全球 AI** 中文高清资讯海报自动生成与微信推送工具（MVP）。

流程：**抓取最新 SAP & 全球 AI RSS 资讯 → Gemini API 结构化中文提炼（Pydantic Schema）→ Jinja2 + Playwright 无头 Chromium 渲染 1080×1440 (`2x`) 高清 PNG 海报 → 自动推送到个人微信 / 企业微信**。

---

## 目录结构

```text
daily-sap-ai-poster/
├── .github/workflows/
│   └── daily-poster.yml      # GitHub Actions 每天北京时间 08:00 定时生成 + 微信推送
├── .env.example              # 环境变量配置模板
├── requirements.txt          # Python 依赖（使用官方 google-genai）
├── main.py                   # 统一命令行入口
├── config/
│   └── sources.json          # SAP & 全球 AI RSS 源清单（预留 Brave Search 扩展位）
├── data/
│   └── seen_urls.json        # 本地 URL 去重记录（运行后自动生成）
├── src/
│   ├── models.py             # Pydantic 数据模型（含 video_hook 预留字段）
│   ├── fetcher.py            # RSS 抓取、48h 时间窗口回退、去重与可扩展 Provider 接口
│   ├── summarizer.py         # Gemini Interactions API 结构化输出 + --mock 样例
│   ├── renderer.py           # 跨平台中文字体检测 + Jinja2 + Playwright 2x 截图
│   └── notifier.py           # 个人微信（PushPlus / Server酱）与企业微信机器人推送
├── templates/
│   └── poster.html           # 现代科技杂志风（深蓝 × 暖白）3:4 竖版海报模板
└── output/
    └── YYYY-MM-DD/           # 每日归档（briefing.json / poster.html / poster.png）
```

---

## 零服务器自动部署：GitHub Actions 每日定时推送

无需购买 24 小时云服务器，仓库已内置 [daily-poster.yml](.github/workflows/daily-poster.yml)（默认每天**北京时间 08:00** 自动运行）：

### 1. 配置 GitHub Secrets

打开 GitHub 仓库 → **Settings → Secrets and variables → Actions → New repository secret**，添加：

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `GEMINI_API_KEY` | 必填（正式运行） | Google AI Studio 获取的 Gemini API Key |
| `PUSHPLUS_TOKEN` | 推荐（个人微信） | 微信扫码登录 [PushPlus](https://www.pushplus.plus) 获取 Token，直接推送到个人微信（含高清海报图 + 文字简报） |
| `SERVERCHAN_SENDKEY` | 可选（个人微信） | [Server酱](https://sct.ftqq.com) SendKey |
| `WECOM_WEBHOOK_URL` | 可选（原图直发） | 企业微信群机器人 Webhook，直接推送 `2160×2880` PNG 原图 + Markdown 摘要 |
| `GEMINI_MODEL` | 可选 | 默认 `gemini-helium`（无需填写） |

> 提示：若使用 `PUSHPLUS_TOKEN` / `SERVERCHAN_SENDKEY` 在微信内直接加载高清海报大图，建议保持仓库为 **Public**，以便通过 jsDelivr CDN 加速国内访问 `latest/poster.png`；若使用私有仓库，推荐使用 `WECOM_WEBHOOK_URL`（或企业微信个人版 + 微信插件）原图直发。

### 2. 手动一键测试

进入仓库 **Actions → Daily SAP x AI Poster → Run workflow**：
* 首次测试可勾选 `mock = true`（不消耗 Gemini API），验证中文排版与微信推送是否畅通；
* 确认收到推送后，后续每天早上 08:00 会自动执行，并把 `data/seen_urls.json` 去重记录自动回写仓库。

---

## 本地运行指南

### 1. 创建虚拟环境并安装依赖

```bash
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

> **Linux 中文字体说明**：若在无桌面环境的 Linux 服务器运行，请安装 Noto CJK 字体避免乱码：
> ```bash
> sudo apt-get update && sudo apt-get install -y fonts-noto-cjk
> ```

### 2. 配置环境变量

```bash
cp .env.example .env
# 编辑 .env，填入 GEMINI_API_KEY（及可选的 PUSHPLUS_TOKEN）
```

### 3. 运行命令

```bash
# 1) Mock 模式（不消耗 API，不发微信，快速调试排版）
python main.py --mock

# 2) 完整流程（抓取 -> Gemini 提炼 -> 出图 -> 微信推送）
python main.py

# 3) 忽略历史去重（方便当天多次重跑测试）
python main.py --no-dedup

# 4) 仅重发微信推送（基于当日已生成的 output/YYYY-MM-DD/）
python main.py --notify-only
```

---

## 扩展预留

1. **外部实时搜索源**：`src/fetcher.py` 已抽象 `NewsSourceProvider` 基类并预留 `BraveSearchNewsProvider`；在 `config/sources.json` 开启 `search_providers.brave_search.enabled` 并设置 `BRAVE_SEARCH_API_KEY` 即可补充实时新闻。
2. **短视频自动合成**：每日产物 `output/YYYY-MM-DD/briefing.json` 已内置 `video_hook` 口播开场白及结构化条目，后续可直接新增 `src/video_generator.py` 消费该 JSON 和 `poster.png`。
