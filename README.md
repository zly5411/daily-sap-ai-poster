# daily-sap-ai-poster

每日 **SAP × 全球 AI** 一源多发自动生产流水线（3:4 海报 + 3 分钟 9:16 口播短视频 + 微信公众号一键复制排版页 + 小红书 8 图轮播 + 微信推送），严格保持 **每日仅 1 次 Gemini API 调用 + 0 额外费用**。

流程：**抓取最新 SAP & 全球 AI RSS 资讯（3000 字原文提取）→ Gemini API 一次生成 3 分钟「2 深 + 4 精」结构化中文剧本与多平台文案 → Playwright 渲染 3:4 高清海报 + 小红书 8 图轮播（ZIP）+ 公众号纯内联排版页（GitHub Pages）+ 9:16 口播短视频（`edge-tts +10%` + 发音词典 + 防遮挡字幕）→ 自动推送到个人微信 / 企业微信**。

---

## 目录结构

```text
daily-sap-ai-poster/
├── .github/workflows/
│   └── daily-poster.yml        # GitHub Actions 每天北京时间 06:47 避峰定时运行（约 07:00~07:10 送达）
├── .env.example                # 环境变量配置模板
├── requirements.txt            # Python 依赖（google-genai, playwright, edge-tts 等）
├── main.py                     # 统一命令行入口
├── config/
│   ├── sources.json            # SAP & 全球 AI RSS 源清单（预留 Brave Search 扩展位）
│   └── pronunciation_map.json  # 仅作用于 TTS 的发音词典（SAP/ABAP/BTP/Joule/Claude 等）
├── data/
│   └── seen_urls.json          # 本地 URL 去重记录（运行后自动生成）
├── src/
│   ├── models.py               # Pydantic 数据模型（2 深 + 4 精、mid_rehook、多平台文案）
│   ├── fetcher.py              # RSS 抓取（3000 字截断）、48h 窗口回退与本地去重
│   ├── summarizer.py           # Gemini Interactions API 结构化输出（5 条内容铁律）+ --mock
│   ├── renderer.py             # 2x 海报、小红书 8 图轮播 + ZIP、公众号纯内联 HTML 渲染
│   ├── video_generator.py      # 9:16 分镜 + edge-tts +10% + 防孤字/MarginV=440 字幕 + 时长日志
│   └── notifier.py             # 个人微信（PushPlus / Server酱）与企业微信一源多发推送
├── templates/
│   ├── poster.html             # 现代科技杂志风（深蓝 × 暖白）3:4 竖版海报模板
│   ├── wechat_article.html     # 公众号纯内联 CSS 排版页（顶部悬浮一键复制按钮 + 一线体感占位）
│   ├── xhs_slide.html          # 小红书 3:4 大字号 8 图轮播模板（封面 + 6 单卡 + 总结尾页）
│   ├── xhs_preview.html        # 小红书 8 图手机端预览页（直连 Release 原图，支持长按存相册 + 复制文案）
│   └── video_slide.html        # 9:16 竖屏口播短视频分镜模板（适配视频号/小红书）
├── assets/
│   └── README.md               # 可选轻 BGM 放置说明（放入 bgm.mp3 即自动 -26dB 循环铺底 + 2s 淡出）
├── latest/                     # 最新一日 poster.png / briefing.json / wechat.html / xhs.html
└── output/
    └── YYYY-MM-DD/             # 每日完整归档（海报、wechat.html、xhs.html、xhs_slides/、ZIP、MP4）
```

---

## 零服务器自动部署：GitHub Actions + GitHub Pages

仓库已内置 [daily-poster.yml](.github/workflows/daily-poster.yml)：
* 默认每天 **北京时间 06:47**（`cron: "47 22 * * *"`，避开整点/半点及 UTC `00:00` 拥堵高峰，约 **07:00~07:10** 送达）自动触发；
* 自动生成 3:4 海报、9:16 递进高亮口播短视频（3 状态帧平滑切换 + 可选 `assets/bgm.mp3` 轻铺底 + 免费 `edge-tts +10%`，**0 新增 API 额度**）、小红书 8 图轮播（ZIP + 8 张独立原图 + 手机预览页）与公众号排版页；
* 视频（`.mp4`）、小红书图包（`xhs-slides-YYYY-MM-DD.zip`，保留最近 7 天）及最新 8 张独立原图（`01_cover.png` ~ `08_outro.png`，每日覆盖不膨胀）均托管在滚动 GitHub Release `latest-video`，不撑大 Git 仓库；
* 公众号排版页（`latest/wechat.html`）与小红书 8 图手机预览页（`latest/xhs.html`）同步至 GitHub Pages，启用 Pages（**Settings → Pages → Deploy from a branch → `main` / `(root)`**）后即可直接打开复制或长按存图。

### 1. 配置 GitHub Secrets / Variables

打开 GitHub 仓库 → **Settings → Secrets and variables → Actions**：

**Secrets（密钥）**：

| Secret 名称 | 是否必填 | 说明 |
| --- | --- | --- |
| `GEMINI_API_KEY` | 必填（正式运行） | Google AI Studio 获取的 Gemini API Key |
| `PUSHPLUS_TOKEN` | 推荐（个人微信） | 微信扫码登录 [PushPlus](https://www.pushplus.plus) 获取 Token |
| `SERVERCHAN_SENDKEY` | 可选（个人微信） | [Server酱](https://sct.ftqq.com) SendKey |
| `WECOM_WEBHOOK_URL` | 可选（原图直发） | 企业微信群机器人 Webhook |

**Variables（可选，按需切换配音引擎或视频时长）**：

| Variable 名称 | 默认值 | 说明 |
| --- | --- | --- |
| `TTS_PROVIDER` | `edge` | `edge`（免费微软神经语音，0 额度）或 `gemini`（走 `GEMINI_API_KEY`） |
| `EDGE_TTS_VOICE` | `zh-CN-YunyangNeural` | 免费中文新闻主播男声（也可换 `zh-CN-XiaoxiaoNeural` 女声） |
| `EDGE_TTS_RATE` | `+10%` | Edge TTS 口播语速 |
| `VIDEO_MODE` | `deep` | `deep`（约 3 分钟深度版）或 `short`（约 90 秒速览版） |
| `GEMINI_TTS_MODEL` | `gemini-3.8-flash-lite-tts` | `TTS_PROVIDER=gemini` 时使用的 Gemini TTS 模型 |

### 2. 手动测试与临时开关
* **手动测试**：进入仓库 **Actions → Daily SAP x AI Poster → Run workflow**，可按需选择 `video_mode`（`deep`/`short`）并勾选 `mock`、`no_dedup`、`with_video`、`with_xhs_slides`。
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

# 1) 快速试听 TTS 专业词发音（约 6~8 秒音频，免 API）
python main.py --test-tts

# 2) Mock 模式测试（默认 deep 3 分钟版；传 --video-mode short 可切 90 秒速览版）
python main.py --mock --with-video
python main.py --mock --with-video --video-mode short

# 3) 完整生产流程（抓取 -> Gemini 提炼 -> 全平台产物 -> 微信推送）
python main.py --with-video --with-wechat --with-xhs-slides
```
