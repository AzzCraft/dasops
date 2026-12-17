from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from tests._root_contract import repository_root_for_test_file


REPO_ROOT = repository_root_for_test_file(__file__)
DASOPS_ROOT = REPO_ROOT


def _env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(DASOPS_ROOT)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _run(args: list[str], *, cwd: Path = REPO_ROOT, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=60, env=_env())
    assert proc.returncode in ok, proc.stdout + proc.stderr
    return proc


def _run_json(args: list[str], *, cwd: Path = REPO_ROOT, ok: tuple[int, ...] = (0,)) -> dict[str, object]:
    proc = _run(args, cwd=cwd, ok=ok)
    return json.loads(proc.stdout)


def _seed_legacy_repo(root: Path) -> None:
    (root / "docs").mkdir(parents=True)
    (root / "docs" / "master_doc.md").write_text(
        "# Legacy Product\n\nSee [old standard](../standard-v1.4.0/SPECIFICATION.md).\n",
        encoding="utf-8",
    )
    (root / "docs" / "ui_spec.md").write_text("# UI Spec\n", encoding="utf-8")
    (root / "README.md").write_text("# Legacy Product\n", encoding="utf-8")
    (root / "VERSION").write_text("1.0.0\n", encoding="utf-8")
    (root / "CHANGELOG.md").write_text("# Changelog\n\n## 1.0.0\n", encoding="utf-8")


def test_ops_002_adopt_normalize_trace_pipeline_yields_verifiable_repo(tmp_path: Path) -> None:
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    _seed_legacy_repo(legacy)

    audit = _run_json([sys.executable, "-m", "dasops", "audit-repo", str(legacy), "--json"], ok=(1,))
    assert audit["task"] == "OPS-002"
    assert audit["ok"] is False
    assert "scripts/verify" in "\n".join(audit["missingArtifacts"])

    adopted = _run_json([sys.executable, "-m", "dasops", "adopt-repo", str(legacy), "--json"])
    assert adopted["task"] == "OPS-002"
    assert "scripts/verify" in "\n".join(adopted["repairedArtifacts"])

    (legacy / "standard").mkdir()
    (legacy / "standard/SPECIFICATION.md").write_text("# Current standard\n")
    normalized = _run_json([sys.executable, "-m", "dasops", "normalize-repo", str(legacy), "--json"])
    assert normalized["task"] == "OPS-002"
    assert normalized["docLinkRepairs"]
    assert "../standard/SPECIFICATION.md" in (legacy / "docs" / "master_doc.md").read_text(encoding="utf-8")

    trace = _run_json([sys.executable, "-m", "dasops", "trace-check", str(legacy), "--json"])
    assert trace["task"] == "OPS-002"
    assert trace["ok"] is True
    assert trace["scope"] == "layout-and-version-only"
    assert trace["relations"] == []

    verify = _run(["bash", "scripts/verify"], cwd=legacy, ok=(2,))
    assert "not_configured" in verify.stderr
    for code in (1, 0):
        gate = legacy / "scripts/verify"
        gate.write_text(f"#!/usr/bin/env bash\nexit {code}\n")
        _run_json([sys.executable, "-m", "dasops", "adopt-repo", str(legacy), "--json"])
        _run(["bash", "scripts/verify"], cwd=legacy, ok=(code,))


def test_ops_002_failure_output_names_missing_artifact_and_command(tmp_path: Path) -> None:
    legacy = tmp_path / "broken"
    legacy.mkdir()

    proc = _run(
        [sys.executable, "-m", "dasops", "trace-check", str(legacy), "--json"],
        ok=(1,),
    )

    output = proc.stdout + proc.stderr
    assert "OPS-002" in output
    assert "trace-check" in output
    assert "docs/master_doc.md" in output


def _linked_product(root):
    _seed_legacy_repo(root)
    _run_json([sys.executable, "-m", "dasops", "adopt-repo", str(root), "--json"])
    master = root / "docs/master_doc.md"
    master.write_text("""###### Workflow W1 — Create invoice
- **FR-001**: invoice
  - **BDD scenarios** (recommended): `SCN-001` → `orders.feature#SCN-001`
- **FR-002**: decline
  - **BDD scenarios**: `W1.S2` → `orders.feature`
""")
    feature = root / "orders.feature"
    feature.write_text("""Feature: Invoice
  # - Workflows: W1
  # - Requirements: FR-001
  # - Contracts: POST /invoice
  # - Gate: orders
  Scenario Outline: SCN-001 bill available stock
    Given a product
    When billed
    Then the total is correct

  # Workflows: W1
  # Requirements: FR-002
  # Contracts: POST /invoice
  # Gate: orders
  Scenario: W1.S2 decline incomplete orders
    Given a missing product
    When billed
    Then billing is declined
""")
    return master, feature


def test_trace_cli_resolves_master_to_scenario_and_rechecks_the_current_file(tmp_path):
    master, feature = _linked_product(tmp_path)
    cmd = [sys.executable, "-m", "dasops", "trace-check", str(tmp_path), "--json"]
    trace = _run_json(cmd)
    assert trace["scope"] == "layout-version-and-declared-scenarios"
    assert [(r["scenario"], r["workflows"], r["requirements"]) for r in trace["relations"]] == [
        ("SCN-001", ["W1"], ["FR-001"]), ("W1.S2", ["W1"], ["FR-002"])]
    assert trace["relations"][0]["contracts"] == ["POST /invoice"]
    assert trace["relations"][1]["gates"] == ["orders"]
    master.write_text(master.read_text().replace("#SCN-001", "#W1.S2"))
    failed = _run_json(cmd, ok=(1,))
    assert not failed["ok"] and "fragment" in str(failed["problems"])


def test_trace_rejects_dangling_or_incomplete_relations(tmp_path):
    from dasops.adopt import trace_report, trace_check
    master, feature = _linked_product(tmp_path)
    old = feature.read_text()
    for source in (
        old.replace("# Workflows: W1", ""), old.replace("# Requirements: FR-002", ""),
        old.replace("# Requirements: FR-002", "# Requirements: FR-001"),
        old.replace("# - Workflows: W1", "# - Workflows: W12"),
        old.replace("# Gate: orders", ""), old.replace("# Contracts: POST /invoice", ""),
        old.replace("Scenario: W1.S2", "Scenario: W1.S20"), old + old,
    ):
        feature.write_text(source)
        assert trace_check(tmp_path), source
        assert not trace_report(tmp_path)["ok"]
    feature.write_text(old)
    original = master.read_text()
    for stale in (original.replace("orders.feature#", "absent.feature#"),
                  original.replace("orders.feature#", "../orders.feature#"),
                  original.replace("orders.feature#", "orders.feature##"),
                  original.replace("###### Workflow W1", "```md\n###### Workflow W1\n```\n"),
                  original.replace("FR-001", "FR-007"),
                  original.replace("→", "??")):
        master.write_text(stale)
        assert not trace_report(tmp_path)["ok"], stale
    master.write_text(original)
    feature.rename(tmp_path / "old.feature")
    feature.symlink_to("old.feature")
    assert not trace_report(tmp_path)["ok"]


def test_legacy_links_are_outside_feature_scope_and_examples_cannot_forge_relations(tmp_path):
    from dasops.adopt import trace_report
    master, feature = _linked_product(tmp_path)
    valid = master.read_text()
    master.write_text(valid.replace("orders.feature", "test_orders.py") + "\n###### Workflow W1 — old\n")
    legacy = trace_report(tmp_path)
    assert legacy["ok"] and legacy["scope"] == "layout-and-version-only"
    master.write_text(valid.replace("invoice\n", "invoice\n- **FR-XXX**: next\n"))
    assert not trace_report(tmp_path)["ok"]
    master.write_text(valid)
    feature.write_text("Feature: docstring\n  ```text/plain\n" + feature.read_text() + "\n  ```\n")
    assert not trace_report(tmp_path)["ok"]
