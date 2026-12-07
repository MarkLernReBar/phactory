# Phactory

**Product requirements · Draft for review · 5 December 2026**

## 1. Summary

Phactory helps a maintainer build a team of engineering agents that understands their repository and can take a requested change through the team’s delivery process. It learns how the product fits together, asks maintainers which decisions matter, and turns the answers into specialist roles, working agreements and checks that run where the team already works. The first release succeeds when any independent team can build and operate its own Factory without a Phactory expert running it for them.

## 2. Background

Phactory grew out of a practical coordination problem in multi-surface software repositories. The person directing frontend, backend and agent-runtime work also had to remember which decisions crossed those boundaries. Surface owners gave that knowledge a home: in cross-surface changes, separate domain owners caught visibility and lock-ordering requirements that affected the implementation before merge. At the same time, unchecked review and proof overhead can stall ordinary changes until teams simplify the merge path. Both experiences shape this product: protect cross-boundary invariants mechanically while letting contained changes move with focused checks.

## 3. Problem and users

| User | Job they need to accomplish | What costs them time or trust today |
|---|---|---|
| Maintainer or technical lead | Teach agents how this particular product should change. | Important rules live in incidents, past reviews and people’s heads. Generic agent instructions miss them. |
| Developer or solo builder | Ask for an outcome and carry it through the normal contribution process. | The developer repeatedly briefs agents, chooses reviewers and reconciles conflicting findings. |
| Domain owner or release owner | Protect the behavior they own and decide when work can advance. | Review requests often lack a specific question. A green check rarely explains which user outcome someone actually observed. |

One person may fill all three roles. A repository with one maintainer should still benefit from separate responsibilities for implementation, review and release.

## 4. Goals and success measures

| Goal | Proposed pilot acceptance |
|---|---|
| Independent adoption | A maintainer of a materially different repository completes setup, corrects at least one inferred rule, activates the Factory and operates a real change without the Phactory team editing their configuration. |
| Faithful routing | Before activation, the maintainer selects an ordinary change, a cross-boundary change, a known historical failure and a case of unnecessary review. They record expected decisions before replay. Each case must produce the agreed owner, reason and evidence requirement after calibration. |
| Useful enforcement | Through the pilot’s normal contribution path, one valid change advances and one known violation is caught with an actionable explanation. A missing required observation cannot produce a passing outcome. |
| Proportionate cost | Record time to first accepted change, review rounds, CI minutes and incorrect blocks across all pilot attempts, including abandoned ones. Compare ordinary changes with the team’s pre-pilot examples. Agree a tolerable overhead with the pilot team before enforcing the checks. |

These are launch criteria and measurements. Speed, cost savings and defect reduction require pilot results.

## 5. Product experience

**Build my Factory.** The maintainer selects a repository. Phactory proposes a map of product areas, owners, dependencies, critical user journeys, existing checks and delivery destinations. Each proposal shows where it came from. Questions concentrate on gaps a repository cannot settle, such as who may approve a public behavior change or what would make an apparently successful release unusable. The maintainer can merge or split roles, correct a rule, or leave an uncertainty visible.

**Try it on work we know.** The maintainer selects past changes and sees who the proposed Factory would involve, what it would check and what it would miss. They can change an answer and compare the new result. Setup ends with an inspectable proposal showing what will be installed, where it will act and which decisions remain human. The maintainer chooses when to activate it.

**Give it an outcome.** A contributor asks the coordinator for a change. The coordinator shows the intended result, the owners involved and the next action. When several requests compete, it respects the team’s priorities, unfinished work and dependencies. It briefs the relevant owners, coordinates implementation and review, and brings back concrete findings. If work reaches a new boundary, the contributor sees what changed, which additional owner or check is needed and which earlier work is still valid.

**Decide whether it is done.** In the existing review surface, the contributor and release owner can see what passed, failed, was skipped or still requires a decision. A library maintainer might require a clean consumer to install the built package. A service team might require an authorized user to complete a workflow and read back the saved result. After an escaped defect or a wasteful review, the maintainer can revise the Factory and replay the case that motivated the change.

## 6. Release requirements and acceptance

| ID | Capability | A user can verify it when… |
|---|---|---|
| R1 | Discover and calibrate | Every proposed blocking rule has a source or explicit maintainer decision. Conflicting ownership and missing evidence are visible and editable before activation. |
| R2 | Generate a usable Factory | Approval produces a coordinator, repository-specific owner briefs and checks usable in the first supported agent environment and the repository’s normal review process. The briefs include local expertise, boundaries and relevant checks. The maintainer can inspect the same ownership decision in both places. |
| R3 | Route by responsibility and impact | A change identifies the direct implementer, affected reviewers and downstream checks, with a reason for each. The maintainer can express one product rule spanning different files or teams. |
| R4 | Coordinate real work | Each assignment includes the outcome, permitted scope, applicable rules and expected proof. A reviewer can request a concrete correction. Interrupted work resumes with its decisions intact, and an absent reviewer remains visibly pending. |
| R5 | Scale effort to risk | A contained change can advance with focused checks. A change touching a protected behavior receives the additional review or proof the maintainer specified. The submitted change is checked against the declared scope. |
| R6 | Preserve authority | Setup begins read-only. Activation and policy changes go through the team’s authorized review path. The maintainer can see which tools or services will receive repository content. A technical verdict grants no additional permission to publish, deploy or perform a live external action. |
| R7 | Make decisions traceable | Each passing or blocking decision identifies the change, governing rule, evidence and responsible party. A material change invalidates the affected decision. An unrelated edit preserves approvals whose basis still holds. |
| R8 | Verify the promised outcome | A change can be eligible to merge while deployment or user acceptance remains outstanding. When the team requires destination proof, completion names the observed outcome and environment. |
| R9 | Maintain and recover | A maintainer can preview a policy revision, inspect its effect on a prior case, activate or revert it, and identify work assessed under the earlier policy. Disabling Phactory leaves the team’s existing contribution process usable. |

## 7. Delivery scope and exclusions

- **First release:** one existing repository at a time, read-only discovery, maintainer calibration, historical replay, inspectable activation, one agent environment, one pull-request integration, and a complete change journey. A synthetic multi-surface workspace supplies the reference cases, and a public third-party repository (`pypa/packaging`) supplies the portability test.
- **Expansion after the pilot:** additional agent environments and code hosts, richer dependency discovery, organization-wide policy and cross-repository coordination. Each extension should preserve the meaning of a Factory decision.
- **Outside the first release:** a replacement IDE or issue tracker, a hosted deployment platform, a universal roster of agents, and automated release authority. Teams keep their existing tools and choose their own risk boundaries.

## 8. Assumptions and open decisions

| Assumption | Confidence | Decision or evidence needed |
|---|---|---|
| Start with a maintained repository that has contribution history and repeatable checks. | High | Select the independent pilot and the historical failure its maintainer most wants the Factory to catch. A first-time repository with no history is a later onboarding case. |
| Start with GitHub pull requests and one agent environment already used by the pilot. | Medium | Confirm the pilot’s environment before choosing the first integration. Equivalent owner responsibilities across environments remain a product requirement. |
| Maintainers will trust an inspectable, reversible setup enough to enable enforcement. | Medium | Observe what a maintainer edits, rejects or declines to activate, and why. |

**Release decision:** proceed beyond the pilot when its maintainer can explain why a real change advanced, why a known violation was stopped, and how to change that decision safely when the team’s needs evolve.
