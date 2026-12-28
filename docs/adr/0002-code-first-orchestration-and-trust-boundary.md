# ADR-002: Code-First 混合编排器与受控服务端/MCP 信任边界

- **状态**：Accepted (Implemented in v0.2)
- **日期**：2026-12-28
- **关联模块**：`src/contract_agent/orchestrator/`, `src/contract_agent/gateway/`, `src/contract_agent/ports/`, `src/contract_agent/diff/`

---

## 1. 背景与动机

在 `v0.1` 完成强一致状态机内核后，`v0.2` 需要将“文档比对、条款审查、外部合同系统/电子签/归档”与 LLM 连接起来。直接将所有工具丢给一个自由 ReAct 循环会导致三个典型生产问题：

1. **编排不可控与高延迟**：确定性步骤（校验指纹 → 并行派发比对与核验 → 聚合结果 → 门控检查）若全交给 LLM 多轮 tool calling，既慢又贵且偶发漏步。
2. **身份伪造与 Prompt Injection 风险**：如果审批工具接口接受模型传入 `actor_id` 或 `approver_role`，合同正文中的恶意指令可能诱导模型伪造法务审批人调用 `approve_case`。
3. **外部依赖耦合**：直接硬编码某家电子签或合同系统 API 会导致测试脆弱、难以在本地完全脱敏复现。

---

## 2. 计划决策（v0.2 契约先行）

### 2.1 Code-First 混合编排模式

- **代码管流程**：编排器以确定性 Python DAG 驱动 `INGESTING → VERIFYING → REVIEW_PENDING`，通过 `ThreadPoolExecutor` / `asyncio` 并行派发差异比对、规则核验与语义审查子任务，所有写回均受 `v0.1` 的 `epoch` 围栏保护。
- **LLM 管语义**：LLM 仅在明确边界的节点介入：
  1. 意图路由（将自然语言指令映射为受限意图 Schema）；
  2. 基于结构化 diff hunk 与条款上下文进行语义风险分类；
  3. 生成带证据引用（`doc_sha256`, `hunk_id`, `clause_id`）的审批摘要。
- **铁律**：LLM 输出永远是建议（`business_verdict=advisory`），不能直接跳过人工审批将案件推进至 `APPROVED` / `SIGNING`。

### 2.2 受控服务端 / MCP 信任边界

- 所有外部请求（CLI / HTTP / MCP）必须经由 `ControlledGateway` 进入：
  - 网关在服务端验签或从受信任会话上下文提取 `AuthenticatedActor(actor_id, role, tenant_id)`，**强制覆盖注入**到业务调用参数中；
  - 暴露给 LLM / MCP 的工具 Schema **彻底剔除 `actor_id` 与 `role` 字段**，从接口面杜绝模型伪造身份；
  - 高风险写操作（`approve_case`, `start_signing`, `finalize_cancel`）在网关层执行基于角色的 RBAC 检查，并强制要求绑定非空 `idempotency_key`。

### 2.3 外部系统 Port / Adapter 与收编 `draftable-tool`

- 在 `ports/` 中以 `Protocol` 定义标准端口：`ContractSystemPort`、`ESignPort`、`ArchivePort`、`DiffEnginePort`、`LLMProviderPort`。
- 提供完全内存/本地文件可复现的 Mock Adapter（支持故障注入、延迟模拟、重复回调测试）。
- 将原 `draftable-tool` 中完全脱敏的纯 Python 比较适配器与 Git-diff 风格报告生成层（`draftable_tool.py` + `diff_report.py` + MCP 工具封装 + 合成样例）收编至 `src/contract_agent/diff/`，作为 `DiffEnginePort` 的一等实现接入编排器。
