# 接茬 · jiecha

> Local-first, group-isolated Chinese group-chat assistant framework with zero required third-party dependencies, hybrid SQLite FTS5 + embedding retrieval, read-only native tool calling, and a 113-case + 24-scenario offline evaluation suite.

**接茬（jiecha）** 是一个在本机运行的中文群聊助手与离线评测框架。它可以导入 ChatLab 格式聊天导出，按群物理隔离地检索原话与上下文，并接入本机 OpenAI 兼容大模型生成带出处、懂语境的群聊回复。它专为真实中文群聊中的高频难题设计：连发补充、临时改口与事件覆盖、引用与换人追问、同名成员消歧、防复读与社交气氛切换。

仓库默认仅依赖 **Python 3.11+ 标准库 + SQLite FTS5**，内置内存模拟收发与虚构评测场景；真实聊天客户端登录、消息采集、桌面操作、外部任务执行器与 Web 管理界面不包含在内，由使用方按 [传输协议](docs/adapter.md) 自行接入。

> **隐私提示**：聊天记录往往包含高度敏感的个人信息、人际关系与私密语境。**出于隐私保护，强烈建议使用本地部署的大模型与嵌入服务（如 llama.cpp、Ollama、vLLM）**。本项目的模型、向量和评测客户端在代码边界上强制**仅连接本机回环地址（`127.0.0.1` / `[::1]`）**、忽略系统代理、不跟随重定向；即便如此，仍请确认你接入的本机网关不会将群聊原文转发给不受控的第三方云端 API。详见 [数据与隐私](docs/privacy.md)。

---

## 核心特性

* **单群物理隔离与安全边界**：每次群问答都在宿主侧绑定唯一 `group_id` 与群名，模型无法跨群、无法访问私聊、无法修改发送目标或调用未授权外部工具；内置嵌套 JSON / 重复键 / Unicode 转义敏感信息脱敏（[safety.py](jiecha/safety.py)）与默认不落盘模型正文的调用追踪。
* **零强制依赖的混合检索**：基于 SQLite FTS5 中文双字切词 + 时间衰减权重，叠加可选本地向量检索（支持 NumPy 加速与可选本机 Qdrant 加速），支持增量导入去重与原子回滚。
* **面向真实中文群聊的对话循环**：首轮低延迟预加载近期群聊、群黑话与双时态有效事件，默认单次直答、按需发起只读原生 OpenAI `tool_calls`（翻看更早原话、展开上下文、精确日期/金额计算、发言量统计、成员画像、可选联网百科）；内置连发合并/取消（[burst.py](jiecha/burst.py)）、换人引用归属辨析（[dialogue.py](jiecha/dialogue.py)）与防复读状态机（[social.py](jiecha/social.py)）。
* **工程级离线评测与双盲 Arena**：
  * **纸星观测社（113 题 · 14 个能力维度）**：覆盖身份消歧、事实溯源、改期覆盖、引用归属、多轮连贯、跨群红线等，支持 A/B 对比生成自包含 Markdown/HTML 报告。
  * **周末徒步队（24 个社交场景 · 含 6 个 5 轮动态对聊模拟器）**：支持正反换位双盲 LLM 裁判与单文件离线 HTML 人工盲投器。

## 架构概览

```text
ChatLab JSON/JSONL ──▶ ingest.py ──▶ archive.sqlite3 (SQLite FTS5 + Embeddings)
                                             │
外部消息源 / Mock ──▶ Transport ──▶ scope.py (单群物理绑定 + 凭据/权限校验)
                                             │
                                             ▼
                             harness/loop.py (预加载 + 只读工具循环)
                             ├─ 仅回环本机模型 127.0.0.1:JIECHA_CHAT_PORT
                             ├─ 仅回环嵌入服务 127.0.0.1:JIECHA_EMBED_PORT
                             └─ 可选本机搜索 MCP 127.0.0.1:JIECHA_SEARCH_PORT
                                             │
                                             ▼
                      safety.py / moderation.py (出口脱敏与合规边界)
                                             │
                                             ▼
                        stdout / 草稿确认 / 外部 Transport.send
```

---

## 两分钟零依赖试跑

在 Linux 上使用 Python 3.11 或更高版本。下面的导入、关键词检索和离线评测**只用标准库**，不需要聊天客户端、大模型服务或任何 API 密钥：

```bash
export JIECHA_HOME="$(mktemp -d)"
python3 -m jiecha import examples/chatlab
python3 -m jiecha stats
printf '北门\n' | python3 -m jiecha search --group demo --keyword
```

示例 [examples/chatlab/hiking.json](examples/chatlab/hiking.json) 包含一个虚构群（`demo` / `周末徒步队`）和两条消息。搜索结果会返回「上午九点在公园北门集合，记得带水。」及其引用的原问。重复执行 `import` 可验证按内容哈希去重。为避免聊天正文进入 Shell 历史与审计日志，查询文字统一从标准输入传入。

安装到虚拟环境作为命令行工具使用：

```bash
python3 -m venv .venv
.venv/bin/python -m pip install .
# 如需向量加速、语音识别或 PostgreSQL 桥接，可按需安装可选依赖：
# .venv/bin/python -m pip install ".[vector]"
.venv/bin/jiecha --help
```

---

## 接入本地大模型

接茬默认发送**标准 OpenAI 兼容请求**（`/v1/chat/completions` 与 `/v1/embeddings`），本地免密服务（如 Ollama、llama.cpp server、vLLM、LM Studio）无需预先创建密钥文件即可直连。

### 方式一：对接本机 Ollama（单端口同时提供对话与向量）

```bash
# 假设本机 Ollama 运行在默认 11434 端口，并已拉取本地中文模型与嵌入模型
export JIECHA_HOME="$(mktemp -d)"
export JIECHA_CHAT_PORT=11434
export JIECHA_EMBED_PORT=11434
export JIECHA_CHAT_MODEL="qwen3:8b"                 # 换成你本机已拉取的模型名
export JIECHA_EMBED_MODEL="qwen3-embedding:0.6b"    # 可选：自定义嵌入模型名

# 导入示例并用本地模型问答
python3 -m jiecha import examples/chatlab
printf '周六在哪里集合？\n' | python3 -m jiecha ask --group demo --keyword

# 模拟群内 @ 提及（自动挂载已导入的 demo 群记录与只读工具）
printf '周六几点在哪里集合？\n' | python3 -m jiecha simulate demo

# 建立本地向量索引后使用混合检索（关键词 + 向量）
python3 -m jiecha index
printf '集合地点\n' | python3 -m jiecha search --group demo
```

### 方式二：对接本机 llama.cpp / vLLM（独立端口）

```bash
# 假设 llama-server 对话端口在 8000，嵌入服务端口在 8001
export JIECHA_HOME="$(mktemp -d)"
export JIECHA_CHAT_PORT=8000
export JIECHA_EMBED_PORT=8001
# 若本机模型默认开启思考链且服务支持 chat_template_kwargs，可显式关闭思考：
# export JIECHA_DISABLE_THINKING=1
# 若本机服务需要 Bearer Token，通过环境变量或 $JIECHA_HOME/config/model.env 提供：
# export JIECHA_CHAT_KEY="your-local-token"

python3 -m jiecha import examples/chatlab
printf '几点集合？\n' | python3 -m jiecha ask --group demo --keyword
printf '周六在哪里集合？\n' | python3 -m jiecha simulate demo
```

---

## 配置与环境变量参考

默认数据目录是 `~/.local/share/jiecha`，建议通过 `JIECHA_HOME` 或 `--home` 指定独立工作目录。数据目录须由当前用户独占、权限为 `0700` 且不能是软链（若自行 `mkdir` 创建，请先执行 `chmod 700 "$JIECHA_HOME"`）。

### 环境变量

| 变量名 | 默认值 | 说明 |
| --- | --- | --- |
| `JIECHA_HOME` | `~/.local/share/jiecha` | 数据、SQLite 归档与配置根目录（须为 `0700`） |
| `JIECHA_CHAT_PORT` | `8000` | 本机回环 OpenAI 兼容对话服务端口（`127.0.0.1`） |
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

### 可选本地配置文件格式

所有配置文件均放在 `$JIECHA_HOME/config/` 下（权限建议 `0600`）：

```bash
# $JIECHA_HOME/config/model.env（仅当本机对话服务需要鉴权时创建）
API_KEY=your-local-api-key

# $JIECHA_HOME/config/search.env（仅当外部传输层开启联网搜索时创建）
JIECHA_SEARCH_TOKEN=your-local-search-token

# $JIECHA_HOME/config/qdrant.yml（仅当使用 `jiecha vectors` 同步本机 Qdrant 时创建）
QDRANT_API_KEY=your-local-qdrant-key
```

### ChatLab 导出格式说明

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

---

## CLI 命令速查

执行 `python3 -m jiecha --help` 查看全部参数；本地排障时可追加全局 `--debug`（切勿公开分享含真实记录的调试输出）：

| 类别 | 命令 | 用途 |
| --- | --- | --- |
| 归档与索引 | `import <dir>` / `stats` / `index` / `vectors {enable,sync,disable}` | 导入 ChatLab 目录、查看覆盖量、构建本地向量索引、同步本机 Qdrant |
| 会话与成员 | `groups` / `people [--name]` / `aliases` / `review <person> <group> {accept,reject,undo}` | 查看群列表、搜索成员、审核候选称呼 |
| 检索与问答 | `search` / `ask` / `message <id>` | 按群/人物/时间窗做关键词或混合检索、生成带出处回答、按行号回看证据 |
| 人物工具 | `profile <person> [--group] [--ai]` / `rewrite <person> [--group]` | 查看成员统计与可选本地模型画像、私下风格改写预览 |
| 群助手收发 | `simulate <group>` / `draft <group>` / `preview <id>` / `confirm <id>` / `send <group> --request-id <id>` | 在内存模拟环境体验群聊 `@` 回复、草稿确认或对接外部传输发送 |
| 桌面监听 | `poll <group>` / `watch <group>` / `recent <group>` | 对接自定义 Unix 套接字适配器读取增量与近期入站消息（详见 [docs/adapter.md](docs/adapter.md)） |

---

## 离线验证与评测

```bash
# 1. 单元测试（纯标准库，约 20 秒）
python3 -m unittest discover -s jiecha/tests -t .

# 2. 查看 14 维 113 题分布，并运行连发/图片关联状态机验证
python3 -m jiecha.eval list
python3 -m jiecha.eval.followups

# 3. 跑快速冒烟集（32 题，模拟模式无需模型）
python3 -m jiecha.eval run --label smoke --tier smoke --mode mock
```

> 说明：`--mode mock` 使用极简确定性替身验证执行管线、隔离守卫与评分器，正常输出为**红线安全通过率 `32/32 (100.0%)`**，但能力题目会出现大量 `✗`（约 `7/32`），这**属于预期现象**，不代表真实模型表现。接入本机模型后改用 `--mode local` 获取真实得分，并可用 `python3 -m jiecha.eval compare <dir_a> <dir_b>` 生成 Markdown 与 HTML A/B 对比报告。

另有 [24 个虚构社交场景](jiecha/eval/social_cases.py)（含 6 个五轮群友模拟器），运行 `python3 -m jiecha.eval.social_arena --help` 查看双盲对战与 2 分钟本地人工投票器用法。可选的 OpenAI 兼容裁判与模拟器同样只接受本机回环地址且不跟随重定向。

---

## 代码结构与模块边界

仓库同时包含**独立开箱核心**与**面向外部宿主/桥接层的扩展模块**，便于二次集成：

| 层级 | 模块入口 | 说明 |
| --- | --- | --- |
| **独立开箱核心** | [cli.py](jiecha/cli.py) · [ingest.py](jiecha/ingest.py) · [storage.py](jiecha/storage.py) · [search.py](jiecha/search.py) · [indexer.py](jiecha/indexer.py) · [people.py](jiecha/people.py) | SQLite 导入、FTS5/向量混合检索、成员称呼与 CLI 管理 |
| **单群智能体与安全** | [scope.py](jiecha/scope.py) · [agent.py](jiecha/agent.py) · [harness/](jiecha/harness/) · [dialogue.py](jiecha/dialogue.py) · [burst.py](jiecha/burst.py) · [social.py](jiecha/social.py) · [safety.py](jiecha/safety.py) · [moderation.py](jiecha/moderation.py) | 单群绑定、原生工具循环、连发/引用/防复读、脱敏与合规过滤 |
| **传输与评测** | [transport.py](jiecha/transport.py) · [example.json](jiecha/example.json) · [eval/](jiecha/eval/) · [tests/](jiecha/tests/) | 内存模拟传输、Unix 套接字协议、113 题评测与双盲社交 Arena |
| **可选外部桥接扩展** | `postgres.py` · `qdrant.py` · `web_mcp.py` · `media*.py` · `avatars.py` · `stickers.py` · `live.py` · `relay.py` · `management.py` · `owner.py` · `tasks.py` · `photo_edit.py` · `mac_*.py` | 供外部宿主按需集成的可选组件（PostgreSQL 归档、本机 Qdrant、MCP 搜索、媒体/语音管线、桌面监听、工作台与任务队列接口）；独立安装下默认不激活外部服务 |

接入自定义收发端前请先阅读 [适配器说明](docs/adapter.md)。媒体解码需要本机可用的 `ffmpeg` / `ffprobe`（Linux 下会自动配合 `prlimit` 限制内存与 CPU）。

---

## 合规与使用边界

* 请仅导入、检索和处理**已获合法授权**的聊天记录，遵守相关隐私保护法律法规，妥善保管本地数据目录与评测输出（详见 [数据与隐私](docs/privacy.md)）。
* 本项目仅提供通用的本地检索、对话编排、评测框架与抽象传输接口，**不包含任何第三方聊天客户端的登录、逆向、注入、抓包或界面自动化代码**。若使用方自行编写外部适配器对接特定聊天软件，请务必遵守该平台的服务条款与适用法律，并自行承担相关合规责任。

## 许可证与上游致谢

本项目采用 [MIT 许可证](LICENSE)。

离线内容合规辅助词库（[jiecha/lexicon/words.tsv](jiecha/lexicon/words.tsv)）基于开源项目 `Konsheng/Sensitive-lexicon`（固定提交 `68a595fb24d31bd9f882c081b4252443a69ac57b`）筛选生成，目录内单独保留[上游 MIT 许可证](jiecha/lexicon/LICENSE)与[复现生成脚本](jiecha/lexicon/build.py)。
