"""Rule execution engine.

Loads an extracted RuleSet and evaluates it against a structured invoice
context. Produces a verdict + list of fired rules with traceable reasons.

Invoice context shape (all fields optional; missing -> the rule's operand
evaluates to None which makes most comparisons False unless op is `not_exists`):

{
  "invoice": {
      "invoice_number": "INV-001",
      "invoice_date": "2025-05-14",       # ISO
      "processing_date": "2025-05-14",
      "grand_total": 150000,
      "total_taxable": 127000,
      "total_tax": 23000,
      "cgst_total": 11500,
      "sgst_total": 11500,
      "igst_total": 0,
      "place_of_supply": "27",
      "is_handwritten": false,
      "has_qr_code": true,
      "qr_invoice_number": "INV-001",
      "qr_vendor_gstin": "27AABCC1234F1Z5",
      "has_digital_signature": false,
      "digital_signature_valid": null,
      "duplicate_exists": false,
      "deviation_age_hours": 0,
      "lines": [
        {"quantity": 10, "unit_rate": 12000, "po_line_id": 1}
      ]
  },
  "po": {"exists": true, "is_active": true, "total_amount": 150000, "is_goods_based": true,
         "lines": [{"id": 1, "quantity": 10, "unit_rate": 12000}]},
  "grn": {"exists": true, "grn_date": "2025-05-13",
          "lines": [{"po_line_id": 1, "quantity_received": 10}]},
  "vendor": {"gstin": "27AABCC1234F1Z5", "pan": "AABCC1234F", "gstin_in_master": true,
             "pan_matches_gstin": true, "is_watchlist": false},
  "buyer":  {"gstin_state_code": "27"},
  "supply": {"is_intra_state": true}
}
"""
from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from .schema import Condition, Operand, Rule, RuleSet


# ----- public API ----------------------------------------------------------

@dataclass
class RuleResult:
    rule_id: str
    source_clause: str
    fired: bool
    action: str
    action_params: dict
    reason: str
    exception_applied: str | None = None

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "source_clause": self.source_clause,
            "fired": self.fired,
            "action": self.action,
            "action_params": self.action_params,
            "reason": self.reason,
            "exception_applied": self.exception_applied,
        }


@dataclass
class Verdict:
    final_status: str          # AUTO_APPROVE | ROUTE_FOR_APPROVAL:<role> | ESCALATE:<role> | REJECT | HOLD | NEEDS_REVIEW
    fired_rules: list[RuleResult] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)
    notifications: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "final_status": self.final_status,
            "fired_rules": [r.to_dict() for r in self.fired_rules],
            "flags": self.flags,
            "notifications": self.notifications,
        }


class RuleEngine:
    def __init__(self, ruleset: RuleSet):
        self.ruleset = ruleset

    @classmethod
    def from_json(cls, path: str | Path) -> "RuleEngine":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        return cls(RuleSet.model_validate(data))

    def evaluate(self, invoice_ctx: dict) -> Verdict:
        ctx = _enrich_context(invoice_ctx)
        rules_sorted = sorted(self.ruleset.rules, key=lambda r: r.priority)

        results: list[RuleResult] = []
        flags: list[str] = []
        notifications: list[dict] = []
        hard_action: tuple[str, dict] | None = None  # REJECT or HOLD short-circuits routing

        for rule in rules_sorted:
            for sub_ctx in _expand_per_line_contexts(rule, ctx):
                fired, reason = _evaluate_condition(rule.condition, sub_ctx)
                if not fired:
                    continue

                action, params, ex_applied = rule.action, dict(rule.action_params), None
                for ex in rule.exceptions:
                    ex_fired, _ = _evaluate_condition(ex.condition, sub_ctx)
                    if ex_fired:
                        action, params, ex_applied = ex.action, dict(ex.action_params), ex.rule_id
                        break

                results.append(RuleResult(
                    rule_id=rule.rule_id,
                    source_clause=rule.source_clause,
                    fired=True,
                    action=action,
                    action_params=params,
                    reason=reason,
                    exception_applied=ex_applied,
                ))

                if action == "FLAG":
                    flag = params.get("flag") or rule.description
                    flags.append(flag)
                if rule.notification:
                    notifications.append({
                        "rule_id": rule.rule_id,
                        "to": rule.notification.to,
                        "within_minutes": rule.notification.within_minutes,
                        "template_fields": rule.notification.template_fields,
                    })
                if action in ("REJECT", "HOLD") and hard_action is None:
                    hard_action = (action, params)

        # Final status: prefer the most restrictive outcome.
        final = _decide_final_status(results, hard_action)
        return Verdict(final_status=final, fired_rules=results, flags=flags, notifications=notifications)


# ----- context enrichment --------------------------------------------------

def _enrich_context(ctx: dict) -> dict:
    """Compute `derived.*` fields and normalize shape so condition eval is trivial."""
    out = json.loads(json.dumps(ctx))  # deep copy

    inv = out.setdefault("invoice", {})
    po = out.setdefault("po", {})
    grn = out.setdefault("grn", {})
    vendor = out.setdefault("vendor", {})
    out.setdefault("buyer", {})
    out.setdefault("supply", {})
    derived = out.setdefault("derived", {})

    # amount variance
    inv_total = inv.get("grand_total")
    po_total = po.get("total_amount")
    if isinstance(inv_total, (int, float)) and isinstance(po_total, (int, float)) and po_total != 0:
        derived["amount_variance_pct"] = (inv_total - po_total) / po_total * 100

    # tax sum diff
    if all(isinstance(inv.get(k), (int, float)) for k in ("total_taxable", "total_tax", "grand_total")):
        derived["tax_sum_diff"] = abs(inv["total_taxable"] + inv["total_tax"] - inv["grand_total"])

    # PO existence default
    po.setdefault("exists", po_total is not None)
    grn.setdefault("exists", bool(grn.get("lines")))

    return out


def _expand_per_line_contexts(rule: Rule, ctx: dict) -> list[dict]:
    """If a rule references `invoice_line.*`, `po_line.*`, or `grn.quantity_received`,
    evaluate it once per invoice line item with the matched PO/GRN line bound in.
    Otherwise return a single context.
    """
    fields_used = set(_walk_fields(rule.condition))
    line_level = any(f.startswith(("invoice_line.", "po_line.")) for f in fields_used) or \
                 "grn.quantity_received" in fields_used
    if not line_level:
        return [ctx]

    inv_lines = ctx.get("invoice", {}).get("lines") or []
    po_lines = {l.get("id"): l for l in (ctx.get("po", {}).get("lines") or [])}
    grn_lines_by_po_line = {}
    for gl in ctx.get("grn", {}).get("lines") or []:
        grn_lines_by_po_line[gl.get("po_line_id")] = gl

    out: list[dict] = []
    for il in inv_lines:
        sub = json.loads(json.dumps(ctx))
        sub.setdefault("invoice_line", {})["quantity"] = il.get("quantity")
        sub["invoice_line"]["unit_rate"] = il.get("unit_rate")
        po_line = po_lines.get(il.get("po_line_id"), {})
        sub.setdefault("po_line", {})["quantity"] = po_line.get("quantity")
        sub["po_line"]["unit_rate"] = po_line.get("unit_rate")
        grn_line = grn_lines_by_po_line.get(il.get("po_line_id"), {})
        sub.setdefault("grn", {})["quantity_received"] = grn_line.get("quantity_received")
        # per-line rate variance
        try:
            iv = sub["invoice_line"]["unit_rate"]; pv = sub["po_line"]["unit_rate"]
            if isinstance(iv, (int, float)) and isinstance(pv, (int, float)) and pv != 0:
                sub.setdefault("derived", {})["rate_variance_pct"] = abs(iv - pv) / pv * 100
        except Exception:
            pass
        out.append(sub)
    return out or [ctx]


def _walk_fields(node: Condition) -> Iterable[str]:
    for child in node.operands:
        if isinstance(child, Condition):
            yield from _walk_fields(child)
        elif isinstance(child, Operand):
            yield child.field


# ----- condition evaluator -------------------------------------------------

def _resolve_field(ctx: dict, dotted: str) -> Any:
    cur: Any = ctx
    for part in dotted.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _resolve_value(v: Any, ctx: dict) -> Any:
    if isinstance(v, dict) and "expr" in v:
        return _safe_eval(v["expr"], ctx)
    return v


_ALLOWED_AST_NODES = (
    ast.BinOp, ast.UnaryOp,
    ast.Add, ast.Sub, ast.Mult, ast.Div,
    ast.USub, ast.UAdd,
    ast.Constant, ast.Name, ast.Attribute, ast.Load,
)


def _safe_eval(expr: str, ctx: dict) -> Any:
    """Evaluate a simple arithmetic expression referencing canonical fields."""
    tree = ast.parse(expr, mode="eval")
    return _eval_node(tree.body, ctx)


def _eval_node(node: ast.AST, ctx: dict) -> Any:
    if not isinstance(node, _ALLOWED_AST_NODES):
        raise ValueError(f"disallowed: {type(node).__name__}")
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        return ctx.get(node.id)
    if isinstance(node, ast.Attribute):
        path = []
        cur: ast.AST = node
        while isinstance(cur, ast.Attribute):
            path.append(cur.attr); cur = cur.value
        if not isinstance(cur, ast.Name):
            raise ValueError("expr must root in a Name")
        return _resolve_field(ctx, cur.id + "." + ".".join(reversed(path)))
    if isinstance(node, ast.BinOp):
        l = _eval_node(node.left, ctx); r = _eval_node(node.right, ctx)
        if l is None or r is None:
            return None
        if isinstance(node.op, ast.Add): return l + r
        if isinstance(node.op, ast.Sub): return l - r
        if isinstance(node.op, ast.Mult): return l * r
        if isinstance(node.op, ast.Div): return l / r if r != 0 else None
    if isinstance(node, ast.UnaryOp):
        v = _eval_node(node.operand, ctx)
        if v is None: return None
        if isinstance(node.op, ast.USub): return -v
        if isinstance(node.op, ast.UAdd): return +v
    raise ValueError(f"unhandled node: {type(node).__name__}")


def _evaluate_condition(node: Condition, ctx: dict) -> tuple[bool, str]:
    """Returns (fired, human_readable_reason)."""
    if not isinstance(node, Condition):
        return False, "malformed condition"

    op = node.operator
    if op == "AND":
        reasons = []
        for c in node.operands:
            ok, r = _evaluate_child(c, ctx)
            reasons.append(r)
            if not ok:
                return False, f"AND failed: {r}"
        return True, " AND ".join(reasons)
    if op == "OR":
        reasons = []
        for c in node.operands:
            ok, r = _evaluate_child(c, ctx)
            if ok:
                return True, f"OR matched: {r}"
            reasons.append(r)
        return False, "OR none matched"
    if op == "NOT":
        if not node.operands:
            return False, "NOT with no operand"
        ok, r = _evaluate_child(node.operands[0], ctx)
        return (not ok), f"NOT({r})"
    return False, f"unknown operator {op}"


def _evaluate_child(child, ctx: dict) -> tuple[bool, str]:
    if isinstance(child, Condition):
        return _evaluate_condition(child, ctx)
    if isinstance(child, Operand):
        return _evaluate_operand(child, ctx)
    return False, "unknown child"


def _evaluate_operand(op: Operand, ctx: dict) -> tuple[bool, str]:
    lhs = _resolve_field(ctx, op.field)
    rhs = _resolve_value(op.value, ctx)

    reason_lhs = f"{op.field}={lhs!r}"
    reason_rhs = f"{rhs!r}"

    if op.op == "exists":
        return (lhs is not None), f"{op.field} exists -> {lhs is not None}"
    if op.op == "not_exists":
        return (lhs is None), f"{op.field} not_exists -> {lhs is None}"

    if lhs is None:
        return False, f"{op.field} is null (cannot compare)"

    try:
        if op.op == "==": return (lhs == rhs), f"{reason_lhs} == {reason_rhs}"
        if op.op == "!=": return (lhs != rhs), f"{reason_lhs} != {reason_rhs}"
        if op.op == ">":  return (lhs > rhs),  f"{reason_lhs} > {reason_rhs}"
        if op.op == "<":  return (lhs < rhs),  f"{reason_lhs} < {reason_rhs}"
        if op.op == ">=": return (lhs >= rhs), f"{reason_lhs} >= {reason_rhs}"
        if op.op == "<=": return (lhs <= rhs), f"{reason_lhs} <= {reason_rhs}"
        if op.op == "in":     return (lhs in rhs), f"{reason_lhs} in {reason_rhs}"
        if op.op == "not_in": return (lhs not in rhs), f"{reason_lhs} not in {reason_rhs}"
        if op.op == "matches":
            import re as _re
            return (bool(_re.search(str(rhs), str(lhs))), f"{reason_lhs} matches {reason_rhs}")
    except TypeError:
        return False, f"type mismatch comparing {reason_lhs} {op.op} {reason_rhs}"

    return False, f"unsupported op {op.op}"


# ----- final-status aggregation -------------------------------------------

# Higher rank wins (most restrictive).
_RANK = {
    "REJECT": 100,
    "HOLD": 90,
    "ESCALATE": 80,
    "ROUTE_FOR_APPROVAL": 70,
    "REQUIRE_ADDITIONAL_APPROVAL": 65,
    "AUTO_APPROVE": 10,
    "FLAG": 5,
    "NOTIFY": 1,
}


def _decide_final_status(results: list[RuleResult], hard: tuple[str, dict] | None) -> str:
    if hard:
        action, params = hard
        if action == "REJECT":
            reason = params.get("reason", "")
            return f"REJECT{f' ({reason})' if reason else ''}"
        if action == "HOLD":
            status = params.get("status", "")
            return f"HOLD{f' ({status})' if status else ''}"

    best_rank = -1
    best: tuple[str, dict] | None = None
    for r in results:
        rk = _RANK.get(r.action, 0)
        if rk > best_rank:
            best_rank = rk
            best = (r.action, r.action_params)
    if best is None:
        return "AUTO_APPROVE"  # nothing fired
    action, params = best
    if action in ("ROUTE_FOR_APPROVAL", "ESCALATE", "REQUIRE_ADDITIONAL_APPROVAL"):
        return f"{action}:{params.get('to', 'unknown')}"
    return action
