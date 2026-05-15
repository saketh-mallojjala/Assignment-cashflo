from src.conflicts import detect_conflicts
from src.schema import Condition, Operand, Rule, RuleSet


def _approval_rule(rule_id, lo, hi, action, role):
    operands = []
    if lo is not None:
        operands.append(Operand(field="invoice.grand_total", op=">=", value=lo))
    if hi is not None:
        operands.append(Operand(field="invoice.grand_total", op="<=", value=hi))
    return Rule(
        rule_id=rule_id,
        source_clause="5.1",
        source_text="x",
        category="APPROVAL",
        description="x",
        condition=Condition(operator="AND", operands=operands),
        action=action,
        action_params={"to": role} if role else {},
        confidence=1.0,
    )


def test_overlapping_approval_actions_flagged():
    a = _approval_rule("AP-APR-A", 0, 100000, "AUTO_APPROVE", None)
    b = _approval_rule("AP-APR-B", 50000, 200000, "ROUTE_FOR_APPROVAL", "department_head")
    conflicts = detect_conflicts(RuleSet(rules=[a, b]))
    hard = [c for c in conflicts if c.severity == "hard"]
    assert hard, "expected a hard conflict between auto-approve and route-for-approval"
    assert hard[0].field == "invoice.grand_total"


def test_disjoint_ranges_no_conflict():
    a = _approval_rule("AP-APR-A", 0, 100000, "AUTO_APPROVE", None)
    b = _approval_rule("AP-APR-B", 100001, 1000000, "ROUTE_FOR_APPROVAL", "department_head")
    conflicts = detect_conflicts(RuleSet(rules=[a, b]))
    assert not [c for c in conflicts if c.severity == "hard"]
