"""Schema round-trip and validator unit tests."""
import json
from pathlib import Path

from src.parser import parse_policy
from src.schema import Rule, RuleSet
from src.validator import validate_ruleset

ROOT = Path(__file__).parent.parent
RULES = ROOT / "tests" / "fixtures" / "minimal_rules.json"
POLICY = ROOT.parent / "Sample_AP_Policy_Document (1) (1).md"


def test_rule_round_trip():
    raw = json.loads(RULES.read_text())
    ruleset = RuleSet.model_validate(raw)
    redump = json.loads(ruleset.model_dump_json())
    # rule_ids preserved
    assert [r["rule_id"] for r in redump["rules"]] == [r["rule_id"] for r in raw["rules"]]


def test_validator_accepts_minimal_ruleset():
    ruleset = RuleSet.model_validate_json(RULES.read_text())
    clauses = parse_policy(POLICY)
    report = validate_ruleset(ruleset, clauses)
    assert report.ok, report.errors
    assert report.rules_failed == 0


def test_validator_rejects_unknown_field():
    bad = Rule.model_validate({
        "rule_id": "AP-XXX-001",
        "source_clause": "1.1",
        "source_text": "x",
        "category": "VALIDATION",
        "description": "bad rule",
        "condition": {
            "kind": "condition", "operator": "AND",
            "operands": [{"kind": "operand", "field": "invoice.nonexistent", "op": "==", "value": 1}],
        },
        "action": "FLAG",
        "action_params": {"flag": "x"},
        "confidence": 1.0,
    })
    rs = RuleSet(rules=[bad])
    clauses = parse_policy(POLICY)
    report = validate_ruleset(rs, clauses)
    assert not report.ok
    assert any("not in canonical vocabulary" in e for e in report.errors)
