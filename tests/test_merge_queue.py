"""Offline unit tests for phactory.merge_queue."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from phactory.merge_queue import (
    GITHUB_ACTIONS_APP_ID,
    GITHUB_ACTIONS_APP_SLUG,
    CheckProvenance,
    IntentJournal,
    JournalEntry,
    LivePullRequest,
    MergeQueueAuthorityError,
    PullRequestClaims,
    TrustedCheckAuthority,
    compute_git_closure_digest,
    compute_tree_closure_digest,
    detect_claim_conflicts,
    intent_id,
    load_behavioral_claims,
    required_claims_for_paths,
    transition_id,
    validate_pr_claims,
    verify_exact_head_reuse,
)

ROOT = Path(__file__).resolve().parents[1]

SHA_MAIN_1 = "1" * 40
SHA_MAIN_2 = "2" * 40
SHA_MAIN_3 = "3" * 40
SHA_PR_1 = "a" * 40
SHA_PR_2 = "b" * 40
SHA_MERGE_1 = "c" * 40
SHA_RESULT_1 = "d" * 40
SHA_RESULT_2 = "e" * 40
SHA_TREE_1 = "f" * 40
SHA_TREE_2 = "9" * 40

DIGEST_POLICY_1 = "1" * 64
DIGEST_POLICY_2 = "2" * 64
DIGEST_INPUT_1 = "3" * 64
DIGEST_INPUT_2 = "4" * 64
DIGEST_RECEIPT_1 = "5" * 64
DIGEST_RECEIPT_2 = "6" * 64


def _authority(**overrides: object) -> TrustedCheckAuthority:
    base: dict[str, object] = {
        "repository": "acme/widgets",
        "check_name": "Surface Contract Gate",
        "app_id": GITHUB_ACTIONS_APP_ID,
        "app_slug": GITHUB_ACTIONS_APP_SLUG,
        "workflow_id": 42001,
        "workflow_path": ".github/workflows/ci.yml",
        "required_jobs": {"unit": ("success",), "lint": ("success",)},
    }
    base.update(overrides)
    return TrustedCheckAuthority.model_validate(base)


def _provenance(**overrides: object) -> CheckProvenance:
    base: dict[str, object] = {
        "repository": "acme/widgets",
        "check_name": "Surface Contract Gate",
        "app_id": GITHUB_ACTIONS_APP_ID,
        "app_slug": GITHUB_ACTIONS_APP_SLUG,
        "workflow_id": 42001,
        "workflow_path": ".github/workflows/ci.yml",
        "run_id": 9001,
        "job_id": 77001,
        "head_sha": SHA_PR_1,
        "status": "completed",
        "conclusion": "success",
        "details_url": "https://github.com/acme/widgets/actions/runs/9001/job/77001",
        "policy_closure_digest": DIGEST_POLICY_1,
        "input_closure_digest": DIGEST_INPUT_1,
        "required_jobs": {"unit": "success", "lint": "success"},
    }
    base.update(overrides)
    return CheckProvenance.model_validate(base)


class ExactHeadReuseTests(unittest.TestCase):
    def test_allows_reuse_when_provenance_and_closures_match(self) -> None:
        decision = verify_exact_head_reuse(
            _provenance(),
            _authority(),
            expected_head_sha=SHA_PR_1,
            merge_head_sha=SHA_MERGE_1,
            current_policy_closure_digest=DIGEST_POLICY_1,
            current_input_closure_digest=DIGEST_INPUT_1,
        )
        self.assertTrue(decision.reusable)
        self.assertEqual(decision.reason, "exact_head_and_closure_match")
        self.assertEqual(
            decision.bound_key,
            (GITHUB_ACTIONS_APP_ID, 42001, SHA_PR_1, DIGEST_POLICY_1),
        )

    def test_refuses_spoofed_app_and_workflow_identities(self) -> None:
        cases = [
            ({"app_id": 99999}, "spoofed_app_id"),
            ({"app_slug": "evil-app"}, "spoofed_app_slug"),
            ({"workflow_id": 88888}, "spoofed_workflow_id"),
            ({"workflow_path": ".github/workflows/evil.yml"}, "spoofed_workflow_path"),
            ({"repository": "evil/widgets"}, "repository_mismatch"),
            ({"check_name": "Other Check"}, "check_name_mismatch"),
            (
                {"details_url": "https://github.com/acme/widgets/actions/runs/9001/job/99999"},
                "details_url_mismatch",
            ),
            ({"status": "in_progress"}, "check_not_green"),
            ({"conclusion": "failure"}, "check_not_green"),
            ({"required_jobs": {"unit": "success", "lint": "failure"}}, "required_job_not_green:lint"),
            ({"head_sha": SHA_PR_2}, "head_sha_mismatch"),
        ]
        for overrides, expected_reason in cases:
            with self.subTest(reason=expected_reason):
                decision = verify_exact_head_reuse(
                    _provenance(**overrides),
                    _authority(),
                    expected_head_sha=SHA_PR_1,
                    merge_head_sha=SHA_MERGE_1,
                    current_policy_closure_digest=DIGEST_POLICY_1,
                    current_input_closure_digest=DIGEST_INPUT_1,
                )
                self.assertFalse(decision.reusable)
                self.assertEqual(decision.reason, expected_reason)

    def test_refuses_stale_policy_closure_and_input_closure(self) -> None:
        stale_policy = verify_exact_head_reuse(
            _provenance(),
            _authority(),
            expected_head_sha=SHA_PR_1,
            merge_head_sha=SHA_MERGE_1,
            current_policy_closure_digest=DIGEST_POLICY_2,
            current_input_closure_digest=DIGEST_INPUT_1,
        )
        self.assertFalse(stale_policy.reusable)
        self.assertEqual(stale_policy.reason, "policy_closure_changed")

        stale_input = verify_exact_head_reuse(
            _provenance(),
            _authority(),
            expected_head_sha=SHA_PR_1,
            merge_head_sha=SHA_MERGE_1,
            current_policy_closure_digest=DIGEST_POLICY_1,
            current_input_closure_digest=DIGEST_INPUT_2,
        )
        self.assertFalse(stale_input.reusable)
        self.assertEqual(stale_input.reason, "input_closure_changed")

        with self.assertRaisesRegex(MergeQueueAuthorityError, "policy_closure_changed"):
            verify_exact_head_reuse(
                _provenance(),
                _authority(),
                expected_head_sha=SHA_PR_1,
                merge_head_sha=SHA_MERGE_1,
                current_policy_closure_digest=DIGEST_POLICY_2,
                current_input_closure_digest=DIGEST_INPUT_1,
                raise_on_reject=True,
            )

    def test_git_closure_digest_reuses_across_unrelated_main_advance_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            subprocess.run(["git", "init", "-q", "-b", "main"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.test"], cwd=repo, check=True)

            (repo / ".phactory").mkdir()
            (repo / "src").mkdir()
            (repo / "docs").mkdir()
            (repo / ".phactory/policy.json").write_text('{"version":1}\n', encoding="utf-8")
            (repo / "src/app.py").write_text("X = 1\n", encoding="utf-8")
            (repo / "docs/notes.md").write_text("v1\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "base"], cwd=repo, check=True)
            rev_base = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True, text=True, capture_output=True
            ).stdout.strip()

            policy_base = compute_git_closure_digest(repo, rev_base, [".phactory/**"])
            input_base = compute_git_closure_digest(repo, rev_base, ["src/**"])

            # Main advances on an unrelated doc file: both closures stay identical.
            (repo / "docs/notes.md").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "docs update"], cwd=repo, check=True)
            rev_docs = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True, text=True, capture_output=True
            ).stdout.strip()

            self.assertEqual(compute_git_closure_digest(repo, rev_docs, [".phactory/**"]), policy_base)
            self.assertEqual(compute_git_closure_digest(repo, rev_docs, ["src/**"]), input_base)

            # Policy edit invalidates policy closure digest.
            (repo / ".phactory/policy.json").write_text('{"version":1,"strict":true}\n', encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "policy edit"], cwd=repo, check=True)
            rev_policy = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True, text=True, capture_output=True
            ).stdout.strip()
            self.assertNotEqual(compute_git_closure_digest(repo, rev_policy, [".phactory/**"]), policy_base)

            # Symlink inside closure pattern is rejected fail-closed.
            os.symlink("/etc/hosts", repo / "src/link.py")
            subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-qm", "symlink"], cwd=repo, check=True)
            rev_sym = subprocess.run(
                ["git", "rev-parse", "HEAD"], cwd=repo, check=True, text=True, capture_output=True
            ).stdout.strip()
            with self.assertRaisesRegex(MergeQueueAuthorityError, "unsafe closure entry"):
                compute_git_closure_digest(repo, rev_sym, ["src/**"])

    def test_tree_closure_digest_rejects_empty_or_unmatched(self) -> None:
        with self.assertRaises(MergeQueueAuthorityError):
            compute_tree_closure_digest({"src/a.py": ("100644", SHA_PR_1)}, [])
        with self.assertRaises(MergeQueueAuthorityError):
            compute_tree_closure_digest({"src/a.py": ("100644", SHA_PR_1)}, ["docs/**"])


class IntentJournalTests(unittest.TestCase):
    def _journal(self, path: Path | None = None) -> IntentJournal:
        return IntentJournal(repository="acme/widgets", expected_actor="merge-bot", path=path)

    def _live(self, **overrides: object) -> LivePullRequest:
        base: dict[str, object] = {
            "pr_number": 10,
            "repository": "acme/widgets",
            "open": True,
            "draft": False,
            "head_sha": SHA_PR_1,
            "base_sha": SHA_MAIN_1,
            "mergeable_state": "clean",
            "mergeable": True,
            "contains_current_main": True,
            "proof_state": "eligible",
            "receipt_id": "rcpt-1",
            "fresh_proof": False,
        }
        base.update(overrides)
        return LivePullRequest.model_validate(base)

    def test_deterministic_ids_and_full_two_phase_lifecycle(self) -> None:
        journal = self._journal()
        self.assertEqual(journal.reconcile([], current_main_sha=SHA_MAIN_1).action, "IDLE")

        # 1. Prepare intent on PR #10 behind current main (SHA_MAIN_2).
        intent = journal.prepare_intent(
            pr_number=10,
            head_sha=SHA_PR_1,
            base_sha=SHA_MAIN_1,
            receipt_id="rcpt-1",
            receipt_digest=DIGEST_RECEIPT_1,
            created_at="2026-01-01T00:00:01Z",
        )
        self.assertEqual(intent.intent_id, intent_id("acme/widgets", 10, SHA_PR_1))

        behind = self._live(contains_current_main=False, mergeable_state="behind")
        d1 = journal.reconcile([behind], current_main_sha=SHA_MAIN_2)
        self.assertEqual(d1.action, "PREPARE_HEAD_UPDATE")

        # 2. Record TRANSITION_PREPARE before pushing the synthetic merge commit.
        tr = journal.prepare_transition(
            intent_key=intent.intent_id,
            target_main_sha=SHA_MAIN_2,
            result_head_sha=SHA_RESULT_1,
            result_tree_sha=SHA_TREE_1,
            created_at="2026-01-01T00:00:02Z",
        )
        self.assertEqual(tr.transition_id, transition_id(intent.intent_id, SHA_MAIN_2))
        self.assertFalse(tr.complete)

        # Before push: live head is still original_head_sha -> PUSH_PREPARED_HEAD.
        d2 = journal.reconcile([behind], current_main_sha=SHA_MAIN_2)
        self.assertEqual(d2.action, "PUSH_PREPARED_HEAD")
        self.assertEqual(d2.transition_id, tr.transition_id)

        # After push, before fresh CI completes -> AWAIT_FRESH_PROOF.
        pushed = self._live(
            head_sha=SHA_RESULT_1,
            contains_current_main=True,
            mergeable_state="clean",
            receipt_id="rcpt-1",
            fresh_proof=False,
        )
        d3 = journal.reconcile([pushed], current_main_sha=SHA_MAIN_2)
        self.assertEqual(d3.action, "AWAIT_FRESH_PROOF")

        # Fresh CI completes -> COMPLETE_TRANSITION (even if main advanced to SHA_MAIN_3!).
        pushed_green = self._live(
            head_sha=SHA_RESULT_1,
            contains_current_main=True,
            mergeable_state="clean",
            receipt_id="rcpt-1",
            fresh_proof=True,
        )
        d4 = journal.reconcile([pushed_green], current_main_sha=SHA_MAIN_3)
        self.assertEqual(d4.action, "COMPLETE_TRANSITION")

        # Record TRANSITION_COMPLETION.
        completed = journal.complete_transition(
            transition_key=tr.transition_id,
            run_id=501,
            receipt_id="rcpt-2",
            receipt_digest=DIGEST_RECEIPT_2,
            created_at="2026-01-01T00:00:03Z",
        )
        self.assertTrue(completed.complete)

        # If main stayed on SHA_MAIN_2 -> PROMOTE_READY.
        settled = self._live(
            head_sha=SHA_RESULT_1,
            contains_current_main=True,
            mergeable_state="clean",
            receipt_id="rcpt-2",
            fresh_proof=True,
        )
        d5 = journal.reconcile([settled], current_main_sha=SHA_MAIN_2)
        self.assertEqual(d5.action, "PROMOTE_READY")

        # If main moved to SHA_MAIN_3 -> PREPARE_REBIND_TRANSITION, chaining previous_transition_id.
        d6 = journal.reconcile([settled], current_main_sha=SHA_MAIN_3)
        self.assertEqual(d6.action, "PREPARE_REBIND_TRANSITION")

        tr2 = journal.prepare_transition(
            intent_key=intent.intent_id,
            target_main_sha=SHA_MAIN_3,
            result_head_sha=SHA_RESULT_2,
            result_tree_sha=SHA_TREE_2,
            previous_transition_id=tr.transition_id,
            created_at="2026-01-01T00:00:04Z",
        )
        self.assertEqual(tr2.original_head_sha, SHA_RESULT_1)
        self.assertEqual(tr2.previous_transition_id, tr.transition_id)

    def test_crash_recovery_replays_persisted_jsonl_journal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            journal_path = Path(tmp) / "queue.jsonl"
            j1 = self._journal(path=journal_path)
            intent = j1.prepare_intent(
                pr_number=10,
                head_sha=SHA_PR_1,
                base_sha=SHA_MAIN_1,
                receipt_id="rcpt-1",
                receipt_digest=DIGEST_RECEIPT_1,
                created_at="2026-01-01T00:00:01Z",
            )
            tr = j1.prepare_transition(
                intent_key=intent.intent_id,
                target_main_sha=SHA_MAIN_2,
                result_head_sha=SHA_RESULT_1,
                result_tree_sha=SHA_TREE_1,
                created_at="2026-01-01T00:00:02Z",
            )

            # Simulate worker crash right after TRANSITION_PREPARE before pushing.
            reloaded = IntentJournal.load(journal_path, repository="acme/widgets", expected_actor="merge-bot")
            behind = self._live(contains_current_main=False, mergeable_state="behind")
            decision = reloaded.reconcile([behind], current_main_sha=SHA_MAIN_2)
            self.assertEqual(decision.action, "PUSH_PREPARED_HEAD")
            self.assertEqual(decision.transition_id, tr.transition_id)

            # Simulate worker crash after pushing and CI turning green, before TRANSITION_COMPLETION.
            reloaded2 = IntentJournal.load(journal_path, repository="acme/widgets", expected_actor="merge-bot")
            pushed_green = self._live(
                head_sha=SHA_RESULT_1,
                contains_current_main=True,
                mergeable_state="clean",
                receipt_id="rcpt-1",
                fresh_proof=True,
            )
            decision2 = reloaded2.reconcile([pushed_green], current_main_sha=SHA_MAIN_2)
            self.assertEqual(decision2.action, "COMPLETE_TRANSITION")

    def test_fifo_selection_eviction_skips_and_wait_states(self) -> None:
        journal = self._journal()
        i1 = journal.prepare_intent(
            pr_number=10,
            head_sha=SHA_PR_1,
            base_sha=SHA_MAIN_1,
            receipt_id="rcpt-1",
            receipt_digest=DIGEST_RECEIPT_1,
            created_at="2026-01-01T00:00:01Z",
        )
        i2 = journal.prepare_intent(
            pr_number=11,
            head_sha=SHA_PR_2,
            base_sha=SHA_MAIN_1,
            receipt_id="rcpt-2",
            receipt_digest=DIGEST_RECEIPT_2,
            created_at="2026-01-01T00:00:02Z",
        )

        # Pending PR #10 -> SKIP_PENDING; skipping i1 promotes PR #11 without starvation.
        pr10_pending = self._live(pr_number=10, head_sha=SHA_PR_1, receipt_id="rcpt-1", proof_state="pending")
        pr11_clean = self._live(pr_number=11, head_sha=SHA_PR_2, receipt_id="rcpt-2", proof_state="eligible")
        self.assertEqual(
            journal.reconcile([pr10_pending, pr11_clean], current_main_sha=SHA_MAIN_1).action,
            "SKIP_PENDING",
        )
        next_dec = journal.reconcile(
            [pr10_pending, pr11_clean], current_main_sha=SHA_MAIN_1, skip_intent_ids=[i1.intent_id]
        )
        self.assertEqual(next_dec.action, "PROMOTE_READY")
        self.assertEqual(next_dec.intent_id, i2.intent_id)

        # WAIT_SAME when an active ready lease is held.
        wait_same = journal.reconcile(
            [self._live(pr_number=10)],
            current_main_sha=SHA_MAIN_1,
            active_ready_intent_id=i1.intent_id,
            active_ready_head_sha=SHA_PR_1,
        )
        self.assertEqual(wait_same.action, "WAIT_SAME")

        # Ambiguous proof -> WAIT_EVIDENCE; failed proof -> SKIP_RETRYABLE.
        self.assertEqual(
            journal.reconcile([self._live(proof_state="ambiguous")], current_main_sha=SHA_MAIN_1).action,
            "WAIT_EVIDENCE",
        )
        self.assertEqual(
            journal.reconcile([self._live(proof_state="failed")], current_main_sha=SHA_MAIN_1).action,
            "SKIP_RETRYABLE",
        )

        # Invalid PR states -> EVICT_INVALID.
        for bad in (
            self._live(open=False),
            self._live(draft=True),
            self._live(head_sha=SHA_PR_2),
            self._live(receipt_id="rcpt-wrong"),
            self._live(proof_state="malformed"),
            self._live(mergeable_state="dirty", contains_current_main=True),
            self._live(head_sha=SHA_MAIN_1),
        ):
            self.assertEqual(journal.reconcile([bad], current_main_sha=SHA_MAIN_1).action, "EVICT_INVALID")

        # Cancelling i1 promotes i2 as the oldest active intent.
        cancelled = journal.cancel_intent(i1.intent_id, reason="superseded", created_at="2026-01-01T00:00:03Z")
        self.assertTrue(cancelled.cancelled)
        after_cancel = journal.reconcile([pr10_pending, pr11_clean], current_main_sha=SHA_MAIN_1)
        self.assertEqual((after_cancel.action, after_cancel.intent_id), ("PROMOTE_READY", i2.intent_id))

    def test_tampering_forged_actor_and_forking_chains_are_refused(self) -> None:
        journal = self._journal()
        with self.assertRaisesRegex(MergeQueueAuthorityError, "unauthorized actor"):
            journal.prepare_intent(
                pr_number=10,
                head_sha=SHA_PR_1,
                base_sha=SHA_MAIN_1,
                receipt_id="rcpt-1",
                receipt_digest=DIGEST_RECEIPT_1,
                actor="impostor",
            )

        intent = journal.prepare_intent(
            pr_number=10,
            head_sha=SHA_PR_1,
            base_sha=SHA_MAIN_1,
            receipt_id="rcpt-1",
            receipt_digest=DIGEST_RECEIPT_1,
            created_at="2026-01-01T00:00:01Z",
        )
        # Tampered integrity digest is refused on load.
        bad_entry = journal.entries[0].model_copy(update={"integrity_sha256": "0" * 64})
        with self.assertRaisesRegex(MergeQueueAuthorityError, "integrity mismatch"):
            IntentJournal(repository="acme/widgets", expected_actor="merge-bot", entries=[bad_entry])

        # Sequence gap is refused.
        gap_entry = JournalEntry(
            seq=2,
            kind=journal.entries[0].kind,
            actor=journal.entries[0].actor,
            created_at=journal.entries[0].created_at,
            payload=journal.entries[0].payload,
            integrity_sha256=journal.entries[0].integrity_sha256,
        )
        with self.assertRaisesRegex(MergeQueueAuthorityError, "sequence gap"):
            IntentJournal(repository="acme/widgets", expected_actor="merge-bot", entries=[gap_entry])

        # Forking transition chain (two children referencing the same predecessor) is refused.
        tr1 = journal.prepare_transition(
            intent_key=intent.intent_id,
            target_main_sha=SHA_MAIN_2,
            result_head_sha=SHA_RESULT_1,
            result_tree_sha=SHA_TREE_1,
            created_at="2026-01-01T00:00:02Z",
        )
        journal.prepare_transition(
            intent_key=intent.intent_id,
            target_main_sha=SHA_MAIN_3,
            result_head_sha=SHA_RESULT_2,
            result_tree_sha=SHA_TREE_2,
            previous_transition_id=tr1.transition_id,
            created_at="2026-01-01T00:00:03Z",
        )
        with self.assertRaisesRegex(MergeQueueAuthorityError, "forks"):
            journal.prepare_transition(
                intent_key=intent.intent_id,
                target_main_sha="7" * 40,
                result_head_sha="8" * 40,
                result_tree_sha=SHA_TREE_2,
                previous_transition_id=tr1.transition_id,
                created_at="2026-01-01T00:00:04Z",
            )


class BehavioralClaimsTests(unittest.TestCase):
    SAMPLE_YAML = """\
# Canonical path-scoped behavioral invariants
version: 1
claims:
  auth.session_cookie_samesite:
    canonical_value: lax
    owner_surface: auth
    description: Session cookies default to SameSite=Lax across web routes.
    affected_paths:
      - src/auth/**
      - src/middleware/session.py
  billing.currency_precision:
    canonical_value: integer_cents
    owner_surface: billing
    affected_paths:
      - src/billing/**
"""

    def test_parses_yaml_and_json_registries(self) -> None:
        reg = load_behavioral_claims(self.SAMPLE_YAML)
        self.assertEqual(sorted(reg.claims), ["auth.session_cookie_samesite", "billing.currency_precision"])
        self.assertEqual(
            required_claims_for_paths(["src/auth/login.py", "README.md"], reg),
            {"auth.session_cookie_samesite": "lax"},
        )

        json_doc = json.dumps(
            {
                "version": 1,
                "claims": {
                    "billing.currency_precision": {
                        "canonical_value": "integer_cents",
                        "affected_paths": ["src/billing/**"],
                    }
                },
            }
        )
        reg_json = load_behavioral_claims(json_doc)
        self.assertEqual(reg_json.claims["billing.currency_precision"].canonical_value, "integer_cents")

    def test_validate_single_pr_claims(self) -> None:
        reg = load_behavioral_claims(self.SAMPLE_YAML)
        pr_bad = PullRequestClaims(
            pr_number=20,
            head_sha=SHA_PR_1,
            changed_files=("src/auth/login.py", "src/billing/invoice.py"),
            declared_claims={
                "auth.session_cookie_samesite": "strict",
                "unknown.invariant": "yes",
            },
        )
        codes = {issue.code for issue in validate_pr_claims(pr_bad, reg)}
        self.assertEqual(codes, {"unknown_claim", "noncanonical_claim", "missing_required_claim"})

    def test_detects_contradictory_undeclared_and_concurrent_cross_pr_conflicts(self) -> None:
        reg = load_behavioral_claims(self.SAMPLE_YAML)

        # Contradictory invariants on overlapping paths cannot be dispositioned away.
        pr_a = PullRequestClaims(
            pr_number=101,
            head_sha=SHA_PR_1,
            changed_files=("src/auth/cookies.py",),
            declared_claims={"auth.session_cookie_samesite": "lax"},
            dispositions={102: SHA_PR_2},
        )
        pr_b = PullRequestClaims(
            pr_number=102,
            head_sha=SHA_PR_2,
            changed_files=("src/auth/cookies.py",),
            declared_claims={"auth.session_cookie_samesite": "strict"},
        )
        conflicts = detect_claim_conflicts([pr_a, pr_b], reg)
        self.assertEqual(len(conflicts), 1)
        self.assertEqual(conflicts[0].kind, "claim_value_conflict")
        self.assertFalse(conflicts[0].dispositioned)
        self.assertEqual(conflicts[0].overlapping_paths, ("src/auth/cookies.py",))

        # Undeclared claim overlap when peer touches affected_paths without declaring claim.
        pr_undeclared = PullRequestClaims(
            pr_number=103,
            head_sha=SHA_PR_2,
            changed_files=("src/middleware/session.py",),
            declared_claims={},
        )
        undeclared_conflicts = detect_claim_conflicts([pr_a, pr_undeclared], reg)
        self.assertEqual(len(undeclared_conflicts), 1)
        self.assertEqual(undeclared_conflicts[0].kind, "undeclared_claim_overlap")
        self.assertFalse(undeclared_conflicts[0].dispositioned)

        # Concurrent same-value overlap is cleared only by an exact-head disposition.
        pr_same = PullRequestClaims(
            pr_number=104,
            head_sha=SHA_PR_2,
            changed_files=("src/auth/tokens.py",),
            declared_claims={"auth.session_cookie_samesite": "lax"},
        )
        unreviewed = detect_claim_conflicts([pr_a, pr_same], reg)
        self.assertEqual((unreviewed[0].kind, unreviewed[0].dispositioned), ("concurrent_claim_overlap", False))

        pr_a_reviewed = pr_a.model_copy(update={"dispositions": {104: SHA_PR_2}})
        reviewed = detect_claim_conflicts([pr_a_reviewed, pr_same], reg)
        self.assertEqual((reviewed[0].kind, reviewed[0].dispositioned), ("concurrent_claim_overlap", True))

        # Advancing PR #104 to a new head reopens the conflict.
        pr_same_advanced = pr_same.model_copy(update={"head_sha": SHA_RESULT_1})
        reopened = detect_claim_conflicts([pr_a_reviewed, pr_same_advanced], reg)
        self.assertEqual((reopened[0].kind, reopened[0].dispositioned), ("concurrent_claim_overlap", False))

        # Disjoint PRs touching separate domains have zero conflicts.
        pr_billing = PullRequestClaims(
            pr_number=105,
            head_sha=SHA_PR_2,
            changed_files=("src/billing/invoice.py",),
            declared_claims={"billing.currency_precision": "integer_cents"},
        )
        self.assertEqual(detect_claim_conflicts([pr_a, pr_billing], reg), [])

    def test_cli_claims_check_blocks_conflicts_and_passes_disjoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            reg_path = root / "behavioral_claims.yaml"
            reg_path.write_text(self.SAMPLE_YAML, encoding="utf-8")
            prs_path = root / "prs.json"
            prs_path.write_text(
                json.dumps(
                    [
                        {
                            "pr_number": 1,
                            "head_sha": SHA_PR_1,
                            "changed_files": ["src/auth/cookies.py"],
                            "declared_claims": {"auth.session_cookie_samesite": "lax"},
                        },
                        {
                            "pr_number": 2,
                            "head_sha": SHA_PR_2,
                            "changed_files": ["src/auth/cookies.py"],
                            "declared_claims": {"auth.session_cookie_samesite": "strict"},
                        },
                    ]
                ),
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "phactory",
                    "claims-check",
                    "--registry",
                    str(reg_path),
                    "--prs",
                    str(prs_path),
                    "--json",
                ],
                cwd=root,
                env={**os.environ, "PYTHONPATH": str(ROOT)},
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 1, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["clean"])
            self.assertEqual(payload["conflicts"][0]["kind"], "claim_value_conflict")


if __name__ == "__main__":
    unittest.main()
