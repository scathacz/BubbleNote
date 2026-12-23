# BubbleNote

**A Bubble-Native Local-First Notebook — Replacing Heavy Folder/Table Note Apps with Frictionless Desktop Capture, Warm Social-Feed Reading, and Hybrid Semantic Memory Search.**

BubbleNote 是一种面向高频阅读、研究与日常思考的**新概念本地永久笔记本**：不再逼你在产生念头的 3 秒内建文件夹、起标题、填分类表，而是把每一条想法、摘录、截图、文件或 AI 解读都沉淀为一颗自带上下文的**原子气泡（Bubble）**；平时像发一条轻动态一样零阻力捕获，回看时像刷暖纸轻社交广场一样轻松，找旧资料时通过**本地 512 维离线语义向量 + FTS5 + LLM 混合检索**秒级还原。

---

## 核心特性

1. **零后台打扰、全按需桌面捕获（PyQt6 暖纸轻透浮层）**
   - 平时 0 定时截屏、0 后台轮询、几乎 0% CPU 占用；右上角仅挂一枚纯鼠标穿透的状态呼吸胶囊。
   - **`Alt + Q`（统一轻指令弹窗）**：先划词再按，自动无感抓选区（不破坏剪贴板）并经 Windows UI Automation 识别浏览器真实 URL / X `@handle`；未划词直接按，零截屏弹出宽敞手写窗，支持 `Ctrl + V` 粘贴截图/文件、拖拽文件、以及 `@人名` 和 `#标签` 行内快捷语法。
   - **`Alt + E`（120fps 区域框选截屏）**：无卡顿预烘焙遮罩截屏，松手直接把图表/公式/K 线切片带入弹窗。
   - **二选一分流**：`Enter` = 问 AI（留空回车默认分析选中内容，回复以轻透暖纸浮泡呈现，支持原地「追问」与一键「存为气泡」）；`Ctrl + Enter` = 0ms 纯本地落库。

2. **极简三空间分舱，零分类焦虑**
   - **`灵感`**：自己的原创思考与火花（未划词直接手打默认归入）。
   - **`情报`**：外部网页、论坛、论文摘录与 AI 解读（划词或框选默认归入）。
   - **`日常`**：待办事项、日常随笔与常驻备忘合一（支持右栏圆点勾选完成）。

3. **轻松社交媒体风格的暖纸 Web 输出端（`Alt + S` 一键直达）**
   - 彻底告别压迫感密集表格与复选框：三栏 Threads 风格轻线程布局 + 暖奶油纸配色；
   - 任何气泡的「续记」以细竖线串联成楼中楼时间线；右侧常驻独立的暖色「待办事项」卡片栏。

4. **十年开放永久存储 + 面向数万条笔记的三路混合语义记忆搜索**
   - **真源与索引彻底分离**：
     - 永久知识库 `BubbleVault`（可指向坚果云 / OneDrive / iCloud / Dropbox 同步目录）：仅存纯开放 UTF-8 `bubbles/YYYY/YYYY-MM.jsonl`、SHA256 去重的 `assets/YYYY-MM/`、专题 `syntheses/` 与每日自动生成的纯 Markdown 镜像 `mirror_md/`；
     - 本机加速索引库独立存于 `.cache/`（脱离同步盘，零 SQLite 锁冲突），内含中文双字/三字 FTS5 全文索引 + 本地离线 ONNX `BAAI/bge-small-zh-v1.5`（512 维 `float16`）语义向量矩阵，5 万条精确余弦检索仅约 4ms。
   - **问记忆 AI（点查 `lookup` + 广域拉全 `sweep` 双模式）**：
     - 既能精准回忆跨词旧方案（如*“我之前存的时序和定性融合方案是什么”*），也能一键拉全某主题近期观点（如*“把最近所有宏观观点都拉出来”*），严格基于个人笔记库带 `[#ID]` 溯源作答。

---

## 架构概览

```text
Desktop Input (PyQt6)                  Permanent Vault (Sync-Friendly Open Format)
  Alt+Q Smart Popover  ──┐              ~/BubbleVault/
  Alt+E 120fps Snip    ──┼── 0ms write ─► bubbles/YYYY/YYYY-MM.jsonl
  Floating AI Bubbles  ──┘              ├── assets/YYYY-MM/     (SHA256 deduped)
                                        ├── syntheses/          (topic summaries)
Local Web Output (FastAPI)              └── mirror_md/          (daily Markdown mirror)
  Alt+S -> http://127.0.0.1:8766
  ├── Warm Threads Feed + Todo Cards   Local Machine Index (Outside Cloud Sync)
  └── Ask Memory (RRF Hybrid Recall)    .cache/vault_*.db       (SQLite FTS5 + 512d Vec)
                                        .models/                (Offline ONNX BGE-zh)
```

---

## 快速开始（Windows 10 / 11，Python 3.10+）

### 1. 安装依赖

```powershell
git clone https://github.com/scathacz/BubbleNote.git
cd BubbleNote
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

### 2. 配置环境变量（BYOK，可选）

不配置 API Key 时，**记笔记、贴图/文件、全文搜索、本地离线语义向量检索与 Web 界面均 100% 离线可用**。如需开启 AI 解读、原地追问、异步识别发言人与 LLM 记忆总结：

```powershell
copy .env.example .env
```

编辑 `.env`（已被 `.gitignore` 严格排除，不会上传到 Git）：

```env
BUBBLENOTE_VAULT_DIR=~/BubbleVault
BUBBLENOTE_API_KEY=your_api_key_here
BUBBLENOTE_BASE_URL=https://api.openai.com/v1
BUBBLENOTE_MAIN_MODEL=gpt-4o-mini
BUBBLENOTE_FAST_MODEL=gpt-4o-mini
```

支持任意 OpenAI 兼容接口（OpenAI、Google Gemini OpenAI 兼容端点、DeepSeek、OpenRouter、Ollama、vLLM 等）。首次启动本地向量检索时，会自动下载约 90MB 的 `BAAI/bge-small-zh-v1.5` ONNX 模型至 `.models/`，此后纯离线运行。

### 3. 启动运行

- **一键启动（桌面浮层 + 本地 Web 笔记台）**：双击 `start_all.bat`，或命令行运行：
  ```powershell
  python main.py --with-web
  ```
- **分离部署（推荐常驻用户，如配合 PM2）**：
  ```powershell
  # 终端 1：启动 Web 笔记台与后台向量引擎
  python -m uvicorn web_app:app --host 127.0.0.1 --port 8766

  # 终端 2：启动桌面热键捕获端
  pythonw main.py
  ```

---

## 快捷键一览

| 快捷键 | 动作 |
| :--- | :--- |
| `Alt + Q` | 打开轻指令弹窗（有划词自动带入原文与网址；无划词直接手写/贴图） |
| `Alt + E` | 120fps 拖拽框选屏幕任意区域截屏进入弹窗 |
| `Alt + S` | 打开本地 Web 笔记台 (`http://127.0.0.1:8766`) |
| `Alt + C` | 清空桌面上所有临时悬浮气泡 |
| `Enter`（弹窗内） | 问 AI（留空回车默认解读选区或图片） |
| `Ctrl + Enter`（弹窗内） | 0ms 记一泡到本地永久库 |
| `Ctrl + V`（弹窗内） | 粘贴剪贴板截图、图片或本地文件附件 |

---

## 隐私与安全说明

- 所有笔记、图片与文档附件 100% 存储在你指定的本地目录（`BubbleVault`），无任何第三方托管数据库。
- 仅在你主动点击「问 AI」「问记忆」或开启异步发言人识别时，才向你自己配置的 `BUBBLENOTE_BASE_URL` 发起请求。
- `.env`、`settings.json`、`.cache/`、`.models/`、`*.jsonl` 与 `*.db` 均已默认写入 `.gitignore`。

## License

[MIT](LICENSE)
