"""Local task continuity. Hosted review never consumes this operator-owned database."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import uuid

from .core import Change, Observation, PlannedEvidence, decide, required_evidence_paths
from .repository import git, make_change, read_policy, repository_id, revision


@contextmanager
def ledger(root, *, write=False):
    folder = Path(git(root, "rev-parse", "--absolute-git-dir").decode().strip()) / "phactory"
    path = folder / "work.sqlite3"
    if not write and not path.exists():
        raise ValueError("No work has been started in this checkout.")
    if write:
        folder.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    try:
        if write:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS work (
                    id TEXT PRIMARY KEY, title TEXT NOT NULL, repository TEXT NOT NULL,
                    base TEXT NOT NULL, head_ref TEXT NOT NULL, paths TEXT NOT NULL,
                    terminal TEXT
                );
                CREATE TABLE IF NOT EXISTS task_times (
                    work_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, finished_at TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS one_active ON work ((1)) WHERE terminal IS NULL;
                CREATE TABLE IF NOT EXISTS observations (
                    id INTEGER PRIMARY KEY, work_id TEXT NOT NULL, body TEXT NOT NULL
                );
            """)
            db.execute("BEGIN IMMEDIATE")
        yield db
        db.commit()
    finally:
        db.close()


def active(db):
    row = db.execute("SELECT * FROM work WHERE terminal IS NULL").fetchone()
    if row is None:
        raise ValueError("No active task. Use 'work start' or 'work history'.")
    return row


def planned_change(policy, change, paths):
    evidence = {path: PlannedEvidence(state="planned") for path in required_evidence_paths(policy, paths)}
    return change.model_copy(update={"files": dict.fromkeys(paths, "planned"), "evidence": evidence})


def start(root, title, base, head, paths):
    if not title.strip():
        raise ValueError("A task needs an outcome.")
    base_sha, head_sha = revision(root, base), revision(root, head)
    ref = git(root, "rev-parse", "--symbolic-full-name", "--verify", "--end-of-options", head).decode().strip()
    if not ref.startswith("refs/"):
        ref = head_sha
    read_policy(root, base_sha)
    identity = repository_id(root)
    if not paths:
        paths = sorted(make_change(root, base_sha, head_sha, identity).files)
    Change(repository=identity, base=base_sha, head=head_sha, files=dict.fromkeys(paths, "planned"))
    with ledger(root, write=True) as db:
        previous = db.execute("SELECT * FROM work WHERE terminal IS NULL").fetchone()
        if previous is not None:
            if (previous["title"], previous["base"], previous["head_ref"], json.loads(previous["paths"])) == (
                title, base_sha, ref, sorted(set(paths))
            ):
                return report(root, db, previous)
            raise ValueError("This checkout already has an active task. Inspect it with 'work status'.")
        work_id = uuid.uuid4().hex
        db.execute("INSERT INTO work VALUES (?, ?, ?, ?, ?, ?, NULL)",
                   (work_id, title, identity, base_sha, ref, json.dumps(sorted(set(paths)))))
        db.execute("INSERT INTO task_times(work_id,started_at) VALUES (?,?)",
                   (work_id, datetime.now(timezone.utc).isoformat()))
        return report(root, db, active(db))


def inputs(root, db, row):
    policy = read_policy(root, row["base"])
    change = make_change(root, row["base"], row["head_ref"], row["repository"], policy=policy)
    observations = observations_for(db, row["id"])
    # The ledger is ordered. A new attestation by the same actor on the same
    # material replaces that actor's verdict while retaining both audit records.
    latest = {(o.rule_id, o.fingerprint, o.actor): o for o in observations}
    return policy, change, list(latest.values())


def observations_for(db, work_id):
    return [Observation.model_validate_json(r[0]) for r in db.execute(
        "SELECT body FROM observations WHERE work_id=? ORDER BY id", (work_id,)
    )]


def report(root, db, row):
    policy, change, observations = inputs(root, db, row)
    decision = decide(policy, change, observations)
    planned = json.loads(row["paths"])
    plan = planned_change(policy, change, planned)
    planned_decision = decide(policy, plan, [])
    active_decision = decision if change.files else planned_decision
    next_action = "Inspect the change and record the promised outcome."
    if active_decision.unowned_paths:
        next_action = "Resolve ownership of " + ", ".join(active_decision.unowned_paths)
    elif not change.files:
        next_action = ("Implement the planned change with the listed owners." if planned
                       else "Declare intended paths with 'work scope --path PATH' before assigning work.")
    elif set(change.files) - set(planned):
        next_action = "Review the additional paths and declare the intended expansion with 'work scope'."
    elif active_decision.merge_status != "ready":
        next_action = "Resolve the outstanding merge obligations shown below."
    elif active_decision.delivery_status != "ready":
        next_action = "Collect the outstanding destination evidence."
    else:
        next_action = "The local decision is ready. Close the task if its declared outcome is met."
    return {
        "id": row["id"], "outcome": row["title"], "repository": row["repository"],
        "base": row["base"], "head": change.head, "planned_paths": planned,
        "planned_owners": planned_decision.direct_surfaces,
        "changed_paths": sorted(change.files), "outside_plan": sorted(set(change.files) - set(planned)),
        "state": "review" if change.files else "planning",
        "next": next_action, "decision": active_decision.model_dump(mode="json"),
        "observations": [o.model_dump(mode="json") for o in observations_for(db, row["id"])],
    }


def current(root):
    with ledger(root) as db:
        return report(root, db, active(db))


def amend(root, paths):
    with ledger(root, write=True) as db:
        row = active(db)
        changed = sorted(set(json.loads(row["paths"])) | set(paths))
        Change(repository=row["repository"], base=row["base"], head=revision(root, row["head_ref"]),
               files=dict.fromkeys(changed, "planned"))
        db.execute("UPDATE work SET paths=? WHERE id=?", (json.dumps(changed), row["id"]))
        return report(root, db, active(db))


def record(root, rule, actor, status, evidence, reviewed_head, fingerprint):
    with ledger(root, write=True) as db:
        row = active(db)
        policy, change, previous = inputs(root, db, row)
        if not change.files or reviewed_head != change.head:
            raise ValueError("Supply the exact reviewed head of the current committed change.")
        decision = decide(policy, change, previous)
        target = next((o for o in decision.obligations if o.rule_id == rule), None)
        if target is None or target.fingerprint != fingerprint:
            raise ValueError("The review no longer matches this obligation. Generate a fresh brief.")
        if target.required_actors and actor not in target.required_actors:
            if target.kind == "review":
                raise ValueError("Review actor must be a named owner for this obligation.")
            raise ValueError(f"{target.kind.capitalize()} actor must be the named verifier "
                             f"{', '.join(target.required_actors)} for this obligation.")
        obs = Observation(rule_id=rule, actor=actor, status=status, evidence=evidence,
                          head=reviewed_head, fingerprint=fingerprint)
        decide(policy, change, [*previous, obs])
        db.execute("INSERT INTO observations(work_id,body) VALUES (?,?)", (row["id"], obs.model_dump_json()))
        return report(root, db, row)


def finish(root, reason=None):
    with ledger(root, write=True) as db:
        row = active(db)
        snapshot = report(root, db, row)
        if reason is None:
            d = snapshot["decision"]
            if (not snapshot["changed_paths"] or snapshot["outside_plan"] or
                    d["merge_status"] != "ready" or d["delivery_status"] != "ready"):
                raise ValueError("Task is incomplete. " + snapshot["next"])
            snapshot["state"] = "closed"
        else:
            if not reason.strip():
                raise ValueError("Supply a reason for abandoning this task.")
            snapshot.update(state="abandoned", reason=reason)
        db.execute("UPDATE work SET terminal=? WHERE id=?", (json.dumps(snapshot), row["id"]))
        db.execute("UPDATE task_times SET finished_at=? WHERE work_id=?",
                   (datetime.now(timezone.utc).isoformat(), row["id"]))
        return snapshot


def history(root):
    with ledger(root) as db:
        rows = db.execute("""
            SELECT w.id, w.title, w.terminal, t.started_at, t.finished_at,
                   (SELECT count(*) FROM observations o WHERE o.work_id=w.id) AS observations
            FROM work w LEFT JOIN task_times t ON w.id=t.work_id ORDER BY w.rowid DESC
        """)
        return [{"id": r["id"], "outcome": r["title"],
                 "state": json.loads(r["terminal"])["state"] if r["terminal"] else "active",
                 "started_at": r["started_at"], "finished_at": r["finished_at"],
                 "recorded_observations": r["observations"]} for r in rows]
