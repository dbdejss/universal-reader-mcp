# Universal Reader MCP

一套**跨 AI 客户端通用**（Antigravity / Cursor / Claude Code）的内容读取 MCP Server 与 Agent Skill：丢入任意**文章/帖子链接**或**视频链接**（支持抖音、B站、YouTube、小红书等），自动提取正文或**音画联合理解视频内容**，让你的 AI 工具直接读懂并输出结构化总结。

## 核心能力

- **文章 / 帖子阅读 (`read_article`)**：`httpx + trafilatura` 直连提取干净 Markdown，遇到 JS 动态渲染或反爬自动降级到 `r.jina.ai`。
- **视频多模态增强模式 (`read_video`)**：
  - **增强模式（配置 `GEMINI_API_KEY`）**：通过 `yt-dlp` 下载轻量 MP4，直接送入 Gemini 原生视频多模态理解——**同时看清每一帧画面操作、屏幕文字与听懂口播语音**，特别适合软件操作教程、PPT 讲解与抖音短视频。
  - **自动降级模式（无需 Key）**：优先提取官方/自动字幕（或本地 `faster-whisper` ASR），配合 `ffmpeg` 按场景变化抽取关键帧截图（可选接 OpenAI 兼容 VLM 识图）。
- **智能路由 (`read_url`)**：支持直接粘贴移动端分享口令（如抖音 `复制打开抖音... https://v.douyin.com/...`），自动提取 URL 并分派给文章或视频管线。
- **三端通用**：标准 MCP `stdio` 协议（并预留 `streamable-http` 远程部署模式）+ 通用 `SKILL.md`。

---

## 快速开始（给 GitHub 其他用户）

### 方式 0：一句话让 AI 帮你装好（Windows，推荐）

前提：电脑已安装 [Git](https://git-scm.com/download/win) 和 [Python 3.10+](https://www.python.org/downloads/)（安装时勾选 Add to PATH）。

把下面这段话直接发给 **Claude Code / Cursor / Antigravity** 的 Agent：

```text
帮我安装 GitHub 上的 https://github.com/dbdejss/universal-reader-mcp ：
1. 克隆到 D:\AI\universal-reader-mcp（目录已存在就先 git pull 更新）；
2. 在项目目录运行 powershell -ExecutionPolicy Bypass -File .\scripts\install_all_clients.ps1 -EnableBridge；
3. 告诉我脚本最后提示的下一步，并提醒我在 .env 里填 GEMINI_API_KEY，不要把 .env 内容打印出来。
```

安装脚本会自动完成：创建虚拟环境并安装依赖、生成 `.env` 和浏览器桥接令牌、接入 Antigravity / Cursor / Claude Code 三端 MCP、设置浏览器桥接服务开机自启。

**装完后还需要你手动做两件事**（AI 无法替你操作）：
1. 在 `.env` 里填入 `GEMINI_API_KEY`（[免费获取](https://aistudio.google.com/apikey)），开启「看画面 + 听口播」的增强模式；
2. 如需读取**抖音 / 小红书**：Chrome 打开 `chrome://extensions` → 开启「开发者模式」→「加载已解压的扩展程序」选择项目里的 `browser-extension` 目录 → 在扩展设置页填入 `http://127.0.0.1:8765` 和 `.env` 里的 `BRIDGE_TOKEN`。

最后重启你的 AI 工具，粘贴一个视频链接试试。

### 方式 A：使用 `uvx` 一行命令接入（无需手动建环境，不含浏览器桥接）

在 **Cursor**（`~/.cursor/mcp.json`）、**Claude Code**（`~/.claude.json`）或 **Antigravity**（`~/.gemini/config/mcp_config.json`）中添加：

```json
{
  "mcpServers": {
    "universal-reader": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/dbdejss/universal-reader-mcp",
        "universal-reader"
      ],
      "env": {
        "GEMINI_API_KEY": "你的_GEMINI_API_KEY"
      }
    }
  }
}
```

### 方式 B：本地克隆并一键接入三端（Windows）

```powershell
git clone https://github.com/dbdejss/universal-reader-mcp.git
cd universal-reader-mcp
# 自动生成 .env、安装依赖、接入三端；-EnableBridge 同时设置浏览器桥接开机自启
powershell -ExecutionPolicy Bypass -File .\scripts\install_all_clients.ps1 -EnableBridge
# 然后编辑 .env 填入 GEMINI_API_KEY
```

---

## 环境变量说明（`.env`）

| 变量名 | 是否必填 | 说明 |
|---|---|---|
| `GEMINI_API_KEY` | 推荐 | 启用视频增强模式（原生看画面 + 听语音） |
| `GEMINI_MODEL` | 可选 | 默认 `gemini-2.5-flash` |
| `VLM_API_KEY` / `VLM_BASE_URL` / `VLM_MODEL` | 可选 | 备用 OpenAI 兼容视觉模型（如 Qwen-VL / GPT-4o），用于关键帧识图 |
| `COOKIES_FILE` | 可选 | 浏览器导出的 `cookies.txt` 路径，用于需登录态的抖音/B站/小红书视频 |
| `MAX_VIDEO_SIZE_MB` | 可选 | 单次下载视频体积上限，默认 `100` |
| `BRIDGE_TOKEN` | 桥接必填 | 浏览器桥接令牌，安装脚本自动生成，需填入 Chrome 扩展设置页 |
| `BRIDGE_URL` / `BRIDGE_TIMEOUT` / `BRIDGE_MAX_PER_MINUTE` | 可选 | 桥接地址（默认 `http://127.0.0.1:8765`）、单次等待秒数（默认 150）、每分钟上限（默认 6） |
| `MCP_AUTH_TOKEN` | 远程模式必填 | 远程 HTTP 模式的 Bearer 鉴权密钥 |

## 远程部署模式（可选）

```bash
universal-reader --transport streamable-http --host 0.0.0.0 --port 8000
```

---

## 各平台支持情况与常见问题（FAQ）

### 1. 为什么小红书链接能看到文案，但视频画面提示需要登录？
这是**小红书平台的风控策略**，并非本工具异常：
- **小红书文案 / 标题 / 标签**：本工具通过 `r.jina.ai` 降级通道可正常读取公开笔记的文字内容。
- **小红书视频流**：小红书网页端对未登录访客会强制重定向到登录页（`/login`），因此**不提供登录态 Cookie 时无法拉取视频画面**。
- **解决方法**：如需解析小红书视频画面（或部分仅登录可见的 B站 1080P / 抖音视频），在浏览器登录对应平台后，使用浏览器扩展（如 `Get cookies.txt LOCALLY`）导出 Netscape 格式的 `cookies.txt`，然后在 `.env` 中配置：
  ```env
  COOKIES_FILE=D:\AI\universal-reader-mcp\cookies.txt
  ```
  > 注：`.gitignore` 已默认忽略 `cookies.txt` 与 `.env`，不会在 `git push` 时泄露你的账号信息。

### 2. 各平台开箱即用支持一览

| 平台 / 类型 | 免登录开箱即用 | 说明 |
|---|---|---|
| **网页文章 / 博客 / GitHub / 技术文档** | ✅ 直接支持 | `httpx + trafilatura` 直连提取，动态页自动降级 `r.jina.ai` |
| **YouTube** | ✅ 直接支持 | `yt-dlp` 解析字幕与视频流 |
| **B站（Bilibili）** | ✅ 直接支持 | 支持常规视频与字幕；高码率/大会员内容可配 `COOKIES_FILE` |
| **抖音（Douyin）** | ⚠️ 需浏览器桥接 | 网页端有动态签名风控，`yt-dlp` / 无头浏览器 / cookies.txt 基本都会 403；请启用下方「浏览器桥接模式」 |
| **小红书（图文 / 文案）** | ✅ 直接支持 | 可直接提取标题、作者、正文文案与话题标签 |
| **小红书（视频画面）** | ⚠️ 需浏览器桥接 | 平台强制登录墙拦截未登录视频流，启用浏览器桥接并在 Chrome 登录后即可解析 |

### 3. 需要额外安装 `ffmpeg` 或下载 Playwright 浏览器吗？
- **不需要手动安装 `ffmpeg`**：项目内置了 `imageio-ffmpeg`，会自动提供 `ffmpeg` 二进制用于视频合并与关键帧抽帧。
- **不需要执行 `playwright install`**：Windows 下会优先复用系统自带的 **Microsoft Edge** 或 **Google Chrome** 进行浏览器渲染兜底（Linux 无桌面服务器环境如需兜底，再执行一次 `playwright install chromium` 即可）。


---

## 浏览器桥接模式（抖音 / 小红书等强风控平台）

抖音、小红书等平台的网页端有动态签名和风控，`yt-dlp` 和无头浏览器经常返回 403 或弹验证。
浏览器桥接模式**借用你自己的 Chrome**：在你已登录的浏览器里正常打开视频页面，读取页面播放器的真实播放地址再下载。
不伪造请求、不破解验证码；遇到登录或验证时，扩展会把标签页切到前台，**由你本人完成**。

```
AI 工具 ──MCP──> universal-reader ──HTTP──> 桥接服务(127.0.0.1:8765) ──WebSocket──> Chrome 扩展
                                                    ▲                                   │
                                                    └──────── 上传 mp4（取走即删）───────┘
```

### 1. 启动桥接服务
安装脚本已在 `.env` 中生成 `BRIDGE_TOKEN`。推荐设置为登录后无窗口自动启动（日志在 `bridge.log`）：
```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install_bridge_autostart.ps1
# 取消开机自启：加 -Uninstall
```
临时手动运行也可以：`.\.venv\Scripts\python.exe -m universal_reader.bridge.server`

### 2. 安装 Chrome 扩展
1. 打开 `chrome://extensions`，右上角开启「开发者模式」；
2. 点「加载已解压的扩展程序」，选择项目里的 `browser-extension` 目录（也可以从 [Releases](https://github.com/dbdejss/universal-reader-mcp/releases) 下载扩展 zip 解压后加载）；
3. 点扩展图标 →「打开设置」，填入桥接地址 `http://127.0.0.1:8765` 和 `.env` 里的 `BRIDGE_TOKEN`，保存；
4. 扩展弹窗显示「已连接桥接服务」即可。

### 3. 使用
在 Claude Code / Cursor / Gemini 里直接粘贴抖音分享文案或链接即可。解析顺序：
- 抖音 / 小红书 / 快手 / 西瓜：**优先走浏览器桥接**；
- 其他平台：`yt-dlp` → B站 API → 浏览器桥接 → 无头浏览器兜底。

### 4. 手机端接入（远程 MCP）
```powershell
.\scripts\start_local_tunnel.ps1
```
脚本会同时启动桥接服务、HTTP 版 MCP 和 Cloudflare 隧道，输出形如 `https://xxx.trycloudflare.com/mcp` 的地址。
在手机 Claude / ChatGPT 中添加自定义连接器，填该地址，鉴权使用 `.env` 里的 `MCP_AUTH_TOKEN`（Bearer）。

> 注意：桥接模式需要**电脑开机、Chrome 已打开并登录对应平台**。

### 使用边界
- 仅用于个人理解视频内容，视频文件被 MCP 取走后立即删除；
- 默认每分钟最多 6 条（`BRIDGE_MAX_PER_MINUTE`），请勿用于批量下载或搬运他人作品；
- 页面使用 blob / MSE 分片播放时暂不支持（会给出明确提示）。
