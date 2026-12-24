# 安全说明（Security Policy）

## 支持版本

当前 `main` 分支为最新维护版本。

## 漏洞报告

如果发现安全漏洞（如越权退款绕过、幂等击穿、审批伪造等），**请勿在公开 Issue 中披露细节**。请优先使用 GitHub 官方私密漏洞报告通道：[Security → Advisories → Report a vulnerability](https://github.com/baishaoying/refund-pilot/security/advisories/new)。我们会在核实后尽快修复并致谢。

## 本项目内置的资金安全防线（设计概览）

1. **金额零信任**：`execute_refund` 不接受模型传入的金额参数，退款金额只由 `rules.py` 纯函数在服务端重新计算。
2. **身份参数服务端覆写**：`user_id` / `customer_id` / `approver_id` / `session_id` 在 LangGraph 节点中被服务端状态强制覆写，模型伪造的同名参数会被剥离。
3. **分级审批硬门禁**：超过自动审批阈值的打款必须持有对应 `tool_call_id` 的审批放行标记；放行标记只由 `interrupt`/`resume` 返回合法决定后生成。
4. **RBAC 审批白名单**：审批人身份仅取自飞书平台回调认证的 `operator.open_id`，必须在 `SUPERVISOR_OPEN_IDS` 白名单内；审批权限按 `tool_call_id` 精确绑定，不串单。
5. **订单归属校验（防 IDOR）**：图节点与数据库写事务双重校验订单归属顾客，非本人订单禁止代退。
6. **数据库原子幂等**：`BEGIN IMMEDIATE` 写事务 + `WHERE status != 'REFUNDED'` 条件更新 + 唯一 `idempotency_key` 约束，从物理层保证同一订单不会退两次款。

> 注意：本项目是面向学习与演示的生产级参考实现，连接真实支付网关前请按企业内控要求补充二次复核、风控审计与密钥托管（KMS/Vault）。
