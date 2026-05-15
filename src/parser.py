"""Segments the AP policy markdown into numbered clauses for LLM extraction.

Output is a list of ParsedClause objects, each carrying its full numbering
(e.g. "2.2(c)"), section title, verbatim text, and any cross-references
(e.g. "Refer Section 2.3(b)") found inside it.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path


# Patterns
_SECTION_RE = re.compile(r"^###\s+Section\s+(\d+):\s*(.+?)\s*$", re.MULTILINE)
_CLAUSE_RE = re.compile(r"^(\d+\.\d+)\s+(.+)$")
_SUBCLAUSE_RE = re.compile(r"^\s*([a-z])\.\s+(.+)$")
_XREF_RE = re.compile(r"Section\s+(\d+\.\d+)(?:\(([a-z])\))?", re.IGNORECASE)


@dataclass
class ParsedClause:
    section_id: str  # "2", "2.2", "2.2(c)"
    section_title: str  # title of the parent section
    text: str  # full verbatim text of this clause (including sub-clauses if any)
    cross_references: list[str] = field(default_factory=list)


def _find_xrefs(text: str) -> list[str]:
    refs = []
    for m in _XREF_RE.finditer(text):
        ref = m.group(1)
        if m.group(2):
            ref += f"({m.group(2)})"
        refs.append(ref)
    return refs


def parse_policy(path: str | Path) -> list[ParsedClause]:
    """Parse an AP policy markdown file into clauses.

    Strategy:
      1. Split by `### Section N: Title`.
      2. Within each section, find lines starting with `N.N ...` -> base clauses.
      3. Continuation lines and sub-clauses (a./b./c./d.) are accumulated into
         the parent clause's text. We also emit each sub-clause as its own
         ParsedClause with id like "2.2(a)" so granular rules can be extracted.
    """
    src = Path(path).read_text(encoding="utf-8")
    clauses: list[ParsedClause] = []

    # Split source into (title, body) per section.
    matches = list(_SECTION_RE.finditer(src))
    for i, m in enumerate(matches):
        section_num = m.group(1)
        section_title = m.group(2).strip()
        body_start = m.end()
        body_end = matches[i + 1].start() if i + 1 < len(matches) else len(src)
        body = src[body_start:body_end]
        clauses.extend(_parse_section(section_num, section_title, body))

    return clauses


def _parse_section(section_num: str, section_title: str, body: str) -> list[ParsedClause]:
    out: list[ParsedClause] = []
    lines = body.splitlines()

    current_clause_id: str | None = None
    current_lines: list[str] = []
    current_subclauses: list[tuple[str, list[str]]] = []  # (letter, lines)
    current_sub_letter: str | None = None

    def flush():
        nonlocal current_clause_id, current_lines, current_subclauses, current_sub_letter
        if current_clause_id is None:
            return
        full_text = "\n".join(current_lines).strip()
        # Append sub-clause text to the parent's text
        sub_blocks = []
        for letter, sublines in current_subclauses:
            sub_blocks.append(f"({letter}) " + " ".join(s.strip() for s in sublines))
        if sub_blocks:
            full_text = full_text + "\n" + "\n".join(sub_blocks)

        out.append(ParsedClause(
            section_id=current_clause_id,
            section_title=section_title,
            text=full_text,
            cross_references=_find_xrefs(full_text),
        ))
        # Also emit each sub-clause as a separate ParsedClause so the LLM can
        # extract one rule per (a)/(b)/(c)/(d) variant.
        for letter, sublines in current_subclauses:
            sub_text = " ".join(s.strip() for s in sublines)
            out.append(ParsedClause(
                section_id=f"{current_clause_id}({letter})",
                section_title=section_title,
                text=sub_text,
                cross_references=_find_xrefs(sub_text),
            ))

        current_clause_id = None
        current_lines = []
        current_subclauses = []
        current_sub_letter = None

    for raw in lines:
        line = raw.rstrip()
        if not line.strip():
            current_sub_letter = None  # blank line ends a sub-clause continuation
            continue

        clause_m = _CLAUSE_RE.match(line)
        if clause_m and clause_m.group(1).startswith(section_num + "."):
            flush()
            current_clause_id = clause_m.group(1)
            current_lines = [clause_m.group(2).strip()]
            current_sub_letter = None
            continue

        sub_m = _SUBCLAUSE_RE.match(line)
        if sub_m and current_clause_id is not None:
            letter = sub_m.group(1)
            current_subclauses.append((letter, [sub_m.group(2).strip()]))
            current_sub_letter = letter
            continue

        # Continuation line: belongs to current sub-clause if one is open,
        # else to the parent clause.
        if current_sub_letter is not None and current_subclauses:
            current_subclauses[-1][1].append(line.strip())
        elif current_clause_id is not None:
            current_lines.append(line.strip())
        # else: text before the first numbered clause -> ignore

    flush()
    return out
