"""Pydantic models defining the canonical rule schema.

This is the contract every extracted rule must conform to. The schema
mirrors the example shape in the challenge brief and is what makes the
rule output deterministic and machine-executable.
"""
from __future__ import annotations

from typing import Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field

# Canonical field names the LLM is allowed to reference in conditions.
# Anything outside this set fails validation.
CANONICAL_FIELDS: set[str] = {
    # Invoice header
    "invoice.invoice_number",
    "invoice.invoice_date",
    "invoice.processing_date",
    "invoice.grand_total",
    "invoice.total_taxable",
    "invoice.total_tax",
    "invoice.cgst_total",
    "invoice.sgst_total",
    "invoice.igst_total",
    "invoice.place_of_supply",
    "invoice.is_handwritten",
    "invoice.has_qr_code",
    "invoice.qr_invoice_number",
    "invoice.qr_vendor_gstin",
    "invoice.has_digital_signature",
    "invoice.digital_signature_valid",
    "invoice.duplicate_exists",
    "invoice.deviation_age_hours",
    # Invoice line items (the rule engine iterates over these for line-level rules)
    "invoice_line.quantity",
    "invoice_line.unit_rate",
    # PO
    "po.exists",
    "po.is_active",
    "po.total_amount",
    "po.is_goods_based",
    "po_line.quantity",
    "po_line.unit_rate",
    # GRN
    "grn.exists",
    "grn.quantity_received",
    "grn.grn_date",
    # Vendor / compliance
    "vendor.gstin",
    "vendor.gstin_in_master",
    "vendor.pan",
    "vendor.pan_matches_gstin",
    "vendor.is_watchlist",
    # Buyer
    "buyer.gstin_state_code",
    # Supply
    "supply.is_intra_state",
    # Derived (the engine computes these before evaluating rules)
    "derived.amount_variance_pct",
    "derived.rate_variance_pct",
    "derived.tax_sum_diff",
}

# Roles that can appear in `action` and `notification.to`.
ROLES: set[str] = {
    "ap_clerk",
    "ap_manager",
    "department_head",
    "finance_controller",
    "cfo",
    "procurement",
    "internal_audit",
    "system",
}

# Allowed top-level actions. Action-specific params live in `action_params`.
ACTIONS: set[str] = {
    "AUTO_APPROVE",
    "REJECT",
    "HOLD",
    "FLAG",
    "ROUTE_FOR_APPROVAL",
    "NOTIFY",
    "ESCALATE",
    "REQUIRE_ADDITIONAL_APPROVAL",
}

CATEGORIES = Literal[
    "VALIDATION",
    "THREE_WAY_MATCH",
    "TAX",
    "COMPLIANCE",
    "APPROVAL",
    "NOTIFICATION",
    "DIGITAL",
]

ComparisonOp = Literal[
    "==", "!=", ">", "<", ">=", "<=",
    "in", "not_in", "matches", "exists", "not_exists",
]


class Operand(BaseModel):
    """A single comparison: field <op> value.

    `value` may be a literal (number/str/bool/list) or an expression
    referencing other canonical fields, written as {"expr": "po.total_amount * 1.10"}.
    """
    model_config = ConfigDict(extra="forbid")
    kind: Literal["operand"] = "operand"
    field: str
    op: ComparisonOp
    value: Any = None  # literal | {"expr": "..."} | null for exists/not_exists


class Condition(BaseModel):
    """Boolean tree. operands can be nested Conditions or leaf Operands."""
    model_config = ConfigDict(extra="forbid")
    kind: Literal["condition"] = "condition"
    operator: Literal["AND", "OR", "NOT"]
    operands: list[Union["Condition", Operand]] = Field(default_factory=list)


Condition.model_rebuild()


class Notification(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["email"] = "email"
    to: list[str]
    within_minutes: int
    template_fields: list[str] = Field(default_factory=list)


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rule_id: str  # e.g. AP-TWM-001
    source_clause: str  # e.g. "Section 2.2(c)"
    source_text: str  # verbatim snippet for traceability
    category: CATEGORIES
    description: str
    condition: Condition
    action: str  # one of ACTIONS
    action_params: dict[str, Any] = Field(default_factory=dict)
    # Each entry in `exceptions` is an additional condition that, if true,
    # OVERRIDES this rule's action. Action override goes in action_params of
    # the exception via `override_action`.
    exceptions: list["Rule"] = Field(default_factory=list)
    requires_justification: bool = False
    notification: Notification | None = None
    priority: int = 100  # lower runs earlier
    confidence: float = 1.0


Rule.model_rebuild()


class RuleSet(BaseModel):
    """Top-level container for an extracted rule set."""
    model_config = ConfigDict(extra="forbid")
    rules: list[Rule]
    metadata: dict[str, Any] = Field(default_factory=dict)


def schema_example_for_prompt() -> str:
    """A compact JSON example shown to the LLM so it knows the target shape."""
    return """{
  "rule_id": "AP-TWM-003",
  "source_clause": "Section 2.2(c)",
  "source_text": "If the Invoice Total Amount exceeds the PO Amount by 10% or more, the invoice is escalated to the Finance Controller with a mandatory justification note.",
  "category": "THREE_WAY_MATCH",
  "description": "Escalate invoice to Finance Controller if invoice total exceeds PO by 10% or more.",
  "condition": {
    "kind": "condition",
    "operator": "AND",
    "operands": [
      {"kind": "operand", "field": "invoice.grand_total", "op": ">=", "value": {"expr": "po.total_amount * 1.10"}}
    ]
  },
  "action": "ESCALATE",
  "action_params": {"to": "finance_controller"},
  "exceptions": [],
  "requires_justification": true,
  "notification": {
    "type": "email",
    "to": ["finance_controller", "internal_audit"],
    "within_minutes": 15,
    "template_fields": ["invoice_number", "vendor_name", "po_number", "deviation_type", "deviation_details", "recommended_action"]
  },
  "priority": 50,
  "confidence": 0.95
}"""
