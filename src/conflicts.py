"""Conflict / overlap detector for extracted rules.

For each pair of rules in the same category, find numeric ranges they
each impose on the same canonical field and check whether those ranges
overlap. If they overlap AND the rules' actions are mutually exclusive,
we flag it as a conflict. Otherwise it's reported as a soft overlap (e.g.
expected, like §5.1 vs §5.5 watchlist where 5.1 has 5.5 as exception).

Limitations: only handles numeric ranges expressed via comparison operators
on the same field. Does not solve general SAT-like overlap problems.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from itertools import combinations
from typing import Iterable

from .schema import Condition, Operand, Rule, RuleSet


# Actions that conflict with each other when conditions overlap.
_EXCLUSIVE_CLASSES: list[set[str]] = [
    {"AUTO_APPROVE"},
    {"REJECT"},
    {"HOLD"},
    {"ROUTE_FOR_APPROVAL", "ESCALATE", "REQUIRE_ADDITIONAL_APPROVAL"},
]


def _action_class(action: str) -> int:
    for i, cls in enumerate(_EXCLUSIVE_CLASSES):
        if action in cls:
            return i
    return -1  # FLAG / NOTIFY don't conflict with routing


@dataclass
class Conflict:
    rule_a: str
    rule_b: str
    field: str
    overlap_range: tuple[float, float]
    action_a: str
    action_b: str
    severity: str  # "hard" | "soft"
    note: str

    def to_dict(self) -> dict:
        return {
            "rule_a": self.rule_a,
            "rule_b": self.rule_b,
            "field": self.field,
            "overlap_range": list(self.overlap_range),
            "action_a": self.action_a,
            "action_b": self.action_b,
            "severity": self.severity,
            "note": self.note,
        }


def detect_conflicts(ruleset: RuleSet) -> list[Conflict]:
    out: list[Conflict] = []
    for a, b in combinations(ruleset.rules, 2):
        if a.category != b.category:
            continue
        ranges_a = _numeric_ranges(a.condition)
        ranges_b = _numeric_ranges(b.condition)
        for field in set(ranges_a) & set(ranges_b):
            lo_a, hi_a = ranges_a[field]
            lo_b, hi_b = ranges_b[field]
            lo = max(lo_a, lo_b)
            hi = min(hi_a, hi_b)
            if lo > hi:  # disjoint
                continue
            ca, cb = _action_class(a.action), _action_class(b.action)
            mutually_exclusive = ca != -1 and cb != -1 and ca != cb
            # Soften the verdict if either side has an exception that covers
            # the same field with an opposite action -- that's intended overrides.
            if _has_exception_covering(a, field) or _has_exception_covering(b, field):
                severity = "soft"
                note = "Overlap exists, but at least one rule has an exception clause covering this field. Likely intended override."
            elif mutually_exclusive:
                severity = "hard"
                note = f"Conditions overlap on {field} ∈ [{lo}, {hi}] and actions are mutually exclusive."
            else:
                severity = "soft"
                note = "Overlap exists but actions are compatible (e.g. FLAG + APPROVE)."
            out.append(Conflict(
                rule_a=a.rule_id,
                rule_b=b.rule_id,
                field=field,
                overlap_range=(lo, hi),
                action_a=a.action,
                action_b=b.action,
                severity=severity,
                note=note,
            ))
    return out


def _numeric_ranges(node: Condition) -> dict[str, tuple[float, float]]:
    """Extract the numeric range each field is constrained to by this condition.

    Only walks AND-trees deterministically. OR / NOT subtrees are conservatively
    ignored (we don't try to compute their union/complement here).
    """
    ranges: dict[str, tuple[float, float]] = {}

    def walk(n: Condition) -> None:
        if n.operator != "AND":
            return
        for child in n.operands:
            if isinstance(child, Condition):
                walk(child)
            elif isinstance(child, Operand):
                if not isinstance(child.value, (int, float)):
                    continue
                v = float(child.value)
                lo, hi = ranges.get(child.field, (-math.inf, math.inf))
                if child.op == ">":
                    lo = max(lo, _nextafter(v, math.inf))
                elif child.op == ">=":
                    lo = max(lo, v)
                elif child.op == "<":
                    hi = min(hi, _nextafter(v, -math.inf))
                elif child.op == "<=":
                    hi = min(hi, v)
                elif child.op == "==":
                    lo = max(lo, v); hi = min(hi, v)
                else:
                    continue
                ranges[child.field] = (lo, hi)

    walk(node)
    return ranges


def _nextafter(x: float, direction: float) -> float:
    return math.nextafter(x, direction)


def _has_exception_covering(rule: Rule, field: str) -> bool:
    for ex in rule.exceptions:
        if field in _numeric_ranges(ex.condition):
            return True
        # also check for non-numeric operands on the field
        for op in _walk_operands(ex.condition):
            if op.field == field:
                return True
    return False


def _walk_operands(node: Condition) -> Iterable[Operand]:
    for child in node.operands:
        if isinstance(child, Condition):
            yield from _walk_operands(child)
        elif isinstance(child, Operand):
            yield child
