#!/usr/bin/env python3
"""Offline end-to-end demonstration for Phactory (<1s, zero external calls).

Demonstrates four mechanical guarantees on a temporary Git repository:
1. Surface inference from tracked Git objects only (`phactory.setup.discover`).
2. Review packet export with SHA-256 byte sealing (`phactory.packet.write_packet`).
3. Exact-head CI reuse verification and two-phase intent journal reconciliation
   (`phactory.merge_queue.verify_exact_head_reuse`, `IntentJournal`).
4. Cross-PR behavioral-claims conflict detection (`phactory.merge_queue.detect_claim_conflicts`).
"""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, text=True, capture_output=True
    ).stdout.strip()


def main() -> int:
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))

    from phactory.cli import format_review, owner_brief
    from phactory.core import decide, load_policy
    from phactory.merge_queue import (
        GITHUB_ACTIONS_APP_ID,
        GITHUB_ACTIONS_APP_SLUG,
        CheckProvenance,
        IntentJournal,
        LivePullRequest,
        PullRequestClaims,
        TrustedCheckAuthority,
        compute_git_closure_digest,
        detect_claim_conflicts,
        load_behavioral_claims,
        verify_exact_head_reuse,
    )
    from phactory.packet import write_packet
    from phactory.repository import make_change
    from phactory.setup import discover

    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="phactory-demo-") as tmp:
        root = Path(tmp)
        repo = root / "widgets"
        repo.mkdir()
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "config", "user.name", "Demo Maintainer")
        _git(repo, "config", "user.email", "maintainer@example.test")

        # Seed tracked repository with CODEOWNERS, policy, and two product surfaces.
        (repo / ".github").mkdir()
        (repo / ".github/CODEOWNERS").write_text(
            "/src/auth/ @auth-lead\n/src/billing/ @billing-lead\n", encoding="utf-8"
        )
        (repo / ".phactory").mkdir()
        policy_data = {
            "version": 1,
            "surfaces": [
                {
                    "id": "auth",
                    "owner": "auth-lead",
                    "paths": ["src/auth/**"],
                    "expertise": "Session cookies, token binding, and login invariants.",
                    "source": ".github/CODEOWNERS:1",
                },
                {
                    "id": "billing",
                    "owner": "billing-lead",
                    "paths": ["src/billing/**"],
                    "expertise": "Integer-cent pricing and invoice immutability.",
                    "source": ".github/CODEOWNERS:2",
                },
                {
                    "id": "docs",
                    "owner": "docs-lead",
                    "paths": ["README.md", ".github/**", ".phactory/**"],
                    "expertise": "Repository documentation and policy configuration.",
                    "source": "Maintainer setup",
                },
            ],
            "rules": [
                {
                    "id": "auth-session-review",
                    "title": "Auth session contract review",
                    "paths": ["src/auth/**"],
                    "surfaces": ["auth"],
                    "kind": "review",
                    "stage": "merge",
                    "question": "Does the cookie policy preserve SameSite=Lax across login flows?",
                    "source": "Security design decision",
                }
            ],
        }
        (repo / ".phactory/policy.json").write_text(json.dumps(policy_data, indent=2) + "\n", encoding="utf-8")
        (repo / "src/auth").mkdir(parents=True)
        (repo / "src/billing").mkdir(parents=True)
        (repo / "src/auth/cookies.py").write_text('SAMESITE = "lax"\n', encoding="utf-8")
        (repo / "src/billing/invoice.py").write_text("CURRENCY_UNIT = 'cents'\n", encoding="utf-8")
        (repo / "README.md").write_text("# Widgets\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "initial repo")
        base_sha = _git(repo, "rev-parse", "HEAD")

        # 1. Surface inference (read-only Git object inspection).
        discovered = discover(repo)
        surface_ids = [s["id"] for s in discovered["policy"]["surfaces"]]
        print(f"1. Surface inference: {len(surface_ids)} surfaces inferred ({', '.join(surface_ids)})")
        assert set(surface_ids) == {"auth", "billing", "docs"}

        # 2. Review packet SHA-256 sealing.
        _git(repo, "checkout", "-qb", "pr-101")
        (repo / "src/auth/cookies.py").write_text('SAMESITE = "lax"\nSECURE = True\n', encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "harden auth cookies")
        pr_head_sha = _git(repo, "rev-parse", "HEAD")

        policy = load_policy((repo / ".phactory/policy.json").read_bytes())
        change = make_change(repo, base_sha, pr_head_sha, repository="acme/widgets", policy=policy)
        decision = decide(policy, change, [])
        obligation = decision.obligations[0]
        brief = {**owner_brief(policy, change, obligation), "outcome": "Harden cookies", "scope_basis": "committed"}
        packet_path = root / "auth-session-review.md"
        sealed = write_packet(repo, policy, change, obligation, format_review(brief), packet_path)
        actual_sha256 = hashlib.sha256(packet_path.read_bytes()).hexdigest()
        assert actual_sha256 == sealed["sha256"]
        print(
            f"2. Review packet sealed: rule={obligation.rule_id} "
            f"fingerprint={obligation.fingerprint[:12]} packet_sha256={sealed['sha256'][:12]}"
        )

        # 3. Exact-head CI reuse verification across main advances + two-phase intent journal.
        policy_digest_pr = compute_git_closure_digest(repo, pr_head_sha, [".phactory/**"])
        input_digest_pr = compute_git_closure_digest(repo, pr_head_sha, ["src/auth/**"])
        authority = TrustedCheckAuthority(
            repository="acme/widgets",
            check_name="Auth Gate",
            app_id=GITHUB_ACTIONS_APP_ID,
            app_slug=GITHUB_ACTIONS_APP_SLUG,
            workflow_id=42001,
            workflow_path=".github/workflows/ci.yml",
            required_jobs={"unit": ("success",)},
        )
        green_check = CheckProvenance(
            repository="acme/widgets",
            check_name="Auth Gate",
            app_id=GITHUB_ACTIONS_APP_ID,
            app_slug=GITHUB_ACTIONS_APP_SLUG,
            workflow_id=42001,
            workflow_path=".github/workflows/ci.yml",
            run_id=9001,
            job_id=77001,
            head_sha=pr_head_sha,
            status="completed",
            conclusion="success",
            details_url="https://github.com/acme/widgets/actions/runs/9001/job/77001",
            policy_closure_digest=policy_digest_pr,
            input_closure_digest=input_digest_pr,
            required_jobs={"unit": "success"},
        )

        # Main advances on README.md only -> closures stay unchanged -> reuse allowed.
        _git(repo, "checkout", "-q", "main")
        (repo / "README.md").write_text("# Widgets\n\nUpdated docs.\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "docs advance on main")
        main_docs_sha = _git(repo, "rev-parse", "HEAD")

        # Synthetic merge tree on pr-101 + main_docs_sha preserves auth & policy closures.
        reuse_ok = verify_exact_head_reuse(
            green_check,
            authority,
            expected_head_sha=pr_head_sha,
            merge_head_sha=main_docs_sha,
            current_policy_closure_digest=compute_git_closure_digest(repo, main_docs_sha, [".phactory/**"]),
            current_input_closure_digest=input_digest_pr,
        )
        assert reuse_ok.reusable

        # Spoofed App ID is refused.
        spoofed = verify_exact_head_reuse(
            green_check.model_copy(update={"app_id": 99999}),
            authority,
            expected_head_sha=pr_head_sha,
            merge_head_sha=main_docs_sha,
            current_policy_closure_digest=policy_digest_pr,
            current_input_closure_digest=input_digest_pr,
        )
        assert not spoofed.reusable and spoofed.reason == "spoofed_app_id"

        # Main advances on .phactory/policy.json -> reuse refused!
        policy_data["rules"][0]["question"] = "Does the cookie policy enforce SameSite=Strict?"
        (repo / ".phactory/policy.json").write_text(json.dumps(policy_data, indent=2) + "\n", encoding="utf-8")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-qm", "tighten policy on main")
        main_policy_sha = _git(repo, "rev-parse", "HEAD")
        reuse_stale = verify_exact_head_reuse(
            green_check,
            authority,
            expected_head_sha=pr_head_sha,
            merge_head_sha=main_policy_sha,
            current_policy_closure_digest=compute_git_closure_digest(repo, main_policy_sha, [".phactory/**"]),
            current_input_closure_digest=input_digest_pr,
        )
        assert not reuse_stale.reusable and reuse_stale.reason == "policy_closure_changed"

        # Two-phase intent journal crash recovery.
        journal_file = root / "merge-queue.jsonl"
        journal = IntentJournal(repository="acme/widgets", expected_actor="merge-bot", path=journal_file)
        intent = journal.prepare_intent(
            pr_number=101,
            head_sha=pr_head_sha,
            base_sha=base_sha,
            receipt_id="rcpt-101",
            receipt_digest=sealed["sha256"],
        )
        tr = journal.prepare_transition(
            intent_key=intent.intent_id,
            target_main_sha=main_docs_sha,
            result_head_sha="d" * 40,
            result_tree_sha="e" * 40,
        )
        reloaded = IntentJournal.load(journal_file, repository="acme/widgets", expected_actor="merge-bot")
        recovered = reloaded.reconcile(
            [
                LivePullRequest(
                    pr_number=101,
                    repository="acme/widgets",
                    head_sha=pr_head_sha,
                    base_sha=base_sha,
                    mergeable_state="behind",
                    contains_current_main=False,
                    receipt_id="rcpt-101",
                )
            ],
            current_main_sha=main_docs_sha,
        )
        assert recovered.action == "PUSH_PREPARED_HEAD" and recovered.transition_id == tr.transition_id
        print(
            f"3. Exact-head CI reuse & journal: docs_advance={reuse_ok.reason}, "
            f"spoofed={spoofed.reason}, policy_edit={reuse_stale.reason}, crash_resume={recovered.action}"
        )

        # 4. Cross-PR behavioral-claims conflict detection.
        registry = load_behavioral_claims(
            "version: 1\n"
            "claims:\n"
            "  auth.session_cookie_samesite:\n"
            "    canonical_value: lax\n"
            "    owner_surface: auth\n"
            "    affected_paths:\n"
            "      - src/auth/**\n"
            "  billing.currency_precision:\n"
            "    canonical_value: integer_cents\n"
            "    owner_surface: billing\n"
            "    affected_paths:\n"
            "      - src/billing/**\n"
        )
        pr_101 = PullRequestClaims(
            pr_number=101,
            head_sha=pr_head_sha,
            changed_files=("src/auth/cookies.py",),
            declared_claims={"auth.session_cookie_samesite": "lax"},
        )
        pr_102 = PullRequestClaims(
            pr_number=102,
            head_sha="b" * 40,
            changed_files=("src/auth/cookies.py",),
            declared_claims={"auth.session_cookie_samesite": "strict"},
        )
        pr_105 = PullRequestClaims(
            pr_number=105,
            head_sha="c" * 40,
            changed_files=("src/billing/invoice.py",),
            declared_claims={"billing.currency_precision": "integer_cents"},
        )
        conflicts = detect_claim_conflicts([pr_101, pr_102, pr_105], registry)
        assert len(conflicts) == 1 and conflicts[0].kind == "claim_value_conflict"
        print(f"4. Cross-PR behavioral claims: blocked {conflicts[0].kind} ({conflicts[0].detail})")

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    print(f"PASS: all 4 offline Phactory guarantees verified in {elapsed_ms}ms.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
