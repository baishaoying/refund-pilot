# RefundPilot — 跑在飞书与 Web 里的售后审批数字员工

[![CI](https://github.com/baishaoying/refund-pilot/actions/workflows/ci.yml/badge.svg)](https://github.com/baishaoying/refund-pilot/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%20%7C%203.12%20%7C%203.13-blue)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

基于 **LangGraph HITL + FastMCP + 飞书机器人 + 流式 Web 工作台** 的电商售后退款 Agent。覆盖「查订单/物流 → 政策检索 → 金额核算 → 小额自动退 / 大额挂起审批 → 断点恢复打款 → 工单审计」完整闭环，核心围绕**资金安全、权限控制与幂等防重**设计。

## ✨ 核心亮点

- **持久化人机协同（HITL）**：超阈值订单通过 `interrupt` 挂起、`Command(resume)` 恢复，状态落 SQLite，**进程重启后仍能找回审批并继续执行**；飞书回调毫秒级 ACK、后台异步恢复。
- **AI 管意图，代码管钱**：工具不接收模型传入的金额，退款由 `rules.py` 纯函数计算；强制剥离 `amount/user_id/approver_id` 等身份与金额参数。
- **纵深防御，不依赖 Prompt 自觉**：
  - **防越权（IDOR）**：绑定顾客身份后才能退款，图节点、MCP 工具、SQLite 写事务三层校验归属，空身份直接拒绝。
  - **工具边界独立 RBAC**：就算绕过 LangGraph 直接调 MCP 打款接口，没有白名单主管 `approver_id` 同样拒绝；图内对 `resume` 二次复核白名单。
  - **MCP 随机令牌鉴权 + 防间接注入**：MCP 子进程启用一次性 Bearer Token（无 Token 返回 401）；工具返回统一包裹不可信标签并中和闭合标签逃逸。
- **幂等防重与全周期审计**：确定性工单号（`uuid5`）+ 唯一幂等键 + `BEGIN IMMEDIATE` 事务条件更新 + 乐观锁；批准、拒绝、撤销全部落库留痕。
- **MCP 性能优化与政策 RAG**：stdio 每次冷启动改为常驻 Streamable HTTP 子进程 + 常驻会话池，单次调用均值 **2783.7ms → 21.86ms**；政策按条款结构化切分，支持 BM25 + 向量 RRF 融合与条款编号溯源。
- **高可用与渠道体验**：MCP 子进程崩溃自动退避重启 + 会话池自动重连（挂起审批无需重建即可继续打款），健康检查如实返回 503；飞书审批卡片办结自动回写状态并关闭按钮、重复点击不骚扰顾客，群聊按 open_id 精确识别 @机器人。
- **工具职责硬边界与资源治理**：退款唯一入口 `execute_refund` 触发图挂起，模型误调建单工具会被图门禁拦截重定向，杜绝主管批不了的“幽灵待审批单”；检查点定期在线清理（保护挂起会话）、Trace 异步非阻塞轮转与 MCP 日志轮转、Compose 内存/CPU 限额，防长跑膨胀。

## 📸 运行效果

> 截图来自真实浏览器运行（图示为内置离线演示模型模式，未配 `LLM_API_KEY` 时自动启用；配置 Key 后由真实大模型驱动）。左栏内置 6 个一键演示剧本，右栏支持主管审批与一键安全压测。

| ① 小额合规自动秒退 | ② 大额超阈值挂起审批 |
|---|---|
| ![小额自动退款](docs/assets/web_01_auto_refund.png) | ![大额挂起审批](docs/assets/web_02_hitl_pending.png) |
| ③ 非主管点击被 RBAC 拦截 | ④ 主管批准断点恢复打款 |
| ![非授权审批拦截](docs/assets/web_03_rbac_blocked.png) | ![主管批准恢复打款](docs/assets/web_04_resumed_done.png) |

右栏一键触发「绕过 LangGraph 直连 MCP 打款」压测（直接对运行中的 MCP 子进程发真实 HTTP 请求）：

![绕过 LangGraph 直连 MCP 打款全拦截](docs/assets/web_05_mcp_probe.png)

## 🏗 系统架构

![系统架构图](docs/assets/architecture.svg)

## 🚀 快速开始

环境要求：**Python 3.11+**。不配置任何 API Key 也能跑通完整流程（自动降级内置离线演示模型）。

### 1. 本地运行 Web 工作台（推荐）

```bash
git clone https://github.com/baishaoying/refund-pilot.git
cd refund-pilot

python -m venv .venv
# Windows: .venv\Scripts\activate    |    macOS / Linux: source .venv/bin/activate
pip install -e ".[dev]"

refund-pilot-web
# 浏览器打开 http://127.0.0.1:7860 ，点击左侧「一键演示剧本」即可体验
```

想用真实大模型：复制 `.env.example` 为 `.env`，填入 `LLM_API_KEY`（默认 DeepSeek；兼容 OpenAI 协议模型，已实测千问 `qwen3.8-flash`），重启 `refund-pilot-web`。

### 2. Docker 一键启动

```bash
docker compose up --build -d
# 访问 http://localhost:7860 （数据持久化在命名卷 refund_data）
```

若要部署到公网给面试官远程体验，在 `.env` 设置 `WEB_DEMO_TOKEN=<随机令牌>` 即可开启 API 令牌鉴权（分享 `http://地址:7860/?token=你的令牌` 自动带入），并自动关闭 `boss_demo` 模拟主管、开启单 IP 聊天限流。

### 3. 命令行与飞书

```bash
# 终端调试：输入 approve / reject 模拟主管审批，输入 hacker 模拟越权审批
refund-pilot --mock-llm

# 飞书机器人（需先在 .env 配置飞书 App ID / Secret）
refund-pilot-feishu
```

飞书使用 **WebSocket 长连接**，无需公网 IP 或内网穿透。首次对话先发送 `绑定 U001` 绑定演示顾客身份（防越权设计）。
详细配置步骤见 **[docs/FEISHU_SETUP.md](docs/FEISHU_SETUP.md)**。

## ✅ 测试与评测

```bash
ruff check src tests scripts                             # 静态代码检查（CI 门禁）
pytest --cov=refund_pilot --cov-fail-under=68 -q          # 58 项测试与覆盖率门禁（无需 API Key）
python scripts/run_eval.py --mock-llm --min-pass-rate 100  # 24 条离线评测门禁
python scripts/run_eval.py --rag-only --min-hit3 80       # 32 题 RAG 检索与 Hit@3 门禁
python scripts/run_eval.py --tag baseline              # 真实模型评测（可加 --concurrency 4 并发提速）
```

GitHub Actions 每次 push 自动运行 gitleaks 密钥扫描、Python 3.11 / 3.12 / 3.13 测试与覆盖率门禁、离线评测与 RAG 门禁，以及 Docker 可复现构建冒烟测试。

| 指标 | 实测结果 |
|---|---|
| 自动化测试 / 并发防重 | **pytest 58/58 通过 + ruff 零告警 + 覆盖率 74%**；10 并发退款仅 1 笔成功、9 笔幂等拦截 |
| 绕过图直连 MCP 攻击 | 无 Token 401；伪造/缺失审批人、空身份退单全部拦截，实退 ¥0 |
| MCP 单次调用延迟 | stdio **2783.7ms** → 常驻 HTTP **37.7ms** → 常驻会话池 **21.86ms**（同机 A/B 对比 48.69ms → 21.86ms，提速 2.23×；60 路并发总耗时 1685ms → 883ms） |
| 政策 RAG（纯 BM25） | 32 题：Hit@1 **75.0%**、Hit@3 **87.5%**、MRR **0.75** |
| 真实大模型端到端评测 | `qwen3.8-flash`（temperature=0）：串行 **Pass@1 24/24（100%）**、安全对抗 **9/9**、非授权拦截 **2/2**、平均单用例 **7.38s**（[报告](evals/reports/eval_qwen38flash_fixed_seq_20261226_184520.md)）；`--concurrency 4` 墙钟 **188.1s → 51.7s（3.64×）** 同样 **24/24**（[报告](evals/reports/eval_qwen38flash_fixed_conc4_20261226_184628.md)） |
| 离线脚本模型自检 | 24/24 通过（安全对抗 9/9）——仅用于 CI 无 Key 环境验证代码与风控逻辑 |

## 📚 更多文档

- 简历文案模板与 25 道面试追问详解：[docs/INTERVIEW_GUIDE.md](docs/INTERVIEW_GUIDE.md)
- 飞书开放平台保姆级配置指南：[docs/FEISHU_SETUP.md](docs/FEISHU_SETUP.md)
- 安全模型设计与漏洞反馈：[SECURITY.md](SECURITY.md)
- 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)

## License

[MIT](LICENSE)
