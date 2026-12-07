# pypa/packaging portability dry run

A technical check that the Phactory CLI works unchanged on a public repository it was not built against. **Operator-run dry run.** No independent maintainer took part. Every owner in `policy.json` is a placeholder (`operator-placeholder-*`), and every review observation is an operator attestation. Nothing here is maintainer acceptance, user acceptance testing or an endorsement by pypa. With one historical PR and one control, this checks the mechanics; it is not an empirical result.

Nothing was written to GitHub. Each run makes one public clone and one fetch of `refs/pull/1232/head`. Revision 1 also ran a read-only `gh pr view 1232` to confirm PR metadata. Every target write (a policy commit, a cherry-pick, a changelog-only revision, a synthetic regression and the task ledger) stayed in a disposable local copy whose push URL is disabled. No upstream code was executed.

| File | Contents |
|---|---|
| `discovery.json` | Unedited `phactory discover --json` output at `b34d12ac`. |
| `calibrate-answers.txt` | Scripted operator answers fed to `phactory calibrate` on stdin. |
| `policy.json` | Calibrated proposal, including the supporting changelog file selected in the interview; sha256 `99198802…a9a95c3d`. |
| `replay.json` | Expected routing for both cases, recorded before any evaluation. |
| `expectations.json` | Expected outcome for each evidence step. Revision 2 recorded 2026-12-05T23:41Z, before any explain, replay or compare with this policy. Revision 1 (23:30:16Z, first run) is kept under `previous_revisions`. |
| `brief-eq-hash-consistency.md` | Generated owner brief for the triggered review. |
| `run.sh` | Reproduces everything below in a scratch directory. |

## Provenance

Source: `https://github.com/pypa/packaging.git`, the upstream repository itself, not a mirror. `main` was at `1eb66ee0a5259a2f6ffb23735bf9a6757abc1e7b` on 2026-12-02. Git checks every commit ID against its content when it fetches.

| Case | Base | Head | What it is |
|---|---|---|---|
| `pr1232-requirement-hash` | `b34d12acb28c9ad3a6b0b3cc82f03a4b0b98c8c0` | `fa40f9db8582c146c3f6c5c55babad79eac224a0` | PR #1232 head (its only commit, parent = base). The PR makes `Requirement.__hash__` consistent with `__eq__` for `foo==1.0.0` vs `foo==1.0.0.0`. It was squash-merged as `d8e08df11bfa50e987375546eda1f0ee3f27bd41` on 2026-06-15, according to `gh pr view`. It changes `CHANGELOG.rst`, `src/packaging/requirements.py` and `tests/test_requirements.py`. |
| `control-docs-only-1272` | `6115033aa6469c0d0f78e53be5cc47b1fbd4b3e7` | `1ecb191ad00037cf4d2ae9d468ef1ac594521127` | #1272. It only changes `docs/requirements.rst`, in the same topic (Requirement), with no runtime change. |

The policy was calibrated at the case base `b34d12ac`. The control is a later commit (2026-06-19) evaluated with the same policy.

CLI under test: the Phactory source checkout run as `python -m phactory` from a clean virtual environment (Python 3.11.15, pydantic 2.14.4). It was not installed editable, so no build files were written into the source tree.

| Run | Source digest (`shasum -a 256 *.py assets/*` in `phactory/`, then sha256 of that listing) | What changed |
|---|---|---|
| Revision 1 (first trial) | `15675730…2bca5116169` (method recorded at the time as "digest of `phactory/*.py` + `assets/*`") | Baseline. Findings 1-3 below were observed here. |
| Revision 2 (this README) | `00cd9ba2…7fac4e742cc`, identical before and after the run | Discover stops proposing matrix-template check names and proposes the `All pass` aggregator; rules accept `evidence_paths`; check and destination fingerprints no longer include surface owner or expertise. Text `explain` names the matched pattern and evidence file (`Judged using CHANGELOG.rst (100644 6821adfa86e4)`). |

Revision 2 ran three times while other workers were still editing the CLI. Runs 1 and 2 (run 2 cloned again inside `run.sh`) ran on earlier sources (`39a09d85…` for run 2). Run 3 ran on the final digest above. All three produced the same statuses, fingerprints, commit IDs, `discovery.json` and `policy.json`. The only differences were the wording of text `explain` and the task UUID/timestamps.

## What discover inferred, and what calibration had to supply

Discover read 132 tracked files at `b34d12ac` and wrote nothing.

| Discover proposed | Problem | Calibration |
|---|---|---|
| One surface `packaging` = `**`, owner `<unassigned>` (no CODEOWNERS) | Activation blocked. It lists the top committers as hints only, labelled "not owners". | Split into `core` (`src/**`, `tests/**`), `docs`, `tooling`, `phactory`, each with a placeholder owner. Expertise is taken from `docs/requirements.rst:51-58` (sets of Requirements compare equal) and the Python data model rule that equal objects hash equal. |
| No rule for job `test` (`${{ matrix.os }} / ${{ matrix.python_version }}`). A question instead, with `unresolved_check` (`requires: resolved check names`, `aggregated_by: ["All pass"]`). | GitHub reports one check per matrix combination, never the template. | None needed: the aggregate below covers it. |
| No rule for job `downstream` (`Downstream ${{ matrix.project }}`). Same question, `aggregated_by: []`. | Nothing aggregates it. | Left out. Requiring it would take one rule per resolved check name (pip, setuptools, build, …). |
| `ci-test-pass`, check `All pass`. Source: `test.yml:148-162 … aggregates test, musl: if: always(), and line 162 evaluates the needed jobs' results`. | None. The job has no test command, but it runs after failures and reads `needs`. | Kept as proposed. Only the responsible surface was set (`core`). |
| `ci-test-musl`. Its question notes that `All pass` also aggregates it. | Redundant with the aggregate. | Dropped. |
| `ci-docs-docs`, `ci-lint-lint`, `ci-test-property-tests`, `ci-test-pickle` | Paths copied correctly from the workflow filters (`lint.yml` `**.py` → `**/*.py`; the others have no filter → `**`). GitHub App 15368 is correct. | Kept. Each was given a responsible surface. |
| Nothing for `lint.yml` job `build` (`needs: lint`, no `if: always()`, never reads `needs`) | Correct: a job that merely depends on another is not an aggregate. | Nothing to do. |
| No delivery rule; question Q6 about `publish.yml` | Needs an answer from a human. | Added `consumer-install` (destination, delivery). |
| No review rules | By design: Phactory adds no review rule without the maintainer's decision. | Added `eq-hash-consistency` (review; triggered by the 6 modules that define `__eq__`/`__hash__`, found with `git grep`) and `changelog-entry` (check; triggered by `src/packaging/**`, judged on `evidence_paths: ["CHANGELOG.rst"]`; source `docs/development/submitting-patches.rst:9-10`). The reference runs originally added this field after calibration. The current interview accepts the same binding before saving the proposal. |

`phactory compare` (discovered vs calibrated, same cases): on #1232 it adds `changelog-entry`, `consumer-install` and `eq-hash-consistency`, removes `ci-test-musl`, reopens nothing and preserves `ci-docs-docs`, `ci-lint-lint`, `ci-test-pass`, `ci-test-pickle` and `ci-test-property-tests`. The control removes `ci-test-musl` and preserves its four checks. Moving the CI checks from the discovered `packaging` surface to `core`/`docs`/`tooling` no longer discards their evidence.

Owner-only reassignment (`core` owner → `operator-placeholder-core-successor`, nothing else changed): on #1232 only `eq-hash-consistency` reopens. The other seven obligations are preserved, including `ci-test-pass`, `ci-test-pickle`, `ci-test-property-tests` and `consumer-install`, which `core` is also responsible for. On the control, all four are preserved. A change of who judges a review stays material; a check result does not depend on who is responsible for it.

Tuning disclosed: the review rule's question and trigger modules were written knowing what #1232 fixes. This is a calibration case. It shows nothing about how the policy generalises.

## Expected vs observed (revision 2)

Expectations were recorded in `expectations.json` before any explain, replay or compare with this policy. Revision 2 was written after revision 1 had been observed, so it already expects the control's delivery to be held at merge. That is a known outcome, not a new prediction.

| Step | Expected (pre-registered) | Observed |
|---|---|---|
| Discover | No template check names; `test`/`downstream` flagged; `ci-test-pass` sourced to `test.yml:148-162` | As expected. The fresh-clone rerun was byte-identical. |
| Replay, both cases | Match `replay.json` | **Matched**, exit 0 |
| Compare discovered vs calibrated | Nothing reopened; 5 checks preserved on #1232 | As expected (see above) |
| Compare owner-only reassignment | Only `eq-hash-consistency` reopens | As expected: 1 reopened, 7 preserved; control 4 preserved |
| Explain #1232 | 8 obligations pending, nothing unowned, review triggered only by `requirements.py` | As expected. Direct owners `core`, `docs`. |
| Explain control | 4 CI checks only, delivery pending | As expected |
| `brief eq-hash-consistency` on control | Refused | `Rule 'eq-hash-consistency' has no obligation on this candidate.`, exit 2 |
| Brief fingerprint, upstream commits vs disposable task | Identical, and equal to revision 1 | Both `6dd37499…6bc0be3`, unchanged from revision 1. A review rule without evidence files keeps fingerprint scheme v1. |
| `record` with wrong fingerprint / non-owner / wrong head | Each refused, nothing written | 3× exit 2 |
| Changelog check (git grep) and operator review attestation | Both pass; merge pending | `passed`, `passed`; merge `pending` (CI checks never observed) |
| **Changelog-only revision** (commit `ad79a28` rewords the entry, keeps `:pull:\`1232\``; only `CHANGELOG.rst` changes) | `changelog-entry` reopens; the review stays valid | `changelog-entry` `pending`, excluded `fingerprint_mismatch` (`c907b726…` → `caee5b24…`). `eq-hash-consistency` stays `passed` with fingerprint `6dd37499…` unchanged. Re-checked and re-recorded `passed`. |
| Synthetic local regression (`__hash__` hashes `str(self.specifier)` again) | Both reopen; excluded changelog-entry ×2, eq-hash ×1 | As expected. `changelog-entry` also reopens because its trigger file `requirements.py` changed. |
| Owner records `failed` with the concrete finding | Merge blocked, close refused | `Merge: blocked  Delivery: blocked`. `work close` exit 2. Task abandoned with 5 observations. |
| `consumer-install` recorded `skipped` | Not a pass | Shown `[skipped]`. Delivery not ready. |

Revision 1 (first run, older CLI) matched its expectations except one miss: it predicted the control's delivery would be ready, but the engine holds delivery at the merge status (`core.py`). Routing matched there as well.

The failed finding is based on reading the source, not on running it. At the regression head, `requirements.py:148` hashes `str(self.specifier)`, while `__eq__` (`:161`) compares canonical `SpecifierSet`s. `tests/test_requirements.py:704` asserts `hash(req1) == hash(req2)` for `foo==1.0.0` / `foo==1.0.0.0`. This matches the defect the PR itself describes. The regression is local and synthetic. It is not a historical upstream commit.

## Phactory findings

| # | Observed in revision 1 | Status in revision 2 |
|---|---|---|
| 1 | Discover wrote matrix templates (`${{ matrix.os }} / …`, `Downstream ${{ matrix.project }}`) as check names, and missed the `All pass` aggregator because it has no `run:` step. `.phactory/github.json` would have pointed at checks that never appear. | **Fixed.** Discover proposes no rule for a job whose name is an expression or that has a strategy matrix (GitHub appends the matrix values to a literal name). It asks for the resolved names instead. A job that `needs` test jobs, runs with `if: always()` and reads `needs` is proposed as a concrete check. One with only part of that shape is offered as a reviewable candidate, because it fails open. Regression test: `tests/test_setup.py::Discovery::test_check_names_are_the_names_github_reports`. It fails on the earlier build (`ci-test-test`, `ci-test-downstream`) and passes now. |
| 2 | A check's fingerprint covered only its triggering paths, so a changelog-only edit could not reopen `changelog-entry`. Any ownership change also reopened every CI check. | **Fixed.** `evidence_paths: ["CHANGELOG.rst"]` binds the check to the changelog. The changelog-only revision reopened it, and the review was untouched. Check and destination fingerprints no longer include surface owner or expertise. |
| 3 | Text `explain` printed excluded evidence without the rule ID. | **Fixed.** It now prints `Excluded observations:` with `<rule>: <reason> — <detail>`. |
| 4 | The control (docs-only) still needs 4 CI checks, because `docs.yml` and `test.yml` have no path filters upstream. | Unchanged. This is faithful to upstream CI, not a Phactory defect. |
| 5 | The original calibration interview needed a separate JSON edit to bind supporting files. | At the save prompt, `files` lets the maintainer name the rule and enter its supporting paths. The example supplies the changelog through that prompt. |
| 6 | (new) `changelog-entry` still reopens when its trigger file changes (the regression step), even though it judges only `CHANGELOG.rst`. | By design: triggering files stay in the fingerprint, and evidence files are added to them. The cost is one extra re-check after a source change. |

## Reproduce

```sh
PHACTORY="python -m phactory" WORK="$(mktemp -d)" sh examples/packaging/run.sh
```

Run `run.sh` from an environment where that command resolves to the trusted CLI. It needs network access for the clone and one PR-ref fetch. Revision 2 ran three times. Each run, including one from a fresh network clone, reproduced byte-identical `discovery.json` and `policy.json`, the same fingerprints and the same local commit IDs (`d0e98fff` policy base, `70b88af3` candidate, `ad79a28` changelog revision, `4f8540a` regression). Only the task UUID and timestamps differ. Revision 1's commit IDs (`4ed8ece6`, `6ae2c947`) differ because the policy commit's content changed.

## Not tested

The project's CI checks (none observed, so they stay pending). Executing packaging's tests or code. Any GitHub adapter path, `activate` or `.phactory/github.json` binding (team policy was deliberately left alone). A blind specialist review. A real consumer install. Discover's aggregator recognition is shape-based (`needs` + `if: always()` + a step reading `needs`). It does not inspect what the step's action does. It was checked against this one public workflow and the unit fixtures, not across other repositories.
