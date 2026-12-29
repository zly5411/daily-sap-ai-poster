# daily-sap-ai-poster

每日 **SAP × 全球 AI** 中文高清资讯海报与 9:16 口播短视频自动生成 + 微信推送工具。

流程：**抓取最新 SAP & 全球 AI RSS 资讯 → Gemini API 结构化中文提炼（Pydantic Schema）→ Playwright 渲染 1080×1440 (`2x`) 高清海报 + 1080×1920 竖屏口播短视频（`edge-tts` / Gemini TTS + FFmpeg 动态中文字幕）→ 自动推送到个人微信 / 企业微信**。

---

## 目录结构

```text
daily-sap-ai-poster/
├── .github/workflows/
│   └── daily-poster.yml      # GitHub Actions 每天北京时间 07:17 避峰定时运行 + 微信推送
├── .env.example              # 环境变量配置模板
├── requirements.txt          # Python 依赖（google-genai, playwright, edge-tts 等）
├── main.py                   # 统一命令行入口
├── config/
│   └── sources.json          # SAP & 全球 AI RSS 源清单（预留 Brave Search 扩展位）
├── data/
│   └── seen_urls.json        # 本地 URL 去重记录（运行后自动生成）
├── src/
│   ├── models.py             # Pydantic 数据模型（含 url、video_hook、spoken_script）
│   ├── fetcher.py            # RSS 抓取、48h 时间窗口回退、去重与可扩展 Provider 接口
│   ├── summarizer.py         # Gemini Interactions API 结构化输出 + --mock 样例
│   ├── renderer.py           # 跨平台中文字体检测 + Jinja2 + Playwright 2x 海报截图
│   ├── video_generator.py    # 9:16 竖屏分镜 + edge-tts / Gemini TTS + FFmpeg 字幕合成
│   └── notifier.py           # 个人微信（PushPlus / Server酱）与企业微信推送（含原文链接与视频链接）
├── templates/
│   ├── poster.html           # 现代科技杂志风（深蓝 × 暖白）3:4 竖版海报模板
│   └── video_slide.html      # 9:16 竖屏口播短视频分镜模板（适配视频号/抖音/小红书）
└── output/
    └── YYYY-MM-DD/           # 每日归档（briefing.json / poster.html / poster.png / daily_video.mp4）
```

---

## 零服务器自动部署：GitHub Actions 每日定时推送

仓库已内置 [daily-poster.yml](.github/workflows/daily-poster.yml)：
* 默认每天 **北京时间 07:17**（`cron: "17 23 * * *"`，主动避开全球整点及 UTC `00:00` 拥堵高峰）自动触发；
* 自动生成高清海报 + 9:16 口播短视频（默认使用免费 `edge-tts`，**0 新增 Gemini API 额度消耗**）；
* 短视频自动上传至滚动 GitHub Release `latest-video`（仅保留最近 7 天，不撑大 Git 仓库），并在微信推送中附带一键下载链接。

### 1. 配置 GitHub Secrets / Variables

打开 GitHub 仓库 → **Settings → Secrets and variables → Actions**：

**Secrets（密钥）**：

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `GEMINI_API_KEY` | 必填（正式运行） | Google AI Studio 获取的 Gemini API Key |
| `PUSHPLUS_TOKEN` | 推荐（个人微信） | 微信扫码登录 [PushPlus](https://www.pushplus.plus) 获取 Token |
| `SERVERCHAN_SENDKEY` | 可选（个人微信） | [Server酱](https://sct.ftqq.com) SendKey |
| `WECOM_WEBHOOK_URL` | 可选（原图直发） | 企业微信群机器人 Webhook |

**Variables（可选，按需切换配音引擎）**：

| Variable 名称 | 默认值 | 说明 |
| --- | --- | --- |
| `TTS_PROVIDER` | `edge` | `edge`（免费微软神经语音，0 额度）或 `gemini`（走 `GEMINI_API_KEY`） |
| `EDGE_TTS_VOICE` | `zh-CN-YunyangNeural` | 免费中文新闻主播男声（也可换 `zh-CN-XiaoxiaoNeural` 女声） |
| `GEMINI_TTS_MODEL` | `gemini-3.8-flash-lite-tts` | `TTS_PROVIDER=gemini` 时使用的 Gemini TTS 模型 |

### 2. 手动测试与临时开关
* **手动测试**：进入仓库 **Actions → Daily SAP x AI Poster → Run workflow**，可按需勾选 `mock`、`no_dedup`、`with_video`。
* **随时暂停**：在同一页面点击右上角 `...` → **Disable workflow** 即可关闭定时推送。

---

## 本地运行指南

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
# Linux 还需安装中文字体与 FFmpeg：
# sudo apt-get update && sudo apt-get install -y fonts-noto-cjk ffmpeg

cp .env.example .env
# 编辑 .env 填入 GEMINI_API_KEY

# 1) Mock 模式生成海报 + 9:16 口播短视频（免 API）
python main.py --mock --with-video

# 2) 完整流程（抓取 -> Gemini 提炼 -> 海报 + 短视频 -> 微信推送）
python main.py --with-video

# 3) 切换为 Gemini TTS 配音
python main.py --with-video --tts-provider gemini
```
