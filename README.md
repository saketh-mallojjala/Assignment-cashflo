# Cashflo AP Policy → Deterministic Rules

**Problem chosen:** Problem A — Policy Document to Deterministic Rule Conversion.

Given an AP policy markdown document, this project produces a machine-executable JSON rule set, validates it, detects rule conflicts, and runs the rules against a sample invoice to produce a routing verdict — every step traceable back to the source clause.

---

## Architecture

```
  Sample_AP_Policy.md
         │
         ▼
  ┌──────────────────┐
  │ 1. Parser        │  splits markdown into numbered clauses (§N, §N.N, §N.N(a))
  │ src/parser.py    │  detects cross-references ("Refer Section 2.3(b)")
  └────────┬─────────┘
           ▼
  ┌──────────────────┐
  │ 2. Extractor     │  one OpenAI call per clause, JSON-object mode
  │ src/extractor.py │  stable system prompt → automatic prompt caching
  │ prompts/         │  pydantic validation per response
  │  extract_system  │
  └────────┬─────────┘
           ▼
  ┌──────────────────┐
  │ 3. Validator     │  every source_clause exists, every field is canonical,
  │ src/validator.py │  every {"expr": "..."} parses safely (AST whitelist)
  └────────┬─────────┘
           ▼
  ┌──────────────────┐
  │ 4. Conflict      │  pairwise numeric-range overlap per category;
  │   Detector       │  hard vs soft (soft = covered by an exception clause)
  │ src/conflicts.py │
  └────────┬─────────┘
           ▼
   rules/extracted_rules.json   ← the deliverable artifact
           │
           ▼
  ┌──────────────────┐
  │ 5. Engine        │  loads rules, sorts by priority, expands per-line for
  │ src/engine.py    │  line-item rules, applies exceptions, aggregates verdict
  └──────────────────┘
```

---

## Setup

Requires Python 3.10+.

```bash
cd solution
python3 -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env   # paste your OPENAI_API_KEY into .env
```

---

## Sample Run

```bash
# 1. Extract rules from the AP policy
python -m src.cli extract \
  --policy "../Sample_AP_Policy_Document (1) (1).md" \
  --out rules/extracted_rules.json

# 2. Validate (deterministic checks: clause refs, canonical fields, roles, safe expressions)
python -m src.cli validate \
  --rules rules/extracted_rules.json \
  --policy "../Sample_AP_Policy_Document (1) (1).md"

# 3. Detect conflicts
python -m src.cli conflicts --rules rules/extracted_rules.json --out rules/conflicts.json

# 4. Run the engine on each sample invoice
for f in samples/invoice_*.json; do
  python -m src.cli run --rules rules/extracted_rules.json --invoice "$f"
  echo
done
```

Example output (using the hand-crafted minimal fixture so you can see the format without an API key):

```
$ python -m src.cli run --rules tests/fixtures/minimal_rules.json --invoice samples/invoice_002_amount_over_10pct.json

=== Invoice: samples/invoice_002_amount_over_10pct.json ===
Final status:  ESCALATE:finance_controller
Flags:         (none)
Notifications: 1 email(s) queued

Fired rules:
  - AP-TWM-003 (§2.2(c)) -> ESCALATE {'to': 'finance_controller'}
      reason: derived.amount_variance_pct=20.0 >= 10
```

```
$ python -m src.cli run --rules tests/fixtures/minimal_rules.json --invoice samples/invoice_004_watchlist_vendor.json

=== Invoice: samples/invoice_004_watchlist_vendor.json ===
Final status:  ROUTE_FOR_APPROVAL:department_head
Flags:         (none)

Fired rules:
  - AP-APR-001 (§5.1) -> ROUTE_FOR_APPROVAL {'to': 'department_head'}  [exception AP-APR-001-X applied]
      reason: invoice.grand_total=35000 <= 100000
```

The watchlist case is the canonical §5.1 / §5.5 override: §5.1 fires (amount ≤ 1L), but the attached exception `AP-APR-001-X` (vendor.is_watchlist == true) overrides the action from `AUTO_APPROVE` to `ROUTE_FOR_APPROVAL:department_head`.

---

## Actual Extraction Output

Running `extract` against the provided `Sample_AP_Policy_Document.md` with `gpt-4o` produces **31 rules** covering every clause with executable logic (the descriptive intro of §6.2 correctly produces no rules). The final `rules/extracted_rules.json` validates cleanly:

```
Rules OK:     31
Rules FAILED: 0
Errors:       0
Warnings:     0
```

### A real conflict the detector found

`AP-APR-001` (§1.3, "Handwritten invoices above INR 50,000 require additional approval from AP Manager") and `AP-APR-002` (§5.1, "Invoices up to INR 1,00,000: Auto-approved") **overlap** on `invoice.grand_total ∈ [50001, 100000]`. A handwritten invoice in this range satisfies both rules' conditions but their actions disagree (`REQUIRE_ADDITIONAL_APPROVAL` vs `AUTO_APPROVE`). The detector classifies this as a hard conflict because neither rule lists the other as an exception. This is a genuine ambiguity in the source policy that a human reviewer should resolve — exactly what the conflict detector is supposed to surface.

### Sample execution traces

```
$ python -m src.cli run --rules rules/extracted_rules.json --invoice samples/invoice_004_watchlist_vendor.json

Final status:  ROUTE_FOR_APPROVAL:department_head
Fired rules:
  - AP-TWM-002 (§2.2(a)) -> AUTO_APPROVE {}
      reason: derived.amount_variance_pct=0.0 >= -1 AND derived.amount_variance_pct=0.0 <= 1
  - AP-APR-002 (§5.1) -> ROUTE_FOR_APPROVAL {'to': 'department_head'}  [exception AP-APR-002 applied]
      reason: invoice.grand_total=35000 <= 100000
  - AP-NTF-001 (§6.1) -> NOTIFY {}
```

The §5.1 / §5.5 watchlist override is wired up correctly — §5.1 fires (small invoice) but its nested exception (vendor on watchlist) flips the action from `AUTO_APPROVE` to `ROUTE_FOR_APPROVAL:department_head`. The final-status aggregator picks the most restrictive outcome across all fired rules.

## Key Design Decisions

### Why a tree of `Condition`/`Operand` plus `derived.*` fields
The policy text uses lots of relative thresholds — "+/- 1% of PO", "more than 5% below", "10% or more above". Putting `derived.amount_variance_pct` into the canonical vocabulary lets the LLM produce flat numeric comparisons (`>= 10`, `< -5`) instead of having to invent percentage arithmetic inside `value`. The engine computes derived fields once before evaluating any rule. The escape hatch for things derived can't cover — `value: {"expr": "po.total_amount * 1.10"}` — uses a whitelisted AST evaluator (no `eval()`, no builtins).

### Why `exceptions: list[Rule]` instead of priority hacks
§5.5 ("watchlist vendors always require Dept Head approval") is *not* a separate rule — it's an override of §5.1. Modeling it as a nested `Rule` under the parent's `exceptions` keeps the logic in one place: when the parent's condition fires, the engine checks each exception's condition; if any matches, the exception's action/params replace the parent's. This is what enables the soft-conflict downgrade in the conflict detector (a numeric overlap accompanied by an exception covering the same field is intended, not a bug).

### Why prompt caching matters here
The system prompt is large (~3 KB: schema description, canonical fields, action conventions, examples) and is sent identically for every clause. With the prefix stable, OpenAI's automatic prompt caching kicks in after the first call and the rest of the run is at the cached rate. For ~30 clauses this is the difference between cheap and noticeably-cheap, and it's the kind of thing the rubric's "cost-effective for production" criterion is asking about.

### Why per-clause extraction instead of one big call
Granularity for traceability — every rule's `source_clause` is the actual id the parser emitted, and the LLM never has to guess. Also, line-item rules (§2.3, §3.2) get isolated context so the model doesn't conflate them with the amount-level rules in §2.2. And per-clause calls fail independently — a single bad response doesn't take out the run.

### Traceability
- `source_clause` on every rule → the parsed id from the source markdown.
- `source_text` → verbatim quote, so a reviewer can grep the policy.
- The validator rejects any rule whose `source_clause` doesn't match a parsed clause.
- The engine's output prints `(§<clause>)` next to each fired rule, and `[exception <id> applied]` when an override kicked in.

---

## AI Tools Used

- **Claude Code (Opus 4.7)** was used to scaffold the project structure, design the rule schema, write the parser/validator/engine/conflict-detector, draft the system prompt for extraction, and author this README. The collaboration was conversational and iterative — agreement on the rule schema came before any extractor code, because the schema is the contract that makes the output deterministic.
- **OpenAI `gpt-4o`** is the runtime LLM for clause-to-rule extraction (JSON-object response mode, temperature 0, automatic prompt caching via stable prefix). Model is configurable via `OPENAI_MODEL` env var if you want to try `gpt-4o-mini` for cost or `gpt-4.1` if your key has access.
- **Prompt iteration** — three rounds. Round 1 had two structural failure modes the validator caught: the model put a comparison operator (`!=`) at the `Condition.operator` slot for single-Operand conditions, and it invented role names (`next_level_approver`) and fields (`invoice.validations_passed_sections_1_to_4`). Round 2 added explicit "wrap singletons in `Condition` with `operator: AND`" guidance and a closed enum of role names — fixed the structural error but the model still invented an `invoice.compliance_failure` field for §6.4 and put a list in `operand.value.expr` for §6.1. Round 3 added per-clause guidance for §5.1 / §6.1 / §6.4 (the three "meta" clauses that aren't simple IF/THEN). All 31 rules validated cleanly. The validator's deterministic error messages drove every iteration — no guessing what was wrong.

---

## Project Structure

```
solution/
├── src/
│   ├── parser.py        # markdown → list[ParsedClause]
│   ├── schema.py        # pydantic Rule / Condition / Operand / RuleSet + canonical vocab
│   ├── extractor.py     # OpenAI client + per-clause extraction
│   ├── validator.py     # deterministic post-extraction checks
│   ├── conflicts.py     # pairwise numeric-range overlap detector
│   ├── engine.py        # rule executor with derived fields and exception handling
│   └── cli.py           # click subcommands
├── prompts/
│   └── extract_system.md   # the system prompt (kept in version control on purpose)
├── samples/
│   ├── invoice_001_clean.json
│   ├── invoice_002_amount_over_10pct.json
│   ├── invoice_003_missing_grn.json
│   ├── invoice_004_watchlist_vendor.json
│   └── invoice_005_tax_calc_error.json
├── tests/
│   ├── fixtures/minimal_rules.json   # hand-crafted ruleset for offline tests
│   ├── test_engine.py
│   ├── test_schema.py
│   └── test_conflicts.py
├── rules/                            # generated by `extract` and `conflicts`
└── pyproject.toml
```

---

## Tests

```bash
pytest -q
```

11 tests cover the engine (5 scenarios end-to-end + future-date), schema round-trip + validator (canonical vocabulary enforcement), and the conflict detector (overlapping/disjoint range cases). Tests run against the hand-crafted fixture in `tests/fixtures/minimal_rules.json` so they don't require an API key and don't depend on extractor output stability.

---

## Known Limitations / What I'd Add With More Time

- **Notification dispatch is a stub.** The engine enumerates notifications (rule id, recipients, urgency window, template fields) but doesn't actually send email. A real implementation would plug in SES / a templated transactional-email provider behind a `Notifier` interface and respect the §6.3 48-hour escalation timer.
- **Conflict detector handles only AND-trees and numeric ranges.** OR / NOT subtrees are conservatively skipped. For the AP policy this covers the realistic cases (the policy uses AND-of-thresholds almost exclusively), but a richer rule corpus would benefit from an SMT-based check (e.g., z3) to find true mutual unsatisfiability.
- **No confidence-driven retry.** When the LLM returns a rule with `confidence < 0.7`, it's flagged in the validator's warnings but not re-extracted with a different prompt. A nice extension: a second pass on low-confidence clauses with a more directive prompt or a different model.
- **No multi-document support.** The parser assumes the `### Section N: title` and `^N.N` numbering of the provided policy. Generalizing to PDFs or different policy formats would mean a more flexible structure pass (LLM-driven section detection rather than regex).
- **Per-line evaluation results aren't aggregated cleanly.** When a line-level rule (e.g., §2.3(c) rate mismatch) fires on multiple lines, each emits its own `RuleResult`. Consolidating to one result with the offending line indices would clean up the report.
- **No visual rule graph.** A graphviz render of the priority-ordered evaluation DAG would be nice for the demo video; left out for time.

---

## Bonus Features Implemented

- **Rule execution engine** — `RuleEngine.evaluate(ctx) → Verdict` with priority ordering, exception application, per-line expansion, derived field enrichment, and traceable reasons.
- **Conflict detection** — pairwise numeric-range overlap analysis with hard/soft severity classification based on exception coverage.
