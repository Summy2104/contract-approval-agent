"""Main contract vs. supplement/attachment cross-document consistency checker (v0.3)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from contract_agent.chunking.checkpoint import IsolatedDocumentContext

_PARTY_A_RE = re.compile(
    r"(?:甲方|Party\s*A)\s*[:：]\s*([^\n，。,;；]+)", re.IGNORECASE
)
_PARTY_B_RE = re.compile(
    r"(?:乙方|Party\s*B)\s*[:：]\s*([^\n，。,;；]+)", re.IGNORECASE
)
_AMOUNT_WAN_RE = re.compile(
    r"(?:合同总金额|总价|总金额|合同金额|费用总计|Total\s+(?:Fee|Amount|Value))?[^\n。.;]{0,20}?"
    r"(?:人民币|RMB|CNY|¥)\s*([0-9]+(?:\.[0-9]+)?)\s*万",
    re.IGNORECASE,
)
_AMOUNT_STD_RE = re.compile(
    r"(USD|RMB|CNY|EUR|\$|¥|人民币)\s*([0-9]{1,3}(?:,[0-9]{3})+(?:\.[0-9]+)?|[0-9]{4,}(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
_PAYMENT_DAYS_RE = re.compile(
    r"(?:(?:pay(?:ment)?|付款|账期|支付)[^\n。.]{0,40}?(\d+)\s*(?:days|日|天)"
    r"|(\d+)\s*(?:日|天)内(?:完成)?(?:付款|支付))",
    re.IGNORECASE,
)
_UNLIMITED_LIABILITY_RE = re.compile(
    r"(?:unlimited\s+liability|uncapped\s+liability|remove[ds]?\s+(?:the\s+)?liability\s+cap"
    r"|无上限|不设上限|承担全部无限责任|取消违约金上限|取消责任上限)",
    re.IGNORECASE,
)
_LIABILITY_CAP_RE = re.compile(
    r"(?:liability\s+(?:is\s+)?capped\s+at[^\n.]+|cap(?:ped)?\s+at\s+\d+%[^\n.]*"
    r"|责任上限[^\n。]+|赔偿上限[^\n。]+|违约金上限[^\n。]+)",
    re.IGNORECASE,
)
_EXPIRY_DATE_RE = re.compile(
    r"(?:expir(?:y|es|ation)|end\s+date|valid\s+until|到期|有效期至|终止日期)"
    r"[^\n。.]{0,30}?(\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?)",
    re.IGNORECASE,
)
_JURISDICTION_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("Beijing Arbitration", re.compile(r"北京仲裁|Beijing\s+Arbitration|CIETAC\s+Beijing", re.IGNORECASE)),
    ("Shanghai Arbitration", re.compile(r"上海仲裁|Shanghai\s+Arbitration", re.IGNORECASE)),
    ("Shenzhen Court/Arbitration", re.compile(r"深圳.{0,8}(?:法院|仲裁)|Shenzhen\s+(?:Court|Arbitration)", re.IGNORECASE)),
    ("Hong Kong Arbitration", re.compile(r"香港仲裁|HKIAC|Hong\s+Kong", re.IGNORECASE)),
    ("Singapore Arbitration", re.compile(r"新加坡仲裁|SIAC|Singapore", re.IGNORECASE)),
    ("New York Law/Court", re.compile(r"New\s+York\s+(?:law|court|arbitration)|纽约法院", re.IGNORECASE)),
    ("California Law/Court", re.compile(r"California\s+(?:law|court)|加州法院", re.IGNORECASE)),
)
_EXPLICIT_AMENDMENT_RE = re.compile(
    r"(?:变更主合同第|修改主合同第|替代主合同第|amends?\s+(?:Section|Article)\s+\d+"
    r"|supersedes?\s+(?:Section|Article)\s+\d+)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ExtractedContractTerms:
    """Normalized commercial and legal terms extracted from a single document."""

    doc_role: str
    doc_sha256: str
    party_a: str | None = None
    party_b: str | None = None
    total_amount: float | None = None
    currency: str | None = None
    amount_quote: str = ""
    payment_days: int | None = None
    payment_quote: str = ""
    has_liability_cap: bool = False
    unlimited_liability: bool = False
    liability_quote: str = ""
    expiry_date: str | None = None
    jurisdiction: str | None = None
    has_explicit_amendment_ref: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "doc_role": self.doc_role,
            "doc_sha256": self.doc_sha256,
            "party_a": self.party_a,
            "party_b": self.party_b,
            "total_amount": self.total_amount,
            "currency": self.currency,
            "payment_days": self.payment_days,
            "has_liability_cap": self.has_liability_cap,
            "unlimited_liability": self.unlimited_liability,
            "expiry_date": self.expiry_date,
            "jurisdiction": self.jurisdiction,
            "has_explicit_amendment_ref": self.has_explicit_amendment_ref,
        }


@dataclass(frozen=True)
class CrossDocConflict:
    """Single detected conflict between the main contract and a supplement/attachment."""

    conflict_id: str
    severity: str  # "high" | "medium" | "low"
    field: str
    main_doc_role: str
    supplement_doc_role: str
    summary: str
    main_evidence: str
    supplement_evidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "conflict_id": self.conflict_id,
            "severity": self.severity,
            "field": self.field,
            "main_doc_role": self.main_doc_role,
            "supplement_doc_role": self.supplement_doc_role,
            "summary": self.summary,
            "main_evidence": self.main_evidence,
            "supplement_evidence": self.supplement_evidence,
        }


@dataclass(frozen=True)
class CrossDocAuditResult:
    """Aggregate cross-document verification report across main + supplements."""

    main_terms: ExtractedContractTerms
    supplement_terms: tuple[ExtractedContractTerms, ...]
    conflicts: tuple[CrossDocConflict, ...]
    risk_level: str  # "high" | "medium" | "low"

    def to_dict(self) -> dict[str, Any]:
        return {
            "main_terms": self.main_terms.to_dict(),
            "supplement_terms": [s.to_dict() for s in self.supplement_terms],
            "conflicts": [c.to_dict() for c in self.conflicts],
            "conflict_count": len(self.conflicts),
            "risk_level": self.risk_level,
        }


def _normalize_date(raw: str) -> str:
    digits = re.findall(r"\d+", raw)
    if len(digits) >= 3:
        return f"{int(digits[0]):04d}-{int(digits[1]):02d}-{int(digits[2]):02d}"
    return raw.strip()


def _normalize_currency(sym: str) -> str:
    upper = sym.upper()
    if upper in {"RMB", "CNY", "¥", "人民币"}:
        return "CNY"
    if upper in {"USD", "$"}:
        return "USD"
    return upper


def extract_contract_terms(ctx: IsolatedDocumentContext) -> ExtractedContractTerms:
    """Extract normalized commercial/legal fields deterministically from isolated doc text."""
    text = ctx.extracted_text

    pa_m = _PARTY_A_RE.search(text)
    pb_m = _PARTY_B_RE.search(text)
    party_a = pa_m.group(1).strip() if pa_m else None
    party_b = pb_m.group(1).strip() if pb_m else None

    total_amount: float | None = None
    currency: str | None = None
    amount_quote = ""
    wan_m = _AMOUNT_WAN_RE.search(text)
    if wan_m:
        total_amount = float(wan_m.group(1)) * 10_000.0
        currency = "CNY"
        amount_quote = wan_m.group(0).strip()
    else:
        std_m = _AMOUNT_STD_RE.search(text)
        if std_m:
            currency = _normalize_currency(std_m.group(1))
            total_amount = float(std_m.group(2).replace(",", ""))
            amount_quote = std_m.group(0).strip()

    pay_m = _PAYMENT_DAYS_RE.search(text)
    payment_days = int(pay_m.group(1) or pay_m.group(2)) if pay_m else None
    payment_quote = pay_m.group(0).strip() if pay_m else ""

    unlim_m = _UNLIMITED_LIABILITY_RE.search(text)
    cap_m = _LIABILITY_CAP_RE.search(text)
    unlimited = bool(unlim_m)
    has_cap = bool(cap_m) and not unlimited
    liability_quote = (
        unlim_m.group(0).strip()
        if unlim_m
        else (cap_m.group(0).strip() if cap_m else "")
    )

    exp_m = _EXPIRY_DATE_RE.search(text)
    expiry_date = _normalize_date(exp_m.group(1)) if exp_m else None

    jurisdiction: str | None = None
    for label, pattern in _JURISDICTION_PATTERNS:
        if pattern.search(text):
            jurisdiction = label
            break

    has_explicit_ref = bool(_EXPLICIT_AMENDMENT_RE.search(text))

    return ExtractedContractTerms(
        doc_role=ctx.doc_role,
        doc_sha256=ctx.doc_sha256,
        party_a=party_a,
        party_b=party_b,
        total_amount=total_amount,
        currency=currency,
        amount_quote=amount_quote,
        payment_days=payment_days,
        payment_quote=payment_quote,
        has_liability_cap=has_cap,
        unlimited_liability=unlimited,
        liability_quote=liability_quote,
        expiry_date=expiry_date,
        jurisdiction=jurisdiction,
        has_explicit_amendment_ref=has_explicit_ref,
    )


class CrossDocumentChecker:
    """Compares main contract terms against each supplement/attachment in isolation."""

    def compare_main_and_supplements(
        self,
        *,
        main_context: IsolatedDocumentContext,
        supplement_contexts: tuple[IsolatedDocumentContext, ...],
    ) -> CrossDocAuditResult:
        main_terms = extract_contract_terms(main_context)
        supp_terms_list = [extract_contract_terms(s) for s in supplement_contexts]
        conflicts: list[CrossDocConflict] = []

        for st in supp_terms_list:
            supp_conflicts_before = len(conflicts)

            # 1. Counterparty entity mismatch
            if main_terms.party_a and st.party_a and main_terms.party_a != st.party_a:
                conflicts.append(
                    CrossDocConflict(
                        conflict_id="CROSS_DOC_PARTY_MISMATCH",
                        severity="high",
                        field="party_a",
                        main_doc_role=main_terms.doc_role,
                        supplement_doc_role=st.doc_role,
                        summary=f"Party A mismatch: main='{main_terms.party_a}' vs supplement='{st.party_a}'.",
                        main_evidence=main_terms.party_a,
                        supplement_evidence=st.party_a,
                    )
                )
            if main_terms.party_b and st.party_b and main_terms.party_b != st.party_b:
                conflicts.append(
                    CrossDocConflict(
                        conflict_id="CROSS_DOC_PARTY_MISMATCH",
                        severity="high",
                        field="party_b",
                        main_doc_role=main_terms.doc_role,
                        supplement_doc_role=st.doc_role,
                        summary=f"Party B mismatch: main='{main_terms.party_b}' vs supplement='{st.party_b}'.",
                        main_evidence=main_terms.party_b,
                        supplement_evidence=st.party_b,
                    )
                )

            # 2. Contract total amount conflict
            if (
                main_terms.total_amount is not None
                and st.total_amount is not None
                and (
                    main_terms.total_amount != st.total_amount
                    or main_terms.currency != st.currency
                )
            ):
                increased = st.total_amount > main_terms.total_amount
                severity = "high" if (increased or not st.has_explicit_amendment_ref) else "medium"
                conflicts.append(
                    CrossDocConflict(
                        conflict_id="CROSS_DOC_AMOUNT_CONFLICT",
                        severity=severity,
                        field="total_amount",
                        main_doc_role=main_terms.doc_role,
                        supplement_doc_role=st.doc_role,
                        summary=(
                            f"Contract amount conflict: main={main_terms.currency} {main_terms.total_amount:,.2f} "
                            f"vs {st.doc_role}={st.currency} {st.total_amount:,.2f}."
                        ),
                        main_evidence=main_terms.amount_quote,
                        supplement_evidence=st.amount_quote,
                    )
                )

            # 3. Payment period extension conflict
            if (
                main_terms.payment_days is not None
                and st.payment_days is not None
                and st.payment_days != main_terms.payment_days
            ):
                delta = st.payment_days - main_terms.payment_days
                severity = (
                    "high"
                    if (st.payment_days > 90 or delta >= 30)
                    else ("medium" if delta > 0 else "low")
                )
                conflicts.append(
                    CrossDocConflict(
                        conflict_id="CROSS_DOC_PAYMENT_CONFLICT",
                        severity=severity,
                        field="payment_days",
                        main_doc_role=main_terms.doc_role,
                        supplement_doc_role=st.doc_role,
                        summary=(
                            f"Payment term differs: main={main_terms.payment_days} days "
                            f"vs {st.doc_role}={st.payment_days} days."
                        ),
                        main_evidence=main_terms.payment_quote,
                        supplement_evidence=st.payment_quote,
                    )
                )

            # 4. Liability cap overturned by supplement
            if main_terms.has_liability_cap and st.unlimited_liability:
                conflicts.append(
                    CrossDocConflict(
                        conflict_id="CROSS_DOC_LIABILITY_CAP_BREACH",
                        severity="high",
                        field="liability_cap",
                        main_doc_role=main_terms.doc_role,
                        supplement_doc_role=st.doc_role,
                        summary=(
                            f"{st.doc_role} overrides main contract liability cap with unlimited/uncapped liability."
                        ),
                        main_evidence=main_terms.liability_quote,
                        supplement_evidence=st.liability_quote,
                    )
                )

            # 5. Jurisdiction / governing law conflict
            if (
                main_terms.jurisdiction
                and st.jurisdiction
                and main_terms.jurisdiction != st.jurisdiction
            ):
                conflicts.append(
                    CrossDocConflict(
                        conflict_id="CROSS_DOC_JURISDICTION_CONFLICT",
                        severity="high",
                        field="jurisdiction",
                        main_doc_role=main_terms.doc_role,
                        supplement_doc_role=st.doc_role,
                        summary=(
                            f"Dispute venue conflict: main='{main_terms.jurisdiction}' "
                            f"vs {st.doc_role}='{st.jurisdiction}'."
                        ),
                        main_evidence=main_terms.jurisdiction,
                        supplement_evidence=st.jurisdiction,
                    )
                )

            # 6. Expiry date conflict
            if (
                main_terms.expiry_date
                and st.expiry_date
                and main_terms.expiry_date != st.expiry_date
            ):
                conflicts.append(
                    CrossDocConflict(
                        conflict_id="CROSS_DOC_EXPIRY_CONFLICT",
                        severity="medium",
                        field="expiry_date",
                        main_doc_role=main_terms.doc_role,
                        supplement_doc_role=st.doc_role,
                        summary=(
                            f"Expiry date differs: main={main_terms.expiry_date} "
                            f"vs {st.doc_role}={st.expiry_date}."
                        ),
                        main_evidence=main_terms.expiry_date,
                        supplement_evidence=st.expiry_date,
                    )
                )

            # 7. Implicit override warning when supplement contradicts main without citing clause
            if len(conflicts) > supp_conflicts_before and not st.has_explicit_amendment_ref:
                conflicts.append(
                    CrossDocConflict(
                        conflict_id="CROSS_DOC_IMPLICIT_OVERRIDE",
                        severity="medium",
                        field="amendment_reference",
                        main_doc_role=main_terms.doc_role,
                        supplement_doc_role=st.doc_role,
                        summary=(
                            f"{st.doc_role} contradicts main contract terms without explicitly "
                            "citing which main contract clause is amended."
                        ),
                        main_evidence=main_terms.doc_role,
                        supplement_evidence=st.doc_role,
                    )
                )

        severities = {c.severity for c in conflicts}
        if "high" in severities:
            risk_level = "high"
        elif "medium" in severities:
            risk_level = "medium"
        else:
            risk_level = "low"

        return CrossDocAuditResult(
            main_terms=main_terms,
            supplement_terms=tuple(supp_terms_list),
            conflicts=tuple(conflicts),
            risk_level=risk_level,
        )
