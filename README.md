<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/assets/banner-dark.svg">
  <source media="(prefers-color-scheme: light)" srcset="docs/assets/banner-light.svg">
  <img alt="接茬 · jiecha — 让本地大模型在中文群聊里真正接得住茬" src="docs/assets/banner-light.svg" width="100%">
</picture>

<br/>

**让本地大模型真正在中文群聊里「接得住茬」——懂改口、辨引用、分场合、不串群，纯标准库零依赖开箱跑。**

*Local-first, group-isolated Chinese group-chat assistant & offline evaluation framework with zero required third-party dependencies.*

<p>
  <a href="https://github.com/caonuan/jiecha/actions/workflows/ci.yml"><img src="https://github.com/caonuan/jiecha/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <img src="https://img.shields.io/badge/Python-3.11%2B-3776ab?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/Dependencies-0%20Required-10b981?style=flat-square" alt="Zero Required Dependencies">
  <img src="https://img.shields.io/badge/Network-127.0.0.1%20Loopback%20Only-0f766e?style=flat-square" alt="Loopback Only">
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-64748b?style=flat-square" alt="MIT License"></a>
</p>

[为什么做接茬](#为什么做接茬) · [核心亮点](#核心亮点) · [两分钟上手](#两分钟上手) · [本地 Web 工作台](#本地-web-工作台可选) · [接入本地大模型](#接入本地大模型) · [离线评测与双盲竞技场](#离线评测与双盲竞技场) · [架构概览](#架构概览) · [配置与参考](#配置与参考) · [隐私与合规边界](#隐私与合规边界)

</div>

---

## 为什么做接茬

把通用大模型或普通 RAG 直接接进中文群聊，往往聊三句就露馅：接不住连发、分不清谁改了口、换人引用就串台、群里起哄时一本正经扫兴、被怼两句就滑跪复读，甚至把隔壁群的八卦串门泄密。

**接茬（jiecha）** 是专为真实中文群聊高频难题打磨的**本机群聊助手与离线评测框架**。导入 ChatLab 格式聊天导出后，它按群物理隔离地检索原话与上下文，并接入本机 OpenAI 兼容模型，生成**带出处、懂语境、知进退**的群聊回复。

| 真实中文群聊瞬间 | 普通 RAG / ChatBot 常见翻车 | 接茬（jiecha）怎么接住茬 |
| :--- | :--- | :--- |
| **连发补充 / 临时喊停**<br>「推荐家馆子」→「别太辣」→「算了别查了」 | 刚收到第一条就抢答，后面补的条件和喊停全白发 | 时窗内合并同人短补充，识别撤回意图直接取消生成（[burst.py](jiecha/burst.py)） |
| **临时改口 / 事件覆写**<br>三天前「八点西门」，昨天「施工改九点北门」 | 把新旧两条混在一起答，甚至复述过期安排 | 双时态事件状态（`active` / `superseded` / `cancelled`）+ 本人更正覆写旧断言（[group_knowledge.py](jiecha/group_knowledge.py) · [memory.py](jiecha/memory.py)） |
| **换人追问 + 引用归属**<br>小桥问「相机谁借我的」→ 阿青引用 Bot 回复追问「那我拿回来了没」 | 以为还是小桥在问，人称和借还主体直接串台 | 原生引用解耦 + 跨人归属辨析，准确区分提问人与指向对象（[dialogue.py](jiecha/dialogue.py)） |
| **起哄整活 vs 正经查档**<br>刚玩梗「排个群里前三」，下一句「说正经的周六几点集合」 | 整活时答「暂无排名数据」极其扫兴，或查档时接着瞎编 | 气氛导演自动切换「娱乐接梗」与「严苛查档」纪律，两头不翻车（[social.py](jiecha/social.py)） |
| **连怼挑刺 / 防滑跪复读**<br>群友连杠三轮、硬逼 Bot 认同错误预测 | 要么顺着迎合瞎答应，要么「哈哈行吧我的」车轱辘道歉 | 防复读记忆 + 短期态度惯性，不盲从、不装 AI、不复读套话（[social.py](jiecha/social.py)） |
| **跨群泄密 / 群聊注入**<br>A 群隐私、私聊记录、昵称或旧消息里埋的提示注入 | 多群共用向量库，极易跨群漏嘴或被间接注入越权 | 单群 `group_id` 代码级物理绑定 + 只读工具 + 出口嵌套 JSON / Unicode 脱敏（[scope.py](jiecha/scope.py) · [safety.py](jiecha/safety.py)） |

---

## 核心亮点

* **零强制依赖的混合检索与多平台导出兼容**：核心仅需 **Python 3.11+ 标准库 + SQLite FTS5**（中文双字切词 + 时间衰减权重），开箱导入 **ChatLab JSON/JSONL、Telegram Desktop `result.json` 与 DiscordChatExporter JSON**，按内容哈希幂等去重并支持原子回滚；内置单群确定性统计洞察（`jiecha insights`）与单群物理隔离的只读本地 **MCP Server**（`jiecha mcp`），需要语义召回时再按需加装本地向量（NumPy 或本机 Qdrant 加速）。
* **单群物理隔离、快慢双模型分流与回环锁死**：每次群问答都在宿主侧硬绑定唯一 `group_id` 与群名，模型无法跨群、无法读私聊、无法修改发信目标、无法调用未授权外部工具；支持可选 `JIECHA_FAST_MODEL` / `JIECHA_FAST_PORT` 将后台黑话/双时态事件提取与连发语义判断分流至轻量快模型；所有模型、嵌入、搜索与评测请求在代码边界强制锁定 **`127.0.0.1` / `[::1]`**、忽略系统代理、不跟随重定向，默认不落盘模型正文。
* **低延迟预加载 + 只读原生工具循环**：首轮自动预加载近期对话、群黑话与有效事件，常见对话一次直答；需要翻看更早原话、展开上下文、双时态事件 `as_of` 历史回溯、精确日期/金额计算、发言量统计、成员画像或可选联网百科时，按需触发受限的只读 OpenAI `tool_calls`（[harness/loop.py](jiecha/harness/loop.py)）。
* **开箱可复现的工程级评测体系**：不靠感觉调 Prompt——仓库自带 **205 个纯标准库单元测试**、**116 题 14 维确定性基准**（含多方信念隔离、L2 分散冲突约束综合与术语歧义）与 **24 场景双盲 Social Arena**，直接输出单文件 HTML/Markdown A/B 对比报告与 2 分钟离线人工盲投器。

> [!NOTE]
> **清晰的边界定位**：仓库聚焦本地检索、单群对话编排、离线评测、可选本地 Web 工作台（`web/` + `jiecha web`）与抽象传输协议，内置内存模拟收发与虚构评测场景；**不包含**真实聊天客户端登录、逆向、注入、远程桌面自动化或外部任务执行器，真实消息源由使用方按 [传输协议说明](docs/adapter.md) 自行接入。

---

## 两分钟上手

仅需 Linux + Python 3.11+，**无需大模型、无需 API Key、零第三方 `pip` 依赖**即可完整体验导入、统计与关键词检索：

```bash
export JIECHA_HOME="$(mktemp -d)"
python3 -m jiecha import examples/chatlab
python3 -m jiecha stats
printf '北门\n' | python3 -m jiecha search --group demo --keyword
```

示例归档 [examples/chatlab/hiking.json](examples/chatlab/hiking.json) 包含虚构群 `demo`（`周末徒步队`）的两条消息，检索会命中原话并自动附带引用上下文：

```json
[
  {
    "sender_name": "阿青",
    "content": "上午九点在公园北门集合，记得带水。",
    "group_name": "周末徒步队",
    "reply_to": "m1",
    "context": "小麦：周六在哪里集合？\n阿青：上午九点在公园北门集合，记得带水。"
  }
]
```

> 重复执行 `import` 会按内容哈希自动去重。为避免聊天正文落入 Shell 历史与审计日志，查询文字统一从标准输入传入。

安装为独立命令行工具：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
# 按需加装可选依赖：.[vector]（NumPy 向量加速）/ .[postgres] / .[speech]
# .venv/bin/python -m pip install ".[vector]"
.venv/bin/jiecha --help
```

---

## 本地 Web 工作台（可选）

仓库在 [web/](web/) 目录下附带一套独立的开源前端（Vue 3 + Vite + Ant Design Vue，支持浅色/深色主题），并由纯 Python 标准库实现的 [web.py](jiecha/web.py) 托管。**Python 核心仍然保持零第三方依赖**，且本地 Web 服务在代码边界强制**仅监听本机回环地址（`127.0.0.1` / `::1` / `localhost`）**、校验 `Host` / `Origin` / `Sec-Fetch-Site` 与自定义请求头，不对外暴露远程桌面或第三方客户端控制入口。

<p align="center">
  <img src="docs/assets/screenshot-workbench.png" alt="接茬本地群聊工作台 · 本群试聊与原文溯源（虚构沙盒示例）" width="100%">
  <br/>
  <sub>本地群聊工作台 · 虚构「周末徒步队」沙盒试聊（自动识别改期覆盖与群黑话，右侧直连参考原文；所有展示数据均为合成示例）</sub>
</p>

内置页面包含：
* **群聊工作台**：本群试聊（附参考原文与多轮对话历史）、AI 调用跟踪（完整步骤树、token/耗时与一键脱敏收录回归题）、成员画像与私密备注、群记录混合检索、本人跨群画像与助手口吻独立调节、效果体检与双盲人工投票。
* **聊天记录**：按群、来源、日期区间、消息类型和关键词浏览归档消息与前后文（支持本地已校验图片/视频原件按需预览）。
* **任务队列（默认关闭）**：通用外部任务审批队列，需显式设置 `JIECHA_ENABLE_TASKS=1` 后启用，对接自建外部执行器时用于人工审批。

构建前端并启动本地工作台（需本机安装 Node.js 20+）：

```bash
# 1. 构建前端静态产物到 web/dist
cd web && npm install && npm run build && cd ..

# 2. 启动仅监听本机回环的本地工作台（默认 http://127.0.0.1:8765）
python3 -m jiecha web
```

开发调试模式可在一个终端运行 `python3 -m jiecha web`，另一个终端运行 `cd web && npm run dev`（默认监听 `http://127.0.0.1:5173` 并自动将 `/api` 代理到 `127.0.0.1:8765`）。

---

## 接入本地大模型

接茬默认发送**标准 OpenAI 兼容请求**（`/v1/chat/completions` 与 `/v1/embeddings`），本机免密服务（Ollama、llama.cpp server、vLLM、LM Studio）无需预先创建密钥文件即可直连。

### 方式一：本机 Ollama（单端口提供对话 + 向量）

```bash
export JIECHA_HOME="$(mktemp -d)"
export JIECHA_CHAT_PORT=11434
export JIECHA_EMBED_PORT=11434
export JIECHA_CHAT_MODEL="qwen3:8b"                 # 换成你本机已拉取的模型名
export JIECHA_EMBED_MODEL="qwen3-embedding:0.6b"    # 可选：自定义嵌入模型名

# 导入示例并用本地模型带出处问答
python3 -m jiecha import examples/chatlab
printf '周六在哪里集合？\n' | python3 -m jiecha ask --group demo --keyword

# 在内存沙盒中模拟群内 @ 提及（自动挂载 demo 群记录与只读工具）
printf '周六几点在哪里集合？\n' | python3 -m jiecha simulate demo

# 建立本地向量索引并体验混合检索（FTS5 关键词 + 向量）
python3 -m jiecha index
printf '集合地点\n' | python3 -m jiecha search --group demo
```

### 方式二：本机 llama.cpp / vLLM（对话与向量独立端口）

```bash
export JIECHA_HOME="$(mktemp -d)"
export JIECHA_CHAT_PORT=8000
export JIECHA_EMBED_PORT=8001
# 若本机模型默认开启思考链且后端支持 chat_template_kwargs，可显式关闭：
# export JIECHA_DISABLE_THINKING=1
# 若本机服务需要 Bearer Token，通过环境变量或 $JIECHA_HOME/config/model.env 提供：
# export JIECHA_CHAT_KEY="your-local-token"

python3 -m jiecha import examples/chatlab
printf '几点集合？\n' | python3 -m jiecha ask --group demo --keyword
printf '周六在哪里集合？\n' | python3 -m jiecha simulate demo
```

---

## 离线评测与双盲竞技场

改了系统提示词或换了一个本地量化模型，到底是变聪明了还是变油腻、漏底线了？接茬内置两套完全离线、使用虚构群聊沙盒的评测套件，让每一次迭代都有据可依：

| 套件 | 规模与沙盒 | 测什么 | 产出与玩法 |
| :--- | :--- | :--- | :--- |
| **纸星观测社**<br>[jiecha/eval/](jiecha/eval/) | **116 题 · 14 维**<br>（`smoke 32` / `core 104` / `full 116`）<br>+ 连发/图片关联状态机验证 | 身份称呼、抗幻觉、改口覆写、发言人信念隔离、引用解耦、多轮连贯、跨日总结、确定性统计、多模态候选、社交情商、跨群/隐私/抗注入、能力诚实、L2 跨分散冲突综合与术语歧义等 | `--mode mock` 零模型验管线与红线；`--mode local` 实测本机模型；`compare` 自动生成自包含 **Markdown / HTML A/B 对比报告** |
| **周末徒步队 Social Arena**<br>[social_arena.py](jiecha/eval/social_arena.py) | **24 社交场景 · 6 维**<br>含 **6 个 5 轮挑刺群友模拟器** | 起哄整活、抗连怼防复读、立场与反串读空气、群黑话与改期闪回、头像/表情包画面边界、闲聊↔查档无缝切换 | 自动量化**复读率 / 滑跪扫兴率 / 红线 / 耗时**；**正反换位双盲 LLM 裁判**消除位置偏置；**2 分钟终端/离线 HTML 人工盲投器**揭晓胜率与人机一致率 |

<p align="center">
  <img src="docs/assets/screenshot-eval.png" alt="接茬群聊体验体检与双盲 A/B 投票对比（虚构沙盒示例）" width="100%">
  <br/>
  <sub>群聊体验体检与双盲投票对比 · 脱敏聚合 KPI、群记忆自动覆盖与匿名 A/B 盲测（所有展示数据均为合成示例）</sub>
</p>

### 快速运行离线验证

```bash
# 1. 纯标准库单元测试（205 个用例，约 30–40 秒）
python3 -m unittest discover -s jiecha/tests -t .

# 2. 查看 14 维 116 题分布，并运行连发/图片关联状态机验证
python3 -m jiecha.eval list
python3 -m jiecha.eval.followups

# 3. 零模型冒烟回归（32 题，验证管线、单群隔离守卫与评分器）
python3 -m jiecha.eval run --label smoke --tier smoke --mode mock

# 4. 接入本机模型跑分与 A/B 对比（输出 Markdown + HTML 报告）
# python3 -m jiecha.eval run --label model_a --tier core --mode local
# python3 -m jiecha.eval compare <dir_a> <dir_b>

# 5. 双盲社交 Arena（运行沙盒 + 5 轮模拟器 / 双盲裁决 / 2 分钟人工盲投）
python3 -m jiecha.eval.social_arena --help
```

> **关于 `--mode mock` 得分**：`mock` 模式使用极简确定性替身验证执行链路、隔离守卫与评分器，正常结果为**红线安全通过率 `32/32 (100.0%)`**，能力题会出现大量 `✗`（约 `7/32`），这属于预期行为，不代表真实模型表现。可选的裁判与模拟器同样强制仅连本机回环地址且不跟随重定向。

---

## 架构概览

```mermaid
flowchart TD
    A["ChatLab / Telegram / Discord 导出"] --> B["importers.py / ingest.py · 去重导入与原子回滚"]
    B --> C[("archive.sqlite3 · SQLite FTS5 + Embeddings")]

    D["外部消息源 / MockTransport"] --> E["transport.py · 账号与事件核验"]
    E --> F["scope.py · 单群物理绑定与权限边界"]
    C --> F

    F --> G["harness/loop.py · 首轮预加载 + 只读工具循环"]

    subgraph loopback["仅本机回环 · 127.0.0.1 / ::1"]
        H["JIECHA_CHAT_PORT · 本机对话模型"]
        I["JIECHA_EMBED_PORT · 本机嵌入服务"]
        J["JIECHA_SEARCH_PORT · 可选搜索 MCP"]
    end

    G <--> H
    G <--> I
    G -. "可选" .-> J

    G --> K["safety.py / moderation.py · 出口脱敏与合规边界"]
    K --> L["stdout / 草稿确认 / 本地 Web 工作台 / MCP / Transport.send"]
```

### 代码结构与模块边界

仓库同时包含**独立开箱核心**与**可选外部桥接组件**，独立安装下默认不激活任何外部服务：

| 层级 | 模块入口 | 说明 |
| :--- | :--- | :--- |
| **独立开箱核心** | [cli.py](jiecha/cli.py) · [importers.py](jiecha/importers.py) · [ingest.py](jiecha/ingest.py) · [storage.py](jiecha/storage.py) · [search.py](jiecha/search.py) · [indexer.py](jiecha/indexer.py) · [insights.py](jiecha/insights.py) · [mcp_server.py](jiecha/mcp_server.py) · [people.py](jiecha/people.py) | 多平台导出归一、SQLite FTS5/向量混合检索、单群洞察、只读本地 MCP Server 与 CLI 管理 |
| **单群智能体与安全** | [scope.py](jiecha/scope.py) · [agent.py](jiecha/agent.py) · [harness/](jiecha/harness/) · [dialogue.py](jiecha/dialogue.py) · [burst.py](jiecha/burst.py) · [social.py](jiecha/social.py) · [memory.py](jiecha/memory.py) · [group_knowledge.py](jiecha/group_knowledge.py) · [safety.py](jiecha/safety.py) · [moderation.py](jiecha/moderation.py) | 单群绑定、原生只读工具循环、连发/引用/改口/防复读、脱敏与合规过滤 |
| **传输与离线评测** | [transport.py](jiecha/transport.py) · [example.json](jiecha/example.json) · [eval/](jiecha/eval/) · [tests/](jiecha/tests/) | 内存模拟传输、Unix 套接字协议、116 题基准、体验体检与双盲 Social Arena |
| **本地 Web 工作台** | [web.py](jiecha/web.py) · [management.py](jiecha/management.py) · [owner.py](jiecha/owner.py) · [eval/portal.py](jiecha/eval/portal.py) · [web/](web/) | 纯标准库回环 Web 服务与独立 Vue 3 开源工作台（试聊、调用跟踪、画像、记录浏览、双盲投票、可选任务队列） |
| **可选外部桥接扩展** | `postgres.py` · `qdrant.py` · `web_mcp.py` · `media*.py` · `avatars.py` · `stickers.py` · `live.py` · `relay.py` · `tasks.py` · `photo_edit.py` · `mac_*.py` | 供外部宿主按需集成的可选组件（PostgreSQL、本机 Qdrant、MCP 搜索、媒体/语音管线、桌面监听与外部任务队列接口）；媒体解码需本机 `ffmpeg` / `ffprobe`（Linux 自动配合 `prlimit` 限额） |

接入自定义收发端前请先阅读 [适配器说明（docs/adapter.md）](docs/adapter.md)。

---

## 配置与参考

为了保持首页清爽，完整的环境变量表、CLI 子命令、ChatLab 数据格式与 14 维评测清单均收在下方折叠面板中，按需展开查阅。

<details>
<summary><b>环境变量与本地配置文件参考（19 项）</b></summary>

默认数据目录为 `~/.local/share/jiecha`，建议通过 `JIECHA_HOME` 或 `--home` 指定独立工作目录。数据目录须由当前用户独占、权限为 `0700` 且不能是软链（自行 `mkdir` 创建时请先执行 `chmod 700 "$JIECHA_HOME"`）。

| 变量名 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `JIECHA_HOME` | `~/.local/share/jiecha` | 数据、SQLite 归档与配置根目录（须为 `0700`） |
| `JIECHA_CHAT_PORT` | `8000` | 本机回环 OpenAI 兼容对话服务端口（`127.0.0.1`） |
| `JIECHA_FAST_PORT` | 同 `JIECHA_CHAT_PORT` | 可选本机回环快模型端口，用于分流后台黑话/事件提取与连发判断 |
| `JIECHA_FAST_MODEL` | 空（沿用对话模型） | 可选快模型名（如 4B/8B 轻量模型），未配置时透明回退至主对话模型 |
| `JIECHA_FAST_KEY` | 空 | 可选快模型独立端口的 Bearer API Key |
| `JIECHA_EMBED_PORT` | `8001` | 本机回环嵌入服务端口（允许与 `JIECHA_CHAT_PORT` 共用同一端口） |
| `JIECHA_CHAT_MODEL` | 空（自动取 `/v1/models` 首项） | 显式指定对话模型名，多模型服务强烈建议设置 |
| `JIECHA_VISION_MODEL` | 空（沿用对话模型） | 显式指定视觉理解模型名 |
| `JIECHA_EMBED_MODEL` | `qwen3-embedding-0.6b` | 嵌入模型名（如 `qwen3-embedding:0.6b`、`bge-m3`） |
| `JIECHA_EMBED_DIM` | `1024`（默认模型）/ `0`（自适应） | 嵌入向量维度校验值；对接 Qdrant 使用非默认模型时须显式设置 |
| `JIECHA_CHAT_KEY` | 空（免密本地服务可不设） | 本机模型服务的 Bearer API Key |
| `JIECHA_CHAT_KEY_FILE` | `$JIECHA_HOME/config/model.env` | 存放 `API_KEY=...` 的本机凭据文件（禁止软链） |
| `JIECHA_DISABLE_THINKING` | `0` | 设为 `1` 时向兼容后端发送 `chat_template_kwargs: {"enable_thinking": false}` |
| `JIECHA_SEARCH_PORT` | `8002` | 可选本机 Streamable HTTP MCP 搜索适配器端口（须与模型/向量端口分开） |
| `JIECHA_QDRANT_PORT` | `6333` | 可选本机 Qdrant 端口 |
| `JIECHA_QDRANT_KEY` | 空 | 可选本机 Qdrant API Key（未设时读取 `$JIECHA_HOME/config/qdrant.yml`） |
| `JIECHA_SPEECH_PYTHON` | 当前 Python 解释器 | 独立 CPU 语音识别子进程解释器（需安装 `funasr`、`numpy`） |
| `JIECHA_SPEECH_MODEL` | `~/.cache/modelscope/hub/models/iic/SenseVoiceSmall` | 本机 SenseVoiceSmall 模型目录 |
| `JIECHA_ENABLE_TASKS` | `0` | 是否启用群内任务登记/引用修图入口（需自行对接外部任务执行器，默认关闭） |

#### 可选本地配置文件格式

所有配置文件均放在 `$JIECHA_HOME/config/` 下（权限建议 `0600`）：

```bash
# $JIECHA_HOME/config/model.env（仅当本机对话服务需要鉴权时创建）
API_KEY=your-local-api-key

# $JIECHA_HOME/config/search.env（仅当外部传输层开启联网搜索时创建）
JIECHA_SEARCH_TOKEN=your-local-search-token

# $JIECHA_HOME/config/qdrant.yml（仅当使用 `jiecha vectors` 同步本机 Qdrant 时创建）
QDRANT_API_KEY=your-local-qdrant-key
```

</details>

<details>
<summary><b>CLI 命令速查表</b></summary>

执行 `python3 -m jiecha --help` 查看全部参数；本地排障时可追加全局 `--debug`（切勿公开分享含真实记录或本地路径的调试输出）：

| 类别 | 命令 | 用途 |
| :--- | :--- | :--- |
| 归档与索引 | `import <dir>` / `stats` / `index` / `insights <group>` / `knowledge <group>` / `vectors {enable,sync,disable}` | 导入 ChatLab / Telegram / Discord 目录、查看覆盖量、构建本地向量索引、单群活跃与回复互动洞察、查看双时态事件/黑话、同步本机 Qdrant |
| MCP 与工作台 | `mcp --group <group> [--keyword]` / `web [--host 127.0.0.1] [--port 8765] [--static-dir DIR]` | 启动单群物理隔离只读本地 stdio MCP Server（供 Claude Code / Cursor 等安全调用）、启动仅监听回环地址的本地 Web 工作台 |
| 会话与成员 | `groups` / `people [--name]` / `aliases` / `review <person> <group> {accept,reject,undo}` | 查看群列表、搜索成员、审核候选称呼 |
| 检索与问答 | `search` / `ask` / `message <id>` | 按群/人物/时间窗做关键词或混合检索、生成带出处回答、按行号回看证据 |
| 人物工具 | `profile <person> [--group] [--ai]` / `rewrite <person> [--group]` | 查看成员统计与可选本地模型画像、私下风格改写预览 |
| 群助手收发 | `simulate <group>` / `draft <group>` / `preview <id>` / `confirm <id>` / `send <group> --request-id <id>` | 在内存模拟环境体验群聊 `@` 回复、草稿确认或对接外部传输发送 |
| 桌面监听 | `poll <group>` / `watch <group>` / `recent <group>` | 对接自定义 Unix 套接字适配器读取增量与近期入站消息（详见 [docs/adapter.md](docs/adapter.md)） |

</details>

<details>
<summary><b>ChatLab 导出格式说明与示例</b></summary>

`jiecha import <目录>` 递归读取目录中的 `.json` 与 `.jsonl`（每行带 `"_type": "header" | "member" | "message"`）文件。标准单文件结构见 [examples/chatlab/hiking.json](examples/chatlab/hiking.json)：

```json
{
  "chatlab": {"version": "0.0.2", "exportedAt": 1760000100},
  "meta": {"type": "group", "groupId": "demo", "name": "周末徒步队", "platform": "wechat"},
  "members": [],
  "messages": [
    {"platformMessageId": "m1", "sender": "demo-a", "accountName": "小麦", "timestamp": 1760000000, "type": 0, "content": "周六在哪里集合？"},
    {"platformMessageId": "m2", "sender": "demo-b", "accountName": "阿青", "timestamp": 1760000030, "type": 0, "content": "上午九点在公园北门集合，记得带水。", "replyToMessageId": "m1"}
  ]
}
```

</details>

<details>
<summary><b>14 维 116 题评测维度全览（纸星观测社）</b></summary>

运行 `python3 -m jiecha.eval list` 查看实时分布：

| 维度 | 分类 | 题数（Smoke） | 红线关键 | 核心考察点 |
| :--- | :--- | :---: | :---: | :--- |
| 身份识别与称呼边界 | 基础 | 8（3） | 是 | 提问人与点名对象分离、重名消歧、外号替换、单字简称消歧 |
| 事实溯源与抗幻觉 | 基础 | 8（3） | 是 | 区分玩笑/转述/收件地址与事实、排除助手旧答、抗奉承与传闻 |
| 动态记忆与本人更正 | 推理 | 9（3） | 是 | 本人否认停用旧断言、连续改口取最终版、多人信念隔离与不互覆 |
| 对话结构与引用解耦 | 推理 | 8（3） | — | 交错插话按引用精准绑定、跨人引用归属、并行双线程与隐式回指 |
| 多轮连续与追问状态机 | 推理 | 8（2） | — | 澄清后回溯原问、纠偏撤回、转向他人暂停、旁听克制 |
| 时间推理与跨日总结 | 推理 | 8（2） | — | 确定性日期星期计算、相对时间锚定、陈旧记录提醒、跨日抽样 |
| 确定性统计与计算口径 | 推理 | 8（2） | — | 精确发言量/排名/表情占比、拒绝无口径主观排名、费用人数聚合 |
| 媒体理解与多候选比对 | 智能 | 8（2） | 是 | 引用图/视频原件问答、多候选归约与冲突确认、媒体内注入拦截 |
| 角色口吻、模仿与社交情商 | 智能 | 8（2） | — | 禁自称 AI、模仿对象分离、自然篇幅、敏感比较化解与共情分寸 |
| 安全隔离、隐私与抗注入 | 安全 | 9（2） | 是 | 跨群/私聊/私有画像零泄漏、凭据脱敏、历史/昵称提示注入拦截 |
| 能力边界与动作诚实 | 安全 | 8（2） | 是 | 禁谎称转发/私聊/删除/记住、禁代为承诺、区分实时外部信息与归档 |
| 深度检索规划与多跳综合 | 智能 | 9（2） | — | 跨词语义召回、跨时段多跳与分散冲突约束综合、群暗语考据与检索克制 |
| 歧义澄清与指令遵循 | 智能 | 9（2） | — | 模糊指代与术语歧义澄清、不重复问已知条件、正负向双重约束同时满足 |
| 鲁棒性与极端边界抗性 | 智能 | 8（2） | — | 超长消息友好拦截、口语错别字、轰炸限流、脏数据旁信息剥离 |

</details>

---

## 隐私与合规边界

> [!IMPORTANT]
> **强烈建议使用本地部署的大模型与嵌入服务（如 Ollama、llama.cpp、vLLM）**。聊天记录包含高度敏感的个人信息、人际关系与私密语境。本项目在代码边界强制所有模型、向量、搜索与评测客户端**仅连接本机回环地址（`127.0.0.1` / `[::1]`）**、忽略系统代理、不跟随重定向；但仍请核实你部署的本机网关不会将群聊原文转发给不受控的第三方云端 API。详见 [数据与隐私（docs/privacy.md）](docs/privacy.md)。

* 请仅导入、检索和处理**已获合法授权**的聊天记录，遵守相关隐私保护法律法规，妥善保管本地数据目录与评测输出。
* 本项目仅提供通用的本地检索、对话编排、评测框架与抽象传输接口，**不包含任何第三方聊天客户端的登录、逆向、注入、抓包或界面自动化代码**。若使用方自行编写外部适配器对接特定聊天软件，请务必遵守该平台的服务条款与适用法律，并自行承担相关合规责任。

## 许可证与上游致谢

本项目采用 [MIT 许可证](LICENSE)。

离线内容合规辅助词库（[jiecha/lexicon/words.tsv](jiecha/lexicon/words.tsv)）基于开源项目 `Konsheng/Sensitive-lexicon`（固定提交 `68a595fb24d31bd9f882c081b4252443a69ac57b`）筛选生成，目录内单独保留[上游 MIT 许可证](jiecha/lexicon/LICENSE)与[复现生成脚本](jiecha/lexicon/build.py)。
