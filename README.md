# Phactory

**Git-native governance, ownership policy compiler, and merge-queue verifier for AI coding agents.**
`CODEOWNERS` tells GitHub who to ping on a pull request, not what cross-module contract they must verify, whether parallel pull requests contradict each other, or whether a green CI check still applies after `main` advances. Phactory infers repository areas, calibrates maintainer ownership and compatibility rules, simulates impact across Git history into HTML, exports SHA-256 scoped review packets, verifies exact-head CI reuse and two-phase merge-queue journals, detects cross-PR behavioral-claim conflicts, separates merge obligations from post-merge delivery proofs, and checks `Phactory-Review: <rule> <fingerprint>` approvals in GitHub Checks using Python 3.11+, Pydantic v2, Git, and SQLite.

[![CI](https://github.com/MarkLernReBar/phactory/actions/workflows/ci.yml/badge.svg)](https://github.com/MarkLernReBar/phactory/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)](pyproject.toml)
[![Tests](https://img.shields.io/badge/tests-242%20passed-2ea44f)](tests)
[![Runtime](https://img.shields.io/badge/runtime-Pydantic%20v2%20%2B%20Git%20%2B%20SQLite-0f766e)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue)](LICENSE)

![phactory terminal walkthrough](assets/demo.gif)

## Why standard approaches break

| Governance gap | CODEOWNERS and static PR templates | What Phactory enforces mechanically |
| --- | --- | --- |
| Cross-surface drift | `CODEOWNERS` routes by single file path and misses multi-directory invariants spanning frontend, API, or sibling crates. | Policy rules declare multi-path triggers, multiple required owners, and exact `evidence_paths` (such as tests or `CHANGELOG.rst`). Rust discovery inspects local `[dependencies]` across crates. |
| Unscoped rubber-stamp approvals | A bare GitHub approval satisfies branch protection without naming which question or files the reviewer checked. | Every review obligation hashes its rule, question, owner expertise, matched files, and evidence blobs into a SHA-256 fingerprint. GitHub approvals must carry `Phactory-Review: <rule-id> <fingerprint>`. |
| Merge-vs-delivery conflation | Green CI checks mark a pull request done even when package installation or staging verification has not run. | `phactory.core.decide()` computes `merge_status` and `delivery_status` separately. A `destination` rule can stay pending or require a named `verifier` role after merge passes. |
| Blind policy rollouts | Maintainers turn on new review rules without knowing which commits they block, who gets paged, or which paths lack owners. | `phactory simulate` replays a proposed policy across first-parent Git history into a local HTML report showing trigger volume, reviewer load, silent rules, and unowned paths. |
| Stale review reuse after material edits | Pushing new commits either drops every approval indiscriminately or keeps stale sign-offs after material changes. | Phactory carries prior observations forward across unrelated commits and reopens only the obligations whose matched files, `evidence_paths`, question, or reviewer changed. |
| Unsafe CI reuse and merge-queue races | Reusing a green PR check after `main` moves lets policy edits or spoofed checks slip into the merge queue, and worker crashes leave partial updates behind. | `verify_exact_head_reuse()` binds check provenance to `(app_id, workflow_id, head_sha, policy_closure_digest)` plus `input_closure_digest`. `IntentJournal` records `INTENT_PREPARE`, `TRANSITION_PREPARE`, and `TRANSITION_COMPLETION` entries for crash-safe reconciliation. |
| Contradictory parallel pull requests | Two open PRs merge cleanly in Git while asserting opposite behavioral invariants on overlapping paths. | `load_behavioral_claims()` and `detect_claim_conflicts()` parse `behavioral_claims.yaml` path-scoped invariants and block contradictory or uncoordinated parallel PRs (`phactory claims-check`). |

## Verify in 60 seconds

Install Phactory in a virtual environment (requires Git 2.41+ for `--attr-source` packet export and Python 3.11+ on macOS or Linux):

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -e .
```

Run the self-contained offline demo in under a second (zero external calls), or run the full test suite:

```sh
python3 examples/demo.py
pytest -q
```

Captured output from `python3 examples/demo.py`:

```text
1. Surface inference: 3 surfaces inferred (auth, billing, docs)
2. Review packet sealed: rule=auth-session-review fingerprint=11e7fbec4295 packet_sha256=b0149a99e0e0
3. Exact-head CI reuse & journal: docs_advance=exact_head_and_closure_match, spoofed=spoofed_app_id, policy_edit=policy_closure_changed, crash_resume=PUSH_PREPARED_HEAD
4. Cross-PR behavioral claims: blocked claim_value_conflict (PR #101 claims auth.session_cookie_samesite='lax' while PR #102 claims auth.session_cookie_samesite='strict')
PASS: all 4 offline Phactory guarantees verified in 766ms.
```

You can also validate the bundled library policy and run read-only discovery and change explanation against a disposable Git repository:

```sh
phactory validate examples/library/policy.json

# Run discovery and explain on a throwaway repository
TMP_REPO="$(mktemp -d)"
git -C "$TMP_REPO" init -q -b main
git -C "$TMP_REPO" config user.name Demo
git -C "$TMP_REPO" config user.email demo@example.test
mkdir -p "$TMP_REPO/src" "$TMP_REPO/tests"
printf 'SCHEMA_VERSION = 1\n' > "$TMP_REPO/src/record.py"
printf 'def test_v1(): assert True\n' > "$TMP_REPO/tests/test_format.py"
printf '# recordlib\n' > "$TMP_REPO/README.md"
git -C "$TMP_REPO" add -A && git -C "$TMP_REPO" commit -qm "initial record format"
(cd "$TMP_REPO" && phactory discover)

printf 'SCHEMA_VERSION = 2\n' > "$TMP_REPO/src/record.py"
git -C "$TMP_REPO" add -A && git -C "$TMP_REPO" commit -qm "bump schema version"
phactory explain --repo "$TMP_REPO" --base HEAD~1 --head HEAD \
  --policy examples/library/policy.json --repository-id example/recordlib

# Run the complete unit test suite
python -m unittest discover -s tests
```

Captured output from running those commands:

```text
$ phactory validate examples/library/policy.json
{
  "valid": true,
  "surfaces": 2,
  "rules": 2
}

$ phactory explain --base HEAD~1 --head HEAD --policy examples/library/policy.json --repository-id example/recordlib
example/recordlib  e05c233b8923fa61b92ff2849b042a6d21ca9001
Policy: examples/library/policy.json
Scope: committed
Direct owners: format
Merge: pending    Delivery: pending
  [pending] compatibility (review, merge): Which previously written records are affected, and what evidence supports the compatibility conclusion?
    Triggered because src/record.py matches src/**. Judged using tests/test_format.py (100644 2fe9f9b170ff). Needs a review result from format-maintainer. No current result from format-maintainer.
  [pending] install (destination, delivery): Can a clean consumer install the built package and read a previously written record?
    Triggered because src/record.py matches src/**. Needs a destination result from a trusted source. No current result.

$ pytest -q
242 passed, 123 subtests passed
```

## Lifecycle architecture

```mermaid
flowchart LR
  D["phactory discover (read-only Git HEAD)"] --> C["phactory calibrate (maintainer interview)"]
  C --> V["phactory validate (Pydantic v2 strict schema)"]
  V --> S["phactory simulate (first-parent HTML report)"]
  S --> A["phactory activate (--apply to .phactory + CI)"]
  A --> W["phactory work / brief / --packet (SHA-256 digest)"]
  W --> M["Merge gate (Phactory-Review markers + CI check bindings)"]
  M --> DEL["Delivery proof (destination rule + optional verifier role)"]
```

Pydantic v2 validates policies, changes, observations, and decisions at every boundary (`extra="forbid"`, `strict=True`). Git supplies file identities and revision history. Local task history is persisted per Git worktree in SQLite.

## Set up a target repository

Run read-only discovery and interactive calibration inside a target Git checkout:

```sh
phactory discover --json > /tmp/phactory-discovery.json
phactory calibrate --from /tmp/phactory-discovery.json --out /tmp/proposed-policy.json
```

The interview lets maintainers edit or drop proposed `surfaces`, add missing responsibilities, and define cross-surface rules. Give each surface an accountable owner, concrete expertise, and path globs. Give each rule a reason, a review question, and provenance. The [library example](examples/library/policy.json) pairs a format review at merge time with a clean consumer install check at delivery time.

In Rust workspaces, `discover` inspects direct local path entries inside each crate's `[dependencies]` table and records the declaring manifest, provider manifest, and whether the dependency is optional. At the calibration save prompt, enter `dependency` to bind provider path changes to the consumer owner and include the declaring manifest as supporting evidence.

Validate and preview activation before writing files:

```sh
phactory validate /tmp/proposed-policy.json
phactory activate --policy /tmp/proposed-policy.json
phactory activate --policy /tmp/proposed-policy.json --apply
git status --short
```

Review and land the generated `.phactory/policy.json` and workflow files through the team's normal pull request flow. Ordinary change evaluation reads policy only from the trusted base revision so a pull request cannot weaken the rules judging itself.

## Simulate a policy on Git history

Before installing anything in a repository, simulate the proposed rules against recent first-parent commits:

```sh
phactory simulate --ref HEAD --limit 30 --policy /tmp/proposed-policy.json --html /tmp/policy-report.html
```

Open `/tmp/policy-report.html` locally to inspect which commits trigger review, how often each owner is called, which rules never fired, and which changed paths lack an owner. Each reviewer is counted once per commit even when multiple rules involve that owner.

## Work on an outcome and export review packets

Start a worktree-scoped task from a branch based on an approved policy:

```sh
phactory work start "Preserve compatibility with older records" --base main --path src/record.py
phactory work next
phactory brief --surface format
# Implement and commit the candidate in the feature branch.
phactory explain
phactory brief compatibility
```

For an external or isolated agent reviewer, export a self-contained packet and share its SHA-256 digest:

```sh
phactory brief compatibility --packet /tmp/compatibility.md
shasum -a 256 /tmp/compatibility.md
```

The packet bundles the review question, owner expertise, candidate commit ID, obligation fingerprint, scoped Git diff, and declared `evidence_paths`. Supporting files are read from the candidate revision, while the review question and authority come from the trusted base policy.

Record local review or destination observations against the exact head and fingerprint printed by the brief:

```sh
phactory record compatibility --actor format-maintainer --status passed \
  --reviewed-head "$REVIEWED_HEAD" --fingerprint "$FINGERPRINT" --evidence "$REVIEW_EVIDENCE"
phactory work status
phactory work scope --path tests/test_format.py
phactory work close
phactory work history
```

A destination rule can restrict attestation to one accountable role by setting `"verifier": "release-operator"` (configurable via `verifier` at calibration's save prompt). Changing that role reopens the destination rule's evidence. Use `phactory work abandon --reason TEXT` to preserve abandoned attempts in task history.

## Replay and compare policies

Evaluate routing deterministically across pinned revisions without opening a task:

```sh
phactory explain --base main --head feature/format-change --json
phactory brief compatibility --base main --head feature/format-change
phactory replay cases.json --repo /path/to/checkout --policy /path/to/calibrated-policy.json
phactory compare cases.json --current .phactory/policy.json --proposed /tmp/proposed-policy.json
```

`replay` exits 0 when observed surfaces, rules, and unowned paths match expectations, 1 on a mismatch, and 2 on invalid inputs. `compare` lists added, removed, reopened, and preserved obligations per case so maintainers can review the blast radius of a policy edit before landing it.

Rules can declare exact supporting files via `evidence_paths` (for example, `"evidence_paths": ["CHANGELOG.rst"]`). Editing an evidence file reopens only the obligations that judge it while keeping unrelated reviews valid.

## Merge-queue authority and cross-PR behavioral claims

`phactory.merge_queue` provides three offline controls with zero dependencies beyond Python 3.11+ and Pydantic v2:

- **Exact-head CI reuse (`verify_exact_head_reuse`, `compute_git_closure_digest`).** Binds check-run provenance strictly to `(app_id, workflow_id, head_sha, policy_closure_digest)` and `input_closure_digest`. A green check carries across a `main` advance only when policy files and transitive inputs stay unchanged; spoofed App or Workflow IDs and stale closures are refused.
- **Two-phase intent journal (`IntentJournal`).** Persists append-only, integrity-hashed `INTENT_PREPARE`, `INTENT_CANCEL`, `TRANSITION_PREPARE`, and `TRANSITION_COMPLETION` records to JSONL. Deterministic FIFO selection and `reconcile()` recover cleanly from worker crashes before push, during CI wait, or before transition completion.
- **Cross-PR behavioral-claim conflict detector (`BehavioralClaim`, `load_behavioral_claims`, `detect_claim_conflicts`).** Parses canonical `behavioral_claims.yaml` path-scoped invariants and blocks parallel PRs that declare contradictory values on overlapping paths (`claim_value_conflict`), touch governed paths without declaring the claim (`undeclared_claim_overlap`), or overlap without an exact-head peer disposition (`concurrent_claim_overlap`).

Run the claim check from the CLI:

```sh
phactory claims-check --registry behavioral_claims.yaml --prs open-prs.json --json
```

## GitHub Checks integration

Activation installs an advisory workflow by default. Configure reviewer logins, CI check bindings, and refresh triggers in `.phactory/github.json` on the base branch:

```json
{
  "version": 1,
  "mode": "advisory",
  "refresh_workflows": ["CI"],
  "reviewers": {"format-maintainer": "your-reviewer"},
  "checks": [
    {"rule_id": "legacy-record-read", "app_id": 15368, "check_name": "legacy-record-compat"}
  ]
}
```

When approving a review obligation on GitHub, include the exact `Phactory-Review: <rule-id> <fingerprint>` line from the brief or check summary. An unbound approval leaves the obligation pending. One review can carry markers for several rules, and a change request blocks every triggered rule owned by that reviewer. Missing, skipped, or cancelled CI checks never satisfy a `check` obligation.

Preview and disable generated files at any time without breaking ordinary repository contribution:

```sh
phactory disable
phactory disable --apply
```

## Portability examples and project documents

- [Public repository dry run (`pypa/packaging`)](examples/packaging/README.md)
- [Library example policy](examples/library/policy.json)
- [Independent maintainer pilot guide](examples/pilot/START-HERE.md) and [pilot record template](examples/pilot/PILOT-RECORD.md)
- [Product requirements](PRD.md)
- [Implementation build plan](BUILD-PLAN.md)

## License

MIT. See [LICENSE](LICENSE).

<!-- PORTFOLIO_STACK_START -->
## Part of the Proof-Carrying Agents stack

This repository belongs to **Layer 5. Agentic software governance, release gates, and CI security** in Mark Lerner's open-source [Proof-Carrying Agents portfolio](https://github.com/MarkLernReBar). Every repository replaces prompt guesswork with a mechanical check you can verify offline.

| Repository | Mechanical guarantee |
| --- | --- |
| **phactory** (this repo) | Git-native agent ownership compiler, SHA-256 review packets, exact-head merge-queue finalizer, and behavioral-claims conflict guard |
| [jsx-ui-contract-guard](https://github.com/MarkLernReBar/jsx-ui-contract-guard) | Zero-browser TypeScript AST CI gate banning inert React buttons, raw visual tokens, and design-system drift with downward-only ratchets |
| [deliverable-release-gate](https://github.com/MarkLernReBar/deliverable-release-gate) | Fail-closed release harness proving HTML-to-workbook metric parity, citation completeness, SHA-256 sealing, and formula-safe XLSX export |
| [arch-check](https://github.com/MarkLernReBar/arch-check) | Executable AST tier boundaries, singular-authority owner gates, claim-verified YAML docs, and silent-exception baselines |
| [proof-closure-pin](https://github.com/MarkLernReBar/proof-closure-pin) | Stdlib AST import-closure test caching and adversarial PR eval-tamper pinning |
| [pg-rls-shield](https://github.com/MarkLernReBar/pg-rls-shield) | PostgreSQL RLS SQL tripwire, 6 AST multi-DB/migration gates, tri-state Supavisor manager, and DDL auto-RLS event triggers |
| [devflow-agent-factory](https://github.com/MarkLernReBar/devflow-agent-factory) | Multi-IDE agent pack projector (Cursor, Claude, Codex, OpenCode) and YAML model router |

Explore all 6 layers and the complete 50-repository architecture map on the [MarkLernReBar profile](https://github.com/MarkLernReBar).
<!-- PORTFOLIO_STACK_END -->
