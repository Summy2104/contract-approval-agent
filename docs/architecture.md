# Contract Approval Agent v2 — 系统架构总览

## 1. 设计目标与核心原则

**Contract Approval Agent v2** 旨在解决传统“纯 ReAct / 工具循环型”合同审批 Agent 在企业级落地时面临的五大系统性风险：

1. **状态失控**：模型自由编排多步流程，在异常中断、人工介入、暂停或取消时容易跳过前置审批门控。
2. **异步脏写**：差异比对、条款审查等耗时子任务异步完成后，若期间用户已暂停、取消或替换了合同文本，过期任务写回会污染最新上下文。
3. **证据漂移**：审批过程中文档内容发生微调（哪怕一个数字或标点），旧核验报告若未级联失效，会导致“拿 A 版本的核验结论批 B 版本的合同”。
4. **信任边界模糊**：如果允许模型自己传入 `actor_id` / `role`，Prompt Injection 或模型幻觉可能伪造审批人身份越权操作。
5. **不可重复与不可评测**：外部回调重试导致重复发签/重复建单，且缺少确定性基准集衡量漏报率、误报率与成本收益。

因此，本系统坚持 **Code-First 确定性骨架 + LLM 语义增强 + 强一致性状态机** 的分层架构：

- **确定性代码负责**：状态机流转、ACID 事务、并发围栏（Epoch）、文档指纹与级联失效、外部幂等、并行任务编排、权限注入与审批门控。
- **LLM 仅负责**：用户自然语言意图理解、结构化差异后的语义条款风险分析、跨文档冲突研判与面向审批人的证据化摘要。

---

## 2. 分层架构图（v0.1 – v0.4 全景）

```mermaid
flowchart TD
    User["业务方 / 法务 / 审批人"] --> Gateway["Controlled Gateway / MCP 信任边界 (v0.2)<br/>强制鉴权并注入 actor_id / role"]
    Gateway --> Orchestrator["Code-First 混合编排器 (v0.2)<br/>确定性 DAG 流转 + 并行子任务调度"]

    subgraph CoreState["v0.1 核心强一致内核"]
        Engine["StateMachineEngine<br/>正向/逆向状态 + Epoch 围栏 + 级联失效 + 幂等键"]
        SQLite["SQLite (WAL + FULL + BEGIN IMMEDIATE)<br/>cases / documents / subtasks / audit_events / idempotency_keys"]
        Engine --> SQLite
    end

    Orchestrator --> Engine

    subgraph Workers["并行核验与能力层 (v0.2 - v0.3)"]
        Diff["Diff Adapter (收编 draftable-tool)<br/>Git-diff 风格差异块与位置证据"]
        Chunker["条款级分块 + Token 门控 + Checkpoint (v0.3)<br/>主合同/补充协议跨文档核对 + OCR 降级"]
        LLM["LLM 语义引擎 (v0.2)<br/>仅做意图/条款语义/摘要（无状态写权限）"]
    end

    Orchestrator --> Diff
    Orchestrator --> Chunker
    Orchestrator --> LLM

    subgraph Ports["外部系统 Port / Adapter (v0.2)"]
        ContractSys["Mock / 真实合同管理系统"]
        ESign["Mock / 真实电子签系统（强幂等键）"]
        Archive["Mock / 真实归档系统"]
    end

    Orchestrator --> Ports
```

---

## 3. v0.1 合同审批状态机

状态机显式建模**正向主流程**与**逆向控制流（暂停、协作取消、文档变更回退）**：

```mermaid
stateDiagram-v2
    [*] --> DRAFT: create_case

    DRAFT --> INGESTING: start_ingesting (需已注册文档)
    INGESTING --> VERIFYING: start_verifying (派发子任务)
    VERIFYING --> REVIEW_PENDING: complete_verification (全部必需子任务有效完成)
    REVIEW_PENDING --> APPROVED: approve_case (强校验证据与文档指纹一致)
    REVIEW_PENDING --> REJECTED: reject_case
    APPROVED --> SIGNING: start_signing (绑定外部幂等键)
    SIGNING --> ARCHIVED: archive_case
    ARCHIVED --> [*]

    %% 逆向控制：暂停与恢复
    INGESTING --> PAUSED: pause_case (epoch+1)
    VERIFYING --> PAUSED: pause_case (epoch+1, 中止在途任务)
    REVIEW_PENDING --> PAUSED: pause_case (epoch+1)
    PAUSED --> INGESTING: resume_case (原态为INGESTING或期间文档变更)
    PAUSED --> VERIFYING: resume_case (epoch+1, 原态为VERIFYING且文档未变)
    PAUSED --> REVIEW_PENDING: resume_case (epoch+1, 原态为REVIEW_PENDING且文档未变)

    %% 文档 SHA-256 变更触发级联失效回退
    VERIFYING --> INGESTING: register_document 内容变更 (epoch+1, 级联失效)
    REVIEW_PENDING --> INGESTING: register_document 内容变更 (epoch+1, 级联失效)
    APPROVED --> INGESTING: register_document 内容变更 (epoch+1, 撤销预审批并级联失效)
    REJECTED --> INGESTING: register_document 修订重提 (epoch+1)

    %% 两阶段协作取消
    DRAFT --> CANCELLING: request_cancel (epoch+1)
    INGESTING --> CANCELLING: request_cancel (epoch+1)
    VERIFYING --> CANCELLING: request_cancel (epoch+1)
    REVIEW_PENDING --> CANCELLING: request_cancel (epoch+1)
    PAUSED --> CANCELLING: request_cancel (epoch+1)
    APPROVED --> CANCELLING: request_cancel (epoch+1)
    REJECTED --> CANCELLING: request_cancel (epoch+1)
    SIGNING --> CANCELLING: request_cancel (epoch+1, 触发电子签撤回对账)
    CANCELLING --> CANCELED: finalize_cancel (任务排空或强制收敛)
    CANCELED --> [*]
```

---

## 4. 关键不变量（System Invariants）

以下不变量全部由 `StateMachineEngine` 在单个 SQLite `BEGIN IMMEDIATE` 事务内原子强制，而非依赖上层 Prompt 约束：

1. **单调代次围栏（Monotonic Epoch Fencing & CAS）**：每次案件级状态流转（正向推进、暂停、恢复、发起取消、完成取消）以及每次文档内容变更级联失效，均严格递增 `cases.epoch`（同时充当异步 Worker 围栏令牌与案件乐观并发 CAS 版本号；同一 `VERIFYING` 代次内的并行子任务写回共享该 `epoch` 互不冲突）。所有子任务结果回写必须显式携带 `expected_epoch`，与当前 `cases.epoch` 不一致时拒绝写入，落盘 `STALE_WRITE_REJECTED` 审计事件并抛出 `StaleEpochError`。
2. **证据指纹绑定（Evidence-to-Digest Binding）**：所有子任务在派发时绑定当前 `doc_bundle_hash`；进入 `REVIEW_PENDING` 或执行 `APPROVED` 前，事务内强制校验所有必需子任务均满足 `status = COMPLETED`、`is_valid = 1` 且 `doc_bundle_hash == cases.doc_bundle_hash`。
3. **文档内容变更级联失效（SHA-256 Cascade Invalidation）**：任一 `doc_role` 的内容 SHA-256 变化时，自动将旧版本置为 `is_active = 0`，重算确定性 `doc_bundle_hash`，并将所有关联旧指纹的 `PENDING`/`RUNNING`/`COMPLETED` 子任务标记为 `INVALIDATED`（`is_valid = 0`）；若文档内容完全相同，则视为幂等重传，不递增 `epoch`、不破坏已完成证据。
4. **锁定期文档不可变（Post-Signing Immutability）**：处于 `SIGNING`、`ARCHIVED`、`CANCELLING`、`CANCELED` 状态的案件，严禁注册或替换文档。
5. **外部幂等一致性（ACID Idempotency）**：带 `idempotency_key` 的写请求在同一事务内校验 `operation + request_hash`；完全一致时原样重放已持久化的响应，参数冲突时拒绝并抛出 `IdempotencyConflictError`。

---

## 5. 架构决策记录（ADR）索引

- [ADR-001: SQLite (WAL) ACID 状态机、Epoch 围栏、级联失效与外部幂等键](adr/0001-sqlite-wal-acid-state-machine.md)
- [ADR-002: Code-First 混合编排器与受控服务端/MCP 信任边界](adr/0002-code-first-orchestration-and-trust-boundary.md)
- [ADR-003: 长合同条款级分块、多文档核对、OCR 降级与 Eval 评测体系](adr/0003-document-chunking-and-eval-strategy.md)
