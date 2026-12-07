"""Guided maintainer review of a discovery proposal before activation."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path, PurePosixPath

from pydantic import ValidationError

from .core import Policy, Rule, _ownership, parse_json, validate_evidence_path, validate_pattern
from .dependencies import DeclaredDependency


def ask(label, default=""):
    suffix = f" [{default}]" if default else ""
    print(label + suffix + ": ", end="", file=sys.stderr, flush=True)
    line = sys.stdin.readline()
    if not line:
        raise ValueError("Calibration ended before confirmation. No policy was written.")
    return line.strip() or default


def items(label, current):
    value = ask(label + " (comma-separated)", ", ".join(current))
    return [v.strip() for v in value.split(",") if v.strip()]


def keep(label, default):
    while True:
        value = ask(label + " (yes/no)", "yes" if default else "no").lower()
        if value in {"yes", "y", "no", "n"}:
            return value in {"yes", "y"}


def surface(entry):
    return {
        "id": ask("Surface ID", entry.get("id", "")),
        "owner": ask("Accountable owner", entry.get("owner", "")),
        "paths": items("Owned paths", entry.get("paths", [])),
        "expertise": ask("What must this owner know?", entry.get("expertise", "")),
        "source": ask("Where does this responsibility come from?", entry.get("source", "")),
    }


def rule(entry):
    updated = {
        "id": ask("Rule ID", entry.get("id", "")),
        "title": ask("Short title", entry.get("title", "")),
        "paths": items("Paths that could change the behavior", entry.get("paths", [])),
        "evidence_paths": entry.get("evidence_paths", []),
        "surfaces": items("Responsible surface IDs", entry.get("surfaces", [])),
        "kind": ask("Evidence kind (review/check/destination)", entry.get("kind", "review")),
        "stage": ask("Required at (merge/delivery)", entry.get("stage", "merge")),
        "question": ask("What must the owner or check establish?", entry.get("question", "")),
        "source": ask("Which decision, incident or document establishes this rule?", entry.get("source", "")),
    }
    if entry.get("verifier") is not None:
        if updated["kind"] == "destination":
            updated["verifier"] = entry["verifier"]
        else:
            print(f"Removed the destination verifier from {updated['kind']} rule {updated['id']!r}.", file=sys.stderr)
    return updated


def declared(proposal):
    records = proposal.get("dependencies", [])
    if not isinstance(records, list):
        raise ValueError("Proposal dependencies must be a list of declared dependency records.")
    parsed = []
    for index, record in enumerate(records, 1):
        try:
            dep = DeclaredDependency.model_validate(record)
        except ValidationError as error:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'record'}: {e['msg']}" for e in error.errors())
            raise ValueError(f"Proposal dependency {index} is malformed: {problems}") from None
        parsed.append(dep)
    return parsed


def describe(dep):
    note = " (optional)" if dep.optional else ""
    return f"{dep.provider_manifest} -> {dep.consumer_manifest} [dependencies].{dep.dependency_key}{note}"


def dependency_rule(dep, policy, rules):
    """Ask for one downstream review rule for a declared dependency; None skips it."""
    provider_dir = str(PurePosixPath(dep.provider_manifest).parent)
    try:
        validate_evidence_path(dep.consumer_manifest)
    except ValueError as error:
        print(f"Cannot bind the consumer manifest to a review: {error}.", file=sys.stderr)
        return None
    if provider_dir == ".":
        print(f"{dep.provider_manifest} is at the repository root. Enter the provider code paths or leave blank to skip.",
              file=sys.stderr)
        default = []
    elif any(ch in provider_dir for ch in "*?[],"):
        print("The provider directory contains pattern or list syntax. Enter explicit paths or leave blank to skip.",
              file=sys.stderr)
        default = []
    else:
        default = [provider_dir + "/**"]
    while True:
        paths = items("Provider package paths that trigger the review", default)
        if not paths:
            print("No provider paths given; dependency skipped.", file=sys.stderr)
            return None
        try:
            if "**" in paths:
                raise ValueError("'**' would review every change; name the provider package paths")
            for value in paths:
                validate_pattern(value)
            break
        except ValueError as error:
            print(f"Invalid provider paths: {error}", file=sys.stderr)
    owners = [o.surface for o in _ownership(policy, dep.consumer_manifest, "").owners]
    print(f"Reviewed owner of {dep.consumer_manifest}: " + (", ".join(owners) or "none") +
          ". Available surface IDs: " + ", ".join(s.id for s in policy.surfaces), file=sys.stderr)
    known = {s.id for s in policy.surfaces}
    while True:
        surfaces = items("Consumer surface IDs that answer the review", owners)
        if not surfaces:
            print("No consumer surface given; dependency skipped.", file=sys.stderr)
            return None
        unknown = [s for s in surfaces if s not in known]
        if not unknown:
            break
        print(f"Unknown surface(s): {', '.join(unknown)}", file=sys.stderr)
    consumer = PurePosixPath(dep.consumer_manifest).parent.name or "root"
    base = re.sub(r"[^A-Za-z0-9._-]+", "-", f"{dep.dependency_key}-for-{consumer}").strip("-._")[:120] or "dependency"
    taken = {r["id"] for r in rules}
    suggestion = base
    suffix = 2
    while suggestion in taken:
        suggestion = f"{base}-{suffix}"
        suffix += 1
    while (rule_id := ask("Rule ID", suggestion)) in taken:
        print(f"Rule {rule_id!r} already exists; choose another ID.", file=sys.stderr)
    title = ask("Short title", f"{dep.dependency_key} changes reviewed for {consumer}")
    while not (question := ask("What must the consumer owner establish about this change?")):
        print("A repository-specific review question is required.", file=sys.stderr)
    return {
        "id": rule_id, "title": title, "paths": paths, "evidence_paths": [dep.consumer_manifest],
        "surfaces": surfaces, "kind": "review", "stage": "merge", "question": question,
        "source": f"Declared dependency {describe(dep)}; downstream review chosen by the maintainer.",
    }


def calibrate(root: Path, proposal_path: Path | None, output: Path):
    if output.exists():
        raise ValueError("Use a new proposal output path. Existing files are preserved.")
    if proposal_path:
        proposal = parse_json(proposal_path.read_bytes())
    else:
        from .setup import discover
        proposal = discover(root)
    if not isinstance(proposal, dict):
        raise ValueError("Expected a discovery proposal or a policy object.")
    draft = proposal.get("policy", proposal)
    if not isinstance(draft, dict) or not isinstance(draft.get("surfaces"), list) or not isinstance(draft.get("rules"), list):
        raise ValueError("Proposal must contain surfaces and rules.")
    if not all(isinstance(item, dict) and isinstance(item.get("id"), str)
               for item in [*draft["surfaces"], *draft["rules"]]):
        raise ValueError("Proposed surfaces and rules must be records with an ID.")
    for item in [*draft["surfaces"], *draft["rules"]]:
        for key, value in item.items():
            if key in {"paths", "surfaces", "evidence_paths"}:
                if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                    raise ValueError(f"Proposed {key} must be a list of names or patterns.")
            elif key == "verifier" and value is None:
                continue
            elif not isinstance(value, str):
                raise ValueError(f"Proposed {key} must be text.")
    dependencies = declared(proposal)
    for group in ("conflicts", "unknowns", "questions"):
        for item in proposal.get(group, []):
            if isinstance(item, dict):
                message = item.get("question") or item.get("detail") or json.dumps(item, ensure_ascii=False)
                subject = item.get("subject", "")
            else:
                subject, message = "", str(item)
            print(" · ".join(str(v) for v in (group, subject, message) if v), file=sys.stderr)
    reviewed = []
    for entry in draft["surfaces"]:
        if keep(f"Include proposed surface {entry['id']}?", True):
            reviewed.append(surface(entry))
    while keep("Add a surface?", False):
        reviewed.append(surface({}))
    print("Available surface IDs: " + ", ".join(s["id"] for s in reviewed), file=sys.stderr)
    rules = []
    for entry in draft["rules"]:
        if keep(f"Include proposed rule {entry['id']}?", True):
            rules.append(rule(entry))
    while keep("Add a rule for a behavior, review or delivery outcome?", False):
        rules.append(rule({}))
    prompt = "Save this proposal for review? (yes/no/files to edit a rule's supporting files"
    if any(r["kind"] == "destination" for r in rules):
        prompt += "/verifier to assign a destination role"
    if dependencies:
        prompt += "/dependency to add an optional downstream review)"
        print(f"{len(dependencies)} declared dependencies found. None is reviewed unless you choose "
              "'dependency' at the save prompt.", file=sys.stderr)
    else:
        prompt += ")"
    chosen: dict[int, str] = {}
    while True:
        policy = Policy.model_validate({"version": 1, "surfaces": reviewed, "rules": rules})
        content = policy.model_dump_json(indent=2)
        print(content, file=sys.stderr)
        choice = ask(prompt, "no").lower()
        if choice in {"yes", "y"}:
            break
        if choice in {"no", "n"}:
            return {"saved": False}
        if choice == "dependency" and dependencies:
            for number, dep in enumerate(dependencies, 1):
                print(f"  {number}. {describe(dep)}", file=sys.stderr)
            picked = ask("Dependency number for an optional downstream review", "none")
            if picked == "none":
                continue
            if not picked.isdigit() or not 1 <= int(picked) <= len(dependencies):
                print(f"Choose a number from 1 to {len(dependencies)}, or none.", file=sys.stderr)
                continue
            index = int(picked) - 1
            if index in chosen:
                print(f"Dependency {picked} is already reviewed by rule {chosen[index]!r}.", file=sys.stderr)
                continue
            added = dependency_rule(dependencies[index], policy, rules)
            if added is None:
                continue
            try:
                Policy.model_validate({"version": 1, "surfaces": reviewed, "rules": [*rules, added]})
            except ValidationError as error:
                print(f"Rule not added: {error}", file=sys.stderr)
                continue
            rules.append(added)
            chosen[index] = added["id"]
            continue
        if choice in {"files", "verifier"}:
            rule_id = ask("Rule ID for supporting files" if choice == "files" else "Destination rule ID")
            selected = next((r for r in rules if r["id"] == rule_id), None)
            if selected is None:
                print(f"Unknown rule {rule_id!r}. Available: {', '.join(r['id'] for r in rules)}", file=sys.stderr)
                continue
            if choice == "verifier":
                if selected["kind"] != "destination":
                    print("Choose a destination rule to assign a verifier.", file=sys.stderr)
                    continue
                role = ask(f"Destination verifier role (currently {selected.get('verifier') or 'unrestricted'}, "
                           "blank clears)")
                if role:
                    try:
                        Rule.model_validate({**selected, "verifier": role})
                    except ValidationError as error:
                        print(f"Invalid verifier: {error}", file=sys.stderr)
                        continue
                    selected["verifier"] = role
                else:
                    selected.pop("verifier", None)
                continue
            value = ask("Exact supporting file paths (comma-separated, '-' clears)",
                        ", ".join(selected.get("evidence_paths", [])))
            selected["evidence_paths"] = [] if value == "-" else [p.strip() for p in value.split(",") if p.strip()]
    with output.open("x", encoding="utf-8") as handle:
        handle.write(content + "\n")
    return {"saved": True, "proposal": str(output), "surfaces": len(reviewed), "rules": len(rules),
            "next": "Preview activation with 'phactory activate --policy PATH'."}
