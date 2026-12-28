# ADR-001: SQLite (WAL) ACID 状态机、Epoch 围栏、文档级联失效与外部幂等键

- **状态**：Accepted (Implemented in v0.1)
- **日期**：2026-12-28
- **关联模块**：`src/contract_agent/domain/`, `src/contract_agent/state_machine/`

---

## 1. 背景与问题陈述

合同审批辅助 Agent 的生命周期横跨“文档摄入 → 多路并行核验（差异比对、条款审查、跨文档核对）→ 人工复核审批 → 电子签 → 归档”，单案处理时间从数秒到数小时不等，并存在高频并发与逆向操作：

1. **并发状态竞争**：多个并行核验 Worker 同时回调写回结果，或用户在同一时刻点击“暂停 / 取消 / 上传修订版”。
2. **过期任务写回（Stale Write-Back）**：Worker 在 `epoch=1` 启动耗时的差异比对或 LLM 审查；期间用户暂停或替换合同，随后旧 Worker 完成并试图回写结果，极易造成“幽灵推进”或新旧证据混用。
3. **文档版本漂移**：同一案件包含主合同、模板基准、补充协议等多个槽位（`doc_role`）。任一文件替换后，必须确保旧核验结论无法被误用于审批通过。
4. **外部调用重试**：网关、消息队列、Webhook 或 MCP 客户端在超时后会重发相同请求，若无幂等层，会导致重复建单、重复扣次或重复触发电子签。

---

## 2. 决策内容

### 2.1 存储引擎选型与 SQLite 并发事务原语

选用 **SQLite 3（WAL 模式）** 作为单节点强一致状态存储内核，而非内存字典或无事务 JSON 文件：

- **`PRAGMA journal_mode = WAL`**：读写不互相阻塞，显著提升并发查询与状态读取吞吐，且崩溃恢复可靠。
- **`PRAGMA synchronous = FULL`**：确保事务提交后 WAL 帧可靠落盘，杜绝断电/崩溃丢状态（元数据事务体量小，本地 SSD 延迟在亚毫秒级，可靠性优先于极限吞吐）。
- **`PRAGMA foreign_keys = ON`**：数据库层强制外键引用完整性。
- **`PRAGMA busy_timeout = 5000`**：写锁竞争时最多等待 5 秒排队，避免瞬时 `SQLITE_BUSY` 失败。
- **显式 `BEGIN IMMEDIATE` 事务（关闭 Python `sqlite3` 隐式事务 `isolation_level=None`）**：
  - **关键原因**：SQLite 默认 `BEGIN DEFERRED` 在读后写时会尝试将 `SHARED` 锁升级为 `RESERVED` 锁；若两个线程同时持有 `SHARED` 锁并尝试升级，SQLite 会**立刻返回 `SQLITE_BUSY` 且不触发 `busy_timeout`**（经典的读升级写死锁）。
  - 使用 `BEGIN IMMEDIATE` 在事务伊始即申请写锁，使 `busy_timeout` 正常生效，所有写事务按严格可串行化（Serializable）顺序执行。

### 2.2 数据表设计（Normalized Schema）

1. **`cases`**：案件主表，包含 `case_id`, `title`, `state`, `epoch`, `doc_revision`, `doc_bundle_hash`, `paused_from_state`, `needs_reingest`, `cancel_reason`, `created_by`, `updated_by`, `created_at`, `updated_at`。
2. **`documents`**：按 `(case_id, doc_role, version)` 存储文档元数据与 `sha256`、`byte_size`、`is_active`。通过部分唯一索引 `UNIQUE(case_id, doc_role) WHERE is_active = 1` 在数据库层保证每个角色仅有一份生效版本。
3. **`subtasks`**：并行核验子任务表，记录 `subtask_id`, `case_id`, `task_type`, `status`, `epoch`, `doc_bundle_hash`, `is_valid`, `payload_json`, `result_json`, `invalidation_reason`。
4. **`audit_events`**：只追加（append-only）不可变审计事件表，记录每次状态变迁、文档变更、级联失效、审批决策与**被拦截的过期写回（`STALE_WRITE_REJECTED`）**。
5. **`idempotency_keys`**：外部幂等键表，以 `idempotency_key` 为主键，记录 `operation`, `request_hash`, `case_id`, `response_json`, `created_at`，与业务写操作在同一 ACID 事务内提交。

### 2.3 正向 + 逆向状态机与 Epoch 代次规则

- **两阶段取消 `CANCELLING → CANCELED`**：
  - `request_cancel` 将案件置入 `CANCELLING`，递增 `epoch`，将所有 `PENDING`/`RUNNING` 子任务标记为 `CANCEL_REQUESTED`，立即阻断在途任务继续写回有效结论。
  - `acknowledge_subtask_cancel` 允许 Worker 优雅回报中止；当所有活跃子任务排空后（或超时调用 `finalize_cancel(..., force=True)` 强制将残留任务标为 `CANCELED`），原子收敛至终态 `CANCELED`。
- **暂停与恢复 `PAUSED`**：
  - `pause_case` 记录 `paused_from_state`、递增 `epoch`、中止在途 `PENDING`/`RUNNING` 子任务（标记 `ABORTED_STALE`）。
  - `resume_case` 递增 `epoch`：若暂停期间发生过文档变更（`needs_reingest = 1`），强制回到 `INGESTING`；否则恢复至 `paused_from_state`（若原为 `REVIEW_PENDING` 且文档未变，历史有效证据继续保留）。
- **Epoch 围栏与乐观并发 CAS 校验**：
  - 每次案件级状态流转（含正向推进与逆向暂停/恢复/取消）及文档内容变更均严格递增 `cases.epoch`；同一 `VERIFYING` 代次下的并行子任务执行不递增 `epoch`，避免并行 Worker 互相踩踏。
  - 这使得 `epoch` 同时扮演两重角色：**异步子任务的单调围栏令牌（Fencing Token）**，以及**案件级并发竞争的乐观锁版本号（CAS）**（例如审批人与取消人在同一 `epoch` 并发提交时，仅一方胜出，另一方必定因 `expected_epoch` 过期触发 `StaleEpochError`，绝不会出现“审批刚通过又被旧视角的取消静默覆盖”）。
  - `submit_subtask_result` 强制要求传入 `expected_epoch: int`。
  - 事务内检查 `case.epoch == expected_epoch` 且 `subtask.epoch == expected_epoch` 且 `case.state == VERIFYING` 且 `subtask.status in {PENDING, RUNNING}`。
  - 若 `expected_epoch != case.epoch`（或子任务已因暂停/取消/级联失效过时），**不修改任务结果与案件状态**，但在事务内写入一条 `STALE_WRITE_REJECTED` 审计记录后提交，再向调用方抛出 `StaleEpochError`。

### 2.4 文档 SHA-256 级联失效机制

- `doc_bundle_hash` 由当前案件所有 `is_active = 1` 的文档按 `doc_role` 字典序规范化序列化后取 SHA-256 计算得出。
- 注册文档时：
  - 若同 `doc_role` 的现行激活版本具有**完全相同的 `sha256`**，视为幂等无变更操作：不递增 `epoch`、不递增 `doc_revision`、不失效已有核验结论。
  - 若为新角色或 `sha256` 发生变化：
    1. 将旧激活文档置为 `is_active = 0`，插入 `version + 1` 的新激活记录；
    2. 递增 `doc_revision` 与 `epoch`，重算 `doc_bundle_hash`；
    3. 级联将所有 `PENDING`/`RUNNING`/`COMPLETED` 子任务置为 `status = INVALIDATED, is_valid = 0`（历史 `result_json` 仍保留供审计追溯，但无法通过审批门控）；
    4. 若案件处于 `VERIFYING` / `REVIEW_PENDING` / `APPROVED` / `REJECTED`，自动回退至 `INGESTING`；若处于 `PAUSED`，置 `needs_reingest = 1`。

### 2.5 外部幂等键语义

- 所有对外写接口均支持可选参数 `idempotency_key: str | None`。
- `request_hash` 由 `operation` 与规范化 JSON 载荷（排除非业务瞬态字段）计算 SHA-256。
- 在同一 `BEGIN IMMEDIATE` 事务中先查 `idempotency_keys`：
  - **命中且 `operation` 与 `request_hash` 一致**：直接返回持久化的原始结果（并标注 `idempotent_replay=True`），不重复修改状态、不重复递增 `epoch`、不产生重复审计日志。
  - **命中但 `operation` 或 `request_hash` 不一致**：抛出 `IdempotencyConflictError`，防止误复用幂等键造成静默数据错乱。
  - **未命中**：执行状态变更，并在同一事务提交前插入 `idempotency_keys`；若业务校验失败回滚，则幂等键不会残留。

---

## 3. 权衡与边界（Trade-offs）

- **单机 vs 分布式**：SQLite (WAL) 面向单节点本地/容器部署，零外部运维依赖、极易复现与压测；未来若演进至多副本无状态服务，只需基于相同的 SQL 契约与 `SELECT ... FOR UPDATE` / 乐观锁替换至 PostgreSQL（表结构与状态机不变量保持完全一致）。
- **`STALE_WRITE_REJECTED` 落盘策略**：过期写回虽抛出异常，但我们选择提交其审计事件而非连审计一起回滚，以保证“被拦截的并发竞态”在事后复盘中完全可见。
- **不在状态机层调用 LLM 或外部网络**：所有事务内仅包含纯本地确定性逻辑，确保锁持有时间在毫秒以内，避免长 I/O 拖死写锁。
