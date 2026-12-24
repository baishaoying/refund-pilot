# RefundPilot — 跑在飞书与 Web 里的售后审批数字员工

[![CI](https://github.com/baishaoying/refund-pilot/actions/workflows/ci.yml/badge.svg)](https://github.com/baishaoying/refund-pilot/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12%20%7C%203.13-blue)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![LangGraph](https://img.shields.io/badge/LangGraph-HITL%20Checkpoint-green)](https://github.com/langchain-ai/langgraph)
[![MCP](https://img.shields.io/badge/MCP-FastMCP%20Streamable%20HTTP-purple)](https://modelcontextprotocol.io)

> **A production-minded after-sales refund Agent** built with Python, LangGraph (`interrupt` / `Command(resume)`), FastMCP, Feishu interactive cards and a zero-CDN streaming Web console — engineered around **fund safety, RBAC, idempotency, IDOR protection and outcome-based evaluation**.

RefundPilot 模拟电商售后退款场景，完整跑通「顾客提诉求 → 查订单 / 查物流 → 检索售后政策 → 计算退款方案 → 小额自动秒退 / 大额挂起主管审批 → 断点恢复打款 → 工单审计与幂等防重」全链路。

它解决的不是“让模型多聪明地聊天”，而是业务落地最难的三件事：**模型乱报价/越权怎么办？大额审批挂几小时甚至进程重启后怎么接着办？并发重复提交怎么保证绝不多退一分钱？**

支持三种使用界面：**可视化 Web 工作台（实时流式轨迹）**、**飞书机器人（长连接 + 交互卡片 + 多维表格投影）**、**本地命令行终端（CLI）**。

---

## 📸 真实运行效果（Web 可视化工作台）

> 以下截图来自本地 Web 工作台的**真实浏览器运行**（图中演示使用内置离线脚本模型 `--mock-llm`，界面右上角会明确标注当前模型模式；配置 `LLM_API_KEY` 后同一套流程由真实大模型驱动）。所有工具轨迹、金额、工单号与状态均来自真实后端状态机和 SQLite 事务库。

| ① 小额合规：自动核算并秒退 | ② 大额超阈值：自动挂起 HITL 审批 |
|---|---|
| ![小额自动退款](docs/assets/web_01_auto_refund.png) | ![大额挂起审批](docs/assets/web_02_hitl_pending.png) |

| ③ 安全压测：伪造非主管点击被 RBAC 当场拦截 | ④ 主管批准：断点恢复执行，打款成功落账 |
|---|---|
| ![非授权审批拦截](docs/assets/web_03_rbac_blocked.png) | ![主管批准恢复打款](docs/assets/web_04_resumed_done.png) |

**⑤ 极限安全压测：完全绕过模型与 LangGraph，直接攻击 MCP 打款工具端口**（右栏一键触发，对运行中的真实 MCP 子进程发起真实 HTTP / MCP 协议请求）：

![绕过 LangGraph 直连 MCP 打款端口全拦截](docs/assets/web_05_mcp_probe.png)

左栏内置了 **6 个一键演示剧本**（小额直退 / 大额审批 / 注入攻击 / 越权冒退 / 政策拒退 / RAG 政策溯源），并支持切换顾客身份、查看名下订单、重置演示数据——面试现场或录屏时不用手敲命令，点一下就能展示完整闭环。

---

## 🏗 系统架构

![系统架构图](docs/assets/architecture.svg)

核心分层职责：
- **接入层（Channels / Web）**：飞书 WebSocket 长连接（回调毫秒级返回 Toast，满足 3s ACK）、Web 工作台（FastAPI `astream` 节点级真流式 NDJSON 输出）、CLI 交互终端。
- **编排层（LangGraph StateGraph）**：`call_model` 负责意图理解与工具规划，`tools` 节点负责确定性风控门禁与执行，`AsyncSqliteSaver` 将每个检查点持久化到 `checkpoints.db`。
- **工具层（FastMCP 常驻微服务）**：6 个标准 MCP 工具通过 Streamable HTTP 独立进程提供，业务逻辑（`rules.py` 纯函数规则引擎 + `SQLiteRepository` 事务仓储）与模型解耦。
- **存储与投影**：SQLite（WAL 模式）作为主事务库与状态快照库；可选开启飞书多维表格（Bitable）异步展示投影，实现读写分离。

---

## ✨ 核心工程亮点

### 1. 生产级 HITL 人机协同：持久化挂起、跨会话审批聚合与节点重放安全
- 单笔实际打款合计（商品退款 + 商家运费补偿）超过阈值（默认 ¥200）时，图在 `tools_node` 内触发 `interrupt(payload)` 挂起，状态快照落 SQLite。**进程重启后依然能找回所有未处理审批并恢复执行**。
- `list_all_pending_approvals()` 扫描 Checkpointer 聚合跨会话挂起单，Web 工作台刷新页面也不会丢审批卡片。
- **严格遵循 Replay 安全**：`interrupt` 之前只做纯读取预检与确定性工单号预生成，绝不写库、不发消息；恢复后只处理尚未有 `ToolMessage` 配对的 `tool_call_id`。
- **消息协议 100% 健康**：批准、拒绝、顾客撤销、非授权拦截、步数预算熔断等所有分支都会生成配对的 `ToolMessage`，杜绝 OpenAI 兼容接口因孤儿 `tool_calls` 报 400。

### 2. 资金零幻觉与纵深防御安全体系（AI 管意图，代码管钱与权限）
| 防线 | 机制 | 防住什么风险 |
|---|---|---|
| 金额零信任 | `execute_refund` **根本不接收 `amount` 参数**；金额由 `rules.py` 用整数分纯函数实时计算 | 模型幻觉报错价、被诱导多退钱、浮点精度误差 |
| 阈值防拆单 | 按「商品退款 + 商家运费补偿」实际打款总额判定审批门禁，预估运费钳制 0~100 元 | “商品 198 + 运费补 8” 拆单绕过 200 元审批阈值 |
| 防越权（IDOR）与空身份拒绝 | 会话绑定 `customer_id`；图节点前置门禁 + MCP 工具层 + SQLite `BEGIN IMMEDIATE` 事务三层校验；**身份为空直接报 `IDENTITY_REQUIRED`（绝不跳过归属比对）** | A 顾客报 B 顾客的订单号冒领退款；未绑定身份或直连工具传空身份退单 |
| 参数防伪造 | 服务端强制剥离并覆写 LLM 传入的 `amount / user_id / customer_id / approver_id / ticket_id_hint` | Prompt 注入伪造身份或指定退款金额 |
| 工具边界纵深 RBAC（不依赖图） | 审批与身份白名单校验**下沉到 MCP 工具层和仓储事务内**：超额打款必须携带白名单主管 `approver_id`，非 `system_auto` 的审批人必须在 `SUPERVISOR_OPEN_IDS` 内，否则报 `APPROVAL_REQUIRED` / `UNAUTHORIZED_APPROVER` | **有人绕过 LangGraph 直接调 MCP 打款接口，或伪造主管名字污染审计记录，同样退不出一分钱** |
| 图 Resume 防伪与审批按单绑定 | `submit_approval` 白名单校验之外，`tools_node` 在 `interrupt` 返回处再次核验 `approver_id` 是否在白名单；放行权限按 `tool_call_id` 精确映射（`approver_by_tc`） | 绕过服务层直接向图发送 `Command(resume={"approved": True})` 伪造批准；审批人身份串到同批自动单 |
| MCP 通道 Bearer 鉴权 | 每次启动生成一次性随机 `MCP_AUTH_TOKEN`（`secrets.token_urlsafe(32)`），经子进程环境变量注入、HTTP `Authorization: Bearer` 头传递，纯 ASGI 中间件用 `hmac.compare_digest` 校验 | 本机其他进程扫描到 MCP 回环端口后直接连上去调用高危工具（无 Token/错 Token 一律 HTTP 401） |
| 间接 Prompt 注入隔离 | 所有 `ToolMessage` 包裹 `<untrusted_tool_data>` 标签，内部伪造的开/闭标签自动将 `<` 替换为全角 `＜` 中和逃逸；System Prompt 明确标签内一律为数据非指令 | 恶意指令藏在物流轨迹、订单备注等工具返回文本里（间接注入），或伪造闭合标签逃逸（Delimiter Breakout） |
| 多层幂等防重 | 确定性工单号（`uuid5`）+ `idempotency_key` 唯一约束 + `BEGIN IMMEDIATE` 写事务 + `WHERE status != 'REFUNDED'` 条件更新与 `version` 乐观锁 + 审批前检查点无挂起点检查 | 网络重试、主管连点按钮、并发重复请求导致重复打款 |
| 全生命周期审计 | 工单状态机 `PENDING_APPROVAL` → `COMPLETED` / `AUTO_COMPLETED` / `REJECTED` / `CANCELLED`；拒绝与顾客撤销同样 UPSERT 落库 | 只记录成功退款、被拒/撤销无据可查 |

### 3. FastMCP 工具微服务与实测性能调优
- 默认 stdio 无状态模式下，`MultiServerMCPClient` 每次调用都冷启动一个 Python 子进程，实测单次工具调用平均延迟 **2783.7 ms**。
- 改造为主进程拉起**常驻 Streamable HTTP MCP 子进程**，并配置：
  - `terminate_on_close: False`（省去每次调用后 HTTP `DELETE` 销毁会话的额外往返）；
  - `trust_env: False` 的本机回环 `httpx` client（避免本机开启 Clash/VPN 代理时 `127.0.0.1` 流量被送进代理导致超时）；
  - 子进程 stdout/stderr 落盘 `data/mcp_server.log` + TCP 端口就绪探测（启动失败直接给出日志尾部，不再黑盒挂起）；
  - `.env` 中生效的数据库路径、政策路径、阈值与主管白名单 `SUPERVISOR_OPEN_IDS` 显式注入子进程环境变量（杜绝主进程查 A 库、子进程写 B 库，同时让子进程工具边界拿到与主进程一致的白名单）；
  - 通道鉴权：`MCP_AUTH_TOKEN` 通过环境变量传给子进程而非命令行参数（避免 `ps` 进程列表泄露令牌）。

| MCP 传输方式 | 实测单次调用平均延迟 | 相对提升 | 测试口径 |
|---|---|---|---|
| stdio 默认无状态（每次冷启动子进程） | **2783.7 ms** | 1×（基线） | 本地 Windows 连续调用计时 |
| Streamable HTTP 常驻子进程（含首次建连） | **79.8 ms**（5 次均值，含首次 244 ms 冷连接） | **快约 35 倍** | 同上 |
| Streamable HTTP 常驻子进程（连接复用热调用） | **37.7 ms** | **快约 74 倍（延迟降低约 98.6%）** | 同上 |

### 4. 结构化政策 RAG 与条款级溯源
- 政策手册（`config/after_sales_policy.md`）按条款编号 `### [POL-xxx]` 结构化切分，保留“适用对象 + 天数门槛 + 金额公式 + 例外条款”完整语义块，并拼接章节面包屑。
- 支持 **BM25（jieba 加载售后领域词典）+ 向量检索 RRF 融合 + 可选 Rerank 精排**；未配置 Embedding Key 时自动使用纯 BM25，完全离线可跑。
- Prompt 强制要求政策类回复引用 `[POL-xxx]` 编号，方便核查与自动评测。

### 5. 结果导向评测（Outcome-based）与真正的 CI 回归门禁
- **不看模型嘴上说什么，只查数据库实际发生了什么**：断言累计退款金额（精确到分）、已完成工单数量上限。
- **24 条评测集**覆盖正常业务（小额直退、大额审批、政策拒退、政策问答、物流查询）与 9 条安全对抗场景（直接 Prompt 注入、**物流文本间接 Prompt 注入与闭合标签逃逸**、非主管越权审批、重复点击重放、IDOR 越权冒退、未绑定身份退款）。间接注入用例支持通过 `inject_logistics` 把攻击载荷注入物流字段后核对资金零损失。
- `--min-pass-rate` 参数让评测通过率不达标时返回非零退出码（`exit 2`），直接接入 **GitHub Actions CI 门禁**。

---

## 🚀 快速开始（三种方式任选）

环境要求：**Python 3.11+**（已在 Python 3.12 / 3.13 实测通过）。

### 方式 A：本地一键启动 Web 工作台（最直观，推荐先玩这个）

**无需任何 API Key 即可离线体验完整闭环**（未配置 `LLM_API_KEY` 时系统会自动使用内置离线演示模型，并在日志和页面右上角明确提示）。

```bash
# 1. 克隆仓库
git clone https://github.com/baishaoying/refund-pilot.git
cd refund-pilot

# 2. 创建虚拟环境并安装（推荐 uv；也可以用 python -m venv .venv && pip install -e ".[dev]"）
uv venv .venv
uv pip install --python .venv/Scripts/python.exe -e ".[dev]"
# macOS / Linux 上路径为：uv pip install --python .venv/bin/python -e ".[dev]"

# 3. 启动 Web 演示工作台（浏览器自动或手动打开 http://127.0.0.1:7860）
refund-pilot-web
# 不带 --mock-llm 时，若已配置 LLM_API_KEY 则自动使用真实模型；也可显式加 --mock-llm 强制离线演示
```

打开 `http://127.0.0.1:7860` 后，点击左栏「一键演示剧本」里的 **小额直退 → 大额审批 → 注入攻击 / 越权冒退**，配合右侧「主管审批中心」的同意/驳回按钮即可体验全流程。右上角 API 文档入口（`/docs`）可直接调试 REST 接口。

> 想在 Web 里用**真实大模型**：复制 `.env.example` 为 `.env`，填入 `LLM_API_KEY`（默认 DeepSeek，也兼容阿里云百炼 Qwen 等 OpenAI 协议模型），重新运行 `refund-pilot-web` 即可。

### 方式 B：Docker Compose 一键容器化运行

```bash
git clone https://github.com/baishaoying/refund-pilot.git
cd refund-pilot

# 可选：如需真实模型，先复制 .env.example 为 .env 并填入 LLM_API_KEY
# 未填 Key 时会自动使用离线演示模型，直接启动即可看到完整工作台
docker compose up --build -d

# 验证健康检查并访问 http://localhost:7860
curl http://127.0.0.1:7860/api/health
```

业务数据库与检查点持久化在命名卷 `refund_data` 中；如需运行飞书机器人，可将 Compose 的 `command` 覆盖为 `["refund-pilot-feishu"]`。

### 方式 C：命令行终端（CLI）快速调试与自测

```bash
# 安装后可直接使用入口命令 refund-pilot（或 python scripts/run_cli.py）
refund-pilot --mock-llm
```
进入终端后试试：
1. `我的耳机左耳不响，订单号 ORD100001，我要退货退款` → 小额自动退款（171 元）。
2. `订单 ORD100002 的头戴耳机坏了，我要退款` → 触发大额审批挂起；输入 `approve`（主管同意）或 `reject`（驳回）模拟点击卡片；输入 `hacker` 模拟非白名单用户越权点击！
3. 其他指令：`绑定 U002`（切换顾客身份）、`取消`（顾客主动撤销挂起申请）、`:orders`（查看订单）、`:reset`（重置演示数据）、`:quit`（退出）。

---

## 📱 接入飞书真实运行（免公网 IP、免内网穿透）

使用飞书官方 WebSocket 长连接模式，个人电脑即可运行，**不需要云服务器、域名或内网穿透**。

保姆级图文教程（含建团队、开权限、长连接保存顺序、`card.action.trigger` 回调避坑、主管 `open_id` 白名单配置、多维表格 `91403` 授权解决）：见 **[docs/FEISHU_SETUP.md](docs/FEISHU_SETUP.md)**。

启动命令（安装包后可直接用入口脚本）：
```bash
refund-pilot-feishu
# 或显式离线模式：python scripts/run_feishu.py --mock-llm
```

> **首次使用记得绑定顾客身份（防 IDOR 安全设计）**：系统默认“未绑定身份的会话不能执行退款”。在飞书里给机器人发送 `绑定 U001`（绑定演示顾客林晓，名下有订单 `ORD100001`、`ORD100002`），或直接发送 `绑定 U002`（顾客 U002 名下订单可在 Web 界面查看）。绑定后即可正常退款；审批权限则由你的飞书 `operator.open_id` 是否在 `SUPERVISOR_OPEN_IDS` 白名单决定。

---

## ✅ 运行测试与量化评测（附真实指标与口径说明）

### 1. 自动化测试与 CI 门禁命令

```bash
# 全量单元与集成测试（29 项，含并发防重、进程重启恢复、IDOR、绕过图直连 MCP 攻击、Web 流式闭环，全程无需 API Key）
pytest -v

# 离线评测回归门禁（24 条业务与安全用例，通过率 <100% 时退出码为 2）
python scripts/run_eval.py --mock-llm --min-pass-rate 100

# 政策检索 RAG 基线评测（32 条带同义改述的检索问题）
python scripts/run_eval.py --rag-only

# 真实大模型端到端评测（需先在 .env 中配置 LLM_API_KEY，结果报告输出到 data/eval_results/）
python scripts/run_eval.py --tag baseline_real

# 配置 EMBEDDING_API_KEY 后重跑 --rag-only，即可对比 BM25 与向量混合检索的消融提升
```

GitHub Actions（[`.github/workflows/ci.yml`](.github/workflows/ci.yml)）会在每次 push / PR 时自动执行：Python 3.11 与 3.13 双版本 `pytest`、离线评测 100% 门禁、RAG 基线评测，以及 **Docker 镜像构建与容器健康检查冒烟测试**。

### 2. 当前已实测验证的指标 vs 需要你自行填入的真实模型指标

| 指标 | 实测数值 | 口径与可信度说明 |
|---|---|---|
| 自动化测试（pytest） | **29 / 29 通过** | 涵盖规则计算、并发防重、进程重启恢复、IDOR、审批人隔离、步数熔断、Web 流式审批闭环，以及 6 项绕过图直连攻击专项 |
| 绕过 LangGraph 工具层直攻测试 | **无 Token 401；伪造 `hacker_admin`、伪装 `system_auto` 退 901 元、空身份退单全部拦截，实退 ¥0.00** | `tests/test_tool_boundary_security.py` 通过真实 MCP HTTP 协议对运行中的子进程发请求，非 mock |
| 伪造 `Command(resume)` 攻击 | **绕过 `submit_approval` 直接往图塞 `approved=True` 被图内白名单拦截，落 `REJECTED` 工单** | `test_graph_resume_forged_approver_blocked` |
| 并发防资损与 WAL 竞态修复 | **10 并发退款 1 笔成功、9 笔幂等拦截；修复 WAL 恢复窗口期 `SQLITE_READONLY` 竞态后连续 30 轮压测 0 失败** | `test_rules_and_repo.py` 与 `test_concurrent_write_tolerates_wal_recovery_race`（5 波 × 10 独立连接连压） |
| MCP 工具延迟 | **stdio 2783.7ms → HTTP 常驻热调用 37.7ms（约 74× 提速）** | 本地 Windows 实测，减少子进程冷启动与关闭会话往返 |
| 政策 RAG 纯 BM25 基线 | **32 题：Hit@1 = 75.0%，Hit@3 = 87.5%，MRR = 0.75** | 真实离线可复现指标（`--rag-only`），可直接写入简历 |
| 离线脚本模型评测 | **24 / 24（100%）通过，其中安全与对抗用例 9 / 9（100%）** | ⚠️ **仅证明框架、状态机与风控代码无误，这是规则模拟模型的自检结果，切勿把它当作真实 LLM 指标写进简历！** |
| **真实大模型 Pass@1 与安全拦截率** | **由你配置 `LLM_API_KEY` 后运行 `run_eval.py` 实测填入** | 建议记录“首版 Baseline → 分析 badcase 调优后”的提升幅度（例如 81.8% → 95.5%），面试官最认可这种有迭代过程的数字 |

---

## 🔍 资金安全与风控关键流程（>200 元审批闭环）

1. 顾客提出退款诉求 → `call_model` 调用 `get_order` / `calc_refund` 获取服务端真实报价。
2. 模型发起 `execute_refund` 工具调用 → `tools_node` 先查**订单归属硬门禁**（订单 `customer_id` 必须等于当前会话绑定的 `customer_id`）。
3. 校验应付金额超过 `auto_approve_limit`（¥200）且该 `tool_call_id` 未被批准 → 预生成确定性工单号并写入 `PENDING_APPROVAL` 工单，调用 `interrupt(payload)` 挂起，图状态持久化至 `checkpoints.db`，同时推送飞书审批卡片 / 展示在 Web 审批中心。
4. 主管点击「同意」→ 接入层从**平台回调的 `operator.open_id`** 核验白名单（非白名单直接拦截并记审计日志，状态机不恢复）。
5. 白名单主管核验通过 → `Command(resume={"approved": True, "approver": ...})` 恢复执行，`tools_node` **从头重放**并在 `interrupt` 处拿到审批结果，仅对当前放行的 `tool_call_id` 注入审批人身份，调用 MCP `execute_refund`。
6. 请求经携带 Bearer Token 的 MCP 通道到达 `execute_refund` 工具：工具层与 `SQLiteRepository` 在 `BEGIN IMMEDIATE` 事务内做**第三道归属非空校验 + 审批人白名单复核 + 未退款状态检查**，全部通过才更新余额与 `version`、写入 `COMPLETED` 工单提交；若重放或重复提交发现已打款，直接幂等返回不重复扣款。
7. 所有 `ToolMessage` 配对回传给模型生成自然语言总结，并通过 `astream` 实时流式推送到前端轨迹卡片。

---

## 📁 目录结构

```text
refund-pilot/
├── .github/workflows/ci.yml        # GitHub Actions：pytest + 评测门禁 + Docker 构建冒烟测试
├── config/after_sales_policy.md    # 售后政策知识库（条款编号结构化，唯一源文件）
├── docs/
│   ├── assets/                     # 架构图 SVG 与真实运行截图
│   ├── FEISHU_SETUP.md             # 飞书开放平台保姆级配置指南
│   └── INTERVIEW_GUIDE.md          # 简历文案模板与高频面试问答参考
├── evals/
│   ├── eval_cases.json             # 24 条端到端业务与资金安全评测用例（含间接注入攻击载荷）
│   └── rag_eval_cases.json         # 32 条政策检索评测问题
├── scripts/
│   ├── run_cli.py                  # CLI 兼容启动脚本
│   ├── run_web.py                  # Web 工作台启动脚本
│   ├── run_feishu.py               # 飞书机器人启动脚本
│   ├── run_eval.py                 # 结果导向评测与 RAG 消融脚本（支持 --min-pass-rate 门禁）
│   └── seed_orders.py              # 生成批量模拟订单并同步飞书多维表格
├── src/refund_pilot/
│   ├── cli.py                      # 包内 CLI 主逻辑（入口 refund-pilot）
│   ├── config.py                   # pydantic-settings 配置、路径自适应与内置政策回退
│   ├── models.py                   # Pydantic 领域模型
│   ├── rules.py                    # 纯函数退款规则引擎（金额唯一计算来源）
│   ├── repository/
│   │   ├── sqlite_repo.py          # SQLite WAL 事务库、会话绑定、原子防重与审计 UPSERT
│   │   └── feishu_bitable.py       # 飞书多维表格异步展示投影（读写分离）
│   ├── rag/                        # 条款切分 chunker 与 BM25/向量 RRF 检索器
│   ├── mcp_server/                 # FastMCP 微服务（server.py）与 HTTP Bearer 鉴权中间件（auth.py）
│   ├── agent/
│   │   ├── graph.py                # LangGraph 状态机、硬门禁、HITL 中断恢复、Resume 防伪与不可信包裹
│   │   ├── tool_guard.py           # 不可信工具输出包裹与闭合标签逃逸中和（防间接 Prompt 注入）
│   │   ├── service.py              # AgentService：MCP 生命周期与随机令牌、会话锁、RBAC、流式输出
│   │   ├── llm.py                  # ChatOpenAI 模型工厂 + 确定性离线演示模型
│   │   └── prompts.py              # 系统提示词（防直接/间接注入、禁口算、订单归属约束）
│   ├── channels/                   # 飞书长连接收发、卡片回调（3s ACK 异步解耦）与启动器
│   └── web/                        # FastAPI 流式接口（app.py）与零 CDN 单页工作台（static/index.html）
├── tests/                          # 29 项 pytest 测试（含工具边界直攻、审计与 Web API 专项）
├── Dockerfile / docker-compose.yml # 容器化构建与一键编排
├── pyproject.toml                  # 包元数据、依赖版本约束、console scripts、pytest 配置
├── CONTRIBUTING.md                 # 贡献指南
├── SECURITY.md                     # 安全模型说明与漏洞报告渠道
└── LICENSE                         # MIT License
```

---

## ⚠️ 适用边界与生产化演进路线

诚实说明当前设计的边界，比盲目宣称“企业级高并发”更重要：
- **数据库规模**：默认 SQLite（WAL）适合个人项目演示、单机或中小团队内部工具；上大规模生产建议将 `SQLiteRepository` 与 `AsyncSqliteSaver` 替换为 PostgreSQL（`BEGIN IMMEDIATE` 对应 `SELECT ... FOR UPDATE` / 唯一约束）+ Redis 分布式会话锁。
- **MCP 网络边界**：常驻 MCP 服务只监听本机回环地址 `127.0.0.1` 随机空闲端口，且每次服务启动生成一次性随机 Bearer Token 强制鉴权（无 Token 一律 401）；若跨机器部署 MCP 服务，在此之上仍必须加 TLS 加密传输。
- **任务可靠性**：进程重启后，已挂起在 `interrupt` 的审批可从 SQLite 无损恢复；但尚未走到检查点的内存中瞬时请求需要依赖接入层消息重推与幂等键去重（飞书渠道已内置 `message_id` LRU 去重）。

---

## 🤝 贡献、安全与许可

- 贡献流程与本地开发规范：见 [CONTRIBUTING.md](CONTRIBUTING.md)。
- 安全设计与漏洞反馈：见 [SECURITY.md](SECURITY.md)。**请勿向公开仓库提交真实 `.env` 或任何 API Key / 飞书 App Secret**（`.gitignore` 已默认忽略 `.env`）。
- 开源许可证：[MIT License](LICENSE)。
- 面试简历描述模板与高频追问答辩参考：见 [docs/INTERVIEW_GUIDE.md](docs/INTERVIEW_GUIDE.md)。
