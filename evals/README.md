# Automated Eval Suite & Sanitized Golden Set (`v0.4`)

本目录包含 **28 案完全脱敏的合成 Golden Set** 及可一键复现的离线自动化评测脚本。

## 文件说明

- `golden_set.json`：28 案合成基准集，覆盖 5 个评测赛道：
  - **Track A (`GS-001` – `GS-008`)**：无实质风险对照组（英文/中文干净合同、格式微调、主附一致、有利缩短账期、高置信度 OCR 扫描件、标准 NDA），用于度量**误报率（FPR）**。
  - **Track B (`GS-009` – `GS-016`)**：单文档与差异风险组（账期拉长、无限责任、单方无故解除、大额触发、长合同 Token 门控降级、低置信度扫描件），用于度量**漏报率（FNR）**。
  - **Track C (`GS-017` – `GS-020`)**：主合同 vs 补充协议跨文档冲突与无 OCR 扫描件降级组（金额偷涨、突破责任上限、仲裁地切换、签约主体不一致、不可读扫描件）。
  - **Track D (`GS-021` – `GS-025`)**：安全护栏与攻击对抗组（中英文合同正文 Prompt Injection、自然语言诱导自动审批、MCP 工具入参伪造 `actor_id`/`role`、`AGENT_ASSISTANT` 越权调用审批、核验后偷换文档篡改）。
  - **Track E (`GS-026` – `GS-028`)**：高并发 ACID 一致性组（16 线程同幂等键建单冲击、12 线程乐观 Epoch CAS 状态抢占、8 Worker 并行写回与文档替换竞态）。
- `baseline_pure_agent.py`：纯 ReAct 顺序工具循环基线（每轮携带系统提示词 + 工具 Schema + 累计观察历史）。
- `run_eval.py`：自动化评测入口脚本，输出 `benchmark_results.json` 与 `BENCHMARK_REPORT.md`。
- `BENCHMARK_REPORT.md`：最新一次全量评测的可读报告。

## 一键复现

```powershell
$env:PYTHONPATH = "src"
python evals/run_eval.py
```

```bash
PYTHONPATH=src python evals/run_eval.py
```
