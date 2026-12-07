"""A destination rule may name the one role whose result counts (Rule.verifier)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path

from pydantic import ValidationError

from phactory import work
from phactory.core import Observation, Policy, canonical_json, decide, policy_digest
from tests.test_core import POLICY_DATA, change, modified, obligation, observe, policy

VERIFIER = "Release verifier"
FILES = {"api/billing/x.py": modified(1, 2), "ui/a.ts": modified(3, 4)}
# Computed by phactory 0.3.0 for POLICY_DATA and FILES, before Rule.verifier existed.
LEGACY_DIGEST = "f201de1c81d4911fe2d1ee612d03b34d79681413054712514943c5226190e899"
LEGACY_FINGERPRINTS = {
    "api-contract": "f9be7bffc346c4163d44d14b4f97249c757e4d2176fe3a482cfca1158cfc0758",
    "api-tests": "c10bf8e877929b46df47d201227f6430980b96a82294040b4d8bbc9ad19dcd41",
    "money": "700affbd54168a7dea4f418bf642329fe110d7c7ee09270217728284ee13579f",
    "ui-review": "ad769b9d48d87bfb2a01db5eed89471fec5779d505a4f1234cc13d53292007f0",
    "staging": "a53120e269b3f5a7a6f0c8213a52048651958ac4c4258ca29eb1594afb0e17d8",
}
MERGE_PASSES = (("ui-review", "UI owner"), ("api-contract", "API owner"), ("money", "Billing owner"),
                ("money", "API owner"), ("api-tests", "CI"))


def rule(data, rule_id):
    return next(r for r in data["rules"] if r["id"] == rule_id)


def with_verifier(value, rule_id="staging"):
    def mutate(data):
        rule(data, rule_id)["verifier"] = value
    return mutate


def merge_ready(decision):
    return [observe(decision, r, actor) for r, actor in MERGE_PASSES]


def fingerprints(decision):
    return {o.rule_id: o.fingerprint for o in decision.obligations}


class VerifierValidation(unittest.TestCase):
    def test_only_destination_rules_accept_a_verifier(self):
        for rule_id in ("ui-review", "api-tests"):
            with self.assertRaisesRegex(ValidationError, "only to destination rules"):
                policy(with_verifier(VERIFIER, rule_id))
        self.assertEqual(policy(with_verifier(VERIFIER)).rules[4].verifier, VERIFIER)

    def test_verifier_must_be_a_name(self):
        for bad in ("", "  ", " Release", "Release\nverifier", 7, ["Release verifier"]):
            with self.subTest(bad=bad), self.assertRaises(ValidationError):
                policy(with_verifier(bad))

    def test_omitted_and_null_verifier_serialize_and_digest_as_0_3_0(self):
        legacy = policy()
        explicit_null = policy(with_verifier(None))
        self.assertEqual(canonical_json(legacy), canonical_json(POLICY_DATA))
        self.assertEqual(canonical_json(explicit_null), canonical_json(POLICY_DATA))
        self.assertNotIn("verifier", canonical_json(legacy))
        self.assertEqual(policy_digest(legacy), LEGACY_DIGEST)
        self.assertEqual(policy_digest(explicit_null), LEGACY_DIGEST)
        for p in (legacy, explicit_null):
            self.assertEqual(fingerprints(decide(p, change(FILES), [])), LEGACY_FINGERPRINTS)

    def test_set_verifier_round_trips_and_changes_the_digest(self):
        p = policy(with_verifier(VERIFIER))
        self.assertEqual(Policy.model_validate(json.loads(canonical_json(p))), p)
        self.assertIn('"verifier":"Release verifier"', canonical_json(p))
        self.assertNotEqual(policy_digest(p), LEGACY_DIGEST)


class VerifierDecision(unittest.TestCase):
    def setUp(self):
        self.p = policy(with_verifier(VERIFIER))
        self.c = change(FILES)
        self.d0 = decide(self.p, self.c, [])
        self.base = merge_ready(self.d0)

    def staging(self, *observations):
        d = decide(self.p, self.c, [*self.base, *observations])
        self.assertEqual(d.merge_status, "ready")
        return d, obligation(d, "staging")

    def test_named_role_is_required_and_reported(self):
        d, o = self.staging()
        self.assertEqual(o.required_actors, [VERIFIER])
        self.assertEqual(o.status, "pending")
        self.assertIn(f"Needs a destination result from {VERIFIER}.", o.reason)
        self.assertIn(f"No current result from {VERIFIER}.", o.reason)
        self.assertEqual(d.delivery_status, "pending")
        self.assertTrue(any(VERIFIER in r for r in d.delivery_reasons))
        legacy = obligation(decide(policy(), self.c, []), "staging")
        self.assertEqual(legacy.required_actors, [])
        self.assertIn("from a trusted source", legacy.reason)

    def test_other_actor_results_are_rejected_for_every_status(self):
        for status in ("passed", "failed", "skipped"):
            with self.subTest(status=status):
                other = observe(self.d0, "staging", "API owner", status)
                d, o = self.staging(other)
                self.assertEqual(o.status, "pending")
                self.assertEqual(o.evidence, [])
                self.assertEqual(d.delivery_status, "pending")
                [rejected] = d.rejected_observations
                self.assertEqual((rejected.observation, rejected.reason), (other, "unauthorized_actor"))
                self.assertIn("is not the verifier named by rule 'staging'", rejected.detail)
                self.assertIn(VERIFIER, rejected.detail)
                # Without a verifier the same observation counts, as in 0.3.0.
                legacy_d0 = decide(policy(), self.c, [])
                legacy = decide(policy(), self.c, [*merge_ready(legacy_d0),
                                                    observe(legacy_d0, "staging", "API owner", status)])
                self.assertEqual(obligation(legacy, "staging").status, status)
                self.assertEqual(legacy.rejected_observations, [])

    def test_other_actor_cannot_mask_or_block_the_verifier(self):
        d, o = self.staging(observe(self.d0, "staging", "API owner", "failed"),
                            observe(self.d0, "staging", VERIFIER, "passed"))
        self.assertEqual((o.status, d.delivery_status), ("passed", "ready"))
        self.assertEqual([e.actor for e in o.evidence], [VERIFIER])

    def test_verifier_results_keep_the_legacy_semantics(self):
        cases = {("passed",): ("passed", "ready"), ("failed",): ("failed", "blocked"),
                 ("skipped",): ("skipped", "pending"), ("passed", "failed"): ("failed", "blocked"),
                 ("skipped", "passed"): ("passed", "ready")}
        legacy_p = policy()
        legacy_d0 = decide(legacy_p, self.c, [])
        for statuses, expected in cases.items():
            with self.subTest(statuses=statuses):
                d, o = self.staging(*[observe(self.d0, "staging", VERIFIER, s, evidence=f"{s} on staging")
                                      for s in statuses])
                self.assertEqual((o.status, d.delivery_status), expected)
                self.assertEqual(d.rejected_observations, [])
                legacy = decide(legacy_p, self.c, [*merge_ready(legacy_d0), *[
                    observe(legacy_d0, "staging", VERIFIER, s, evidence=f"{s} on staging") for s in statuses]])
                self.assertEqual((obligation(legacy, "staging").status, legacy.delivery_status), expected)
        _, passed = self.staging(observe(self.d0, "staging", VERIFIER))
        self.assertIn(f"Passed by {VERIFIER}.", passed.reason)

    def test_setting_changing_and_clearing_the_verifier_reopens_only_that_destination(self):
        legacy = fingerprints(decide(policy(), self.c, []))
        named = fingerprints(self.d0)
        other = fingerprints(decide(policy(with_verifier("Another verifier")), self.c, []))
        cleared = fingerprints(decide(policy(with_verifier(None)), self.c, []))
        self.assertEqual(legacy, LEGACY_FINGERPRINTS)
        self.assertEqual(cleared, LEGACY_FINGERPRINTS)
        self.assertEqual(len({legacy["staging"], named["staging"], other["staging"]}), 3)
        for fps in (named, other):
            self.assertEqual({k: v for k, v in fps.items() if k != "staging"},
                             {k: v for k, v in legacy.items() if k != "staging"})

    def test_attestation_before_the_verifier_changed_no_longer_counts(self):
        legacy_d0 = decide(policy(), self.c, [])
        before = observe(legacy_d0, "staging", VERIFIER)  # counted under the legacy rule
        d, o = self.staging(before)
        self.assertEqual(o.status, "pending")
        self.assertEqual([r.reason for r in d.rejected_observations], ["fingerprint_mismatch"])
        self.assertIn("1 earlier observation no longer matches", o.reason)
        renamed = policy(with_verifier("Another verifier"))
        d = decide(renamed, self.c, [*merge_ready(decide(renamed, self.c, [])),
                                     observe(self.d0, "staging", VERIFIER)])
        self.assertEqual(obligation(d, "staging").status, "pending")
        self.assertEqual([r.reason for r in d.rejected_observations], ["unauthorized_actor"])

    def test_verifier_on_another_destination_and_unrelated_commits_carry_forward(self):
        def second_destination(data):
            data["rules"].append({"id": "docs-site", "title": "Docs site", "paths": ["docs/**"],
                                  "surfaces": ["docs"], "kind": "destination", "stage": "delivery",
                                  "question": "Is the page live?", "source": "release rules"})
            rule(data, "staging")["verifier"] = VERIFIER
        p = policy(second_destination)
        files = {**FILES, "docs/a.md": modified(5, 6)}
        d0 = decide(p, change(files), [])
        def relabel(data):
            second_destination(data)
            rule(data, "docs-site")["verifier"] = "Docs editor"
        relabelled = policy(relabel)
        d1 = decide(relabelled, change(files), [])
        self.assertEqual(obligation(d0, "staging").fingerprint, obligation(d1, "staging").fingerprint)
        self.assertNotEqual(obligation(d0, "docs-site").fingerprint, obligation(d1, "docs-site").fingerprint)
        self.assertEqual(obligation(d1, "docs-site").required_actors, ["Docs editor"])

        attested = observe(d0, "staging", VERIFIER)
        unrelated = change({**files, "ui/b.ts": modified(7, 8)}, head="d" * 40)
        carried = obligation(decide(p, unrelated, [attested]), "staging")
        self.assertEqual(carried.status, "passed")
        self.assertTrue(carried.evidence[0].carried_forward)
        material = change({**files, "api/billing/x.py": modified(1, 9)}, head="d" * 40)
        stale = decide(p, material, [attested])
        self.assertEqual(obligation(stale, "staging").status, "pending")
        self.assertEqual([r.reason for r in stale.rejected_observations], ["fingerprint_mismatch"])

    def test_direct_decide_input_is_not_trusted_for_the_role(self):
        forged = Observation(rule_id="staging", fingerprint=obligation(self.d0, "staging").fingerprint,
                             head=self.c.head, actor="release verifier", status="passed", evidence="claims the role")
        d, o = self.staging(forged)
        self.assertEqual(o.status, "pending")
        self.assertEqual([r.reason for r in d.rejected_observations], ["unauthorized_actor"])


LIBRARY = Path(__file__).resolve().parents[1] / "examples/library/policy.json"


class RecordRefusesTheWrongRole(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Library Maintainer")
        self.git("config", "user.email", "maintainer@example.test")
        data = json.loads(LIBRARY.read_bytes())
        rule(data, "install")["verifier"] = "release-verifier"
        (self.root / ".phactory").mkdir()
        (self.root / ".phactory/policy.json").write_text(json.dumps(data))
        (self.root / "src").mkdir()
        (self.root / "src/record.py").write_text("version = 1\n")
        base = self.commit("initial")
        work.start(self.root, "Read old records", base, "HEAD", ["src/record.py"])
        (self.root / "src/record.py").write_text("version = 2\n")
        self.head = self.commit("implement")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.root, check=True, text=True,
                              capture_output=True).stdout.strip()

    def commit(self, message):
        self.git("add", ".")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def fingerprint(self, rule_id):
        return obligation_dict(work.current(self.root), rule_id)["fingerprint"]

    def rows(self):
        db = sqlite3.connect(Path(self.git("rev-parse", "--absolute-git-dir")) / "phactory/work.sqlite3")
        try:
            return db.execute("SELECT id, work_id, body FROM observations ORDER BY id").fetchall()
        finally:
            db.close()

    def record(self, rule_id, actor, status="passed"):
        return work.record(self.root, rule_id, actor, status, "Clean install read a v1 record.", self.head,
                           self.fingerprint(rule_id))

    def test_wrong_role_is_refused_without_writing_and_the_verifier_closes(self):
        self.record("compatibility", "format-maintainer")
        install = obligation_dict(work.current(self.root), "install")
        self.assertEqual(install["required_actors"], ["release-verifier"])
        before = self.rows()
        for actor, status in (("release-maintainer", "passed"), ("format-maintainer", "failed"),
                              ("Release-Verifier", "skipped")):
            with self.subTest(actor=actor, status=status):
                with self.assertRaisesRegex(ValueError, "must be the named verifier release-verifier"):
                    self.record("install", actor, status)
                self.assertEqual(self.rows(), before)
        with self.assertRaisesRegex(ValueError, "^Review actor must be a named owner for this obligation.$"):
            self.record("compatibility", "release-verifier")
        self.assertEqual(self.rows(), before)
        with self.assertRaisesRegex(ValueError, "Task is incomplete"):
            work.finish(self.root)

        done = self.record("install", "release-verifier")
        self.assertEqual(len(self.rows()), len(before) + 1)
        self.assertEqual(done["decision"]["delivery_status"], "ready")
        self.assertEqual(done["decision"]["rejected_observations"], [])
        self.assertEqual(work.finish(self.root)["state"], "closed")

    def test_named_pass_does_not_close_while_other_conditions_are_unmet(self):
        self.record("install", "release-verifier")
        snapshot = work.current(self.root)
        self.assertEqual(obligation_dict(snapshot, "install")["status"], "passed")
        self.assertEqual(snapshot["decision"]["merge_status"], "pending")
        with self.assertRaisesRegex(ValueError, "Task is incomplete"):
            work.finish(self.root)


def obligation_dict(snapshot, rule_id):
    return next(o for o in snapshot["decision"]["obligations"] if o["rule_id"] == rule_id)


if __name__ == "__main__":
    unittest.main()
