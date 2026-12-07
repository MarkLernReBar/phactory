"""Unit tests for the Phactory decision engine (phactory.core)."""

from __future__ import annotations

import copy
import hashlib
import json
import unittest

from pydantic import ValidationError

from phactory.core import (
    Change,
    Decision,
    Observation,
    Policy,
    canonical_json,
    decide,
    load_change,
    load_policy,
    match_path,
    parse_file_change,
    parse_json,
    pattern_specificity,
    policy_digest,
    required_evidence_paths,
    validate_pattern,
)

ZERO = "0" * 40
BASE = "a" * 40
HEAD = "b" * 40
HEAD2 = "c" * 40
REPO = "example/billing-app"


def oid(n: int) -> str:
    return f"{n:040x}"


def modified(old: int, new: int) -> str:
    return f":100644 100644 {oid(old)} {oid(new)} M"


def added(new: int) -> str:
    return f":000000 100644 {ZERO} {oid(new)} A"


def deleted(old: int) -> str:
    return f":100644 000000 {oid(old)} {ZERO} D"


POLICY_DATA = {
    "version": 1,
    "surfaces": [
        {"id": "ui", "owner": "UI owner", "paths": ["ui/**"], "expertise": "Rendering and a11y.",
         "source": "surfaces.yaml#ui"},
        {"id": "billing", "owner": "Billing owner", "paths": ["ui/billing/**", "api/billing/**"],
         "expertise": "Invoices and money.", "source": "surfaces.yaml#billing"},
        {"id": "api", "owner": "API owner", "paths": ["api/**"], "expertise": "Public API contracts.",
         "source": "surfaces.yaml#api"},
        {"id": "docs", "owner": "Docs owner", "paths": ["docs/**", "*.md"], "expertise": "Docs.",
         "source": "maintainer decision 2026-12-01"},
        {"id": "factory", "owner": "Maintainer", "paths": [".phactory/**"], "expertise": "Policy.",
         "source": "maintainer decision 2026-12-01"},
    ],
    "rules": [
        {"id": "ui-review", "title": "UI behaviour", "paths": ["ui/**"], "surfaces": ["ui"],
         "kind": "review", "stage": "merge", "question": "Does this preserve accessible rendering?",
         "source": "PR 101"},
        {"id": "api-contract", "title": "API contract", "paths": ["api/**"], "surfaces": ["api"],
         "kind": "review", "stage": "merge", "question": "Is the public contract backward compatible?",
         "source": "PR 102"},
        {"id": "money", "title": "Money invariant", "paths": ["ui/billing/**", "api/billing/**"],
         "surfaces": ["billing", "api"], "kind": "review", "stage": "merge",
         "question": "Are amounts integral cents end to end?", "source": "incident 12"},
        {"id": "api-tests", "title": "API tests", "paths": ["api/**/*.py"], "surfaces": ["api"],
         "kind": "check", "stage": "merge", "question": "Do the API unit tests pass?", "source": "CI"},
        {"id": "staging", "title": "Staging proof", "paths": ["api/**"], "surfaces": ["api"],
         "kind": "destination", "stage": "delivery",
         "question": "Did an authorized user complete checkout on staging?", "source": "release rules"},
    ],
}


def policy(mutate=None) -> Policy:
    data = copy.deepcopy(POLICY_DATA)
    if mutate:
        mutate(data)
    return Policy.model_validate(data)


def change(files: dict[str, str], head: str = HEAD, base: str = BASE, repository: str = REPO) -> Change:
    return Change.model_validate({"repository": repository, "base": base, "head": head, "files": files})


def obligation(decision: Decision, rule_id: str):
    matches = [o for o in decision.obligations if o.rule_id == rule_id]
    return matches[0] if matches else None


def observe(decision: Decision, rule_id: str, actor: str, status: str = "passed",
            evidence: str = "Checked the cited code.", head: str | None = None) -> Observation:
    return Observation.model_validate({
        "rule_id": rule_id, "fingerprint": obligation(decision, rule_id).fingerprint,
        "head": head or decision.head, "actor": actor, "status": status, "evidence": evidence,
    })


class PolicyValidationTest(unittest.TestCase):
    def assertInvalid(self, mutate):
        with self.assertRaises(ValidationError):
            policy(mutate)

    def test_reference_policy_is_valid_and_round_trips_canonically(self):
        p = policy()
        self.assertEqual(Policy.model_validate(json.loads(canonical_json(p))), p)
        self.assertEqual(canonical_json(p), canonical_json(Policy.model_validate(p.model_dump(mode="json"))))

    def test_extra_fields_including_commands_are_rejected(self):
        self.assertInvalid(lambda d: d.update(extra=True))
        self.assertInvalid(lambda d: d["rules"][3].update(command="pytest"))
        self.assertInvalid(lambda d: d["surfaces"][0].update(run="make test"))

    def test_version_must_be_integer_one(self):
        for bad in (2, "1", True, 1.0):
            self.assertInvalid(lambda d, bad=bad: d.update(version=bad))

    def test_blank_and_padded_identity_strings_are_rejected(self):
        self.assertInvalid(lambda d: d["surfaces"][0].update(owner="  "))
        self.assertInvalid(lambda d: d["surfaces"][0].update(owner=" UI owner"))
        self.assertInvalid(lambda d: d["surfaces"][0].update(expertise=""))
        self.assertInvalid(lambda d: d["rules"][0].update(question="\n"))
        self.assertInvalid(lambda d: d["rules"][0].update(id="has space"))

    def test_duplicate_ids_and_entries_are_rejected(self):
        self.assertInvalid(lambda d: d["surfaces"].append(dict(d["surfaces"][0])))
        self.assertInvalid(lambda d: d["rules"].append(dict(d["rules"][0])))
        self.assertInvalid(lambda d: d["surfaces"][0].update(paths=["ui/**", "ui/**"]))
        self.assertInvalid(lambda d: d["rules"][2].update(surfaces=["api", "api"]))

    def test_cross_references_and_required_lists(self):
        self.assertInvalid(lambda d: d["rules"][0].update(surfaces=["ghost"]))
        self.assertInvalid(lambda d: d["rules"][0].update(surfaces=[]))
        self.assertInvalid(lambda d: d["rules"][0].update(paths=[]))
        self.assertInvalid(lambda d: d["rules"][0].update(kind="approve"))
        self.assertInvalid(lambda d: d["rules"][0].update(stage="deploy"))

    def test_unsupported_or_unsafe_patterns_are_rejected(self):
        for bad in ("/ui/**", "ui/", "ui//x", "../ui", "ui/./x", "ui/[ab].ts", "!ui/**", "ui/a**",
                    "**/**/x", "ui\\x", ".git/**", " ui/**", ""):
            with self.assertRaises(ValueError, msg=bad):
                validate_pattern(bad)

    def test_json_loader_rejects_duplicate_keys_and_nan(self):
        text = json.dumps(POLICY_DATA)
        self.assertEqual(load_policy(text), policy())
        with self.assertRaises(ValueError):
            parse_json('{"version": 1, "version": 1}')
        with self.assertRaises(ValueError):
            parse_json('{"x": NaN}')
        with self.assertRaises(ValueError):
            load_change(
                f'{{"repository":"r","base":"{BASE}","head":"{HEAD}",'
                f'"files":{{"a":"{oid(1)}","a":"{oid(2)}"}}}}'
            )


class ChangeValidationTest(unittest.TestCase):
    def test_unsafe_paths_are_rejected(self):
        for path in ("/etc/passwd", "../x", "a//b", "a/", "a\\b", ".git/config", "./a", "a/./b", "", "a\x00b"):
            with self.assertRaises(ValidationError, msg=repr(path)):
                change({path: oid(1)})

    def test_commit_ids_must_be_full_lowercase(self):
        for bad in ("abc123", "A" * 40, "g" * 40):
            with self.assertRaises(ValidationError):
                change({}, head=bad)
        with self.assertRaises(ValidationError):
            change({}, head="b" * 64)  # base is SHA-1 length

    def test_git_raw_representations(self):
        self.assertEqual(parse_file_change(added(1)).status, "A")
        self.assertEqual(parse_file_change(deleted(1)).status, "D")
        self.assertEqual(parse_file_change(modified(1, 2)).status, "M")
        self.assertEqual(parse_file_change(f":100644 100644 {oid(1)} {oid(2)} R087").status, "R087")
        self.assertEqual(parse_file_change(oid(5)).status, "present")
        self.assertEqual(parse_file_change("planned").status, "planned")
        for bad in (
            f":100644 100644 {ZERO} {oid(2)} A",       # addition with source mode
            f":000000 100644 {oid(1)} {oid(2)} A",     # addition with source object
            f":100644 100644 {oid(1)} {ZERO} M",       # unhashed worktree content
            f":100644 100644 {oid(1)} {oid(1)} M",     # records no change
            f":100644 100644 {oid(1)} {oid(2)} R101",  # impossible similarity
            f":100644 100644 {oid(1)} {oid(2)} X",
            f":100644 100644 {oid(1)} {'b' * 64} M",   # mixed id lengths
            f":100644  100644 {oid(1)} {oid(2)} M",    # non-canonical spacing
            ZERO, "deadbeef", "",
        ):
            with self.assertRaises(ValueError, msg=bad):
                parse_file_change(bad)

    def test_object_id_length_must_match_commits(self):
        with self.assertRaises(ValidationError):
            change({"ui/a.ts": "e" * 64})

    def test_observation_validation(self):
        good = {"rule_id": "r", "fingerprint": "f" * 64, "head": HEAD, "actor": "UI owner",
                "status": "passed", "evidence": "ok"}
        Observation.model_validate(good)
        for key, bad in (("fingerprint", "f" * 63), ("status", "approved"), ("evidence", " "),
                         ("actor", ""), ("head", "main"), ("extra", 1)):
            with self.assertRaises(ValidationError, msg=key):
                Observation.model_validate({**good, key: bad})


class GlobTest(unittest.TestCase):
    def test_single_star_stays_within_a_segment(self):
        self.assertTrue(match_path("ui/*.ts", "ui/a.ts"))
        self.assertFalse(match_path("ui/*.ts", "ui/x/a.ts"))
        self.assertTrue(match_path("*.md", "README.md"))
        self.assertFalse(match_path("*.md", "docs/README.md"))
        self.assertTrue(match_path("ui/*", "ui/.hidden"))

    def test_double_star_spans_segments_including_root(self):
        self.assertTrue(match_path("**/*.py", "a.py"))
        self.assertTrue(match_path("**/*.py", "a/b/c.py"))
        self.assertTrue(match_path("api/**/*.py", "api/x.py"))
        self.assertTrue(match_path("api/**/*.py", "api/v1/x/y.py"))
        self.assertTrue(match_path("**", "anything/at/all"))

    def test_trailing_double_star_matches_contents_not_the_name(self):
        self.assertTrue(match_path("ui/**", "ui/a"))
        self.assertTrue(match_path("ui/**", "ui/a/b/c"))
        self.assertFalse(match_path("ui/**", "ui"))
        self.assertFalse(match_path("ui/**", "uix/a"))

    def test_question_mark_and_case_sensitivity(self):
        self.assertTrue(match_path("v?/x", "v1/x"))
        self.assertFalse(match_path("v?/x", "v10/x"))
        self.assertFalse(match_path("v?/x", "v/x"))
        self.assertFalse(match_path("ui/**", "UI/a"))
        self.assertTrue(match_path("a+b/(x).ts", "a+b/(x).ts"))  # regex metacharacters are literal

    def test_specificity_ordering(self):
        self.assertGreater(pattern_specificity("ui/billing/**"), pattern_specificity("ui/**"))
        self.assertGreater(pattern_specificity("ui/**"), pattern_specificity("**"))
        self.assertGreater(pattern_specificity("docs/*.md"), pattern_specificity("docs/**"))


class OwnershipTest(unittest.TestCase):
    def test_most_specific_surface_owns_and_overrides_are_visible(self):
        d = decide(policy(), change({"ui/billing/total.ts": modified(1, 2)}), [])
        self.assertEqual(d.direct_surfaces, ["billing"])
        record = d.paths[0]
        self.assertEqual([(o.surface, o.pattern) for o in record.owners], [("billing", "ui/billing/**")])
        self.assertEqual([(o.surface, o.pattern) for o in record.overridden], [("ui", "ui/**")])

    def test_catch_all_does_not_capture_factory_bookkeeping(self):
        def add_catch_all(d):
            d["surfaces"].append({"id": "product", "owner": "Product owner", "paths": ["**"],
                                  "expertise": "Everything else.", "source": "maintainer"})
        d = decide(policy(add_catch_all), change({".phactory/policy.json": modified(1, 2)}), [])
        self.assertEqual(d.direct_surfaces, ["factory"])
        self.assertEqual(d.obligations, [])
        self.assertEqual((d.merge_status, d.delivery_status), ("ready", "ready"))
        catch = decide(policy(add_catch_all), change({"scripts/x.sh": added(3)}), [])
        self.assertEqual(catch.direct_surfaces, ["product"])
        self.assertEqual(catch.unowned_paths, [])

    def test_equally_specific_matches_co_own(self):
        def tie(d):
            d["surfaces"].append({"id": "design", "owner": "Design owner", "paths": ["ui/**"],
                                  "expertise": "Design system.", "source": "maintainer"})
        d = decide(policy(tie), change({"ui/a.ts": modified(1, 2)}), [])
        self.assertEqual(d.direct_surfaces, ["design", "ui"])
        self.assertEqual(len(d.paths[0].owners), 2)

    def test_unowned_paths_stay_pending_until_modeled(self):
        d = decide(policy(), change({"scripts/deploy.sh": modified(1, 2)}), [])
        self.assertEqual(d.unowned_paths, ["scripts/deploy.sh"])
        self.assertEqual(d.obligations, [])
        self.assertEqual((d.merge_status, d.delivery_status), ("pending", "pending"))
        self.assertIn("scripts/deploy.sh", " ".join(d.merge_reasons))

    def test_unowned_path_blocks_ready_even_when_obligations_pass(self):
        first = decide(policy(), change({"ui/a.ts": modified(1, 2), "tools/x": added(9)}), [])
        d = decide(policy(), change({"ui/a.ts": modified(1, 2), "tools/x": added(9)}),
                   [observe(first, "ui-review", "UI owner")])
        self.assertEqual(obligation(d, "ui-review").status, "passed")
        self.assertEqual(d.merge_status, "pending")


class NeutralAndNoOpTest(unittest.TestCase):
    def test_no_op_change_gets_an_explicit_ready_decision(self):
        d = decide(policy(), change({}), [])
        self.assertEqual((d.merge_status, d.delivery_status), ("ready", "ready"))
        self.assertEqual(d.obligations, [])
        self.assertEqual(d.merge_reasons, ["No files changed."])

    def test_document_only_change_needs_no_review(self):
        d = decide(policy(), change({"README.md": modified(1, 2), "docs/guide.md": added(4)}), [])
        self.assertEqual(d.direct_surfaces, ["docs"])
        self.assertEqual(d.obligations, [])
        self.assertEqual((d.merge_status, d.delivery_status), ("ready", "ready"))

    def test_owned_change_with_no_rule_adds_no_synthetic_review(self):
        def no_ui_rule(d):
            d["rules"] = [r for r in d["rules"] if r["id"] != "ui-review"]
        d = decide(policy(no_ui_rule), change({"ui/a.ts": modified(1, 2)}), [])
        self.assertEqual(d.direct_surfaces, ["ui"])
        self.assertEqual(d.obligations, [])
        self.assertEqual(d.merge_status, "ready")
        self.assertEqual(d.merge_reasons, ["All changed paths are owned and no merge rule applies."])


class ObligationTest(unittest.TestCase):
    def test_trigger_explains_why(self):
        d = decide(policy(), change({"api/billing/invoice.py": modified(1, 2)}), [])
        self.assertEqual([o.rule_id for o in d.obligations], ["api-contract", "api-tests", "money", "staging"])
        money = obligation(d, "money")
        self.assertEqual([(t.path, t.pattern) for t in money.triggers], [("api/billing/invoice.py", "api/billing/**")])
        self.assertIn("api/billing/invoice.py matches api/billing/**", money.reason)
        self.assertEqual(money.required_actors, ["API owner", "Billing owner"])
        self.assertEqual(money.surfaces, ["api", "billing"])
        self.assertEqual(d.direct_surfaces, ["billing"])
        self.assertEqual(d.affected_surfaces, ["api", "billing"])

    def test_one_rule_expresses_a_multi_directory_invariant(self):
        ui_side = decide(policy(), change({"ui/billing/total.ts": modified(1, 2)}), [])
        api_side = decide(policy(), change({"api/billing/total.py": modified(1, 2)}), [])
        both = decide(policy(), change({"ui/billing/total.ts": modified(1, 2),
                                         "api/billing/total.py": modified(3, 4)}), [])
        for d in (ui_side, api_side, both):
            self.assertIsNotNone(obligation(d, "money"))
        self.assertEqual(obligation(both, "money").paths, ["api/billing/total.py", "ui/billing/total.ts"])

    def test_review_passes_only_with_the_named_owner(self):
        c = change({"ui/a.ts": modified(1, 2)})
        d0 = decide(policy(), c, [])
        self.assertEqual(obligation(d0, "ui-review").status, "pending")
        self.assertEqual(d0.merge_status, "pending")
        d1 = decide(policy(), c, [observe(d0, "ui-review", "UI owner")])
        self.assertEqual(obligation(d1, "ui-review").status, "passed")
        self.assertEqual((d1.merge_status, d1.delivery_status), ("ready", "ready"))

    def test_review_by_a_non_owner_is_rejected(self):
        c = change({"ui/a.ts": modified(1, 2)})
        d0 = decide(policy(), c, [])
        d = decide(policy(), c, [observe(d0, "ui-review", "API owner"), observe(d0, "ui-review", "ui owner")])
        self.assertEqual(obligation(d, "ui-review").status, "pending")
        self.assertEqual([r.reason for r in d.rejected_observations], ["unauthorized_actor"] * 2)

    def test_cross_surface_review_needs_every_owner(self):
        c = change({"api/billing/x.py": modified(1, 2)})
        d0 = decide(policy(), c, [])
        one = decide(policy(), c, [observe(d0, "money", "Billing owner")])
        self.assertEqual(obligation(one, "money").status, "pending")
        self.assertIn("No current result from API owner", obligation(one, "money").reason)
        both = decide(policy(), c, [observe(d0, "money", "Billing owner"), observe(d0, "money", "API owner")])
        self.assertEqual(obligation(both, "money").status, "passed")

    def test_skipped_is_not_a_pass(self):
        c = change({"api/v1/x.py": modified(1, 2)})
        d0 = decide(policy(), c, [])
        obs = [observe(d0, "api-contract", "API owner"),
               observe(d0, "api-tests", "ci", "skipped", "runner unavailable")]
        d = decide(policy(), c, obs)
        self.assertEqual(obligation(d, "api-tests").status, "skipped")
        self.assertEqual(d.merge_status, "pending")
        self.assertIn("a skip is not a pass", obligation(d, "api-tests").reason)

    def test_skip_followed_by_a_real_result_uses_the_result(self):
        c = change({"api/v1/x.py": modified(1, 2)})
        d0 = decide(policy(), c, [])
        d = decide(policy(), c, [observe(d0, "api-tests", "ci", "skipped", "queued"),
                                 observe(d0, "api-tests", "ci", "passed", "42 passed")])
        self.assertEqual(obligation(d, "api-tests").status, "passed")

    def test_failure_blocks_and_every_finding_is_kept(self):
        c = change({"api/v1/x.py": modified(1, 2)})
        d0 = decide(policy(), c, [])
        d = decide(policy(), c, [observe(d0, "api-contract", "API owner", "failed", "Removes field total."),
                                 observe(d0, "api-contract", "API owner", "failed", "Renames enum value.")])
        o = obligation(d, "api-contract")
        self.assertEqual(o.status, "failed")
        self.assertIn("2 findings", o.reason)
        self.assertIn("Removes field total.", o.reason)
        self.assertIn("Renames enum value.", o.reason)
        self.assertEqual(len(o.evidence), 2)
        self.assertEqual((d.merge_status, d.delivery_status), ("blocked", "blocked"))

    def test_conflicting_results_fail_regardless_of_order(self):
        c = change({"api/v1/x.py": modified(1, 2)})
        d0 = decide(policy(), c, [])
        fail = observe(d0, "api-tests", "ci", "failed", "1 failed")
        ok = observe(d0, "api-tests", "ci", "passed", "rerun passed")
        forward = decide(policy(), c, [fail, ok])
        backward = decide(policy(), c, [ok, fail])
        self.assertEqual(obligation(forward, "api-tests").status, "failed")
        self.assertIn("Conflicting passed and failed results", obligation(forward, "api-tests").reason)
        self.assertEqual(obligation(backward, "api-tests").status, "failed")
        self.assertEqual(forward.merge_status, backward.merge_status)

    def test_check_results_accept_any_trusted_actor(self):
        c = change({"api/v1/x.py": modified(1, 2)})
        d0 = decide(policy(), c, [])
        d = decide(policy(), c, [observe(d0, "api-tests", "github-actions", "passed", "run 77 green")])
        self.assertEqual(obligation(d, "api-tests").status, "passed")
        self.assertEqual(obligation(d, "api-tests").required_actors, [])

    def test_unknown_or_untriggered_rules_are_rejected(self):
        c = change({"ui/a.ts": modified(1, 2)})
        d0 = decide(policy(), c, [])
        ghost = observe(d0, "ui-review", "UI owner").model_copy(update={"rule_id": "ghost"})
        idle = observe(d0, "ui-review", "API owner").model_copy(update={"rule_id": "api-contract"})
        d = decide(policy(), c, [ghost, idle])
        self.assertEqual([r.reason for r in d.rejected_observations], ["unknown_rule", "not_triggered"])
        self.assertEqual(obligation(d, "ui-review").status, "pending")

    def test_fingerprint_from_another_rule_cannot_pass(self):
        c = change({"api/billing/x.py": modified(1, 2)})
        d0 = decide(policy(), c, [])
        borrowed = observe(d0, "api-contract", "API owner").model_copy(update={"rule_id": "money"})
        d = decide(policy(), c, [borrowed])
        self.assertEqual(obligation(d, "money").status, "pending")
        self.assertEqual(d.rejected_observations[0].reason, "fingerprint_mismatch")


class DeliveryStageTest(unittest.TestCase):
    def setUp(self):
        self.c = change({"api/v1/x.py": modified(1, 2)})
        self.d0 = decide(policy(), self.c, [])
        self.merge_obs = [observe(self.d0, "api-contract", "API owner"),
                          observe(self.d0, "api-tests", "ci", "passed", "ok")]

    def test_mergeable_while_destination_proof_is_outstanding(self):
        d = decide(policy(), self.c, self.merge_obs)
        self.assertEqual((d.merge_status, d.delivery_status), ("ready", "pending"))
        self.assertTrue(any("staging" in r for r in d.delivery_reasons))

    def test_destination_observation_completes_delivery(self):
        proof = observe(self.d0, "staging", "Release owner", "passed",
                        "Authorized user checked out on staging; order 991 read back.")
        d = decide(policy(), self.c, [*self.merge_obs, proof])
        self.assertEqual((d.merge_status, d.delivery_status), ("ready", "ready"))

    def test_delivery_is_not_ready_while_merge_is_incomplete(self):
        proof = observe(self.d0, "staging", "Release owner")
        d = decide(policy(), self.c, [proof])
        self.assertEqual(obligation(d, "staging").status, "passed")
        self.assertEqual((d.merge_status, d.delivery_status), ("pending", "pending"))
        self.assertEqual(d.delivery_reasons[0], "Merge stage is pending.")

    def test_failed_destination_blocks_delivery_only(self):
        bad = observe(self.d0, "staging", "Release owner", "failed", "Order not persisted.")
        d = decide(policy(), self.c, [*self.merge_obs, bad])
        self.assertEqual((d.merge_status, d.delivery_status), ("ready", "blocked"))


class FreshnessTest(unittest.TestCase):
    def passed_ui(self, files):
        c = change(files)
        d0 = decide(policy(), c, [])
        return observe(d0, "ui-review", "UI owner")

    def test_unrelated_commit_carries_review_forward_with_original_head(self):
        proof = self.passed_ui({"ui/a.ts": modified(1, 2)})
        later = change({"ui/a.ts": modified(1, 2), "docs/notes.md": added(7)}, head=HEAD2)
        d = decide(policy(), later, [proof])
        o = obligation(d, "ui-review")
        self.assertEqual(o.status, "passed")
        self.assertTrue(o.evidence[0].carried_forward)
        self.assertEqual(o.evidence[0].head, HEAD)
        self.assertIn("Carried forward unchanged from " + HEAD[:12], o.reason)
        self.assertEqual(d.merge_status, "ready")

    def test_fingerprint_ignores_commit_ids_and_unmatched_files(self):
        a = decide(policy(), change({"ui/a.ts": modified(1, 2)}), [])
        b = decide(policy(), change({"ui/a.ts": modified(1, 2), "README.md": modified(5, 6)},
                                    head=HEAD2, base="d" * 40), [])
        self.assertEqual(obligation(a, "ui-review").fingerprint, obligation(b, "ui-review").fingerprint)

    def test_stale_proof_after_material_change_reopens(self):
        proof = self.passed_ui({"ui/a.ts": modified(1, 2)})
        later = change({"ui/a.ts": modified(1, 3)}, head=HEAD2)
        d = decide(policy(), later, [proof])
        self.assertEqual(obligation(d, "ui-review").status, "pending")
        self.assertEqual(d.rejected_observations[0].reason, "fingerprint_mismatch")
        self.assertIn("inputs have changed", d.rejected_observations[0].detail)
        self.assertIn("1 earlier observation no longer matches", obligation(d, "ui-review").reason)

    def test_scope_expansion_within_a_rule_reopens_it(self):
        proof = self.passed_ui({"ui/a.ts": modified(1, 2)})
        wider = change({"ui/a.ts": modified(1, 2), "ui/b.ts": added(8)}, head=HEAD2)
        d = decide(policy(), wider, [proof])
        self.assertEqual(obligation(d, "ui-review").status, "pending")

    def test_scope_expansion_to_new_surface_keeps_prior_review(self):
        proof = self.passed_ui({"ui/a.ts": modified(1, 2)})
        wider = change({"ui/a.ts": modified(1, 2), "api/v1/y.py": added(8)}, head=HEAD2)
        d = decide(policy(), wider, [proof])
        self.assertEqual(obligation(d, "ui-review").status, "passed")
        self.assertEqual(obligation(d, "api-contract").status, "pending")
        self.assertEqual(d.merge_status, "pending")

    def test_rebase_that_changes_the_base_version_reopens(self):
        proof = self.passed_ui({"ui/a.ts": modified(1, 2)})
        rebased = change({"ui/a.ts": modified(4, 2)}, head=HEAD2, base="d" * 40)
        self.assertEqual(obligation(decide(policy(), rebased, [proof]), "ui-review").status, "pending")

    def test_proof_from_a_different_repository_is_rejected(self):
        proof = self.passed_ui({"ui/a.ts": modified(1, 2)})
        fork = change({"ui/a.ts": modified(1, 2)}, repository="someone/fork")
        d = decide(policy(), fork, [proof])
        self.assertEqual(obligation(d, "ui-review").status, "pending")
        self.assertEqual(d.rejected_observations[0].reason, "fingerprint_mismatch")
        self.assertIn("different repository, rule or policy", d.rejected_observations[0].detail)

    def test_planned_scope_cannot_satisfy_an_observed_change(self):
        planned = decide(policy(), change({"ui/a.ts": "planned"}), [])
        proof = observe(planned, "ui-review", "UI owner")
        d = decide(policy(), change({"ui/a.ts": modified(1, 2)}), [proof])
        self.assertEqual(obligation(d, "ui-review").status, "pending")


class SelectiveReuseTest(unittest.TestCase):
    """Policy revisions reopen only obligations whose material inputs changed."""

    files = (("ui/a.ts", modified(1, 2)), ("api/v1/x.py", modified(3, 4)))

    def proofs(self):
        d0 = decide(policy(), change(dict(self.files)), [])
        return [observe(d0, "ui-review", "UI owner"), observe(d0, "api-contract", "API owner"),
                observe(d0, "api-tests", "ci", "passed", "ok")]

    def statuses(self, mutate):
        d = decide(policy(mutate), change(dict(self.files), head=HEAD2), self.proofs())
        return {o.rule_id: o.status for o in d.obligations if o.stage == "merge"}

    def test_surface_expertise_change_reopens_only_its_rules(self):
        s = self.statuses(lambda d: d["surfaces"][0].update(expertise="Rendering, a11y and i18n."))
        self.assertEqual(s, {"ui-review": "pending", "api-contract": "passed", "api-tests": "passed"})

    def test_owner_change_reopens_only_its_reviews(self):
        # The reviewer changed, so the review reopens. The api-tests check result
        # does not depend on who is responsible for it, so it is kept.
        s = self.statuses(lambda d: d["surfaces"][2].update(owner="Platform owner"))
        self.assertEqual(s, {"ui-review": "passed", "api-contract": "pending", "api-tests": "passed"})

    def test_check_and_destination_survive_owner_expertise_and_responsibility_edits(self):
        files = {"api/v1/x.py": modified(3, 4)}
        d0 = decide(policy(), change(files), [])
        proofs = [observe(d0, "api-contract", "API owner"), observe(d0, "api-tests", "ci", "passed", "ok"),
                  observe(d0, "staging", "Release owner", "passed", "order 991 read back")]

        def edit(d):
            d["surfaces"][2].update(owner="Platform owner", expertise="Contracts, SDKs and versioning.")
            for rule in d["rules"]:
                if rule["id"] in ("api-tests", "staging"):
                    rule["surfaces"] = ["billing"]  # responsibility reassigned
        d = decide(policy(edit), change(files, head=HEAD2), proofs)
        self.assertEqual({o.rule_id: o.status for o in d.obligations},
                         {"api-contract": "pending", "api-tests": "passed", "staging": "passed"})
        self.assertEqual([r.observation.rule_id for r in d.rejected_observations], ["api-contract"])

    def test_check_still_reopens_on_question_or_matched_file_change(self):
        d0 = decide(policy(), change({"api/v1/x.py": modified(3, 4)}), [])
        proof = observe(d0, "api-tests", "ci", "passed", "ok")
        asked = decide(policy(lambda d: d["rules"][3].update(question="Do API and e2e tests pass?")),
                       change({"api/v1/x.py": modified(3, 4)}), [proof])
        edited = decide(policy(), change({"api/v1/x.py": modified(3, 5)}), [proof])
        self.assertEqual(obligation(asked, "api-tests").status, "pending")
        self.assertEqual(obligation(edited, "api-tests").status, "pending")

    def test_question_change_reopens_only_that_rule(self):
        s = self.statuses(lambda d: d["rules"][1].update(question="Is the change versioned?"))
        self.assertEqual(s, {"ui-review": "passed", "api-contract": "pending", "api-tests": "passed"})

    def test_non_material_edits_reuse_everything(self):
        def edit(d):
            d["rules"][0].update(title="Renamed", source="new provenance", paths=["ui/**", "web/**"])
            d["surfaces"][0].update(source="re-ratified", paths=["ui/**", "web/**"])
            d["surfaces"][3].update(expertise="Docs and changelog.")
            d["rules"].append({"id": "web-only", "title": "Web", "paths": ["web/**"], "surfaces": ["ui"],
                               "kind": "check", "stage": "merge", "question": "Builds?", "source": "x"})
        self.assertEqual(self.statuses(edit), {"ui-review": "passed", "api-contract": "passed",
                                               "api-tests": "passed"})


class DecisionRecordTest(unittest.TestCase):
    def test_decision_is_versioned_deterministic_and_round_trips(self):
        c = change({"api/billing/x.py": modified(1, 2), "ui/a.ts": deleted(3), "zz/unknown": added(4)})
        d0 = decide(policy(), c, [])
        obs = [observe(d0, "money", "Billing owner"), observe(d0, "ui-review", "Nobody")]
        d1, d2 = decide(policy(), c, obs), decide(policy(), c, list(obs))
        self.assertEqual(d1.version, 1)
        self.assertEqual(canonical_json(d1), canonical_json(d2))
        self.assertEqual(Decision.model_validate(json.loads(canonical_json(d1))), d1)
        self.assertEqual(Decision.model_validate(d1.model_dump(mode="json")), d1)
        self.assertEqual(len(d1.policy_digest), 64)

    def test_duplicate_observations_count_once(self):
        c = change({"api/v1/x.py": modified(1, 2)})
        d0 = decide(policy(), c, [])
        fail = observe(d0, "api-contract", "API owner", "failed", "Breaks clients.")
        o = obligation(decide(policy(), c, [fail, fail]), "api-contract")
        self.assertEqual(len(o.evidence), 1)
        self.assertIn("1 finding:", o.reason)

    def test_rename_endpoints_both_trigger(self):
        rename = f":100644 100644 {oid(1)} {oid(1)} R100"
        d = decide(policy(), change({"ui/old.ts": rename, "api/v1/new.ts": rename}), [])
        self.assertIsNotNone(obligation(d, "ui-review"))
        self.assertIsNotNone(obligation(d, "api-contract"))
        moved_out = decide(policy(), change({"ui/legacy.ts": deleted(1)}), [])
        self.assertEqual(obligation(moved_out, "ui-review").paths, ["ui/legacy.ts"])

    def test_decide_requires_validated_models(self):
        with self.assertRaises(TypeError):
            decide(POLICY_DATA, change({}), [])  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            decide(policy(), change({}), [{"rule_id": "x"}])  # type: ignore[list-item]


PRESENT_1 = {"state": "present", "mode": "100644", "oid": oid(101)}
PRESENT_2 = {"state": "present", "mode": "100644", "oid": oid(102)}
ABSENT = {"state": "absent"}
PLANNED_EVIDENCE = {"state": "planned"}


def with_changelog_rules(d):
    """'Triggered by src, judged using CHANGELOG.rst', as a check and as a review."""
    d["surfaces"].append({"id": "core", "owner": "Core owner", "paths": ["src/**"],
                          "expertise": "Requirement semantics.", "source": "maintainer"})
    d["rules"].append({"id": "changelog-entry", "title": "Changelog", "paths": ["src/**"],
                       "surfaces": ["core"], "kind": "check", "stage": "merge",
                       "question": "Does CHANGELOG.rst describe this change?", "source": "submitting-patches",
                       "evidence_paths": ["CHANGELOG.rst"]})
    d["rules"].append({"id": "release-note-review", "title": "Release note", "paths": ["src/**"],
                       "surfaces": ["core"], "kind": "review", "stage": "merge",
                       "question": "Is the user-visible change described accurately?", "source": "maintainer",
                       "evidence_paths": ["CHANGELOG.rst", "docs/upgrade.rst"]})


def evidence_change(evidence, files=None, head=HEAD):
    return Change.model_validate({"repository": REPO, "base": BASE, "head": head,
                                  "files": files or {"src/req.py": modified(1, 2)}, "evidence": evidence})


class BackwardCompatibilityTest(unittest.TestCase):
    """Values computed by the engine before evidence files existed (scheme v1)."""

    def test_review_fingerprints_without_evidence_paths_are_unchanged(self):
        d = decide(policy(), change({"api/billing/x.py": modified(1, 2), "ui/a.ts": modified(3, 4)}), [])
        self.assertEqual({o.rule_id: o.fingerprint for o in d.obligations if o.kind == "review"}, {
            "api-contract": "f9be7bffc346c4163d44d14b4f97249c757e4d2176fe3a482cfca1158cfc0758",
            "money": "700affbd54168a7dea4f418bf642329fe110d7c7ee09270217728284ee13579f",
            "ui-review": "ad769b9d48d87bfb2a01db5eed89471fec5779d505a4f1234cc13d53292007f0",
        })
        self.assertEqual([e for o in d.obligations for e in o.evidence_files], [])

    def test_policy_without_evidence_paths_serializes_and_digests_as_before(self):
        p = policy()
        self.assertNotIn("evidence_paths", canonical_json(p))
        self.assertEqual(canonical_json(p), canonical_json(POLICY_DATA))
        self.assertEqual(policy_digest(p), hashlib.sha256(canonical_json(POLICY_DATA).encode()).hexdigest())
        self.assertNotIn("evidence", canonical_json(change({"ui/a.ts": modified(1, 2)})))


class EvidencePathValidationTest(unittest.TestCase):
    def test_evidence_paths_are_exact_safe_unique_files(self):
        policy(with_changelog_rules)
        for bad in (["CHANGELOG*"], ["docs/?.rst"], ["docs/[ab].rst"], ["/etc/passwd"], ["../x"], ["a//b"],
                    [".git/config"], ["docs/"], [" CHANGELOG.rst"], [""], ["CHANGELOG.rst", "CHANGELOG.rst"]):
            def mutate(d, bad=bad):
                with_changelog_rules(d)
                d["rules"][-1]["evidence_paths"] = bad
            with self.assertRaises(ValidationError, msg=repr(bad)):
                policy(mutate)

    def test_policy_with_evidence_paths_round_trips(self):
        p = policy(with_changelog_rules)
        self.assertIn('"evidence_paths":["CHANGELOG.rst"]', canonical_json(p))
        self.assertEqual(load_policy(canonical_json(p)), p)

    def test_change_evidence_is_typed(self):
        c = evidence_change({"CHANGELOG.rst": PRESENT_1, "docs/upgrade.rst": ABSENT, "x": PLANNED_EVIDENCE})
        self.assertEqual(load_change(canonical_json(c)), c)
        for bad in ({"state": "present", "mode": "100644"},                    # no object
                    {"state": "present", "mode": "100600", "oid": oid(1)},      # not a Git mode
                    {"state": "present", "mode": "100644", "oid": "e" * 64},    # id length differs from head
                    {"state": "absent", "oid": oid(1)},                         # extra field
                    {"state": "unresolved"},                                    # derived, never an input
                    {"state": "missing"}, "absent", None):
            with self.assertRaises(ValidationError, msg=repr(bad)):
                evidence_change({"CHANGELOG.rst": bad})
        with self.assertRaises(ValidationError):
            evidence_change({"CHANGELOG*": ABSENT})


class EvidenceFilesTest(unittest.TestCase):
    def setUp(self):
        self.p = policy(with_changelog_rules)

    def decide(self, evidence, observations=(), files=None, head=HEAD):
        return decide(self.p, evidence_change(evidence, files, head), list(observations))

    def test_evidence_paths_never_trigger(self):
        d = self.decide({"CHANGELOG.rst": PRESENT_1}, files={"CHANGELOG.rst": modified(1, 2)})
        self.assertEqual(d.obligations, [])
        self.assertEqual(required_evidence_paths(self.p, ["CHANGELOG.rst", "docs/x.md"]), [])
        self.assertEqual(required_evidence_paths(self.p, ["src/req.py"]), ["CHANGELOG.rst", "docs/upgrade.rst"])

    def test_obligation_presents_the_evidence_it_is_judged_on(self):
        d = self.decide({"CHANGELOG.rst": PRESENT_1, "docs/upgrade.rst": ABSENT})
        o = obligation(d, "release-note-review")
        self.assertEqual([e.model_dump() for e in o.evidence_files], [
            {"path": "CHANGELOG.rst", "state": "present", "mode": "100644", "oid": oid(101)},
            {"path": "docs/upgrade.rst", "state": "absent", "mode": None, "oid": None},
        ])
        self.assertIn(f"Judged using CHANGELOG.rst (100644 {oid(101)[:12]}); docs/upgrade.rst (absent at head).",
                      o.reason)
        self.assertEqual(Decision.model_validate(json.loads(canonical_json(d))), d)

    def test_each_evidence_state_has_a_distinct_fingerprint(self):
        states = {"present-1": PRESENT_1, "present-2": PRESENT_2, "absent": ABSENT, "planned": PLANNED_EVIDENCE,
                  "executable": {**PRESENT_1, "mode": "100755"}}
        prints = {name: obligation(self.decide({"CHANGELOG.rst": state}), "changelog-entry").fingerprint
                  for name, state in states.items()}
        prints["unresolved"] = obligation(self.decide({}), "changelog-entry").fingerprint
        self.assertEqual(len(set(prints.values())), len(prints), prints)

    def test_changed_evidence_reopens_check_and_review_but_not_unrelated_review(self):
        both = {"CHANGELOG.rst": PRESENT_1, "docs/upgrade.rst": ABSENT}
        d0 = self.decide(both)
        proofs = [observe(d0, "changelog-entry", "ci", "passed", "entry present"),
                  observe(d0, "release-note-review", "Core owner")]
        same = self.decide(both, proofs, head=HEAD2)
        self.assertEqual(obligation(same, "changelog-entry").status, "passed")
        self.assertEqual(obligation(same, "release-note-review").status, "passed")
        for evidence in ({**both, "CHANGELOG.rst": PRESENT_2}, {**both, "CHANGELOG.rst": ABSENT}):
            d = self.decide(evidence, proofs, head=HEAD2)
            self.assertEqual(obligation(d, "changelog-entry").status, "pending", evidence)
            self.assertEqual(obligation(d, "release-note-review").status, "pending", evidence)
            self.assertEqual({r.reason for r in d.rejected_observations}, {"fingerprint_mismatch"})
        # Only the rule that reads docs/upgrade.rst reopens when it appears.
        d = self.decide({**both, "docs/upgrade.rst": PRESENT_1}, proofs, head=HEAD2)
        self.assertEqual(obligation(d, "changelog-entry").status, "passed")
        self.assertEqual(obligation(d, "release-note-review").status, "pending")

    def test_unresolved_evidence_never_passes_or_inherits_a_pass(self):
        resolved = {"CHANGELOG.rst": PRESENT_1, "docs/upgrade.rst": ABSENT}
        d0 = self.decide(resolved)
        green = [observe(d0, "changelog-entry", "ci", "passed", "ok"),
                 observe(d0, "release-note-review", "Core owner")]
        # Partially or wholly unresolved: the earlier green results do not carry over.
        nothing = self.decide({}, green)
        for rule in ("changelog-entry", "release-note-review"):
            self.assertEqual(obligation(nothing, rule).status, "pending", rule)
        self.assertIn("Evidence not resolved at the candidate head: CHANGELOG.rst",
                      obligation(nothing, "changelog-entry").reason)
        partial = self.decide({"CHANGELOG.rst": PRESENT_1}, green)
        self.assertEqual(obligation(partial, "changelog-entry").status, "passed")
        self.assertEqual(obligation(partial, "release-note-review").status, "pending")
        self.assertEqual([e.state for e in obligation(partial, "release-note-review").evidence_files],
                         ["present", "unresolved"])
        for d in (nothing, partial):
            self.assertEqual(d.merge_status, "pending")
        # A result recorded against the unresolved fingerprint itself is refused too.
        unresolved = self.decide({})
        claimed = [observe(unresolved, "changelog-entry", "ci", "passed", "ok"),
                   observe(unresolved, "release-note-review", "Core owner"),
                   observe(unresolved, "changelog-entry", "ci", "failed", "no entry")]
        d = self.decide({}, claimed)
        self.assertEqual({o.rule_id: o.status for o in d.obligations if o.rule_id != "ui-review"},
                         {"changelog-entry": "pending", "release-note-review": "pending"})
        self.assertEqual([r.reason for r in d.rejected_observations], ["unresolved_evidence"] * 3)
        self.assertEqual([e.state for e in obligation(d, "changelog-entry").evidence_files], ["unresolved"])

    def test_planned_evidence_cannot_satisfy_an_observed_file(self):
        planned = self.decide({"CHANGELOG.rst": PLANNED_EVIDENCE, "docs/upgrade.rst": PLANNED_EVIDENCE},
                              files={"src/req.py": "planned"})
        proof = observe(planned, "changelog-entry", "ci", "passed", "ok")
        d = self.decide({"CHANGELOG.rst": PRESENT_1, "docs/upgrade.rst": ABSENT}, [proof])
        self.assertEqual(obligation(d, "changelog-entry").status, "pending")

    def test_decision_with_evidence_is_deterministic(self):
        evidence = {"docs/upgrade.rst": ABSENT, "CHANGELOG.rst": PRESENT_1, "unrelated.txt": PRESENT_2}
        d1 = self.decide(evidence)
        d2 = self.decide(dict(reversed(list(evidence.items()))))
        self.assertEqual(canonical_json(d1), canonical_json(d2))


if __name__ == "__main__":
    unittest.main()
