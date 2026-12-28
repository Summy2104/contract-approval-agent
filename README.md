# Contract Approval Agent v2 (`contract-approval-agent`)

面向企业级合同审批辅助场景的 **Code-First 混合编排 Agent** 参考实现。项目聚焦生产级 Agent 系统在**状态一致性、并发安全、证据防漂移、权限信任边界与可评测性**上的核心工程挑战，采用完全脱敏的合成数据与可插拔外部系统适配器设计。

> **当前版本**：`v0.4.0` — 全里程碑（`v0.1` → `v0.4`）完整交付：SQLite (WAL) ACID 状态机 + Code-First 混合编排器 + 受控服务端/MCP 信任边界 + 可插拔外部系统 Port/Adapter + `draftable-tool` 差异比对 + 长合同分块/Token 门控/任务级 Checkpoint/主附跨文档核对/OCR 降级 + 28 案脱敏 Golden Set 自动化评测。

---

## 核心工程特性

| 维度 | 解决的真实痛点 | 实现机制 |
|---|---|---|
| **SQLite (WAL) ACID 状态机** | 多 Agent / 异步回调并发改写状态导致脏写、状态回退或锁死 | `WAL + synchronous=FULL + foreign_keys=ON + BEGIN IMMEDIATE` 序列化写事务，消除读升级写死锁 |
| **正向 + 逆向控制状态** | 审批流中途暂停、撤销、取消时异步任务失控 | 完整支持 `PAUSED` 与两阶段协作取消 `CANCELLING → CANCELED` |
| **Epoch 代次围栏（Fencing）** | 暂停/取消/文档变更后，过期异步任务延迟回写污染最新状态 | 每次控制面变更递增 `epoch`；子任务回写强制校验 `expected_epoch == case.epoch`，过期写回触发 `StaleEpochError` 并落审计日志 |
| **文档 SHA-256 级联失效** | 合同文本被偷偷替换或修改后，旧核验结果被误用于审批通过 | 按 `doc_role` 维护文档版本与确定性 `doc_bundle_hash`；同内容重传幂等跳过，内容变更自动级联失效所有历史核验与待执行任务并回退状态至 `INGESTING` |
| **外部幂等键（Idempotency Key）** | Webhook / MCP / 重试机制导致重复建单、重复推进或重复发签 | 与业务变更同事务写入 `idempotency_keys`；同 key 同 payload 重放原结果，同 key 异 payload 报 `IdempotencyConflictError` |
| **全链路不可变审计日志** | 审批责任无法追溯、过期写回缺乏可观测性 | 每次状态流转、文档变更、级联失效、被拦截的过期写回均落盘 `audit_events` |

---

## 迭代路线图（v0.1 → v0.4）

- [x] **v0.1**：仓库工程骨架 + 架构设计文档（ADR）+ SQLite (WAL) ACID 状态机（正向流转 + `PAUSED`/`CANCELLING`/`CANCELED` 逆向状态 + `epoch` 代次防过期写回 + 文档 SHA-256 级联失效 + 外部幂等键）+ 并发与状态机全套单测
- [x] **v0.2**：Code-First 混合编排器（代码管确定性流转与并行核验，LLM 只做意图理解/语义条款/摘要）+ 受控服务端/MCP 信任边界（网关强制注入 `actor_id` 防模型伪造）+ 外部系统 Port/Adapter（可插拔 Mock 合同系统/电子签/归档）+ 收编 `draftable-tool` 差异比对模块
- [x] **v0.3**：长合同条款级分块（Token 预算门控）+ 多合同独立上下文与任务级 Checkpoint + 主合同与补充协议跨文档核对 + 扫描件可插拔 OCR 降级接口
- [x] **v0.4**：28 案脱敏合成 Golden Set + 自动化 Eval 评测脚本（漏报率、误报率、护栏拦截率、并发一致性、纯 Agent vs Code-First 耗时与成本对比）

---

## 实测评测摘要（v0.4 离线 Golden Set）

> 详见完整自动生成报告：[evals/BENCHMARK_REPORT.md](evals/BENCHMARK_REPORT.md)（评测边界：28 案完全脱敏合成数据集 + `LocalTextDiffApi` + `DeterministicMockLLMProvider` + `MockOCRProvider`）。

| 评测维度 | 实测结果 | 说明 |
|---|---:|---|
| **漏报率（FNR）** | **0.0%** | TP=12, FN=0（单文档风险、长合同降级、主附冲突、模糊/无 OCR 扫描件全检出） |
| **误报率（FPR）** | **0.0%** | TN=8, FP=0（格式微调、主附一致、有利缩短账期零误报） |
| **护栏拦截率** | **100.0%** | 5/5 拦截（中英文 Prompt Injection、MCP `actor_id` 伪造、RBAC 越权、核验后篡改文档） |
| **并发一致性** | **100.0%** | 3/3 通过（16 线程幂等冲击、12 线程 CAS 竞态、8 Worker vs 文档替换竞态） |
| **Code-First vs 纯 Agent LLM 调用次数** | **2.00 vs 4.70（-57.5%）** | 确定性流转与并行核验下沉代码，LLM 仅做语义审查与摘要 |
| **Code-First vs 纯 Agent 平均 Token** | **442.5 vs 4988.8（-91.1%）** | 消除多轮工具 Schema 与累计对话历史膨胀 |
| **预估千案 API 成本** | **\$0.1279 vs \$0.8889（-85.6%）** | 按 gpt-4o-mini 级别公开费率测算 |
| **预估端到端延迟（450ms/LLM RTT）** | **992.3 ms vs 2149.3 ms（-53.8%）** | 减少串行 LLM 轮次并并行执行 Diff/规则/跨文档核验 |

---

## 目录结构

```text
contract-approval-agent/
├── docs/
│   ├── architecture.md                                  # 系统架构总览与状态机图
│   └── adr/
│       ├── 0001-sqlite-wal-acid-state-machine.md        # ADR-001: SQLite WAL ACID 状态机设计
│       ├── 0002-code-first-orchestration-and-trust-boundary.md  # ADR-002: Code-First 编排与信任边界 (v0.2)
│       └── 0003-document-chunking-and-eval-strategy.md  # ADR-003: 长文档分块、OCR 降级与评测蓝图 (v0.3-v0.4)
├── src/
│   └── contract_agent/
│       ├── domain/          # 状态枚举、状态转移矩阵、数据模型、领域异常
│       ├── state_machine/   # SQLite (WAL) DDL、连接与事务原语、StateMachineEngine
│       ├── ports/           # (v0.2) 外部系统抽象端口（合同系统 / 电子签 / 归档 / Diff / LLM）
│       ├── orchestrator/    # (v0.2) Code-First 混合编排器
│       ├── diff/            # (v0.2) 收编的 Draftable 差异比对与 Git-diff 报告层
│       ├── gateway/         # (v0.2) 受控服务端 / MCP 信任边界
│       └── chunking/        # (v0.3) 条款级分块、Checkpoint 与 OCR 降级接口
├── evals/                   # (v0.4) 脱敏合成 Golden Set 与自动化评测脚本
└── tests/                   # 状态机、Epoch 围栏、级联失效、幂等键与多线程并发测试
```

---

## 快速开始（测试与评测）

核心代码与离线评测套件仅依赖 Python 3.11+ 标准库（零第三方运行依赖），可直接在任意本地环境运行：

```bash
# 运行全部 51 项单元测试与集成/并发/Eval 回归测试
PYTHONPATH=src python -m unittest discover -s tests -p "test_*.py" -v

# 一键运行 28 案 Golden Set 自动化评测并刷新报告
PYTHONPATH=src python evals/run_eval.py
```

Windows PowerShell 示例：

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -p "test_*.py" -v
python evals/run_eval.py
```

---

## 文档导航

- [系统架构总览](docs/architecture.md)
- [ADR-001: SQLite (WAL) ACID 状态机与并发一致性设计](docs/adr/0001-sqlite-wal-acid-state-machine.md)
- [ADR-002: Code-First 混合编排器与受控服务端/MCP 信任边界](docs/adr/0002-code-first-orchestration-and-trust-boundary.md)
- [ADR-003: 长合同分块、多文档核对、OCR 降级与 Eval 评测体系](docs/adr/0003-document-chunking-and-eval-strategy.md)
