"""Replay one frozen policy over recent first-parent history.

The question this answers for a maintainer deciding whether to adopt or edit a
policy: on the changes this repository actually made recently, how often would
the policy ask a person to review, which changed paths no surface owns, which
rules never fire, and which commits explain those numbers?

Method. Starting at the resolved ``ref``, walk the first-parent chain for at
most ``limit`` commits, newest first. Each commit is one sample: the diff from
its first parent to the commit, so a merge counts once as everything it brought
into the mainline. That diff goes through the same ``make_change`` and
``decide`` the ``explain`` command uses, with the one given policy and no
observations. Nothing is checked out and no model runs.

What a result is not. Commits are sampled, not pull requests. The policy that
was in force at each commit, any approvals given, and what happened after merge
are not consulted, so the report claims no review time saved, defect caught or
historical outcome.

Boundaries are reported, not hidden. A true root commit has no parent to diff
against; a shallow-clone boundary has parents this clone does not hold. Either
is listed in ``excluded`` and is not a sample; a shallow boundary is never
called a root.
"""

from __future__ import annotations

import hashlib
import os
import unicodedata
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict

from .core import Policy, canonical_json, decide, policy_digest
from .repository import RepositoryError, git, make_change, repository_id, revision

MAX_LIMIT = 500
METHOD: Literal["phactory.simulation.v1"] = "phactory.simulation.v1"
LIMIT_REASON = (
    f"limit must be 1-{MAX_LIMIT}: each sampled commit costs several Git reads and one decision, "
    "and older history says less about how the current policy would behave."
)

_RESULT = ConfigDict(extra="forbid", strict=True, frozen=True)


class SimulatedChange(BaseModel):
    """One first-parent commit evaluated under the frozen policy."""

    model_config = _RESULT

    head: str
    base: str
    subject: str  # Untrusted commit text; use ``display`` before printing it.
    paths: list[str]
    reviews: list[str]  # Triggered rule IDs of kind "review".
    rules: list[str]  # Every triggered rule ID.
    unowned: list[str]  # Changed paths no surface owns.
    reviewers: list[str]  # Named owners those reviews require.


class Excluded(BaseModel):
    """A walked commit that has no first-parent diff in this clone."""

    model_config = _RESULT

    head: str
    reason: Literal["root", "shallow_boundary"]
    subject: str
    detail: str


class Simulation(BaseModel):
    model_config = _RESULT

    method: Literal["phactory.simulation.v1"]
    simulation_id: str
    repository: str
    requested_ref: str
    ref: str
    policy_digest: str
    limit: int
    max_limit: int
    walked: int
    sampled: int
    review_changes: int
    unowned_changes: int
    rule_hits: dict[str, int]
    owner_reviews: dict[str, int]
    unowned_paths: dict[str, int]
    changes: list[SimulatedChange]
    excluded: list[Excluded]
    history_end: Literal["limit", "root", "shallow_boundary"]
    scope: str


def _shallow_commits(root: Path) -> set[str]:
    path = Path(os.fsdecode(git(root, "rev-parse", "--git-path", "shallow").rstrip(b"\n")))
    if not path.is_absolute():
        path = root / path
    return set(path.read_text("ascii").split()) if path.exists() else set()


def _first_parent_log(root: Path, ref: str, count: int) -> list[tuple[str, list[str], str]]:
    # %P is empty for a root and for a shallow boundary; the caller tells them apart.
    raw = git(root, "log", "--first-parent", "-z", "--encoding=UTF-8", f"--max-count={count}",
              "--format=%H%x1f%P%x1f%s", ref, "--")
    rows = []
    for record in raw.split(b"\0"):
        if not record:
            continue
        sha, parents, subject = record.split(b"\x1f", 2)
        rows.append((sha.decode("ascii"), parents.decode("ascii").split(),
                     subject.decode("utf-8", errors="replace")))
    return rows


def simulate(root: Path, policy: Policy, ref: str, limit: int) -> Simulation:
    """Apply ``policy`` to the ``limit`` newest first-parent commits ending at ``ref``."""
    if not isinstance(policy, Policy):
        raise TypeError(f"policy must be a Policy, got {type(policy).__name__}")
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise ValueError(LIMIT_REASON)
    head = revision(root, ref)
    repository = repository_id(root)
    digest = policy_digest(policy)
    shallow = _shallow_commits(root)
    log = _first_parent_log(root, head, limit + 1)
    walked, more = log[:limit], len(log) > limit

    changes: list[SimulatedChange] = []
    excluded: list[Excluded] = []
    for sha, parents, subject in walked:
        if sha in shallow:
            excluded.append(Excluded(
                head=sha, reason="shallow_boundary", subject=subject,
                detail="This clone does not hold its parents; fetch more history to sample it."))
            continue
        if not parents:
            excluded.append(Excluded(
                head=sha, reason="root", subject=subject,
                detail="Repository root commit: there is no parent to diff against."))
            continue
        try:
            change = make_change(root, parents[0], sha, repository, policy=policy)
            decision = decide(policy, change, [])
        except ValueError as exc:
            raise RepositoryError(f"Commit {sha[:12]} could not be evaluated: {exc}") from exc
        reviews = [o for o in decision.obligations if o.kind == "review"]
        changes.append(SimulatedChange(
            head=sha, base=change.base, subject=subject, paths=sorted(change.files),
            reviews=sorted(o.rule_id for o in reviews),
            rules=sorted(o.rule_id for o in decision.obligations),
            unowned=list(decision.unowned_paths),
            reviewers=sorted({actor for o in reviews for actor in o.required_actors}),
        ))

    # Each count is "distinct changes", so overlapping rules or co-owned paths
    # never count one change twice.
    rule_hits = {r.id: sum(r.id in c.rules for c in changes) for r in policy.rules}
    owners = {s.owner for s in policy.surfaces}
    owner_reviews = {o: sum(o in c.reviewers for c in changes) for o in sorted(owners)}
    unowned_paths: dict[str, int] = {}
    for c in changes:
        for p in c.unowned:
            unowned_paths[p] = unowned_paths.get(p, 0) + 1

    history_end: Literal["limit", "root", "shallow_boundary"]
    if more:
        history_end = "limit"
    elif walked and walked[-1][0] in shallow:
        history_end = "shallow_boundary"
    else:
        history_end = "root"
    identity = {"method": METHOD, "repository": repository, "ref": head, "policy": digest, "limit": limit,
                "sample": [[c.base, c.head] for c in changes], "end": history_end}
    return Simulation(
        method=METHOD,
        simulation_id=hashlib.sha256(canonical_json(identity).encode("utf-8")).hexdigest(),
        repository=repository, requested_ref=ref, ref=head, policy_digest=digest,
        limit=limit, max_limit=MAX_LIMIT, walked=len(walked), sampled=len(changes),
        review_changes=sum(bool(c.reviews) for c in changes),
        unowned_changes=sum(bool(c.unowned) for c in changes),
        rule_hits=dict(sorted(rule_hits.items())), owner_reviews=owner_reviews,
        unowned_paths=dict(sorted(unowned_paths.items(), key=lambda kv: (-kv[1], kv[0]))),
        changes=changes, excluded=excluded, history_end=history_end,
        scope=("Sampled first-parent commits under one frozen policy, without observations. "
               "Not pull requests; the policy in force at the time, approvals, review time and "
               "post-merge outcomes were not consulted."),
    )


def display(text: str, width: int = 100) -> str:
    """Make untrusted Git text safe for a terminal: escape controls and format characters."""
    out = []
    for ch in text:
        if unicodedata.category(ch) in {"Cc", "Cf", "Zl", "Zp"}:
            out.append(f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    safe = "".join(out)
    return safe if len(safe) <= width else safe[: width - 1] + "…"


def _share(count: int, total: int) -> str:
    return f"{count} of {total}" + (f" ({count * 100 // total}%)" if total else "")


def format_simulation(report: Simulation) -> str:
    n = report.sampled
    lines = [
        (f"Policy simulation: {display(report.repository)} at {report.ref[:12]} "
         f"(requested {display(report.requested_ref, 60)})"),
        f"Policy {report.policy_digest[:12]}, applied unchanged to every sampled commit.",
        f"Sampled {n} first-parent commit diffs out of {report.walked} walked (limit {report.limit}).",
    ]
    ends = {"limit": "older history exists beyond the limit",
            "root": "reached the repository root",
            "shallow_boundary": "reached a shallow-clone boundary; older history is not in this clone"}
    lines.append("History: " + ends[report.history_end] + ".")
    for e in report.excluded:
        label = "root commit" if e.reason == "root" else "shallow boundary"
        lines.append(f"Excluded {label} {e.head[:12]} {display(e.subject, 60)}: {e.detail}")
    lines += ["", f"Human review: {_share(report.review_changes, n)} changes",
              f"Ownership unresolved: {_share(report.unowned_changes, n)} changes"]
    if report.unowned_paths:
        top = list(report.unowned_paths.items())[:10]
        lines += [f"  {display(p)} ({c})" for p, c in top]
        if len(report.unowned_paths) > len(top):
            lines.append(f"  … {len(report.unowned_paths) - len(top)} more paths")
    lines += ["", "Reviewer load (distinct changes):"]
    lines += [f"  {display(o, 60)}: {c}" for o, c in report.owner_reviews.items()]
    lines += ["", "Rule hits (distinct changes):"]
    lines += [f"  {r}: {c}" for r, c in report.rule_hits.items()]
    never = [r for r, c in report.rule_hits.items() if not c]
    lines.append("Never triggered: " + (", ".join(never) or "none"))
    notable = [c for c in report.changes if c.reviews or c.unowned]
    lines += ["", f"Changes that need review or lack an owner ({len(notable)}, newest first):"]
    for c in notable:
        lines.append(f"  {c.head[:12]} {display(c.subject, 72)}")
        if c.reviews:
            lines.append(f"    review: {', '.join(c.reviews)} -> {display(', '.join(c.reviewers))}")
        if c.unowned:
            lines.append(f"    unowned: {display(', '.join(c.unowned))}")
    lines += ["", report.scope]
    return "\n".join(lines)
