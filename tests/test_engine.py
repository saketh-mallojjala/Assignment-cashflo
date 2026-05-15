"""End-to-end engine tests against the hand-crafted minimal ruleset."""
import json
from pathlib import Path

import pytest

from src.engine import RuleEngine

ROOT = Path(__file__).parent.parent
RULES = ROOT / "tests" / "fixtures" / "minimal_rules.json"


@pytest.fixture
def engine():
    return RuleEngine.from_json(RULES)


def _load_sample(name):
    return json.loads((ROOT / "samples" / name).read_text())


def test_clean_invoice_auto_approves(engine):
    verdict = engine.evaluate(_load_sample("invoice_001_clean.json"))
    assert verdict.final_status == "AUTO_APPROVE", verdict.to_dict()


def test_amount_over_10pct_escalates(engine):
    verdict = engine.evaluate(_load_sample("invoice_002_amount_over_10pct.json"))
    assert verdict.final_status.startswith("ESCALATE:finance_controller"), verdict.to_dict()
    # Section 6.4-style notification should be queued
    assert any("finance_controller" in n["to"] for n in verdict.notifications)


def test_missing_grn_holds(engine):
    verdict = engine.evaluate(_load_sample("invoice_003_missing_grn.json"))
    assert verdict.final_status.startswith("HOLD"), verdict.to_dict()
    assert "Awaiting GRN" in verdict.final_status


def test_watchlist_overrides_auto_approve(engine):
    verdict = engine.evaluate(_load_sample("invoice_004_watchlist_vendor.json"))
    assert verdict.final_status == "ROUTE_FOR_APPROVAL:department_head", verdict.to_dict()
    # The exception under AP-APR-001 should be the one that fired
    approval = [r for r in verdict.fired_rules if r.rule_id == "AP-APR-001"]
    assert approval and approval[0].exception_applied == "AP-APR-001-X"


def test_tax_mismatch_flags(engine):
    verdict = engine.evaluate(_load_sample("invoice_005_tax_calc_error.json"))
    assert "Tax Calculation Error" in verdict.flags, verdict.to_dict()


def test_future_dated_rejects(engine):
    ctx = _load_sample("invoice_001_clean.json")
    ctx["invoice"]["invoice_date"] = "2030-01-01"
    ctx["invoice"]["processing_date"] = "2026-05-14"
    verdict = engine.evaluate(ctx)
    assert verdict.final_status.startswith("REJECT"), verdict.to_dict()
