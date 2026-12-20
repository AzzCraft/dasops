from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from tests._root_contract import repository_root_for_test_file

from dasops.template_audit import run_template_audit


REPO_ROOT = repository_root_for_test_file(__file__)


class TemplateAuditTests(unittest.TestCase):
    def test_factory_template_audit_passes_on_current_repo(self) -> None:
        report = run_template_audit(REPO_ROOT)
        self.assertEqual(report.problems, [], f"unexpected template audit problems: {report.problems}")
        payload = report.to_payload()
        self.assertIn("problemDetails", payload)
        self.assertIn("commandParityChecks", payload)
        self.assertIn("frontendEvidenceContract", payload)
        self.assertIn("unsupportedHints", payload)
        self.assertNotRegex((REPO_ROOT / "README.md").read_text(encoding="utf-8"),
                            r"(?<![A-Za-z0-9_])python -m(?: pip)?\b")

    def test_beta2_quickstart_documents_tools_and_pinned_suite(self) -> None:
        readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
        prerequisites = readme.split("### 0) Prerequisites", 1)[1].split("### 1) Install", 1)[0]
        for tool in ("Linux", "Git 2.30", "Python 3.10", "Go 1.26.9"):
            self.assertIn(tool, prerequisites)
        pin = "a97bfb0ce64191e7881d33da0d1f1b3aab0e12b3"
        guide = readme.split("### 1) Install", 1)[1].split("#### Standard 1.4 only", 1)[0]
        self.assertIn("https://github.com/AzzCraft/dasops/blob/main/README.md#1-install", guide.split("```bash", 1)[0])
        self.assertIn(f"https://github.com/AzzCraft/das-suite/tree/{pin}", guide)
        self.assertNotIn("das-suite/blob/v1.2.2-beta.2", guide)
        install = guide.split("```bash", 1)[1].split("```", 1)[0]
        clone = 'git clone --no-checkout https://github.com/AzzCraft/das-suite.git "$SUITE_ROOT"'
        checkout = f'git -C "$SUITE_ROOT" checkout --detach {pin}'
        self.assertIn(clone, install)
        self.assertIn(checkout, install)
        self.assertLess(install.index(clone), install.index(checkout))
        self.assertLess(install.index(checkout), install.index('git -C "$SUITE_ROOT" archive'))
        self.assertIn('python3 -m dassuite report --workspace --repo-root "$SUITE_ROOT"', install)
        self.assertIn('--standard-release 1.5.0-beta.2', readme)
        self.assertIn('--from-suite "$SUITE_ROOT"', readme)

    def test_template_audit_rejects_gui_entry_outside_factory_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            scratch.mkdir()
            for name in ("templates", "docs", "gui"):
                shutil.copytree(REPO_ROOT / name, scratch / name)
            readme = scratch / "README.md"
            text = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
            readme.write_text(text, encoding="utf-8")
            self.assertEqual(run_template_audit(scratch).problems, [])
            readme.write_text(text.replace('"$FACTORY_ROOT/gui/app.py"', 'gui/app.py'), encoding="utf-8")
            report = run_template_audit(scratch)
            self.assertFalse(report.command_parity["factoryReadmeGui"])
            self.assertTrue(any(item.code == "command_parity_mismatch" and item.path == "README.md"
                                for item in report.problem_details), report.problem_details)
            readme.write_text(text, encoding="utf-8")
            self.assertEqual(run_template_audit(scratch).problems, [])

    def test_template_audit_detects_missing_fail_closed_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            (scratch / "templates" / "das-product" / "scripts" / "verify-backend").write_text(
                "#!/usr/bin/env bash\nexit 0\n",
                encoding="utf-8",
            )
            report = run_template_audit(scratch)
            self.assertTrue(
                any("verify gate does not declare fail-closed behavior" in item for item in report.problems),
                report.problems,
            )
            self.assertTrue(
                any(item.code == "verify_script_not_fail_closed" for item in report.problem_details),
                report.problem_details,
            )

    def test_template_audit_detects_shape_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            tooling_lock = scratch / "templates" / "das-product" / "tooling_lock.json"
            payload = json.loads(tooling_lock.read_text(encoding="utf-8"))
            payload["toolchain"] = {"name": "python3"}
            tooling_lock.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

            report = run_template_audit(scratch)
            self.assertTrue(
                any(item.code == "structured_artifact_shape_drift" for item in report.problem_details),
                report.problem_details,
            )

    def test_template_audit_detects_missing_tooling_refs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            tooling_lock = scratch / "templates" / "das-product" / "tooling_lock.json"
            payload = json.loads(tooling_lock.read_text(encoding="utf-8"))
            payload.pop("suiteLockRef", None)
            tooling_lock.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

            report = run_template_audit(scratch)
            self.assertTrue(
                any(item.code == "structured_artifact_missing_key" and "suiteLockRef" in item.message for item in report.problem_details),
                report.problem_details,
            )

    def test_template_audit_detects_missing_verify_guardrail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            verify_script = scratch / "templates" / "das-product" / "scripts" / "verify"
            verify_script.write_text(
                verify_script.read_text(encoding="utf-8").replace("check_stale_lock_semantics", "check_removed_stale_semantics"),
                encoding="utf-8",
            )

            report = run_template_audit(scratch)
            self.assertTrue(
                any(item.code == "verify_guardrail_missing" for item in report.problem_details),
                report.problem_details,
            )

    def test_template_audit_detects_unsupported_command_hint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            readme = scratch / "templates" / "das-product" / "README.md"
            readme.write_text(
                readme.read_text(encoding="utf-8") + "\nLegacy bootstrap: python scaffold.py\n",
                encoding="utf-8",
            )

            report = run_template_audit(scratch)
            self.assertTrue(
                any(item.code == "unsupported_command_hint" for item in report.problem_details),
                report.problem_details,
            )

    def test_template_audit_detects_orchestrator_status_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            prompt = scratch / "templates" / "das-product" / "prompts" / "orchestrator.md"
            prompt.write_text(
                prompt.read_text(encoding="utf-8").replace(
                    "Status values are limited to: `TODO`, `IN_PROGRESS`, `DONE`, `BLOCKED`, `PROPOSED`.",
                    "Status values are limited to: `TODO`, `IN_PROGRESS`, `DONE`.",
                ),
                encoding="utf-8",
            )

            report = run_template_audit(scratch)
            self.assertTrue(
                any(item.code == "command_parity_mismatch" for item in report.problem_details),
                report.problem_details,
            )

    def test_template_audit_detects_missing_visual_regression_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            manual = scratch / "templates" / "das-product" / "docs" / "USER_MANUAL.md"
            manual.write_text(
                manual.read_text(encoding="utf-8").replace("baseline ratchet", "baseline-rule"),
                encoding="utf-8",
            )

            report = run_template_audit(scratch)
            self.assertTrue(
                any(
                    item.code == "command_parity_mismatch"
                    and "baseline ratchet" in item.message
                    for item in report.problem_details
                ),
                report.problem_details,
            )

    def test_template_audit_detects_missing_cadence_clone_mode_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            vendor_readme = scratch / "templates" / "das-product" / "vendor" / "README.md"
            vendor_readme.write_text(
                vendor_readme.read_text(encoding="utf-8").replace(
                    './scripts/install_cadence_vendor.sh --git-base https://github.com/<org> --commit "$CADENCE_COMMIT"',
                    "./scripts/install_cadence_vendor.sh --from-suite <path> --tier oss",
                ),
                encoding="utf-8",
            )

            report = run_template_audit(scratch)
            self.assertTrue(
                any(
                    item.code == "command_parity_mismatch"
                    and 'install_cadence_vendor.sh --git-base https://github.com/<org> --commit "$CADENCE_COMMIT"' in item.message
                    for item in report.problem_details
                ),
                report.problem_details,
            )

    def test_template_audit_detects_missing_cadence_runtime_exec_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            manual = scratch / "templates" / "das-product" / "docs" / "USER_MANUAL.md"
            manual.write_text(
                manual.read_text(encoding="utf-8").replace(
                    "Cadence host-local stays `mode=host-launcher`; non-host profiles use `mode=runtime-exec` and fail closed unless `CADENCE_SANDBOX_CONTAINER_ADAPTER` or `CADENCE_SANDBOX_MICROVM_ADAPTER` returns verified runtime proof.\n\n",
                    "",
                ),
                encoding="utf-8",
            )

            report = run_template_audit(scratch)
            self.assertTrue(
                any(
                    item.code == "command_parity_mismatch"
                    and "mode=runtime-exec" in item.message
                    for item in report.problem_details
                ),
                report.problem_details,
            )

    def test_template_audit_detects_missing_gui_runtime_exec_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            gui = scratch / "gui" / "app.py"
            gui.write_text(
                gui.read_text(encoding="utf-8").replace(
                    "- Cadence host-local stays `mode=host-launcher`; non-host profiles use `mode=runtime-exec` and fail closed unless `CADENCE_SANDBOX_CONTAINER_ADAPTER` or `CADENCE_SANDBOX_MICROVM_ADAPTER` returns verified runtime proof.\"",
                    "\"",
                ),
                encoding="utf-8",
            )

            report = run_template_audit(scratch)
            self.assertTrue(
                any(
                    item.code == "command_parity_mismatch"
                    and "CADENCE_SANDBOX_CONTAINER_ADAPTER" in item.message
                    for item in report.problem_details
                ),
                report.problem_details,
            )

    def test_template_audit_detects_frontend_evidence_contract_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            verify_frontend = scratch / "templates" / "das-product" / "scripts" / "verify_frontend_evidence.py"
            self.assertIn("artifacts/frontend/visualMatrix.json", verify_frontend.read_text(encoding="utf-8"))
            verify_frontend.write_text(
                verify_frontend.read_text(encoding="utf-8").replace(
                    "artifacts/frontend/visualMatrix.json",
                    "artifacts/frontend/visual-drift.json",
                ),
                encoding="utf-8",
            )

            report = run_template_audit(scratch)
            self.assertTrue(
                any(item.code == "frontend_evidence_contract_mismatch" for item in report.problem_details),
                report.problem_details,
            )

    def test_template_audit_detects_frontend_runtime_semantics_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_dir:
            scratch = Path(tmp_dir) / "factory"
            shutil.copytree(REPO_ROOT, scratch)
            verify_frontend = scratch / "templates" / "das-product" / "scripts" / "verify_frontend_evidence.py"
            verify_frontend.write_text(
                verify_frontend.read_text(encoding="utf-8").replace(
                    "json.loads",
                    "json.dumps",
                ),
                encoding="utf-8",
            )

            report = run_template_audit(scratch)
            self.assertTrue(
                any(item.code == "frontend_evidence_runtime_mismatch" for item in report.problem_details),
                report.problem_details,
            )


if __name__ == "__main__":
    unittest.main()
