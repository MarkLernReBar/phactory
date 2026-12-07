"""Multi-surface reference replay: policy semantics and CLI routing offline.

Builds throwaway Git repositories exercising bounded UI changes, cross-surface runtime/knowledge
changes, contained fixture changes versus runtime changes, bookkeeping-only controls, and
validation of the bundled library and packaging examples.
"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from phactory.cli import Replay
from phactory.core import load_policy

ROOT = Path(__file__).resolve().parents[1]
LIBRARY_POLICY = ROOT / "examples/library/policy.json"
PACKAGING_POLICY = ROOT / "examples/packaging/policy.json"
PACKAGING_MANIFEST = ROOT / "examples/packaging/replay.json"

BOOKKEEPING = ".phactory/contracts/change.json"

MULTI_SURFACE_POLICY = {
    "version": 1,
    "surfaces": [
        {
            "id": "harness",
            "owner": "factory-maintainer",
            "paths": [".phactory/**"],
            "expertise": "Owns Phactory policy and workflow contract files.",
            "source": "synthetic multi-surface reference policy",
        },
        {
            "id": "ui",
            "owner": "ui-owner",
            "paths": ["frontend/**"],
            "expertise": "Owns interactive views, keyboard navigation, and accessible focus states.",
            "source": "synthetic multi-surface reference policy",
        },
        {
            "id": "runtime",
            "owner": "runtime-owner",
            "paths": ["backend/runtime/**"],
            "expertise": "Owns orchestration loops, prompt dispatch, and tool execution.",
            "source": "synthetic multi-surface reference policy",
        },
        {
            "id": "knowledge",
            "owner": "knowledge-owner",
            "paths": ["backend/knowledge/**"],
            "expertise": "Owns tenant visibility scopes and index lock ordering.",
            "source": "synthetic multi-surface reference policy",
        },
        {
            "id": "billing",
            "owner": "billing-owner",
            "paths": ["backend/billing/**"],
            "expertise": "Owns ledger calculations, invoice serialization, and seed fixtures.",
            "source": "synthetic multi-surface reference policy",
        },
    ],
    "rules": [
        {
            "id": "ui-interaction",
            "title": "UI interaction and accessibility review",
            "paths": ["frontend/**"],
            "surfaces": ["ui"],
            "kind": "review",
            "stage": "merge",
            "question": "Do interactive controls preserve focus order and target sizing?",
            "source": "synthetic reference rule",
        },
        {
            "id": "ui-staging",
            "title": "UI staging walkthrough",
            "paths": ["frontend/**"],
            "surfaces": ["ui"],
            "kind": "destination",
            "stage": "delivery",
            "question": "Was the modified view verified in a live staging build?",
            "source": "synthetic reference rule",
        },
        {
            "id": "knowledge-visibility",
            "title": "Cross-surface knowledge read contract",
            "paths": ["backend/runtime/**", "backend/knowledge/**"],
            "surfaces": ["runtime", "knowledge"],
            "kind": "review",
            "stage": "merge",
            "question": "Do cross-surface reads preserve tenant visibility and lock ordering?",
            "source": "synthetic reference rule",
        },
        {
            "id": "billing-tests",
            "title": "Billing test suite",
            "paths": ["backend/billing/**"],
            "surfaces": ["billing"],
            "kind": "check",
            "stage": "merge",
            "question": "Does the billing unit test suite pass?",
            "source": "synthetic reference rule",
        },
        {
            "id": "billing-runtime",
            "title": "Billing runtime invariant review",
            "paths": ["backend/billing/services/**"],
            "surfaces": ["billing"],
            "kind": "review",
            "stage": "merge",
            "question": "Are monetary amounts kept as integer cents across persistence boundaries?",
            "source": "synthetic reference rule",
        },
    ],
}

CASE_SPECS = {
    "bounded-ui": {
        "paths": [BOOKKEEPING, "frontend/src/components/StepCard.tsx", "frontend/src/components/stepCard.css"],
        "expected_surfaces": ["harness", "ui"],
        "expected_rules": ["ui-interaction", "ui-staging"],
    },
    "cross-surface-runtime-knowledge": {
        "paths": [
            BOOKKEEPING,
            "backend/runtime/router.py",
            "backend/knowledge/reader.py",
            "backend/knowledge/tests/test_reader.py",
        ],
        "expected_surfaces": ["harness", "knowledge", "runtime"],
        "expected_rules": ["knowledge-visibility"],
    },
    "contained-billing-fixture": {
        "paths": [
            BOOKKEEPING,
            "backend/billing/fixtures/seed_invoices.py",
            "backend/billing/tests/test_seed_invoices.py",
        ],
        "expected_surfaces": ["billing", "harness"],
        "expected_rules": ["billing-tests"],
    },
    "control-bookkeeping-only": {
        "paths": [BOOKKEEPING],
        "expected_surfaces": ["harness"],
        "expected_rules": [],
    },
}


def run_cli(cwd, *args):
    return subprocess.run(
        [sys.executable, "-m", "phactory", *args],
        cwd=cwd,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
        capture_output=True,
        text=True,
        check=False,
    )


class BundledExamplesValidation(unittest.TestCase):
    def test_bundled_library_and_packaging_examples_are_valid_and_pinned(self):
        library = load_policy(LIBRARY_POLICY.read_bytes())
        self.assertGreaterEqual(len(library.surfaces), 2)
        self.assertGreaterEqual(len(library.rules), 2)

        packaging = load_policy(PACKAGING_POLICY.read_bytes())
        manifest = Replay.model_validate(json.loads(PACKAGING_MANIFEST.read_text()))
        ids = [c.id for c in manifest.cases]
        self.assertEqual(len(ids), len(set(ids)))
        known = {r.id for r in packaging.rules}
        for case in manifest.cases:
            self.assertRegex(case.base, r"^[0-9a-f]{40}$", case.id)
            self.assertRegex(case.head, r"^[0-9a-f]{40}$", case.id)
            self.assertLessEqual(set(case.expected_rules), known, case.id)


class OfflineMultiSurfaceRouting(unittest.TestCase):
    """Exercise multi-surface routing, scoping, controls, and mismatches offline."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Replay Test")
        self.git("config", "user.email", "replay@example.test")
        (self.repo / "README.md").write_text("synthetic base\n")
        self.base = self.commit("base")
        self.policy_path = self.repo.parent / f"{self.repo.name}-policy.json"
        self.policy_path.write_text(json.dumps(MULTI_SURFACE_POLICY, indent=2))
        self.addCleanup(self.policy_path.unlink)

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, text=True, capture_output=True
        ).stdout.strip()

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def head_touching(self, case_id):
        self.git("checkout", "-q", "--detach", self.base)
        for path in CASE_SPECS[case_id]["paths"]:
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f"synthetic content for {case_id}\n")
        return self.commit(case_id)

    def manifest(self, cases):
        path = self.repo.parent / f"{self.repo.name}-manifest.json"
        path.write_text(json.dumps({"version": 1, "cases": cases}))
        self.addCleanup(path.unlink)
        return path

    def test_reference_paths_route_to_recorded_expectations(self):
        cases = []
        for case_id, spec in CASE_SPECS.items():
            cases.append({
                "id": case_id,
                "base": self.base,
                "head": self.head_touching(case_id),
                "expected_surfaces": spec["expected_surfaces"],
                "expected_rules": spec["expected_rules"],
            })
        proc = run_cli(
            self.repo,
            "replay",
            str(self.manifest(cases)),
            "--policy",
            str(self.policy_path),
            "--repository-id",
            "synthetic/multi-surface",
            "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        result = json.loads(proc.stdout)
        self.assertTrue(result["matched"])
        self.assertTrue(all(not c["observed"]["unowned"] for c in result["cases"]))

    def test_metadata_only_change_requires_no_product_owner(self):
        head = self.head_touching("control-bookkeeping-only")
        proc = run_cli(
            self.repo,
            "explain",
            "--base",
            self.base,
            "--head",
            head,
            "--policy",
            str(self.policy_path),
            "--repository-id",
            "synthetic/multi-surface",
            "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        decision = json.loads(proc.stdout)["decision"]
        self.assertEqual(decision["direct_surfaces"], ["harness"])
        self.assertEqual(decision["obligations"], [])
        self.assertEqual(decision["merge_status"], "ready")

    def test_dev_fixture_gets_focused_check_but_runtime_change_gets_owner_review(self):
        seed = self.head_touching("contained-billing-fixture")
        self.git("checkout", "-q", "--detach", self.base)
        runtime = self.repo / "backend/billing/services/ledger.py"
        runtime.parent.mkdir(parents=True)
        runtime.write_text("synthetic runtime change\n")
        runtime_head = self.commit("runtime")
        cases = [
            {
                "id": "fixture",
                "base": self.base,
                "head": seed,
                "expected_surfaces": ["billing", "harness"],
                "expected_rules": ["billing-tests"],
            },
            {
                "id": "runtime",
                "base": self.base,
                "head": runtime_head,
                "expected_surfaces": ["billing"],
                "expected_rules": ["billing-runtime", "billing-tests"],
            },
        ]
        proc = run_cli(
            self.repo,
            "replay",
            str(self.manifest(cases)),
            "--policy",
            str(self.policy_path),
            "--repository-id",
            "synthetic/multi-surface",
            "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)

    def test_wrong_expectation_is_reported_as_a_mismatch(self):
        head = self.head_touching("bounded-ui")
        cases = [
            {
                "id": "wrong",
                "base": self.base,
                "head": head,
                "expected_surfaces": ["harness", "ui"],
                "expected_rules": ["ui-interaction"],
            }
        ]
        proc = run_cli(
            self.repo,
            "replay",
            str(self.manifest(cases)),
            "--policy",
            str(self.policy_path),
            "--repository-id",
            "synthetic/multi-surface",
            "--json",
        )
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(
            json.loads(proc.stdout)["cases"][0]["observed"]["rules"],
            ["ui-interaction", "ui-staging"],
        )


if __name__ == "__main__":
    unittest.main()
