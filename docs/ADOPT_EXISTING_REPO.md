# Adopting an Existing Repo into DAS Governance

## Overview

This guide explains how to bring an existing repository under DAS verification governance using the OPS-002 `audit-repo`, `adopt-repo`, `normalize-repo`, and `trace-check` flow.

## Prerequisites

- Python 3.10+
- `dasops` installed (`pip install -e .` from the dasops repo)
- Target repo must be a git repository

## Steps

### 1. Audit the Repository

```bash
python3 -m dasops audit-repo <repo-path> --json
```

This checks for:
- Required structural files (VERSION, CHANGELOG.md, README.md, LICENSE, NOTICE)
- Required doc files (docs/master_doc.md, docs/ui_spec.md)
- Change management infrastructure (openspec/changes)
- Build/verify prerequisites (BUILD_REQUIREMENTS.md, VERIFY_REQUIREMENTS.md)
- Cadence configuration (cadence.yaml or cadence.yml)
- Verification script (scripts/verify)

### 2. Normalize the Repository

```bash
python3 -m dasops adopt-repo <repo-path> --json
```

This creates missing governance baseline files with concrete default content.
Type conflicts are refused before seeding; move or back up the conflicting path and retry. Existing files are preserved.
The generated executable verify script returns `not_configured` (exit 2). Replace
it with the actual project gate; adoption does not prove that verification ran.

### 3. Repair Documentation Links

```bash
python3 -m dasops normalize-repo <repo-path> --json
```

Repairs known stale links only when the old target is missing and the proposed local file exists. Valid historical links remain unchanged. Other broken links require manual correction.

### 4. Trace Check

```bash
python3 -m dasops trace-check <repo-path> --json
```

Verifies:
- VERSION file is non-empty
- Current version appears in CHANGELOG.md
- Required baseline layout has the expected file/directory types

In a repository without explicit feature links the scope remains
`layout-and-version-only`. A direct test path stays readable and gives no
automatic scenario coverage. To trace a selected Gherkin scenario, use the
Appendix C declarations in `docs/master_doc.md`. An example follows.

```markdown
###### Workflow W1 — Create an invoice
- **FR-001**: invoice total
  - **BDD scenarios**: `SCN-001` → `features/orders.feature#SCN-001`
```

The path starts at the repository root. The optional fragment must match
the exact, unique leading scenario ID, such as `SCN-001` or `W1.S2`.
Put Appendix J comments immediately before each selected scenario or outline.

```gherkin
Feature: Invoicing
  # Workflows: W1
  # Requirements: FR-001
  # Contracts: POST /invoices
  # Gate: orders
  Scenario: SCN-001 Apply a discount once
    Given two units at 3000 cents and a 500 cent discount
    When the customer requests the invoice
    Then the invoice total is 5500 cents
```

The report resolves both Master declarations and records the contract and
gate names. It reads the current files on each invocation. The reader supports
this finite comment and ID convention. It does not run Gherkin steps or
validate the implementation of a contract by name.

For an execution claim, list the exact expanded JUnit IDs in the selected
check's `requiredTests`. Map each selected case in the change's
`verification_plan.md` outside fenced examples. Use the check ID as the gate.

```markdown
- BDD case: `SCN-001` → `tests.test_orders::test_total[discount]`
```

The product's full verification reads fresh JUnit results. Use `dasops status`
for document readiness and the planned mapping. Use each check's `result.json`
for observations, including a failed attempt or a missing case. Only the
applicable protected process can issue acceptance. A six-column task row,
a draft, a previous completion, or a passing local command cannot grant it.
When migrating, record an explicit decision to omit an optional method.
Missing applicability facts remain unknown.

### 5. Run Verification

After configuring the project gate, run it from the target repository:

```bash
cd <repo-path>
bash scripts/verify
```

## Common Issues

| Issue | Resolution |
|-------|-----------|
| Missing cadence.yaml | Run `dasops adopt-repo <repo-path>` to seed a missing file, then configure it for the project |
| Broken doc links | Run `dasops normalize-repo <repo-path>` for supported safe repairs; inspect remaining links manually |
| VERSION not in CHANGELOG | Add a release entry to CHANGELOG.md |
