"""Contributor and maintainer entry points for a repository's Factory."""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from . import work
from .core import decide, parse_json
from .core import load_policy as parse_policy
from .repository import make_change, read_policy, repo_root


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str = Field(min_length=1)
    base: str
    head: str
    expected_surfaces: list[str]
    expected_rules: list[str]
    expected_unowned: list[str] = Field(default_factory=list)


class Replay(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    cases: list[Case] = Field(min_length=1)

    @field_validator("version", mode="before")
    @classmethod
    def integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Replay version must be the integer 1.")
        return value


def load_policy(root, path, base):
    return parse_policy(path.read_bytes()) if path else read_policy(root, base)


def context(root, args):
    if args.base:
        policy = load_policy(root, args.policy, args.base)
        change = make_change(root, args.base, args.head or "HEAD", args.repository_id, policy=policy)
        return policy, change, [], None, "committed"
    if args.head or args.policy or args.repository_id:
        raise ValueError("Supply --base for an explicit candidate or policy preview.")
    with work.ledger(root) as db:
        row = work.active(db)
        policy, change, observations = work.inputs(root, db, row)
        basis = "committed"
        if not change.files:
            change = work.planned_change(policy, change, json.loads(row["paths"]))
            observations, basis = [], "planned"
        return policy, change, observations, row["title"], basis


def owner_brief(policy, change, obligation):
    owners = [s for s in policy.surfaces if s.id in obligation.surfaces]
    brief = {
        "repository": change.repository, "base": change.base, "head": change.head,
        "rule_id": obligation.rule_id, "kind": obligation.kind, "stage": obligation.stage,
        "question": obligation.question, "fingerprint": obligation.fingerprint,
        "review_marker": f"Phactory-Review: {obligation.rule_id} {obligation.fingerprint}",
        "owners": [{"surface": s.id, "owner": s.owner, "expertise": s.expertise,
                    "policy_source": s.source, "owned_patterns": s.paths} for s in owners],
        "review_paths": sorted(obligation.paths),
        "evidence_files": [file.model_dump(mode="json") for file in obligation.evidence_files],
        "instructions": (
            "Inspect the specified revision. Answer the question with concrete findings and evidence. "
            "If a correction is needed, cite its location and consequence. Identify unobserved behavior. "
            "Return the review head and obligation fingerprint with the verdict."
        ),
    }
    if obligation.kind == "destination" and obligation.required_actors:
        brief["verifier"] = obligation.required_actors[0]
        brief["instructions"] = (
            "Collect the named verifier's observation at the destination. Identify the artifact or revision, "
            "what was exercised, and the result. Record the evidence with this head and fingerprint."
        )
    return brief


def replay(root, path, policy_path, repository):
    manifest = Replay.model_validate(parse_json(path.read_bytes()))
    if len({c.id for c in manifest.cases}) != len(manifest.cases):
        raise ValueError("Replay case IDs must be unique.")
    results = []
    for c in manifest.cases:
        p = load_policy(root, policy_path, c.base)
        change = make_change(root, c.base, c.head, repository, policy=p)
        decision = decide(p, change, [])
        actual = {"surfaces": sorted(decision.direct_surfaces),
                  "rules": sorted(o.rule_id for o in decision.obligations),
                  "unowned": sorted(decision.unowned_paths)}
        expected = {"surfaces": sorted(c.expected_surfaces), "rules": sorted(c.expected_rules),
                    "unowned": sorted(c.expected_unowned)}
        results.append({"id": c.id, "base": change.base, "head": change.head,
                        "policy_digest": decision.policy_digest, "changed_paths": sorted(change.files),
                        "policy_source": str(policy_path) if policy_path else c.base,
                        "expected": expected, "observed": actual, "matched": actual == expected,
                        "obligations": [o.model_dump(mode="json") for o in decision.obligations]})
    return {"matched": all(r["matched"] for r in results), "cases": results,
            "method": "explicit policy calibration" if policy_path else "historical base policy",
            "scope": "Deterministic routing only. Owner judgment requires a separate, blinded review."}


def compare_policies(root, manifest, current_policy, proposed_policy, repository):
    before = replay(root, manifest, current_policy, repository)
    after = replay(root, manifest, proposed_policy, repository)
    cases = []
    for prior, candidate in zip(before["cases"], after["cases"], strict=True):
        if (prior["base"], prior["head"]) != (candidate["base"], candidate["head"]):
            raise ValueError("A case revision moved during comparison. Pin both commits and retry.")
        old = {o["rule_id"]: o for o in prior["obligations"]}
        new = {o["rule_id"]: o for o in candidate["obligations"]}
        cases.append({
            "id": candidate["id"], "head": candidate["head"],
            "before": prior["observed"], "after": candidate["observed"],
            "old_policy": prior["policy_digest"], "proposed_policy": candidate["policy_digest"],
            "added": sorted(new.keys() - old.keys()), "removed": sorted(old.keys() - new.keys()),
            "reopened": sorted(i for i in old.keys() & new.keys() if old[i]["fingerprint"] != new[i]["fingerprint"]),
            "preserved": sorted(i for i in old.keys() & new.keys() if old[i]["fingerprint"] == new[i]["fingerprint"]),
            "expectations_before": prior["matched"], "expectations_after": candidate["matched"],
        })
    return {"cases": cases, "scope": "Preview only. No policy or existing approval was modified."}


def parser():
    cli = argparse.ArgumentParser(prog="phactory", description=__doc__)
    cmd = cli.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", type=Path, default=Path.cwd(), help="Target Git checkout")
    common.add_argument("--json", action="store_true", help="Machine-readable output")

    def sub(name, description):
        return cmd.add_parser(name, help=description, parents=[common])

    sub("discover", "Inspect tracked evidence and propose a policy without writing.")
    calibration = sub("calibrate", "Review ownership, expertise and proof rules with the maintainer.")
    calibration.add_argument("--from", dest="proposal", type=Path, help="Saved discovery or policy JSON")
    calibration.add_argument("--out", required=True, type=Path, help="New proposal file")
    sub("validate", "Check an editable policy.").add_argument("policy", type=Path)
    activate = sub("activate", "Preview the installation, then apply it explicitly.")
    activate.add_argument("--policy", required=True, type=Path)
    activate.add_argument("--apply", action="store_true")
    sub("disable", "Preview or remove generated integration files.").add_argument("--apply", action="store_true")

    for name, description in (("explain", "Explain ownership and proof for a committed change."),
                              ("brief", "Generate a revision-bound specialist brief.")):
        p = sub(name, description)
        if name == "brief":
            target = p.add_mutually_exclusive_group(required=True)
            p.add_argument("--packet", type=Path, help="Write a portable Markdown review packet to a new file")
            target.add_argument("rule", nargs="?", help="Review obligation ID")
            target.add_argument("--surface", help="Generate an implementer's assignment for this direct surface")
        p.add_argument("--base", help="Trusted base revision (omit to use active task)")
        p.add_argument("--head", help="Candidate revision (default HEAD with explicit base)")
        p.add_argument("--policy", type=Path, help="Explicit preview policy instead of approved base policy")
        p.add_argument("--repository-id", help="Explicit identity for detached calibration clones")
    simulation = sub("simulate", "Measure how a policy would route recent first-parent changes.")
    simulation.add_argument("--policy", type=Path, help="Proposed policy (default: policy committed at --ref)")
    simulation.add_argument("--ref", default="HEAD", help="Last revision in the sample")
    simulation.add_argument("--limit", type=int, default=30, help="Number of historical changes to sample")
    simulation.add_argument("--html", type=Path, help="Write an inspectable offline report to a new file")
    rp = sub("replay", "Compare historical routing with recorded expectations.")
    rp.add_argument("manifest", type=Path)
    rp.add_argument("--policy", type=Path)
    rp.add_argument("--repository-id")
    cp = sub("compare", "Preview which historical obligations a policy revision would change.")
    cp.add_argument("manifest", type=Path)
    cp.add_argument("--current", type=Path, required=True)
    cp.add_argument("--proposed", type=Path, required=True)
    cp.add_argument("--repository-id")

    claims_check = sub("claims-check", "Validate behavioral claims and detect cross-PR conflicts.")
    claims_check.add_argument("--registry", type=Path, required=True, help="Path to behavioral_claims.yaml")
    claims_check.add_argument("--prs", type=Path, required=True, help="JSON list of open PR claim snapshots")

    evidence = sub("record", "Attach a local observation to the active task.")
    evidence.add_argument("rule")
    evidence.add_argument("--actor", required=True)
    evidence.add_argument("--status", choices=["passed", "failed", "skipped"], required=True)
    evidence.add_argument("--evidence", required=True)
    evidence.add_argument("--reviewed-head", required=True, help="Full commit ID from the review brief")
    evidence.add_argument("--fingerprint", required=True, help="Material-input fingerprint from the brief")

    tasks = cmd.add_parser("work", help="Start, resume and close a local change.").add_subparsers(
        dest="action", required=True)
    start = tasks.add_parser("start", parents=[common])
    start.add_argument("outcome")
    start.add_argument("--base", required=True)
    start.add_argument("--head", default="HEAD")
    start.add_argument("--path", action="append", default=[])
    tasks.add_parser("scope", parents=[common]).add_argument("--path", action="append", required=True)
    for name in ("status", "next", "history", "close"):
        tasks.add_parser(name, parents=[common])
    tasks.add_parser("abandon", parents=[common]).add_argument("--reason", required=True)
    return cli


def run(args):
    if args.command == "validate":
        p = parse_policy(args.policy.read_bytes())
        return {"valid": True, "surfaces": len(p.surfaces), "rules": len(p.rules)}
    if args.command == "claims-check":
        from .merge_queue import PullRequestClaims, detect_claim_conflicts, load_behavioral_claims, validate_pr_claims
        registry = load_behavioral_claims(args.registry)
        raw_prs = parse_json(args.prs.read_bytes())
        if not isinstance(raw_prs, list):
            raise ValueError("PR snapshot file must contain a JSON array.")
        prs = [
            PullRequestClaims.model_validate(
                {
                    **row,
                    "changed_files": tuple(row.get("changed_files", ())),
                    "dispositions": {int(k): v for k, v in (row.get("dispositions") or {}).items()},
                }
            )
            for row in raw_prs
        ]
        issues = [issue.model_dump(mode="json") for pr in prs for issue in validate_pr_claims(pr, registry)]
        conflicts = [conflict.model_dump(mode="json") for conflict in detect_claim_conflicts(prs, registry)]
        blocking = len(issues) + sum(1 for c in conflicts if not c["dispositioned"])
        return {
            "clean": blocking == 0,
            "blocking_count": blocking,
            "issues": issues,
            "conflicts": conflicts,
        }
    use_archive = args.command in {"replay", "compare", "simulate"} or (args.command in {"brief", "explain"} and bool(args.base))
    root = repo_root(args.repo, allow_bare=use_archive)
    if args.command == "simulate":
        from .repository import revision
        from .simulation import simulate
        tip = revision(root, args.ref)
        policy = load_policy(root, args.policy, tip)
        report = simulate(root, policy, tip, args.limit).model_copy(update={"requested_ref": args.ref})
        if args.html:
            from .report import write_report
            write_report(report, args.html)
        return report
    if args.command == "calibrate":
        from .calibration import calibrate
        return calibrate(root, args.proposal, args.out)
    if args.command in {"discover", "activate", "disable"}:
        from .setup import configure, discover
        if args.command == "discover":
            return discover(root)
        if args.command == "disable":
            return configure(root, None, apply=args.apply, disable=True)
        return configure(root, parse_policy(args.policy.read_bytes()), apply=args.apply)
    if args.command in {"explain", "brief"}:
        policy, change, observations, outcome, basis = context(root, args)
        decision = decide(policy, change, observations)
        if args.command == "explain":
            return {"repository": change.repository, "base": change.base, "head": change.head,
                    "outcome": outcome, "scope_basis": basis,
                    "policy": str(args.policy or "trusted task or base revision"),
                    "decision": decision.model_dump(mode="json")}
        if args.packet and (args.surface or basis != "committed"):
            raise ValueError("A review packet needs a committed change and a review rule ID.")
        if args.surface:
            if args.surface not in decision.direct_surfaces:
                raise ValueError(f"{args.surface!r} has no direct assignment on this change.")
            surface = next(s for s in policy.surfaces if s.id == args.surface)
            paths = [p.path for p in decision.paths if any(o.surface == surface.id for o in p.owners)]
            obligations = [o for o in decision.obligations
                           if surface.id in o.surfaces or set(paths).intersection(o.paths)]
            return {"type": "implementation", "outcome": outcome, "scope_basis": basis,
                    "repository": change.repository, "base": change.base, "head": change.head,
                    "surface": surface.id, "owner": surface.owner, "expertise": surface.expertise,
                    "source": surface.source, "assigned_paths": paths,
                    "obligations": [o.model_dump(mode="json") for o in obligations],
                    "instructions": "Keep edits inside the assigned paths. If additional scope is needed, "
                                    "return it to the coordinator. Report tests run, findings and remaining proof."}
        ob = next((o for o in decision.obligations if o.rule_id == args.rule), None)
        if ob is None:
            raise ValueError(f"Rule {args.rule!r} has no obligation on this candidate.")
        brief = {**owner_brief(policy, change, ob), "outcome": outcome, "scope_basis": basis, "type": "review"}
        if args.packet:
            from .packet import write_packet
            if ob.kind != "review":
                raise ValueError("Select a review rule to export a reviewer packet.")
            return write_packet(root, policy, change, ob, format_review(brief), args.packet)
        return brief
    if args.command == "replay":
        return replay(root, args.manifest, args.policy, args.repository_id)
    if args.command == "compare":
        return compare_policies(root, args.manifest, args.current, args.proposed, args.repository_id)
    if args.command == "record":
        return work.record(root, args.rule, args.actor, args.status, args.evidence,
                           args.reviewed_head, args.fingerprint)
    if args.action == "start":
        return work.start(root, args.outcome, args.base, args.head, args.path)
    if args.action == "scope":
        return work.amend(root, args.path)
    if args.action == "history":
        return work.history(root)
    if args.action in ("close", "abandon"):
        return work.finish(root, getattr(args, "reason", None))
    data = work.current(root)
    if args.action == "next":
        return {k: data[k] for k in ("outcome", "state", "next", "planned_owners", "outside_plan", "decision")}
    return data


def format_review(b):
    lines = [f"# Owner brief — {b['rule_id']}", "", b["question"], "",
             f"Scope: {b['scope_basis']}", f"Outcome: {b['outcome'] or 'Review the candidate change.'}",
             f"Repository: {b['repository']}", f"Base: {b['base']}", f"Review head: {b['head']}",
             f"Fingerprint: {b['fingerprint']}", f"Stage: {b['stage']}", ""]
    if "verifier" in b:
        lines += [f"Destination verifier: {b['verifier']}", ""]
    for s in b["owners"]:
        lines += [f"## {s['owner']} ({s['surface']})", s["expertise"],
                  "Authority: " + s["policy_source"], "Owns: " + ", ".join(s["owned_patterns"]), ""]
    lines += ["## Changed paths", *b["review_paths"]]
    if b["evidence_files"]:
        lines += ["", "## Evidence files at the reviewed revision"]
        lines += [f"{file['path']} ({file['oid'] or file['state']})" for file in b["evidence_files"]]
    lines += ["", b["instructions"]]
    if b["kind"] == "review" and b["scope_basis"] == "committed":
        lines += ["", "Review binding:", b["review_marker"]]
    return "\n".join(lines)


def present(args, result):
    if args.command == "simulate":
        from .simulation import format_simulation
        if args.json:
            return result.model_dump_json(indent=2)
        location = f"\nReport: {args.html}" if args.html else ""
        return format_simulation(result) + location
    if args.json:
        return json.dumps(result, indent=2, ensure_ascii=False)
    if args.command == "brief":
        if getattr(args, "packet", None):
            return f"Review packet: {result['path']}\nSHA-256: {result['sha256']}"
        b = result
        if b["type"] == "implementation":
            lines = [f"# Assignment — {b['owner']}", "", b["outcome"] or "Implement the specified change.",
                     f"Scope: {b['scope_basis']} | Head: {b['head']}", b["expertise"],
                     "", "## Assigned files", *b["assigned_paths"], "", "## Proof obligations"]
            lines += [f"- {o['rule_id']}: {o['question']}" for o in b["obligations"]]
            return "\n".join([*lines, "", b["instructions"]])
        return format_review(b)
    if args.command == "explain":
        d = result["decision"]
        lines = [f"{result['repository']}  {result['head']}", f"Policy: {result['policy']}",
                 "Scope: " + result["scope_basis"],
                 "Direct owners: " + (", ".join(d["direct_surfaces"]) or "none"),
                 f"Merge: {d['merge_status']}    Delivery: {d['delivery_status']}"]
        impacted = sorted(set(d["affected_surfaces"]) - set(d["direct_surfaces"]))
        if impacted:
            lines.append("Other affected surfaces: " + ", ".join(impacted))
        if d["unowned_paths"]:
            lines.append("Ownership unresolved: " + ", ".join(d["unowned_paths"]))
        for o in d["obligations"]:
            lines += [f"  [{o['status']}] {o['rule_id']} ({o['kind']}, {o['stage']}): {o['question']}",
                      "    " + o["reason"]]
        if d["rejected_observations"]:
            lines.append("Excluded observations:")
        lines += [f"  {o['observation']['rule_id']}: {o['reason']} — {o['detail']}"
                  for o in d["rejected_observations"]]
        return "\n".join(lines)
    if args.command in {"work", "record"} and isinstance(result, dict):
        d = result["decision"]
        lines = [result["outcome"], f"Task: {result['state']}"]
        if result["state"] not in {"closed", "abandoned"}:
            lines.append(f"Next: {result['next']}")
        if result.get("outside_plan"):
            lines.append("Additional scope: " + ", ".join(result["outside_plan"]))
        lines.append("Direct owners: " + (", ".join(d["direct_surfaces"]) or "none"))
        if result["state"] != "planning":
            lines.append(f"Merge: {d['merge_status']}    Delivery: {d['delivery_status']}")
        lines.extend(f"  [{o['status']}] {o['rule_id']}: {o['question']}" for o in d["obligations"])
        return "\n".join(lines)
    return json.dumps(result, indent=2, ensure_ascii=False)


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        result = run(args)
        print(present(args, result))
        return 1 if (
            (args.command == "replay" and not result["matched"])
            or (args.command == "claims-check" and not result["clean"])
        ) else 0
    except (ValueError, OSError, sqlite3.Error) as exc:
        print(f"phactory: {exc}", file=sys.stderr)
        return 2
