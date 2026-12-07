import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, ClassVar

ROOT = Path(__file__).resolve().parents[1]


def run_interview(root, answers):
    return subprocess.run(
        [sys.executable, "-m", "phactory", "calibrate", "--repo", str(root),
         "--from", str(root / "discovery.json"), "--out", str(root / "result.json"), "--json"],
        input="\n".join(answers) + "\n", cwd=root, text=True, capture_output=True, check=False,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
    )


class MaintainerCalibration(unittest.TestCase):
    def run_interview(self, root, answers):
        return run_interview(root, answers)

    def test_packaging_interview_reproduces_the_reference_policy(self):
        example = ROOT / "examples/packaging"
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            (root / "discovery.json").write_bytes((example / "discovery.json").read_bytes())
            result = self.run_interview(root, (example / "calibrate-answers.txt").read_text().splitlines())
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((root / "result.json").read_bytes(), (example / "policy.json").read_bytes())

    def test_reviewing_existing_rule_preserves_its_supporting_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            policy = json.loads((ROOT / "examples/library/policy.json").read_bytes())
            policy["surfaces"] = policy["surfaces"][:1]
            policy["rules"] = [{**policy["rules"][0], "evidence_paths": ["README.md"]}]
            (root / "discovery.json").write_text(json.dumps(policy))
            accept_surface = ["yes", "", "", "", "", "", "no"]
            accept_rule = ["yes", "", "", "", "", "", "", "", "", "no"]
            saved = self.run_interview(root, [*accept_surface, *accept_rule, "yes"])
            self.assertEqual(saved.returncode, 0, saved.stderr)
            result = json.loads((root / "result.json").read_bytes())
            self.assertEqual(result["rules"][0]["evidence_paths"], ["README.md"])

    def test_destination_verifier_can_be_assigned_preserved_and_cleared(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            policy = json.loads((ROOT / "examples/library/policy.json").read_bytes())
            policy["surfaces"] = policy["surfaces"][:1]
            policy["rules"] = [policy["rules"][1]]
            original = policy["rules"][0].copy()
            accept_surface = ["yes", "", "", "", "", "", "no"]
            accept_rule = ["yes", "", "", "", "", "", "", "", "", "no"]
            for edit, expected in [
                (["verifier", "install", "release-qa"], {**original, "verifier": "release-qa"}),
                ([], {**original, "verifier": "release-qa"}),
                (["verifier", "install", ""], original),
            ]:
                (root / "discovery.json").write_text(json.dumps(policy))
                saved = self.run_interview(root, [*accept_surface, *accept_rule, *edit, "yes"])
                self.assertEqual(saved.returncode, 0, saved.stderr)
                result = root / "result.json"
                policy = json.loads(result.read_text())
                self.assertEqual(policy["rules"], [expected])
                result.unlink()

    def test_proposed_owner_can_be_corrected_and_an_invariant_added(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            subprocess.run(["git", "init", "-q", str(root)], check=True)
            source = {"policy": {"version": 1, "surfaces": [{"id": "format", "owner": "guess",
                    "paths": ["src/**"], "expertise": "Knows old readers", "source": "CODEOWNERS"}], "rules": []},
                    "questions": ["Who actually owns the wire format?"]}
            (root / "discovery.json").write_text(json.dumps(source))
            answers = ["yes", "", "format-maintainer", "", "", "team review", "no", "yes",
                       "compat", "Old readers", "src/**, fixtures/**", "format", "review", "merge",
                       "Can the previous client read the new output?", "compatibility decision", "no"]
            cancelled = self.run_interview(root, [*answers, "no"])
            self.assertEqual(cancelled.returncode, 0, cancelled.stderr)
            self.assertFalse((root / "result.json").exists())
            saved = self.run_interview(root, [*answers, "files", "compat", "README.md", "yes"])
            self.assertEqual(saved.returncode, 0, saved.stderr)
            policy = json.loads((root / "result.json").read_text())
            self.assertEqual(policy["surfaces"][0]["owner"], "format-maintainer")
            self.assertEqual(policy["rules"][0]["paths"], ["src/**", "fixtures/**"])
            self.assertEqual(policy["rules"][0]["evidence_paths"], ["README.md"])
            self.assertFalse((root / ".phactory").exists())
            self.assertNotEqual(self.run_interview(root, []).returncode, 0)


class DependencyReviewOptIn(unittest.TestCase):
    DISCOVERY: ClassVar[dict[str, Any]] = {
        "policy": {"version": 1, "rules": [], "surfaces": [
            {"id": "repo", "owner": "maintainers", "paths": ["**"], "expertise": "Whole repo", "source": "CODEOWNERS"},
            {"id": "web", "owner": "web-team", "paths": ["apps/web/**"], "expertise": "Web app", "source": "CODEOWNERS"},
        ]},
        "dependencies": [
            {"consumer_manifest": "apps/web/Cargo.toml", "provider_manifest": "packages/core/Cargo.toml",
             "dependency_key": "core", "optional": False},
            {"consumer_manifest": "apps/web/Cargo.toml", "provider_manifest": "Cargo.toml",
             "dependency_key": "toolkit", "optional": True},
        ],
    }
    # Accept both surfaces unchanged, add none, no proposed or manual rules.
    REVIEWED: ClassVar[list[str]] = ["yes", "", "", "", "", "", "yes", "", "", "", "", "", "no", "no"]

    def interview(self, answers, discovery=None):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        subprocess.run(["git", "init", "-q", str(root)], check=True)
        (root / "discovery.json").write_text(json.dumps(discovery or self.DISCOVERY))
        result = run_interview(root, answers)
        saved = root / "result.json"
        return result, (json.loads(saved.read_text()) if saved.exists() else None)

    def test_dependencies_are_offered_once_and_none_is_reviewed_by_default(self):
        result, policy = self.interview([*self.REVIEWED, "dependency", "", "yes"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("2 declared dependencies found", result.stderr)
        self.assertIn("1. packages/core/Cargo.toml -> apps/web/Cargo.toml [dependencies].core\n", result.stderr)
        self.assertIn("2. Cargo.toml -> apps/web/Cargo.toml [dependencies].toolkit (optional)", result.stderr)
        self.assertEqual(policy["rules"], [])

    def test_chosen_dependency_becomes_scoped_review_for_the_consumer_owner(self):
        from phactory.core import load_policy, required_evidence_paths
        answers = [*self.REVIEWED, "dependency", "1", "", "", "", "", "",
                   "Does the web app still build against the new core API?",
                   "dependency", "1", "yes"]
        result, policy = self.interview(answers)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Reviewed owner of apps/web/Cargo.toml: web.", result.stderr)
        self.assertIn("A repository-specific review question is required.", result.stderr)
        self.assertIn("Dependency 1 is already reviewed by rule 'core-for-web'.", result.stderr)
        self.assertEqual(policy["rules"], [{
            "id": "core-for-web", "title": "core changes reviewed for web", "paths": ["packages/core/**"],
            "surfaces": ["web"], "kind": "review", "stage": "merge",
            "question": "Does the web app still build against the new core API?",
            "source": "Declared dependency packages/core/Cargo.toml -> apps/web/Cargo.toml "
                      "[dependencies].core; downstream review chosen by the maintainer.",
            "evidence_paths": ["apps/web/Cargo.toml"],
        }])
        loaded = load_policy(json.dumps(policy))
        self.assertEqual(required_evidence_paths(loaded, ["packages/core/src/lib.rs"]), ["apps/web/Cargo.toml"])
        self.assertEqual(required_evidence_paths(loaded, ["apps/web/src/main.rs", "README.md"]), [])

    def test_root_provider_needs_explicit_narrow_paths_and_owner_can_be_overridden(self):
        first = ["dependency", "1", "", "", "", "", "Does web still build against core?"]
        answers = [*self.REVIEWED, *first, "dependency", "2", "",
                   "dependency", "2", "**", "src/toolkit/**", "nobody", "repo", "core-for-web", "", "",
                   "Do web callers handle the toolkit change?", "yes"]
        result, policy = self.interview(answers)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Cargo.toml is at the repository root", result.stderr)
        self.assertIn("No provider paths given; dependency skipped.", result.stderr)
        self.assertIn("'**' would review every change", result.stderr)
        self.assertIn("Unknown surface(s): nobody", result.stderr)
        self.assertIn("Rule 'core-for-web' already exists; choose another ID.", result.stderr)
        _, rule = policy["rules"]
        self.assertEqual((rule["id"], rule["paths"], rule["surfaces"]), ("toolkit-for-web", ["src/toolkit/**"], ["repo"]))
        self.assertIn("[dependencies].toolkit (optional)", rule["source"])

    def test_literal_manifest_paths_do_not_turn_into_review_globs(self):
        edge = dict(self.DISCOVERY["dependencies"][0], provider_manifest="crates/core?/Cargo.toml")
        other = dict(edge, consumer_manifest="apps/[web]/Cargo.toml")
        result, policy = self.interview(
            [*self.REVIEWED, "dependency", "1", "", "dependency", "2", "yes"],
            {**self.DISCOVERY, "dependencies": [edge, other]},
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("pattern or list syntax", result.stderr)
        self.assertIn("Cannot bind the consumer manifest", result.stderr)
        self.assertEqual(policy["rules"], [])

    def test_cancelled_or_malformed_dependency_input_writes_nothing(self):
        result, policy = self.interview([*self.REVIEWED, "dependency", "1", "", ""])
        self.assertNotEqual(result.returncode, 0)
        self.assertIsNone(policy)
        broken = {**self.DISCOVERY, "dependencies": [{"consumer_manifest": "apps/web/Cargo.toml"}]}
        result, policy = self.interview(self.REVIEWED, broken)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Proposal dependency 1 is malformed", result.stderr)
        self.assertIsNone(policy)
