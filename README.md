# daily-sap-ai-poster

每日 **SAP × 全球 AI** 中文高清资讯海报自动生成工具（MVP）。

流程：**抓取最新 SAP & 全球 AI RSS 资讯 → Gemini API 结构化中文提炼（Pydantic Schema）→ Jinja2 + Playwright 无头 Chromium 渲染 1080×1440 (`2x`) 高清 PNG 海报**。

---

## 目录结构

```text
daily-sap-ai-poster/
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
│   └── renderer.py           # 跨平台中文字体检测 + Jinja2 + Playwright 2x 截图
├── templates/
│   └── poster.html           # 现代科技杂志风（深蓝 × 暖白）3:4 竖版海报模板
└── output/
    └── YYYY-MM-DD/           # 每日归档（briefing.json / poster.html / poster.png）
```

---

## 快速开始

### 1. 创建虚拟环境并安装依赖

```bash
python3 -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
playwright install chromium
```

> **Linux 中文字体说明**：若在无桌面环境的 Linux 服务器运行，建议确保已安装 Noto CJK 字体，避免中文方块乱码：
> ```bash
> sudo apt-get update && sudo apt-get install -y fonts-noto-cjk
> ```

### 2. 配置环境变量

```bash
cp .env.example .env
# 编辑 .env，填入你的 GEMINI_API_KEY
```

默认模型为官方最新快速通用模型 **`gemini-helium`**（原 `gemini-2.5-flash` 已废弃），可通过 `.env` 中的 `GEMINI_MODEL` 自由切换。

### 3. 运行命令

```bash
# 1) Mock 模式（不消耗 API，快速调试排版）
python main.py --mock

# 2) 完整流程（抓取 -> Gemini 提炼 -> 输出 briefing.json / poster.html / poster.png）
python main.py

# 3) 忽略历史去重（方便当天多次重跑测试）
python main.py --no-dedup

# 4) 指定日期归档目录
python main.py --mock --date 2026-12-28
```

---

## 扩展预留

1. **外部实时搜索源**：`src/fetcher.py` 已抽象 `NewsSourceProvider` 基类并预留 `BraveSearchNewsProvider`；在 `config/sources.json` 开启 `search_providers.brave_search.enabled` 并设置 `BRAVE_SEARCH_API_KEY` 即可补充实时新闻。
2. **短视频自动合成**：每日产物 `output/YYYY-MM-DD/briefing.json` 已内置 `video_hook` 口播开场白及结构化条目，后续可直接新增 `src/video_generator.py` 消费该 JSON 和 `poster.png`。
