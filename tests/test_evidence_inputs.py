"""Evidence files resolved from real Git commits ("triggered by src, judged using CHANGELOG.rst").

Each test builds a throwaway repository. Commit IDs are local to the test.
"""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from phactory.core import Observation, Policy, decide, load_policy
from phactory.repository import RepositoryError, evidence_at, make_change

ROOT = Path(__file__).resolve().parents[1]
REPO_ID = "example/evidence"

POLICY = Policy.model_validate({
    "version": 1,
    "surfaces": [
        {"id": "core", "owner": "Core owner", "paths": ["src/**", "tests/**"],
         "expertise": "Requirement hashing and equality.", "source": "maintainer"},
        {"id": "docs", "owner": "Docs owner", "paths": ["docs/**", "CHANGELOG.rst"],
         "expertise": "User documentation.", "source": "maintainer"},
    ],
    "rules": [
        {"id": "changelog-entry", "title": "Changelog entry", "paths": ["src/**"], "surfaces": ["core"],
         "kind": "check", "stage": "merge", "question": "Does CHANGELOG.rst describe this change?",
         "source": "submitting-patches.rst", "evidence_paths": ["CHANGELOG.rst"]},
        {"id": "release-note-review", "title": "Release note", "paths": ["src/**"], "surfaces": ["core"],
         "kind": "review", "stage": "merge", "question": "Is the user-visible change described accurately?",
         "source": "maintainer", "evidence_paths": ["CHANGELOG.rst"]},
        {"id": "eq-hash", "title": "Equality and hashing", "paths": ["src/**"], "surfaces": ["core"],
         "kind": "review", "stage": "merge", "question": "Do equal requirements hash equally?",
         "source": "maintainer"},
    ],
})


class GitRepo:
    def __init__(self, path: Path):
        self.path = path
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Evidence Test")
        self.git("config", "user.email", "evidence@example.test")
        self.git("config", "commit.gpgsign", "false")

    def git(self, *args: str) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        return subprocess.run(["git", "-C", str(self.path), *args], check=True, capture_output=True,
                              text=True, env=env).stdout.strip()

    def write(self, rel: str, text: str) -> None:
        target = self.path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD")

    def blob(self, rev: str, path: str) -> str:
        return self.git("rev-parse", f"{rev}:{path}")


class EvidenceFromGitTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = GitRepo(Path(tmp.name))
        self.repo.write("src/requirements.py", "def __hash__(self): return hash(str(self.specifier))\n")
        self.repo.write("CHANGELOG.rst", "Changelog\n=========\n")
        self.repo.write("docs/guide.rst", "Guide\n")
        self.base = self.repo.commit("base")
        # The candidate: a source fix with its changelog line.
        self.repo.write("src/requirements.py", "def __hash__(self): return hash(self._canonical_specifier)\n")
        self.repo.write("CHANGELOG.rst", "Changelog\n=========\n\n* Hash matches equality (:pull:`1`)\n")
        self.fix = self.repo.commit("fix")

    def change(self, head: str, *, with_policy: bool = True):
        return make_change(self.repo.path, self.base, head, REPO_ID, policy=POLICY if with_policy else None)

    def green(self, head: str) -> list[Observation]:
        decision = decide(POLICY, self.change(head), [])
        by_rule = {o.rule_id: o for o in decision.obligations}
        return [
            Observation(rule_id=rule, fingerprint=by_rule[rule].fingerprint, head=head, actor=actor,
                        status="passed", evidence="checked")
            for rule, actor in (("changelog-entry", "ci"), ("release-note-review", "Core owner"),
                                ("eq-hash", "Core owner"))
        ]

    def statuses(self, head: str, observations: list[Observation], *, with_policy: bool = True):
        decision = decide(POLICY, self.change(head, with_policy=with_policy), observations)
        return {o.rule_id: o.status for o in decision.obligations}, decision

    # ------------------------------------------------------------------ resolution

    def test_candidate_evidence_is_the_head_tree_mode_and_blob(self):
        change = self.change(self.fix)
        self.assertEqual(sorted(change.files), ["CHANGELOG.rst", "src/requirements.py"])
        self.assertEqual({p: e.model_dump() for p, e in change.evidence.items()}, {
            "CHANGELOG.rst": {"state": "present", "mode": "100644", "oid": self.repo.blob(self.fix, "CHANGELOG.rst")},
        })
        statuses, decision = self.statuses(self.fix, self.green(self.fix))
        self.assertEqual(statuses, dict.fromkeys(["changelog-entry", "eq-hash", "release-note-review"], "passed"))
        self.assertEqual(decision.merge_status, "ready")

    def test_without_a_policy_no_evidence_is_resolved_and_nothing_passes(self):
        bare = self.change(self.fix, with_policy=False)
        self.assertEqual(bare.evidence, {})
        statuses, decision = self.statuses(self.fix, self.green(self.fix), with_policy=False)
        self.assertEqual(statuses, {"changelog-entry": "pending", "release-note-review": "pending",
                                    "eq-hash": "passed"})
        self.assertEqual(decision.merge_status, "pending")

    def test_change_that_triggers_nothing_resolves_nothing(self):
        self.repo.git("checkout", "-q", "--detach", self.base)
        self.repo.write("docs/guide.rst", "Guide, revised\n")
        docs_only = self.repo.commit("docs only")
        change = self.change(docs_only)
        self.assertEqual(change.evidence, {})
        self.assertEqual(decide(POLICY, change, []).obligations, [])

    # ------------------------------------------------------------------ source vs changelog changes

    def test_changelog_only_commit_reopens_rules_judged_on_it_and_keeps_others(self):
        green = self.green(self.fix)
        self.repo.write("CHANGELOG.rst", "Changelog\n=========\n")  # entry removed, source untouched
        changelog_only = self.repo.commit("drop changelog line")
        statuses, decision = self.statuses(changelog_only, green)
        self.assertEqual(statuses, {"changelog-entry": "pending", "release-note-review": "pending",
                                    "eq-hash": "passed"})
        self.assertEqual(sorted((r.observation.rule_id, r.reason) for r in decision.rejected_observations),
                         [("changelog-entry", "fingerprint_mismatch"),
                          ("release-note-review", "fingerprint_mismatch")])
        eq_hash = next(o for o in decision.obligations if o.rule_id == "eq-hash")
        self.assertTrue(eq_hash.evidence[0].carried_forward)

    def test_changelog_alone_does_not_trigger(self):
        self.repo.git("checkout", "-q", "--detach", self.base)
        self.repo.write("CHANGELOG.rst", "Changelog\n=========\n\n* Unrelated note\n")
        only_changelog = self.repo.commit("changelog only")
        self.assertEqual(decide(POLICY, self.change(only_changelog), []).obligations, [])

    def test_source_only_commit_reopens_every_source_rule(self):
        green = self.green(self.fix)
        self.repo.write("src/requirements.py", "def __hash__(self): return hash(repr(self.specifier))\n")
        source_only = self.repo.commit("regress source, changelog unchanged")
        self.assertEqual(self.repo.blob(source_only, "CHANGELOG.rst"), self.repo.blob(self.fix, "CHANGELOG.rst"))
        statuses, _ = self.statuses(source_only, green)
        self.assertEqual(statuses, dict.fromkeys(["changelog-entry", "eq-hash", "release-note-review"], "pending"))

    def test_unrelated_commit_carries_every_result_forward(self):
        green = self.green(self.fix)
        self.repo.write("docs/guide.rst", "Guide, revised\n")
        later = self.repo.commit("unrelated docs")
        statuses, decision = self.statuses(later, green)
        self.assertEqual(statuses, dict.fromkeys(["changelog-entry", "eq-hash", "release-note-review"], "passed"))
        self.assertEqual(decision.rejected_observations, [])

    # ------------------------------------------------------------------ deletion and absence

    def test_deleted_evidence_is_absent_and_reopens(self):
        green = self.green(self.fix)
        self.repo.git("rm", "-q", "CHANGELOG.rst")
        deleted = self.repo.commit("delete changelog")
        change = self.change(deleted)
        self.assertEqual(change.evidence["CHANGELOG.rst"].model_dump(), {"state": "absent"})
        statuses, _ = self.statuses(deleted, green)
        self.assertEqual(statuses["changelog-entry"], "pending")
        self.assertEqual(statuses["release-note-review"], "pending")

    def test_never_existing_evidence_is_absent_not_an_error_and_not_present(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        other = GitRepo(Path(tmp.name))
        other.write("src/requirements.py", "v1\n")
        base = other.commit("base")
        other.write("src/requirements.py", "v2\n")
        head = other.commit("source only, project has no changelog")
        never = make_change(other.path, base, head, REPO_ID, policy=POLICY)
        self.assertEqual(never.evidence["CHANGELOG.rst"].model_dump(), {"state": "absent"})
        # The same source edit with an existing changelog is judged on different material.
        other.write("CHANGELOG.rst", "Changelog\n")
        with_file = other.commit("add changelog")
        present = make_change(other.path, base, with_file, REPO_ID, policy=POLICY)
        prints = [{o.rule_id: o.fingerprint for o in decide(POLICY, c, []).obligations} for c in (never, present)]
        self.assertNotEqual(prints[0]["changelog-entry"], prints[1]["changelog-entry"])
        self.assertNotEqual(prints[0]["release-note-review"], prints[1]["release-note-review"])
        self.assertEqual(prints[0]["eq-hash"], prints[1]["eq-hash"])

    def test_lookup_is_exact_and_reports_directories_by_tree_identity(self):
        found = evidence_at(self.repo.path, self.fix, ["CHANGELOG", "CHANGELOG.rst", "docs", "docs/guide.rst/x"])
        self.assertEqual(found["CHANGELOG"].state, "absent")          # a prefix of a real file is not it
        self.assertEqual(found["docs/guide.rst/x"].state, "absent")  # below a file
        self.assertEqual(found["CHANGELOG.rst"].oid, self.repo.blob(self.fix, "CHANGELOG.rst"))
        self.assertEqual((found["docs"].mode, found["docs"].oid), ("040000", self.repo.blob(self.fix, "docs")))

    def test_executable_bit_is_material(self):
        green = self.green(self.fix)
        self.repo.git("update-index", "--chmod=+x", "CHANGELOG.rst")
        self.repo.git("commit", "-q", "-m", "chmod changelog")
        chmod = self.repo.git("rev-parse", "HEAD")
        self.assertEqual(self.change(chmod).evidence["CHANGELOG.rst"].mode, "100755")
        self.assertEqual(self.statuses(chmod, green)[0]["changelog-entry"], "pending")

    # ------------------------------------------------------------------ command errors are not absence

    def test_unreadable_tree_is_an_error_not_an_absent_file(self):
        def evidence_rule(d):
            d["rules"][0]["evidence_paths"] = ["docs/guide.rst"]
        data = POLICY.model_dump(mode="json")
        evidence_rule(data)
        policy = Policy.model_validate(data)
        docs_tree = self.repo.blob(self.fix, "docs")
        self.assertEqual(docs_tree, self.repo.blob(self.base, "docs"))  # unchanged, so diff never reads it
        loose = self.repo.path / ".git/objects" / docs_tree[:2] / docs_tree[2:]
        self.assertTrue(loose.is_file())
        loose.chmod(0o644)
        loose.unlink()
        make_change(self.repo.path, self.base, self.fix, REPO_ID)  # the diff alone still works
        with self.assertRaises(RepositoryError):
            make_change(self.repo.path, self.base, self.fix, REPO_ID, policy=policy)
        with self.assertRaises(RepositoryError):
            evidence_at(self.repo.path, "f" * 40, ["CHANGELOG.rst"])

    def test_evidence_lookup_validates_paths(self):
        for bad in ("../CHANGELOG.rst", "CHANGELOG*", ".git/config", "/abs"):
            with self.assertRaises(ValueError, msg=bad):
                evidence_at(self.repo.path, self.fix, [bad])


class LibraryPolicyEvidenceTest(unittest.TestCase):
    """The bundled library example binds compatibility review to tests/test_format.py."""

    def test_library_compatibility_evidence_binds_test_file_and_reopens_on_edit(self):
        policy = load_policy((ROOT / "examples/library/policy.json").read_bytes())
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        repo = GitRepo(Path(tmp.name))
        repo.write("src/record.py", "VERSION = 1\n")
        repo.write("tests/test_format.py", "def test_v1(): assert True\n")
        base = repo.commit("base")
        repo.write("src/record.py", "VERSION = 2\n")
        first = repo.commit("bump format")
        change1 = make_change(repo.path, base, first, "example/recordlib", policy=policy)
        d1 = decide(policy, change1, [])
        compat1 = next(o for o in d1.obligations if o.rule_id == "compatibility")
        self.assertEqual([e.path for e in compat1.evidence_files], ["tests/test_format.py"])
        self.assertEqual(compat1.evidence_files[0].state, "present")

        obs = Observation(
            rule_id="compatibility",
            fingerprint=compat1.fingerprint,
            head=first,
            actor="format-maintainer",
            status="passed",
            evidence="Verified backward read test.",
        )
        repo.write("tests/test_format.py", "def test_v1(): assert True\ndef test_v2(): assert True\n")
        second = repo.commit("update format test")
        change2 = make_change(repo.path, base, second, "example/recordlib", policy=policy)
        d2 = decide(policy, change2, [obs])
        compat2 = next(o for o in d2.obligations if o.rule_id == "compatibility")
        self.assertNotEqual(compat1.fingerprint, compat2.fingerprint)
        self.assertEqual(compat2.status, "pending")
        self.assertEqual(d2.rejected_observations[0].reason, "fingerprint_mismatch")


if __name__ == "__main__":
    unittest.main()
