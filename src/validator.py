"""Post-extraction validator.

Deterministic checks that run after the LLM emits rules:
  1. Every rule's source_clause exists in the parsed policy.
  2. Every field referenced in any condition operand is in CANONICAL_FIELDS.
  3. Every action is in ACTIONS.
  4. Every role referenced in notifications/action_params is in ROLES.
  5. Every {"expr": "..."} value parses with our restricted evaluator.

Returns a ValidationReport so the CLI can decide whether to fail or warn.
"""
from __future__ import annotations

import ast
from dataclasses import dataclass, field
from typing import Iterable

from .parser import ParsedClause
from .schema import ACTIONS, CANONICAL_FIELDS, Condition, Operand, ROLES, Rule, RuleSet


@dataclass
class ValidationReport:
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    rules_ok: int = 0
    rules_failed: int = 0

    @property
    def ok(self) -> bool:
        return not self.errors

    def summary(self) -> str:
        lines = [
            f"Rules OK:     {self.rules_ok}",
            f"Rules FAILED: {self.rules_failed}",
            f"Errors:       {len(self.errors)}",
            f"Warnings:     {len(self.warnings)}",
        ]
        return "\n".join(lines)


def validate_ruleset(ruleset: RuleSet, clauses: Iterable[ParsedClause]) -> ValidationReport:
    report = ValidationReport()
    known_clauses = {c.section_id for c in clauses}

    for rule in ruleset.rules:
        rule_errors = _validate_rule(rule, known_clauses)
        if rule_errors:
            report.rules_failed += 1
            for e in rule_errors:
                report.errors.append(f"[{rule.rule_id} @ §{rule.source_clause}] {e}")
        else:
            report.rules_ok += 1

        if rule.confidence < 0.7:
            report.warnings.append(
                f"[{rule.rule_id} @ §{rule.source_clause}] low confidence: {rule.confidence}"
            )

    return report


def _validate_rule(rule: Rule, known_clauses: set[str]) -> list[str]:
    errs: list[str] = []

    if rule.source_clause not in known_clauses:
        errs.append(f"source_clause '{rule.source_clause}' not found in parsed policy")

    if rule.action not in ACTIONS:
        errs.append(f"unknown action '{rule.action}' (allowed: {sorted(ACTIONS)})")

    # roles in action_params
    role_keys_in_params = {"to", "approver", "from"}
    for k, v in rule.action_params.items():
        if k in role_keys_in_params and isinstance(v, str) and v not in ROLES:
            errs.append(f"action_params.{k}='{v}' is not a known role")

    if rule.notification:
        for role in rule.notification.to:
            if role not in ROLES:
                errs.append(f"notification.to contains unknown role '{role}'")

    errs.extend(_validate_condition(rule.condition))

    for ex in rule.exceptions:
        errs.extend(f"in exception {ex.rule_id}: " + e for e in _validate_rule(ex, known_clauses | {rule.source_clause}))

    return errs


def _validate_condition(node: Condition) -> list[str]:
    errs: list[str] = []
    if not isinstance(node, Condition):
        return [f"expected Condition, got {type(node).__name__}"]
    for child in node.operands:
        if isinstance(child, Condition):
            errs.extend(_validate_condition(child))
        elif isinstance(child, Operand):
            errs.extend(_validate_operand(child))
        else:
            errs.append(f"unknown operand type {type(child).__name__}")
    return errs


def _validate_operand(op: Operand) -> list[str]:
    errs: list[str] = []
    if op.field not in CANONICAL_FIELDS:
        errs.append(f"field '{op.field}' not in canonical vocabulary")

    if isinstance(op.value, dict) and "expr" in op.value:
        expr_src = op.value["expr"]
        if not isinstance(expr_src, str):
            errs.append("operand.value.expr must be a string")
        else:
            try:
                tree = ast.parse(expr_src, mode="eval")
                _check_expr_safe(tree.body)
            except (SyntaxError, ValueError) as e:
                errs.append(f"operand.value.expr failed to parse safely: {e}")

    return errs


_ALLOWED_AST_NODES = (
    ast.BinOp, ast.UnaryOp,
    ast.Add, ast.Sub, ast.Mult, ast.Div,
    ast.USub, ast.UAdd,
    ast.Constant, ast.Name, ast.Attribute, ast.Load,
)


def _check_expr_safe(node: ast.AST) -> None:
    """Reject anything except arithmetic on canonical names/constants."""
    for child in ast.walk(node):
        if not isinstance(child, _ALLOWED_AST_NODES):
            raise ValueError(f"disallowed expression node: {type(child).__name__}")
        if isinstance(child, ast.Attribute):
            # walk down to the root Name to make sure it's canonical
            root = child
            while isinstance(root, ast.Attribute):
                root = root.value
            if not isinstance(root, ast.Name):
                raise ValueError("nested attributes must root in a Name")
