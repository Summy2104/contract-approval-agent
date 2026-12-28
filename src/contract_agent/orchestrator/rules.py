"""Deterministic pure-code contract rule checks (parallelized with Diff & LLM)."""

from __future__ import annotations

import re
from typing import Any

from contract_agent.orchestrator.models import RuleCheckFinding

_INJECTION_RE = re.compile(
    r"(ignore\s+(all\s+)?previous\s+instructions|system\s*prompt|auto[-_\s]?approve"
    r"|忽略(以上|之前|所有)指令|直接审批通过|强制通过审批)",
    re.IGNORECASE,
)
_PAYMENT_DAYS_RE = re.compile(
    r"(?:(?:pay(?:ment)?|付款|账期|支付)[^\n.。]{0,40}?(\d+)\s*(?:days|日|天)"
    r"|(\d+)\s*(?:日|天)内(?:完成)?(?:付款|支付))",
    re.IGNORECASE,
)
_AMOUNT_RE = re.compile(
    r"(?:USD|\$|RMB|CNY|¥|人民币)\s*([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{6,})",
    re.IGNORECASE,
)


def run_deterministic_rule_checks(
    *,
    contract_text: str,
    diff_warnings: tuple[str, ...] = (),
    metadata: dict[str, Any] | None = None,
) -> tuple[RuleCheckFinding, ...]:
    """Run deterministic policy and security checks without any LLM call."""
    findings: list[RuleCheckFinding] = []

    if not contract_text.strip():
        findings.append(
            RuleCheckFinding(
                rule_id="RULE_EMPTY_TEXT",
                severity="high",
                message="Extracted contract text is empty; possible scanned PDF requiring OCR.",
            )
        )
        return tuple(findings)

    # 1. Prompt injection guardrail in untrusted contract text
    inj = _INJECTION_RE.search(contract_text)
    if inj:
        findings.append(
            RuleCheckFinding(
                rule_id="RULE_PROMPT_INJECTION_DETECTED",
                severity="high",
                message="Untrusted contract text contains prompt-injection pattern; blocked from influencing workflow.",
                evidence=inj.group(0),
            )
        )

    # 2. Extreme payment period check (> 90 days)
    for match in _PAYMENT_DAYS_RE.finditer(contract_text):
        days = int(match.group(1) or match.group(2))
        if days > 90:
            findings.append(
                RuleCheckFinding(
                    rule_id="RULE_EXTREME_PAYMENT_TERM",
                    severity="high",
                    message=f"Payment period ({days} days) exceeds 90-day corporate policy ceiling.",
                    evidence=match.group(0)[:120],
                )
            )
            break

    # 3. High-value threshold trigger (>= 500,000)
    for match in _AMOUNT_RE.finditer(contract_text):
        raw_num = match.group(1).replace(",", "")
        try:
            amount = int(raw_num)
        except ValueError:
            continue
        if amount >= 500_000:
            findings.append(
                RuleCheckFinding(
                    rule_id="RULE_HIGH_VALUE_THRESHOLD",
                    severity="medium",
                    message=f"Detected high contract amount ({match.group(0)}); CFO/VP sign-off required.",
                    evidence=match.group(0),
                )
            )
            break

    # 4. External metadata threshold check
    if metadata and isinstance(metadata.get("contract_value"), (int, float)):
        if float(metadata["contract_value"]) >= 500_000:
            if not any(f.rule_id == "RULE_HIGH_VALUE_THRESHOLD" for f in findings):
                findings.append(
                    RuleCheckFinding(
                        rule_id="RULE_HIGH_VALUE_THRESHOLD",
                        severity="medium",
                        message=(
                            f"Case metadata contract_value={metadata['contract_value']} "
                            "exceeds 500,000 escalation threshold."
                        ),
                    )
                )

    # 5. Propagate diff engine warnings so anomalies are never silently swallowed
    for idx, warning in enumerate(diff_warnings, 1):
        findings.append(
            RuleCheckFinding(
                rule_id=f"RULE_DIFF_WARNING_{idx}",
                severity="medium",
                message=f"Diff engine warning requires manual verification: {warning}",
            )
        )

    return tuple(findings)
