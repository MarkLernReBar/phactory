import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / "examples/library/policy.json"


class ContributorJourney(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = Path(self.tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Library Maintainer")
        self.git("config", "user.email", "maintainer@example.test")
        (self.repo / ".phactory").mkdir()
        (self.repo / ".phactory/policy.json").write_bytes(POLICY.read_bytes())
        (self.repo / "src").mkdir()
        (self.repo / "src/record.py").write_text("version = 1\n")
        (self.repo / "README.md").write_text("Library\n")
        self.base = self.commit("initial release")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, text=True,
                              capture_output=True).stdout.strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def cli(self, *args, code=0):
        proc = subprocess.run([sys.executable, "-m", "phactory", *args, "--json"], cwd=self.repo,
                              env={**os.environ, "PYTHONPATH": str(ROOT)}, capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, code, (proc.stderr, proc.stdout))
        return json.loads(proc.stdout) if proc.stdout else proc.stderr

    def record(self, rule, actor, evidence):
        brief = self.cli("brief", rule)
        return self.cli("record", rule, "--actor", actor, "--status", "passed", "--evidence", evidence,
                        "--reviewed-head", brief["head"], "--fingerprint", brief["fingerprint"])

    def test_work_survives_process_restart_and_proof_has_a_destination(self):
        task = self.cli("work", "start", "Read old records", "--base", self.base, "--path", "src/record.py")
        self.assertEqual(task["state"], "planning")
        self.assertEqual(task["planned_owners"], ["format"])
        before_implementation = self.cli("brief", "--surface", "format")
        self.assertEqual(before_implementation["scope_basis"], "planned")
        self.assertEqual(before_implementation["assigned_paths"], ["src/record.py"])
        self.assertEqual(before_implementation["outcome"], "Read old records")
        self.assertEqual(self.cli("brief", "compatibility")["scope_basis"], "planned")
        self.assertEqual(self.cli("work", "status")["id"], task["id"])
        self.assertIn("incomplete", self.cli("work", "close", code=2))
        (self.repo / "src/record.py").write_text("version = 2\n")
        self.commit("implement")
        decision = self.cli("explain")["decision"]
        self.assertNotEqual(decision["merge_status"], "ready")
        b = self.cli("brief", "compatibility")
        self.assertIn("previously written", b["question"])
        self.assertIn("named owner", self.cli("record", "compatibility", "--actor", "elsewhere",
                      "--status", "passed", "--reviewed-head", b["head"], "--fingerprint", b["fingerprint"],
                      "--evidence", "source inspection", code=2))
        self.record("compatibility", "format-maintainer", "Inspected reader and compatibility test.")
        d = self.cli("work", "next")["decision"]
        self.assertEqual(d["merge_status"], "ready")
        self.assertNotEqual(d["delivery_status"], "ready")
        (self.repo / "README.md").write_text("Library usage\n")
        self.commit("independent documentation")
        current = self.cli("work", "status")
        self.assertEqual(current["outside_plan"], ["README.md"])
        self.assertEqual(current["decision"]["merge_status"], "ready")
        self.assertIn("exact reviewed head", self.cli("record", "compatibility", "--actor", "format-maintainer",
                      "--status", "passed", "--reviewed-head", b["head"], "--fingerprint", b["fingerprint"],
                      "--evidence", "old checkout", code=2))
        self.cli("work", "scope", "--path", "README.md")
        self.record("install", "release-maintainer", "Clean consumer installation and record read verified.")
        self.assertEqual(self.cli("work", "close")["state"], "closed")
        self.assertEqual(self.cli("work", "history")[0]["state"], "closed")

    def test_supporting_file_edit_reopens_review_and_names_excluded_rule(self):
        policy = json.loads(POLICY.read_bytes())
        policy["rules"][0]["evidence_paths"] = ["README.md"]
        (self.repo / ".phactory/policy.json").write_text(json.dumps(policy))
        base = self.commit("bind review to supporting document")
        self.cli("work", "start", "Format change", "--base", base, "--path", "src/record.py")
        planned = self.cli("brief", "compatibility")
        self.assertEqual(planned["evidence_files"][0]["state"], "planned")
        (self.repo / "src/record.py").write_text("version = 2\n")
        self.commit("change format")
        active = self.cli("brief", "compatibility")
        explicit = self.cli("brief", "compatibility", "--base", base)
        self.assertEqual(active["fingerprint"], explicit["fingerprint"])
        self.assertEqual(active["evidence_files"][0]["oid"], self.git("rev-parse", "HEAD:README.md"))
        passed = self.record("compatibility", "format-maintainer", "Checked the documented format.")
        self.assertEqual(passed["decision"]["merge_status"], "ready")
        (self.repo / "README.md").write_text("New format support\n")
        self.commit("change supporting document only")
        decision = self.cli("explain")["decision"]
        self.assertEqual(decision["merge_status"], "pending")
        self.assertEqual(decision["rejected_observations"][0]["reason"], "fingerprint_mismatch")
        text = subprocess.run([sys.executable, "-m", "phactory", "explain"], cwd=self.repo,
                              env={**os.environ, "PYTHONPATH": str(ROOT)}, check=True, capture_output=True, text=True)
        self.assertIn("compatibility: fingerprint_mismatch", text.stdout)

    def test_packet_and_report_from_the_cli(self):
        import hashlib
        with tempfile.TemporaryDirectory() as folder:
            packet = Path(folder) / "review.md"
            html = Path(folder) / "report.html"
            self.cli("work", "start", "Preserve old records", "--base", self.base, "--path", "src/record.py")
            self.cli("brief", "compatibility", "--packet", str(packet), code=2)
            self.assertFalse(packet.exists())
            (self.repo / "tests").mkdir()
            (self.repo / "tests/test_format.py").write_text("# retain the v1 reader invariant\n")
            (self.repo / "src/record.py").write_text("version = 2\n")
            head = self.commit("Support <old> records")
            (self.repo / "tests/test_format.py").write_text("# uncommitted material\n")
            receipt = self.cli("brief", "compatibility", "--packet", str(packet))
            text = packet.read_text()
            self.assertEqual(receipt["head"], head)
            self.assertEqual(receipt["sha256"], hashlib.sha256(packet.read_bytes()).hexdigest())
            self.assertIn("v1 reader invariant", text)
            self.assertNotIn("uncommitted material", text)
            self.cli("brief", "compatibility", "--packet", str(packet), code=2)
            self.assertEqual(packet.read_text(), text)
            report = self.cli("simulate", "--ref", head, "--limit", "1", "--html", str(html))
            self.assertEqual((report["sampled"], report["review_changes"]), (1, 1))
            self.assertEqual(report["changes"][0]["head"], head)
            self.assertIn("Support &lt;old&gt; records", html.read_text())
            self.assertNotIn("Support <old> records", html.read_text())

    def test_reassessment_preserves_the_original_evidence(self):
        (self.repo / "src/record.py").write_text("version = 2\n")
        self.commit("change")
        self.cli("work", "start", "Prove compatibility", "--base", self.base)
        b = self.cli("brief", "compatibility")
        self.cli("record", "compatibility", "--actor", "format-maintainer", "--status", "failed",
                 "--evidence", "Previous reader verification failed.", "--reviewed-head", b["head"],
                 "--fingerprint", b["fingerprint"])
        self.assertEqual(self.cli("explain")["decision"]["merge_status"], "blocked")
        current = self.record("compatibility", "format-maintainer", "Rechecked with the supported reader.")
        self.assertEqual(current["decision"]["merge_status"], "ready")
        self.assertEqual([o["status"] for o in current["observations"]], ["failed", "passed"])

    def test_candidate_cannot_replace_base_policy_and_renames_keep_both_sides(self):
        self.git("mv", "src/record.py", "docs-file with space.py")
        edited = json.loads(POLICY.read_text())
        edited["rules"] = []
        (self.repo / ".phactory/policy.json").write_text(json.dumps(edited))
        head = self.commit("rename and change proposed policy")
        d = self.cli("explain", "--base", self.base, "--head", head)["decision"]
        self.assertIn("compatibility", [o["rule_id"] for o in d["obligations"]])
        self.assertIn("docs-file with space.py", d["unowned_paths"])
        self.assertIn("src/record.py", d["obligations"][0]["paths"])

    def test_replay_matches_expectations_and_detects_a_miss(self):
        (self.repo / "src/record.py").write_text("version = 2\n")
        head = self.commit("source change")
        manifest = {"version": 1, "cases": [{"id": "public-format", "base": self.base, "head": head,
                    "expected_surfaces": ["format"], "expected_rules": ["install", "compatibility"]}]}
        path = self.repo / "cases.json"
        path.write_text(json.dumps(manifest))
        self.assertTrue(self.cli("replay", str(path))["matched"])
        revised = json.loads(POLICY.read_text())
        revised["rules"][0]["question"] += " Include the earliest supported record in the review."
        candidate = self.repo / "proposed.json"
        candidate.write_text(json.dumps(revised))
        comparison = self.cli("compare", str(path), "--current", str(POLICY), "--proposed", str(candidate))
        self.assertEqual(comparison["cases"][0]["reopened"], ["compatibility"])
        self.assertEqual(comparison["cases"][0]["preserved"], ["install"])
        manifest["cases"][0]["expected_rules"] = []
        path.write_text(json.dumps(manifest))
        self.assertFalse(self.cli("replay", str(path), code=1)["matched"])

    def test_real_activation_generates_the_workflow_and_is_reversible(self):
        before = self.git("status", "--porcelain")
        self.cli("discover")
        self.cli("activate", "--policy", str(POLICY))
        self.assertEqual(self.git("status", "--porcelain"), before)
        self.cli("activate", "--policy", str(POLICY), "--apply")
        self.assertTrue((self.repo / ".github/workflows/phactory.yml").is_file())
        self.assertTrue((self.repo / ".phactory/runtime/phactory/github.py").is_file())
        skills = list((self.repo / ".bb/skills").glob("*/SKILL.md"))
        self.assertGreaterEqual(len(skills), 3)
        self.assertTrue(any("compatibility" in p.read_text() or "record format" in p.read_text()
                            for p in skills))
        installed = self.git("status", "--porcelain")
        self.cli("activate", "--policy", str(POLICY), "--apply")
        self.assertEqual(self.git("status", "--porcelain"), installed)
        self.cli("disable", "--apply")
        self.assertFalse((self.repo / ".github/workflows/phactory.yml").exists())
        self.assertTrue((self.repo / ".phactory/policy.json").exists())

    def test_material_change_reopens_review_and_abandon_preserves_history(self):
        (self.repo / "src/record.py").write_text("version = 2\n")
        self.commit("format change")
        self.cli("work", "start", "Format change", "--base", self.base)
        self.record("compatibility", "format-maintainer", "Checked previous records.")
        (self.repo / "src/record.py").write_text("version = 3\n")
        self.commit("different format")
        self.assertNotEqual(self.cli("explain")["decision"]["merge_status"], "ready")
        self.cli("work", "abandon", "--reason", "Separate proposals required.")
        self.assertEqual(self.cli("work", "history")[0]["state"], "abandoned")
