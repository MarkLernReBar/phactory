# Phactory build plan

Planning recommendation for [the PRD](PRD.md), informed by multi-surface Factory operation and architecture review. The PRD sets the product requirements. The interfaces and milestones here are proposed implementation choices.

Development and validation stay self-contained using agent runs, disposable checkouts and public repository portability dry runs.

## First milestone

Give a maintainer one change and answer three questions through the working product: who owns it, what specifically needs that owner’s judgment, and what evidence supports the decision? Build local impact analysis, one generated specialist brief and a replay of a real review together. If the system selects the right owner and the owner misses the issue, record a routing success and a review miss. The specialist demonstration still needs to pass.

Use a synthetic multi-surface repository as the first reference. Exercise four representative change classes: a bounded UI change requiring interaction review and staging proof, a cross-surface change spanning runtime orchestration and knowledge-store owners, a contained fixture/seed change needing focused tests without runtime owner review, and a bookkeeping-only control verifying that Factory metadata alone cannot force an unrelated product owner into review. These are development cases whose routing outcomes are known in advance.

Complement those synthetic checks with an independent public repository portability dry run ([`examples/packaging/README.md`](examples/packaging/README.md)) against pinned commits in `pypa/packaging`.

## What to implement first

1. **Define the records.** Start with Python and Pydantic for Surface, Change, Obligation, Observation and Decision. A surface names its responsibilities, decisions and protected behavior. Each review obligation names a deciding party, a question, what material the reviewer may see, and what would satisfy it. Begin with a small hand-authored policy so we can see what discovery will eventually have to produce.
2. **Make the decision repeatable.** Build a local `phactory explain` command. Given an approved policy, a base revision, a candidate revision and available observations, it should report direct owners, other affected parties, required checks and the reason for each. Pending, skipped and failed proof must remain distinguishable. Use this same decision function in historical replay and CI.
3. **Run one owner through an existing agent environment.** Generate the owner’s brief from approved expertise and bind it to the checkout and review question. On a cross-surface candidate, use a neutral question about effects on downstream reads. Withhold the original review, its findings and subsequent corrections. Look for an independently evidenced finding about visibility or read behavior. A maintainer should be able to act on the finding from its cited code and explanation. Keep the original author’s account separate from the reviewer’s evidence.
4. **Demonstrate it from a clean checkout.** Run the local explanation and replay. Show the expected and observed owner, triggered obligation, review finding, decision and evidence for each case. A second operator should be able to rerun the deterministic portion and inspect a specialist verdict. Do not score a coincidentally matching phrase as a caught defect.

## Decisions that keep the design coherent

| Decision | Consequence |
|---|---|
| Maintainers own a versioned policy in their repository. Discovery proposes changes. | Contributors can inspect an activation or policy revision in an ordinary PR. Evaluate a candidate against trusted policy. Preview its proposed rules separately so a change cannot approve itself. |
| Software derives obligations. Owners judge the questions that require expertise. | An owner may approve, request a correction, or identify a human decision. Its response supplies evidence. Technical approval has no effect on repository, deployment or data-access permissions. |
| A review names the exact revision and the material it assessed. | New CI decisions bind to the current candidate. If an unrelated commit leaves a reviewed obligation, its applicable policy and all relevant inputs identical, carry the earlier observation forward with its original provenance. Changed or uncertain inputs reopen the affected obligation. This reconciles freshness with R7’s requirement to preserve unaffected approvals. |
| Start with a local tool, one agent host and the pilot’s GitHub contribution path. | Record sufficient decision and task state to resume interrupted work. Prove resumption before introducing a hosted controller or independent database. Show a concise next action in the contributor’s existing interface. |
| Merge readiness and delivery completion have separate evidence. | A passing PR can still owe a package-install check, staging interaction or persisted result. The pilot maintainer defines the destination and who may operate it. |

## Delivery sequence

| Milestone | Demonstration and exit condition | PRD |
|---|---|---|
| 1. Explain and review | The reference cases above traverse the local entry point. A generated owner supplies a useful, evidenced finding or requests a concrete correction on the cross-surface case. A contained case avoids unnecessary review. | R2, R3, R5, R7 in reference form |
| 2. Exercise Factory setup in an internal checkout | Read approved repository sources, propose owners and checks with provenance, show gaps and data destinations, and let the maintainer correct at least one rule. Preview the generated coordinator, owner briefs and checks before activation. | R1, R2, R6 |
| 3. Deliver a real change in advisory mode | A contributor requests an outcome. The coordinator briefs owners, tracks findings, resumes after interruption and re-evaluates expanded scope. GitHub independently explains the actual diff. Local and hosted decisions agree on identical inputs. | R3–R7 |
| 4. Demonstrate the delivery boundary and recovery | Show an eligible PR still awaiting its promised destination proof, then record that outcome. Preview and revert a rule change. Disable the Factory and verify ordinary contribution still works. | R8, R9 |
| 5. Internal end-to-end acceptance | Exercise a valid change and a known failure. Retain the revisions, decisions, evidence, rule revision and observed destination result. Attribute measured effort to the internal run. | R1–R9 under internal operation |

## Historical replay and independent proof

Freeze each historical case at the point being assessed. Supply the base tree, information available by that point and the candidate diff as it stood then. Record the maintainer’s expectations separately before replay. Later reviews, fixes and incident reports may score the result but must stay out of discovery and reviewer context. A rule introduced after the incident can demonstrate that the current system would prevent recurrence. It cannot establish that the historical team would have discovered the defect unaided.

Calibrate on the named reference cases. Evaluate generalization using held-out changes or prospective work in a clean checkout, including a known failure, a cross-boundary change and a case of needless review. If a held-out case informs a policy edit, move it into calibration and use a fresh evaluation case. Preserve a previously accepted observation across a demonstrably unrelated change and invalidate it for a material change.

## Local 0.2 acceptance

The first blind review recovered the touch-target finding but missed the hover transition. The specialist had a summary of the motion guidance and never received the design guide that stated the rule. Version 0.2 gives the reviewer a portable packet assembled from the scoped diff and the files the maintainer says the decision depends on. The same fingerprint governs ordinary briefs and exported packets. Replaying the old miss with the guide attached measures this specific repair. Preserve the original result and label the new run as retrospective.

The maintainer can also simulate a proposed policy before installing anything in their repository. First-parent history supplies a denominator and concrete examples for review load, gaps in ownership and rules that never fired. Actual defect detection, reviewer time and adoption still require prospective observation. These additions use the existing policy and decision engine.

## What internal trials establish

The operator-run trial on PyPA’s public `packaging` repository exercises portability. Internal runs can establish routing accuracy, reproducible failures and recovery, and the evidence behind a merge or delivery decision. Adoption and coordination savings for independent teams remain unverified.

See the [operator guide](README.md) for the implementation and its verification boundaries.
