"""LLM-driven rule extractor.

For each parsed clause, calls the OpenAI Chat Completions API in JSON-object
mode with a stable system prompt (so prompt caching kicks in automatically)
and parses the response into our pydantic Rule models.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Iterable

from openai import OpenAI
from pydantic import ValidationError

from .parser import ParsedClause
from .schema import Rule, RuleSet, schema_example_for_prompt

_PROMPT_PATH = Path(__file__).parent.parent / "prompts" / "extract_system.md"


def _load_system_prompt() -> str:
    base = _PROMPT_PATH.read_text(encoding="utf-8")
    return base + "\n\n## Concrete example of one well-formed rule\n\n```json\n" + schema_example_for_prompt() + "\n```"


def _build_user_prompt(clause: ParsedClause) -> str:
    xref_line = (
        f"\nCross-references found in this clause: {', '.join(clause.cross_references)}"
        if clause.cross_references else ""
    )
    return (
        f"Clause id: {clause.section_id}\n"
        f"Section title: {clause.section_title}{xref_line}\n\n"
        f"Clause text:\n\"\"\"\n{clause.text}\n\"\"\"\n\n"
        "Emit the JSON rule set for this clause."
    )


class Extractor:
    def __init__(self, model: str | None = None, api_key: str | None = None):
        self.model = model or os.getenv("OPENAI_MODEL", "gpt-4o")
        self.client = OpenAI(api_key=api_key or os.getenv("OPENAI_API_KEY"))
        self.system_prompt = _load_system_prompt()

    def extract_clause(self, clause: ParsedClause) -> list[Rule]:
        """Extract rules for a single clause. Returns [] on parse failure (with stderr log)."""
        resp = self.client.chat.completions.create(
            model=self.model,
            response_format={"type": "json_object"},
            temperature=0,
            messages=[
                {"role": "system", "content": self.system_prompt},
                {"role": "user", "content": _build_user_prompt(clause)},
            ],
        )
        raw = resp.choices[0].message.content or "{}"
        try:
            data = json.loads(raw)
            rules_data = data.get("rules", [])
            rules: list[Rule] = []
            for rd in rules_data:
                try:
                    rules.append(Rule.model_validate(rd))
                except ValidationError as e:
                    print(f"  [warn] §{clause.section_id}: rule failed validation: {e.errors()[:2]}")
            return rules
        except json.JSONDecodeError as e:
            print(f"  [warn] §{clause.section_id}: JSON parse failed: {e}")
            return []

    def extract_all(self, clauses: Iterable[ParsedClause]) -> RuleSet:
        clauses = list(clauses)
        all_rules: list[Rule] = []
        skipped_summary_clauses: list[str] = []
        for c in clauses:
            # Skip the "umbrella" clause when sub-clauses exist (e.g., 2.2 when
            # 2.2(a)..(d) will be processed) -- avoids duplicate rules.
            if _is_umbrella_clause(c, clauses):
                skipped_summary_clauses.append(c.section_id)
                continue
            print(f"  extracting §{c.section_id} ...", flush=True)
            rules = self.extract_clause(c)
            print(f"    -> {len(rules)} rule(s)")
            all_rules.extend(rules)

        all_rules = _normalize(all_rules)

        return RuleSet(
            rules=all_rules,
            metadata={
                "model": self.model,
                "clause_count": len(clauses),
                "skipped_umbrella_clauses": skipped_summary_clauses,
            },
        )


def _normalize(rules: list[Rule]) -> list[Rule]:
    """Post-extraction fixups that are deterministic and cheap:

      1. Make rule_ids unique by appending a sequence number per category.
      2. Nest §5.5 under §5.1 as an exception (canonical override pattern).
    """
    # 1) unique rule_ids per category
    seq_by_cat: dict[str, int] = {}
    for r in rules:
        seq_by_cat[r.category] = seq_by_cat.get(r.category, 0) + 1
        # category -> 3-letter prefix
        prefix = {
            "VALIDATION": "AP-VAL",
            "THREE_WAY_MATCH": "AP-TWM",
            "TAX": "AP-TAX",
            "COMPLIANCE": "AP-CMP",
            "APPROVAL": "AP-APR",
            "NOTIFICATION": "AP-NTF",
            "DIGITAL": "AP-DIG",
        }.get(r.category, "AP-GEN")
        r.rule_id = f"{prefix}-{seq_by_cat[r.category]:03d}"

    # 2) nest §5.5 under §5.1 as exception (only if both exist standalone)
    parent = next((r for r in rules if r.source_clause == "5.1"), None)
    override = next((r for r in rules if r.source_clause == "5.5"), None)
    if parent and override and override not in parent.exceptions:
        parent.exceptions.append(override)
        rules = [r for r in rules if r is not override]

    return rules


def _is_umbrella_clause(c: ParsedClause, all_clauses: Iterable[ParsedClause]) -> bool:
    """A clause is 'umbrella' if it has sub-clauses (e.g. 2.2 has 2.2(a)..(d))."""
    prefix = c.section_id + "("
    return any(other.section_id.startswith(prefix) for other in all_clauses if other.section_id != c.section_id)
