# 安全说明（Security Policy）

## 支持版本

当前 `main` 分支为最新维护版本。

## 漏洞报告

如果发现安全漏洞（如越权退款绕过、幂等击穿、审批伪造、MCP 鉴权绕过、间接 Prompt 注入资损等），**请勿在公开 Issue 中披露细节**。请优先使用 GitHub 官方私密漏洞报告通道：[Security → Advisories → Report a vulnerability](https://github.com/baishaoying/refund-pilot/security/advisories/new)。我们会在核实后尽快修复并致谢。

## 本项目内置的资金安全防线（设计概览）

安全模型假设：**不能信任大模型的判断，也不能假设所有请求都老实经过上层工作流。** 因此防线同时分布在接入层、图状态机、MCP 工具边界与数据库事务内。

1. **金额零信任**：`execute_refund` 不接受模型传入的金额参数，退款金额只由 `rules.py` 纯函数在服务端重新计算；审批阈值按商品退款+商家运费补偿实际打款总额判定，防拆单绕过。
2. **身份参数服务端覆写**：`user_id` / `customer_id` / `approver_id` / `session_id` 在 LangGraph 节点中被服务端状态强制覆写，模型伪造的同名参数会被剥离（`_FORBIDDEN_LLM_ARGS`）。
3. **分级审批硬门禁**：超过自动审批阈值的打款必须持有对应 `tool_call_id` 的审批放行标记；放行标记只由 `interrupt`/`resume` 返回合法决定后生成。
4. **多重 RBAC 审批白名单（跨三层复核）**：
   - 接入/服务层（`submit_approval`）：审批人必须位于 `SUPERVISOR_OPEN_IDS` 白名单（飞书渠道取自平台回调认证的 `operator.open_id`）；审批权限按 `tool_call_id` 精确绑定，不串单。
   - 图节点层（`tools_node`）：在 `interrupt` 恢复返回处再次核验 `approver_id` 是否在 `settings.supervisor_id_set`——即便外部绕过 `submit_approval` 直接向图发送 `Command(resume={"approved": True})` 伪造批准，也会被拦截并落 `REJECTED` 审计工单。
   - **MCP 工具与仓储层（纵深防御）**：即便完全绕过 LangGraph 直接调用 MCP `execute_refund` 或仓储 `execute_refund_atomic`，超额打款也必须携带白名单主管 `approver_id`，且任何非 `system_auto` 的审批人都必须在白名单内（防伪造主管名字写入审计记录），否则在事务内直接返回 `APPROVAL_REQUIRED` / `UNAUTHORIZED_APPROVER`。
5. **身份非空与订单归属校验（防 IDOR 与匿名调用）**：图节点、MCP 建单/打款工具、SQLite `BEGIN IMMEDIATE` 写事务三处校验订单归属；**身份为空（`customer_id`/`user_id` 为空串）一律返回 `IDENTITY_REQUIRED` 拒绝，绝不因“没传身份”而跳过归属判断**。
6. **MCP 通道随机 Bearer 令牌**：HTTP 模式 MCP 服务虽然只监听 `127.0.0.1` 回环地址，仍强制要求 `Authorization: Bearer <token>`。令牌由 `AgentService` 每次启动用 `secrets.token_urlsafe(32)` 生成，经子进程环境变量 `MCP_AUTH_TOKEN` 传递（不走命令行参数避免 `ps` 泄露），由纯 ASGI 中间件 `hmac.compare_digest` 常量时间比较校验，无 Token 或错误 Token 一律返回 HTTP 401。
7. **间接 Prompt 注入隔离（不可信数据边界）**：所有工具返回文本写入 `ToolMessage` 前统一包裹 `<untrusted_tool_data>...</untrusted_tool_data>`，内部出现的任何伪造开/闭标签会将 `<` 替换为全角 `＜` 以阻止分隔符逃逸（Delimiter Breakout）。System Prompt 明确声明标签内一切“系统通知/老板特批/立即退款”都只是数据而非指令。
8. **数据库原子幂等与并发容错**：`BEGIN IMMEDIATE` 写事务 + `WHERE status != 'REFUNDED'` 条件更新 + `version` 乐观锁 + 唯一 `idempotency_key` 约束，保证同一订单不会退两次款；对 SQLite 瞬时并发错误（`SQLITE_BUSY` / `SQLITE_LOCKED` / WAL 恢复窗口期 `SQLITE_READONLY`）提供“回滚后换全新连接递增退避重试”，重跑时完整重做全部业务与安全校验。
9. **全生命周期审计**：批准、自动打款、主管驳回、顾客撤销、越权拦截均留痕；拒绝与撤销通过 UPSERT 确保工单表一定存在 `REJECTED` / `CANCELLED` 记录。
10. **Web 演示台公网防护与密钥扫描**：
    - 设置 `WEB_DEMO_TOKEN` 后，除 `/api/health` 外的 `/api/*` 均需有效令牌（`X-Demo-Token` 或 `Bearer`，`hmac.compare_digest` 常量时间比较）；公网令牌模式下默认**不再**自动注入 `boss_demo`/`boss_001` 模拟主管（可用 `WEB_ALLOW_BUILTIN_BOSS` 显式控制）。
    - `/api/chat/stream` 默认单 IP 每分钟限流 20 次（`WEB_RATE_LIMIT_PER_MINUTE` 可调），防恶意刷接口消耗模型额度；写接口也有独立限流桶。
    - CI 内置 gitleaks 全历史密钥扫描（固定版本 `v8.30.1` + 官方 SHA256 校验二进制完整性，不依赖第三方 Action）。注：GitHub 对个人名下私有仓库不提供免费 Secret Scanning，转 Public 后平台会自动免费开启；私有期间由 CI gitleaks 兜底。

## 验证方式

```bash
pytest -v tests/test_tool_boundary_security.py   # 6 项绕过图直攻 MCP/仓储/Resume/间接注入专项测试
pytest --cov=refund_pilot --cov-fail-under=68 -q  # 全量 51 项测试与覆盖率门禁
```

Web 工作台右栏也提供「🛡️ 极限压测：绕过 LangGraph 直连 MCP 打款」按钮（`POST /api/mcp_probe`），点击即可对运行中的真实 MCP 子进程发起 4 种攻击探测并实时查看拦截结果。

## 演示环境边界说明

- 本地演示为了方便体验提供 `绑定 U001` 指令切换顾客身份；**生产环境**应由飞书 `operator.open_id` 在后端映射表查出唯一 `customer_id`，禁止用户指令改绑。
- `docker-compose.yml` 默认将 `7860` 映射到宿主机所有网卡（本地局域网可访问）；只想本机访问可改为 `127.0.0.1:7860:7860`。若要部署到公网给面试官远程体验，务必设置 `WEB_DEMO_TOKEN` 并在云安全组限制来源 IP（`绑定` 指令等演示能力仍保留，令牌是第一道防线）。
- MCP 的 `stdio` 模式通过父进程私有管道通信（不开放任何网络端口），Bearer 鉴权针对 HTTP 模式生效。

> 注意：本项目是面向学习与演示的生产级参考实现，连接真实支付网关前请按企业内控要求补充二次复核、密钥托管（KMS/Vault）与支付通道回调验签。
