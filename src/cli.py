"""Command-line entry point.

Subcommands:
  extract   — parse policy + LLM extraction -> rules JSON
  validate  — deterministic validation pass
  conflicts — overlap/conflict detection
  run       — execute the rules against a sample invoice
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import click
from dotenv import load_dotenv

from .conflicts import detect_conflicts
from .engine import RuleEngine
from .extractor import Extractor
from .parser import parse_policy
from .schema import RuleSet
from .validator import validate_ruleset


@click.group()
def cli():
    """AP Policy -> Deterministic Rules."""
    load_dotenv()


@cli.command()
@click.option("--policy", "policy_path", required=True, type=click.Path(exists=True))
@click.option("--out", "out_path", required=True, type=click.Path())
@click.option("--model", default=None, help="OpenAI model override (default: env OPENAI_MODEL or gpt-4o)")
def extract(policy_path: str, out_path: str, model: str | None):
    """Extract rules from a policy document via LLM."""
    clauses = parse_policy(policy_path)
    click.echo(f"Parsed {len(clauses)} clauses from {policy_path}")

    ex = Extractor(model=model)
    ruleset = ex.extract_all(clauses)

    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(ruleset.model_dump_json(indent=2), encoding="utf-8")
    click.echo(f"\n✓ Wrote {len(ruleset.rules)} rules to {out_path}")


@cli.command()
@click.option("--rules", "rules_path", required=True, type=click.Path(exists=True))
@click.option("--policy", "policy_path", required=True, type=click.Path(exists=True))
def validate(rules_path: str, policy_path: str):
    """Validate rules against the canonical vocabulary + clause map."""
    ruleset = RuleSet.model_validate_json(Path(rules_path).read_text(encoding="utf-8"))
    clauses = parse_policy(policy_path)
    report = validate_ruleset(ruleset, clauses)
    click.echo(report.summary())
    if report.warnings:
        click.echo("\nWarnings:")
        for w in report.warnings:
            click.echo(f"  - {w}")
    if report.errors:
        click.echo("\nErrors:", err=True)
        for e in report.errors:
            click.echo(f"  - {e}", err=True)
        sys.exit(1)


@cli.command()
@click.option("--rules", "rules_path", required=True, type=click.Path(exists=True))
@click.option("--out", "out_path", default="rules/conflicts.json", type=click.Path())
def conflicts(rules_path: str, out_path: str):
    """Detect conflicting/overlapping rules."""
    ruleset = RuleSet.model_validate_json(Path(rules_path).read_text(encoding="utf-8"))
    conflict_list = detect_conflicts(ruleset)
    hard = [c for c in conflict_list if c.severity == "hard"]
    soft = [c for c in conflict_list if c.severity == "soft"]
    click.echo(f"Hard conflicts: {len(hard)}")
    click.echo(f"Soft overlaps:  {len(soft)}")
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_text(
        json.dumps({"hard": [c.to_dict() for c in hard], "soft": [c.to_dict() for c in soft]}, indent=2),
        encoding="utf-8",
    )
    click.echo(f"✓ Wrote report to {out_path}")


@cli.command()
@click.option("--rules", "rules_path", required=True, type=click.Path(exists=True))
@click.option("--invoice", "invoice_path", required=True, type=click.Path(exists=True))
def run(rules_path: str, invoice_path: str):
    """Execute rules against an invoice JSON; print the verdict."""
    engine = RuleEngine.from_json(rules_path)
    invoice_ctx = json.loads(Path(invoice_path).read_text(encoding="utf-8"))
    verdict = engine.evaluate(invoice_ctx)

    click.echo(f"=== Invoice: {invoice_path} ===")
    click.echo(f"Final status:  {verdict.final_status}")
    click.echo(f"Flags:         {verdict.flags or '(none)'}")
    click.echo(f"Notifications: {len(verdict.notifications)} email(s) queued")
    click.echo("\nFired rules:")
    if not verdict.fired_rules:
        click.echo("  (none)")
    for r in verdict.fired_rules:
        ex_note = f"  [exception {r.exception_applied} applied]" if r.exception_applied else ""
        click.echo(f"  - {r.rule_id} (§{r.source_clause}) -> {r.action} {r.action_params}{ex_note}")
        click.echo(f"      reason: {r.reason}")


if __name__ == "__main__":
    cli()
