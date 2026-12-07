"""GitHub pull-request gate.

Runs inside the workflow that ``phactory activate`` installs. The runtime is checked out
from the default branch; the policy and ``.phactory/github.json`` come from the PR's base
revision; the candidate is only read as Git objects (its diff inventory), never checked
out, imported or executed.

Evidence comes only from GitHub records the candidate cannot author for itself:

* pull-request reviews by the GitHub login of a surface owner named in the base policy
  (the owner itself, ``@login``, or a role mapped to one login in ``.phactory/github.json``
  ``reviewers``). An approval counts only for the rules whose marker line
  ``Phactory-Review: <rule> <fingerprint>`` it carries, and only when that fingerprint is
  the rule's fingerprint at the reviewed commit under the current base policy. A change of
  question, owner, expertise or matched files therefore needs a fresh approval, while an
  unrelated commit carries the approval forward. An owner's latest change request fails
  every rule that owner answers for, marker or not. The PR author and committers cannot
  approve, and a body edited by anyone but its reviewer does not count;
* check runs from an app ID and check name a maintainer declared in the base
  ``.phactory/github.json``; the gate's own check is never evidence.

Each verdict is turned into an ``Observation`` (actor = the policy's owner role) and the
core ``decide`` produces the decision, so local ``phactory explain`` and CI agree on
identical inputs.

The result is published as one check run, ``phactory/merge``, on the exact head:
``neutral`` in advisory mode (never blocks), ``success`` / ``action_required`` /
``failure`` in enforce mode so a branch rule can require it. Only runs whose workflow
definition comes from the default branch publish: ``pull_request_target`` into the default
branch, ``workflow_run``, ``check_run`` and ``workflow_dispatch`` on the default branch.
Review events run the pull request's own copy of a workflow, so they reach the gate only
through the permissionless notice workflow (:data:`REVIEW_NOTICE_WORKFLOW`) and
``workflow_run``.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
import unicodedata
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlencode

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .core import Decision, Obligation, Observation, ObservationStatus, Policy, decide, parse_json
from .repository import RepositoryError, git, make_change, read_policy, revision

CONFIG_PATH = ".phactory/github.json"
GATE_CHECK_NAME = "phactory/merge"
GITHUB_ACTIONS_APP_ID = 15368
# A candidate that edits these defines which Actions jobs run on its own head and what they report.
WORKFLOW_PREFIXES = (".github/workflows/", ".github/actions/")
SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_REPO_ID = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_API_PATH = re.compile(r"(/[A-Za-z0-9_.-]+)+")
VERDICTS = ("APPROVED", "CHANGES_REQUESTED", "DISMISSED")
FAILED_CONCLUSIONS = {"failure", "timed_out", "action_required", "startup_failure"}
SKIPPED_CONCLUSIONS = {"skipped", "neutral"}
SUMMARY_LIMIT = 60_000  # GitHub rejects check-run summaries above 65535 characters.
# Events whose workflow definition GitHub takes from the default branch (or, for
# pull_request_target, the base branch, which must then be the default branch).
TRUSTED_EVENTS = ("pull_request_target", "workflow_run", "check_run", "workflow_dispatch")
# A GitHub user or organization login.
LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")
# ``Phactory-Review: <rule id> <fingerprint>``, the line ``phactory brief`` and the check summary print.
MARKER = re.compile(r"Phactory-Review:[ \t]*([A-Za-z0-9][A-Za-z0-9._-]{0,127})[ \t]+([0-9a-f]{64})(?![0-9a-f])")
REVIEW_NOTICE_NAME = "Phactory review notice"
GATE_WORKFLOW_NAME = "Phactory"  # ``name:`` of the installed gate; it must never trigger itself
REVIEW_NOTICE_PATH = ".github/workflows/phactory-review-notice.yml"
# Companion workflow for automatic recalculation after a review. GitHub runs review-triggered
# workflows from the pull request's merge ref, i.e. a definition the candidate can edit, so this
# one holds no token permission and reads nothing. Its completion fires ``workflow_run`` in the
# gate, whose definition GitHub always takes from the default branch.
REVIEW_NOTICE_WORKFLOW = f"""\
# Installed by `phactory activate` next to phactory.yml; remove with `phactory disable`.
# A review was submitted or dismissed. This run has no permissions and reads nothing; its
# completion starts the Phactory workflow from the default branch (`workflow_run`), which
# re-reads the PR, its reviews and its checks from GitHub before publishing `{GATE_CHECK_NAME}`.
name: {REVIEW_NOTICE_NAME}

on:
  pull_request_review:
    types: [submitted, dismissed]

permissions: {{}}

jobs:
  notice:
    runs-on: ubuntu-latest
    timeout-minutes: 2
    steps:
      - name: Hand over to the Phactory workflow on the default branch
        run: 'true'
"""
RECALCULATES_ON = (
    "new commits, reopen, ready for review, PR edit or base change (`pull_request_target`); "
    f"review submitted or dismissed (`workflow_run` after `{REVIEW_NOTICE_NAME}`); "
    "a declared check run completing (`check_run`; `workflow_run` for GitHub Actions checks when configured); "
    "manual `workflow_dispatch` with the PR number on the default branch. "
    "Every run re-reads reviews and checks from GitHub."
)


class GateError(RuntimeError):
    """A fact the gate needs could not be established. Never treated as a pass."""


class GitHubError(GateError):
    def __init__(self, status: int, path: str, message: str):
        super().__init__(f"GitHub API returned {status} for {path}: {message}")
        self.status = status


# --------------------------------------------------------------------------- configuration


class CheckBinding(BaseModel):
    """A check run that is trusted evidence for one policy rule of kind ``check``."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    rule_id: str = Field(min_length=1)
    app_id: int = Field(gt=0)
    check_name: str = Field(min_length=1, max_length=255)


class GitHubConfig(BaseModel):
    """Maintainer-owned ``.phactory/github.json``; only ever read from the base revision.

    ``reviewers`` maps a policy owner role (e.g. ``format-maintainer``) to the one GitHub
    login whose reviews answer for it. Owners that already are logins need no entry.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1]
    mode: Literal["advisory", "enforce"] = "advisory"
    checks: list[CheckBinding] = Field(default_factory=list)
    reviewers: dict[str, str] = Field(default_factory=dict)
    # Display names of GitHub Actions workflows whose completion recalculates the gate (its
    # ``workflow_run.workflows``). A completion only requests recalculation; evidence still comes
    # from ``checks`` alone. ``phactory activate`` renders them into the generated workflow.
    refresh_workflows: list[str] = Field(default_factory=list)

    @field_validator("reviewers")
    @classmethod
    def _logins(cls, value: dict[str, str]) -> dict[str, str]:
        normalized = {}
        for role, login in value.items():
            name = login.removeprefix("@")
            if not LOGIN.fullmatch(name):
                raise ValueError(f"reviewers[{role!r}] must be one GitHub login, got {login!r}")
            normalized[role] = name
        return normalized

    @field_validator("refresh_workflows")
    @classmethod
    def _literal_workflow_names(cls, value: list[str]) -> list[str]:
        seen = {REVIEW_NOTICE_NAME.casefold()}
        for name in value:
            if not name.strip() or name != name.strip():
                raise ValueError(f"refresh_workflows entry {name!r} must be a workflow name without surrounding "
                                 "whitespace")
            if any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp") for c in name):
                raise ValueError(f"refresh_workflows entry {name!r} contains a control or line-break character")
            if "${{" in name or any(c in name for c in "*?+[]\\") or name.startswith("!"):
                raise ValueError(f"refresh_workflows entry {name!r} must be a literal workflow name, not a pattern "
                                 "or expression")
            if name.casefold() == GATE_WORKFLOW_NAME.casefold():
                raise ValueError(f"refresh_workflows cannot name the gate's own workflow {GATE_WORKFLOW_NAME!r}")
            if name.casefold() in seen:
                raise ValueError(f"refresh_workflows repeats {name!r}"
                                 + (" (always included)" if name.casefold() == REVIEW_NOTICE_NAME.casefold() else ""))
            seen.add(name.casefold())
        return value

    @model_validator(mode="after")
    def _no_self_evidence_or_duplicates(self) -> GitHubConfig:
        seen: set[tuple[str, int, str]] = set()
        for binding in self.checks:
            if binding.check_name == GATE_CHECK_NAME:
                raise ValueError(f"'{GATE_CHECK_NAME}' is the gate's own check and cannot be its evidence")
            key = (binding.rule_id, binding.app_id, binding.check_name)
            if key in seen:
                raise ValueError(f"duplicate check binding {key}")
            seen.add(key)
        return self

    def bindings(self, rule_id: str) -> list[CheckBinding]:
        return [b for b in self.checks if b.rule_id == rule_id]

    def watches(self, app_id: Any, check_name: str) -> bool:
        return any(b.app_id == app_id and b.check_name == check_name for b in self.checks)

    def reviewer(self, owner: str) -> tuple[str | None, str | None]:
        """The GitHub login that answers for a policy owner, or why there is none."""
        if owner in self.reviewers:
            return self.reviewers[owner], None
        name = owner.removeprefix("@")
        if "/" in name:
            return None, (f"Owner `{owner}` is a team; reviews are verified per login. Map the role to one "
                          f"login in {CONFIG_PATH} `reviewers` or name a login in the policy.")
        if not LOGIN.fullmatch(name):
            return None, (f"Owner `{owner}` is not a GitHub login. Map it to one login in {CONFIG_PATH} "
                          "`reviewers`.")
        return name, None


DEFAULT_CONFIG = GitHubConfig(version=1)


def read_config(root: Path, rev: str) -> GitHubConfig:
    """The config at ``rev``; an absent file means advisory mode with no check bindings."""
    commit = revision(root, rev)
    if not git(root, "ls-tree", "--name-only", commit, "--", CONFIG_PATH).strip():
        return DEFAULT_CONFIG
    try:
        return GitHubConfig.model_validate(parse_json(git(root, "show", f"{commit}:{CONFIG_PATH}")))
    except ValueError as exc:  # includes ValidationError and duplicate JSON keys
        raise GateError(f"{CONFIG_PATH} at {commit[:12]} is invalid: {exc}") from exc


def validate_config(config: GitHubConfig, policy: Policy) -> None:
    rules = {rule.id: rule for rule in policy.rules}
    for binding in config.checks:
        rule = rules.get(binding.rule_id)
        if rule is None:
            raise GateError(f"{CONFIG_PATH} binds unknown rule '{binding.rule_id}'")
        if rule.kind != "check":
            raise GateError(f"{CONFIG_PATH} binds rule '{binding.rule_id}' of kind '{rule.kind}'; "
                            "only check rules take check runs")
    owners = {surface.owner for surface in policy.surfaces}
    for role in config.reviewers:
        if role not in owners:
            raise GateError(f"{CONFIG_PATH} maps reviewer role {role!r}, which no surface in the policy names")


# --------------------------------------------------------------------------- GitHub API

Transport = Callable[[str, str, dict[str, str], bytes | None], tuple[int, dict[str, str], bytes]]


def urllib_transport(method: str, url: str, headers: dict[str, str], body: bytes | None):
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, {k.lower(): v for k, v in response.headers.items()}, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, {k.lower(): v for k, v in exc.headers.items()}, exc.read()
    except urllib.error.URLError as exc:
        raise GateError(f"GitHub API unreachable: {exc.reason}") from exc


class GitHubClient:
    """Read-only client: GETs confined to one repository's API paths, plus GraphQL queries."""

    def __init__(self, repository: str, token: str, *, api_url: str = "https://api.github.com",
                 graphql_url: str | None = None, transport: Transport = urllib_transport):
        if not _REPO_ID.fullmatch(repository):
            raise GateError(f"Not a GitHub repository identity: {repository!r}")
        if not token:
            raise GateError("GITHUB_TOKEN is not set")
        self.repository = repository
        api_url = api_url.rstrip("/")
        self._base = f"{api_url}/repos/{repository}"
        # github.com serves GraphQL at /graphql; GitHub Enterprise Server at /api/graphql.
        self._graphql = graphql_url or (api_url[:-len("/v3")] + "/graphql" if api_url.endswith("/api/v3")
                                        else api_url + "/graphql")
        self._token = token
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "phactory-gate",
        }

    def query(self, query: str, variables: dict[str, Any]) -> Any:
        """A GraphQL read. GraphQL uses POST, but ``query`` operations cannot change anything."""
        if not query.lstrip().startswith("query"):
            raise GateError("Only GraphQL query operations are allowed")
        body = json.dumps({"query": query, "variables": variables}).encode()
        status, _, raw = self._transport("POST", self._graphql, {**self._headers(),
                                                                 "Content-Type": "application/json"}, body)
        if status != 200:
            raise GitHubError(status, "graphql", raw.decode("utf-8", errors="replace")[:300])
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise GateError("GitHub returned invalid JSON for a GraphQL query") from exc
        if not isinstance(data, dict) or data.get("errors") or not isinstance(data.get("data"), dict):
            raise GateError(f"GitHub GraphQL query failed: {str(data.get('errors') if isinstance(data, dict) else data)[:300]}")
        return data["data"]

    def _get(self, path: str, params: dict[str, Any] | None) -> tuple[Any, dict[str, str]]:
        if not _API_PATH.fullmatch(path) or "/../" in path + "/":
            raise GateError(f"Refusing API path {path!r}")
        url = self._base + path + ("?" + urlencode(params) if params else "")
        status, response_headers, body = self._transport("GET", url, self._headers(), None)
        if status != 200:
            raise GitHubError(status, path, body.decode("utf-8", errors="replace")[:300])
        try:
            return json.loads(body), response_headers
        except ValueError as exc:
            raise GateError(f"GitHub returned invalid JSON for {path}") from exc

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self._get(path, params)[0]

    def paginate(self, path: str, params: dict[str, Any] | None = None, key: str | None = None) -> list[Any]:
        """Every page in order. Page URLs are built here; ``Link`` only says whether to continue."""
        items: list[Any] = []
        page = 1
        while True:
            data, headers = self._get(path, {**(params or {}), "per_page": 100, "page": page})
            batch = data.get(key) if key and isinstance(data, dict) else data
            if not isinstance(batch, list):
                raise GateError(f"GitHub returned a non-list page for {path}")
            items.extend(batch)
            if 'rel="next"' not in headers.get("link", ""):
                return items
            page += 1


# --------------------------------------------------------------------------- evidence


def _login(user: Any) -> str:
    return user["login"] if isinstance(user, dict) and isinstance(user.get("login"), str) else ""


def excluded_reviewers(pr: dict[str, Any], commits: list[dict[str, Any]]) -> set[str]:
    """Casefolded logins that may not approve: the PR author and every commit author or committer."""
    excluded = {_login(pr.get("user")).casefold()}
    for commit in commits:
        for role in ("author", "committer"):
            login = _login(commit.get(role))
            if login != "web-flow":  # GitHub's own committer for web edits and merges
                excluded.add(login.casefold())
    excluded.discard("")
    return excluded


def review_marker(rule_id: str, fingerprint: str) -> str:
    """The line an owner puts in an approving review body to answer one rule's question."""
    return f"Phactory-Review: {rule_id} {fingerprint}"


def markers(body: Any) -> set[tuple[str, str]]:
    """``(rule id, fingerprint)`` pairs named in a review body."""
    return set(MARKER.findall(body)) if isinstance(body, str) else set()


def owner_verdicts(reviews: list[dict[str, Any]], login: str) -> list[dict[str, Any]]:
    """The login's approvals, change requests and dismissed reviews, oldest first. Comments are not verdicts."""
    return sorted(
        (r for r in reviews
         if _login(r.get("user")).casefold() == login.casefold() and r.get("state") in VERDICTS),
        key=lambda r: (r.get("submitted_at") or "", r.get("id") or 0),
    )


REVIEW_EDITS = """query($ids: [ID!]!) {
  nodes(ids: $ids) { ... on PullRequestReview { id lastEditedAt editor { login } author { login } } }
}"""


def edited_by_others(client: GitHubClient, reviews: list[dict[str, Any]]) -> set[int]:
    """IDs of marker-carrying approvals whose body was last edited by someone other than the reviewer.

    Collaborators with write access can edit other people's comments, so a marker counts only
    in a body its reviewer wrote. The REST review record has no edit history; GraphQL does.
    """
    candidates = [r for r in reviews if r.get("state") == "APPROVED" and markers(r.get("body"))]
    untrusted = {int(r["id"]) for r in candidates if not isinstance(r.get("node_id"), str)}
    ids = [r["node_id"] for r in candidates if isinstance(r.get("node_id"), str)]
    by_node = {r["node_id"]: r for r in candidates if isinstance(r.get("node_id"), str)}
    for start in range(0, len(ids), 100):
        chunk = ids[start:start + 100]
        nodes = client.query(REVIEW_EDITS, {"ids": chunk}).get("nodes")
        if not isinstance(nodes, list) or len(nodes) != len(chunk):
            raise GateError("GitHub did not return the edit history of every review")
        for node_id, node in zip(chunk, nodes, strict=True):
            if not isinstance(node, dict) or node.get("id") != node_id:
                raise GateError(f"GitHub returned no edit history for review {node_id}")
            if node.get("lastEditedAt") is None:
                continue
            editor = _login(node.get("editor"))
            if not editor or editor.casefold() != _login(node.get("author")).casefold():
                untrusted.add(int(by_node[node_id]["id"]))
    return untrusted


# Fingerprint of ``rule_id`` at an earlier reviewed commit, or None when it cannot be established.
FingerprintAt = Callable[[str, str], "str | None"]


def review_evidence(
    obligation: Obligation, head: str, reviews: list[dict[str, Any]], excluded: set[str],
    pr_url: str, fingerprint_at: FingerprintAt, config: GitHubConfig = DEFAULT_CONFIG,
    untrusted: set[int] | frozenset[int] = frozenset(),
) -> tuple[list[Observation], list[str]]:
    """At most one observation per owner role, from the reviews of the login that answers for it.

    * latest verdict a change request: ``failed`` for every rule of that owner (no marker needed);
    * latest verdict an approval: ``passed`` from the newest approval since the owner's last change
      request or dismissal that carries this rule's marker, when the marker's fingerprint equals the
      rule's fingerprint at the reviewed commit under the current base policy.
    The observation keeps the fingerprint at the reviewed commit, so ``decide`` carries it forward
    only while the rule's material inputs are unchanged.
    """
    observations: list[Observation] = []
    notes: list[str] = []
    marker = review_marker(obligation.rule_id, obligation.fingerprint)
    for owner in obligation.required_actors:
        login, problem = config.reviewer(owner)
        if login is None:
            notes.append(problem or f"No GitHub login answers for `{owner}`.")
            continue
        who = f"@{login}" + ("" if login.casefold() == owner.lstrip("@").casefold() else f" ({owner})")
        if login.casefold() in excluded:
            notes.append(f"{who} authored or committed to this PR and cannot approve it; "
                         "this stays pending until the policy names another owner for the rule.")
            continue
        verdicts = owner_verdicts(reviews, login)
        if not verdicts or verdicts[-1]["state"] == "DISMISSED":
            notes.append(f"Awaiting an approving review from {who} containing `{marker}`.")
            continue
        review: dict[str, Any] = verdicts[-1]
        if verdicts[-1]["state"] == "APPROVED":
            found_review: dict[str, Any] | None = None
            for candidate in reversed(verdicts):
                if candidate["state"] != "APPROVED":
                    break
                if any(rule == obligation.rule_id for rule, _ in markers(candidate.get("body"))):
                    found_review = candidate
                    break
            if found_review is None:
                notes.append(f"{who} approved without a marker for this rule. An approval counts only for the "
                             f"rules it names; approve again with `{marker}` in the review body.")
                continue
            if int(found_review["id"]) in untrusted:
                notes.append(f"{who}'s approval was edited by someone else, so its markers do not count. "
                             "Re-review at head needed.")
                continue
            review = found_review
        reviewed = review.get("commit_id")
        if not isinstance(reviewed, str) or not SHA.fullmatch(reviewed):
            notes.append(f"{who}'s review names no commit; re-review needed.")
            continue
        approved = review["state"] == "APPROVED"
        verdict = "approved" if approved else "requested changes"
        fingerprint = obligation.fingerprint if reviewed == head else fingerprint_at(reviewed, obligation.rule_id)
        if fingerprint is None:
            notes.append(f"{who} {verdict} at `{reviewed[:12]}`, which is no longer available or was "
                         "outside this rule; re-review at head needed.")
            continue
        if approved and (obligation.rule_id, fingerprint) not in markers(review.get("body")):
            notes.append(f"{who}'s marker for this rule does not match the question, owners or files the rule "
                         f"has at `{reviewed[:12]}` under the current policy; approve again with `{marker}`.")
            continue
        if fingerprint != obligation.fingerprint:
            notes.append(f"{who} {verdict} at `{reviewed[:12]}`; the files this rule covers changed "
                         f"since, so re-review at head is needed (`{marker}`).")
        elif not approved:
            notes.append(f"{who} requested changes; once addressed, approve with `{marker}`.")
        observations.append(Observation(
            rule_id=obligation.rule_id, fingerprint=fingerprint, head=reviewed, actor=owner,
            status="passed" if approved else "failed",
            evidence=f"{pr_url}#pullrequestreview-{int(review['id'])} {review['state']} by @{login} at {reviewed}",
        ))
    return observations, notes


def _run_state(run: dict[str, Any]) -> Literal["pending", "passed", "failed", "skipped"]:
    if run.get("status") != "completed":
        return "pending"
    conclusion = run.get("conclusion")
    if conclusion == "success":
        return "passed"
    if conclusion in FAILED_CONCLUSIONS:
        return "failed"
    if conclusion in SKIPPED_CONCLUSIONS:
        return "skipped"
    return "pending"  # cancelled, stale or unknown: neither a pass nor a finding; needs a re-run


def check_evidence(
    client: GitHubClient, config: GitHubConfig, obligation: Obligation, head: str, changed_paths: list[str],
) -> tuple[Observation | None, list[str]]:
    """All bindings of a rule combine into one observation, only when every one is conclusive."""
    bindings = config.bindings(obligation.rule_id)
    if not bindings:
        return None, [f"No trusted check source is declared for this rule in {CONFIG_PATH}."]
    touches_workflows = any(path.startswith(WORKFLOW_PREFIXES) for path in changed_paths)
    states: list[Literal["pending", "passed", "failed", "skipped"]] = []
    evidence: list[str] = []
    notes: list[str] = []
    for binding in bindings:
        label = f"`{binding.check_name}` (app {binding.app_id})"
        if binding.app_id == GITHUB_ACTIONS_APP_ID and touches_workflows:
            states.append("pending")
            notes.append(f"{label}: this PR edits workflow definitions, so GitHub Actions results on its "
                         "head are not independent evidence. Land the workflow change separately.")
            continue
        runs = client.paginate(
            f"/commits/{head}/check-runs",
            {"check_name": binding.check_name, "app_id": binding.app_id, "filter": "latest"},
            key="check_runs",
        )
        latest: dict[Any, dict[str, Any]] = {}  # newest run per check suite (a re-run supersedes)
        for run in runs:
            if ((run.get("app") or {}).get("id") != binding.app_id or run.get("name") != binding.check_name
                    or run.get("head_sha") != head or not isinstance(run.get("id"), int)):
                continue
            suite = (run.get("check_suite") or {}).get("id")
            if suite not in latest or run["id"] > latest[suite]["id"]:
                latest[suite] = run
        if not latest:
            states.append("pending")
            notes.append(f"{label}: not reported on head `{head[:12]}`.")
            continue
        for run in latest.values():
            state = _run_state(run)
            states.append(state)
            detail = run.get("conclusion") or run.get("status")
            evidence.append(f"check run {run['id']} {binding.check_name} (app {binding.app_id}) {detail} at {head}")
            if state == "pending":
                notes.append(f"{label}: {detail}; awaiting a completed run.")
            elif state != "passed":
                notes.append(f"{label}: {detail}.")
    status: ObservationStatus
    if "failed" in states:
        status = "failed"
    elif "pending" in states:
        return None, notes
    elif "skipped" in states:
        status = "skipped"
    else:
        status = "passed"
    return Observation(
        rule_id=obligation.rule_id, fingerprint=obligation.fingerprint, head=head,
        actor="github-checks:" + ",".join(sorted({f"{b.app_id}/{b.check_name}" for b in bindings})),
        status=status, evidence="; ".join(evidence),
    ), notes


# --------------------------------------------------------------------------- evaluation


class GateResult(BaseModel):
    """One PR's evaluation. ``error`` is set whenever any required fact was missing."""

    model_config = ConfigDict(extra="forbid")

    number: int
    head: str
    base_ref: str = ""
    base: str = ""
    mode: Literal["advisory", "enforce"] | None = None
    decision: Decision | None = None
    notes: dict[str, list[str]] = Field(default_factory=dict)
    # Per review rule still needing an owner: the marker line and the logins that may supply it.
    review_requests: dict[str, tuple[str, list[str]]] = Field(default_factory=dict)
    error: str | None = None
    # Set when this run must not publish for the PR (another run owns the result).
    not_published: str | None = None


class Fetcher:
    """Brings base and candidate commits in as objects. Nothing is checked out or executed."""

    def __init__(self, root: Path):
        self.root = root

    def base_and_head(self, base_ref: str, head: str) -> str:
        git(self.root, "check-ref-format", "--branch", base_ref)
        git(self.root, "fetch", "--no-tags", "--no-recurse-submodules", "--quiet", "origin",
            f"+refs/heads/{base_ref}:refs/phactory/base", head)
        git(self.root, "cat-file", "-e", f"{head}^{{commit}}")
        return revision(self.root, "refs/phactory/base")

    def commit(self, sha: str) -> bool:
        """Whether an earlier reviewed commit is available, fetching it if needed."""
        try:
            git(self.root, "cat-file", "-e", f"{sha}^{{commit}}")
            return True
        except RepositoryError:
            pass
        try:
            git(self.root, "fetch", "--no-tags", "--no-recurse-submodules", "--quiet", "origin", sha)
            git(self.root, "cat-file", "-e", f"{sha}^{{commit}}")
            return True
        except RepositoryError:
            return False  # reported to the reader as "no longer available; re-review needed"


def evaluate_pull_request(root: Path, client: GitHubClient, number: int, *,
                          fetcher: Fetcher | None = None, expected_head: str | None = None,
                          default_branch: str | None = None) -> GateResult:
    """Evaluate one open PR. ``expected_head`` and ``default_branch`` come from a trusted trigger:
    a PR that has moved past the event's head, or targets another branch, is left to the run
    that owns it and is not published from this one."""
    fetcher = fetcher or Fetcher(root)
    pr = client.get(f"/pulls/{number}")
    base_repo = ((pr.get("base") or {}).get("repo") or {}).get("full_name", "")
    if base_repo.casefold() != client.repository.casefold():
        raise GateError(f"PR #{number} belongs to {base_repo!r}, not {client.repository}")
    head = (pr.get("head") or {}).get("sha", "")
    if not isinstance(head, str) or not SHA.fullmatch(head):
        raise GateError(f"PR #{number} has no exact head commit")
    result = GateResult(number=number, head=head, base_ref=str(pr["base"].get("ref", "")))
    if expected_head and head != expected_head:
        result.not_published = (f"the PR moved from `{expected_head[:12]}` to `{head[:12]}` after this event; "
                                "the run for the new head publishes its result")
        return result
    if default_branch and result.base_ref != default_branch:
        result.not_published = (f"it targets `{result.base_ref}`; only pull requests into the default branch "
                                f"`{default_branch}` are gated, because only that branch's workflow is trusted")
        return result
    try:
        if pr.get("state") != "open":
            raise GateError(f"PR #{number} is {pr.get('state')}; only open PRs are evaluated")
        result.base = fetcher.base_and_head(result.base_ref, head)
        config = read_config(root, result.base)
        result.mode = config.mode
        policy = read_policy(root, result.base)
        validate_config(config, policy)
        repository = client.repository.lower()  # matches repository.repository_id for github.com
        change = make_change(root, result.base, head, repository=repository, policy=policy)
        triggered = decide(policy, change, []).obligations

        observations: list[Observation] = []
        reviews: list[dict[str, Any]] = []
        excluded: set[str] = set()
        untrusted: set[int] = set()
        if any(o.kind == "review" for o in triggered):
            commits = client.paginate(f"/pulls/{number}/commits")
            if len(commits) != pr.get("commits"):
                raise GateError(f"PR #{number} has {pr.get('commits')} commits but GitHub listed {len(commits)} "
                                "(the API stops at 250); cannot verify who authored the change")
            excluded = excluded_reviewers(pr, commits)
            reviews = client.paginate(f"/pulls/{number}/reviews")
            untrusted = edited_by_others(client, reviews)

        earlier: dict[str, Decision | None] = {}

        def fingerprint_at(sha: str, rule_id: str) -> str | None:
            if sha not in earlier:
                earlier[sha] = (decide(policy, make_change(root, result.base, sha, repository=repository, policy=policy), [])
                                if fetcher.commit(sha) else None)
            found = earlier[sha]
            return next((o.fingerprint for o in found.obligations if o.rule_id == rule_id), None) if found else None

        pr_url = f"https://github.com/{client.repository}/pull/{number}"
        for obligation in triggered:
            if obligation.kind == "review":
                found, notes = review_evidence(obligation, head, reviews, excluded, pr_url, fingerprint_at,
                                               config, untrusted)
                observations.extend(found)
            elif obligation.kind == "check":
                one, notes = check_evidence(client, config, obligation, head, sorted(change.files))
                observations.extend([one] if one else [])
            else:
                notes = ["Destination proof is recorded at the destination, not taken from the PR."]
            if notes:
                result.notes[obligation.rule_id] = notes
        result.decision = decide(policy, change, observations)
        for obligation in result.decision.obligations:
            if obligation.kind == "review" and obligation.status != "passed":
                logins = [config.reviewer(owner)[0] for owner in obligation.required_actors]
                result.review_requests[obligation.rule_id] = (
                    review_marker(obligation.rule_id, obligation.fingerprint),
                    [f"@{login}" for login in logins if login and login.casefold() not in excluded])
    except (GateError, ValueError) as exc:  # ValueError covers RepositoryError and ValidationError
        result.error = f"{type(exc).__name__}: {exc}"
    return result


# --------------------------------------------------------------------------- triggers


class Trigger(BaseModel):
    reason: str
    numbers: list[int] = Field(default_factory=list)
    # Head each PR had when the event fired. A PR that has moved on is left to its newer run;
    # a PR that cannot be read gets a failure on this head so no earlier result stands unchallenged.
    heads: dict[int, str] = Field(default_factory=dict)
    default_branch: str = ""
    # Why this run may not publish; empty when it may.
    untrusted: str = ""

    @property
    def can_publish(self) -> bool:
        return not self.untrusted


def _event_sha(value: Any) -> str:
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise GateError("Event does not name an exact commit")
    return value


def open_pulls_for_head(client: GitHubClient, head: str) -> list[int]:
    return sorted(int(pr["number"]) for pr in client.paginate("/pulls", {"state": "open"})
                  if (pr.get("head") or {}).get("sha") == head)


def _for_head(
    reason: str, client: GitHubClient, head: str, *, default_branch: str, untrusted: str
) -> Trigger:
    numbers = open_pulls_for_head(client, head)
    return Trigger(
        reason=reason,
        numbers=numbers,
        heads={n: head for n in numbers},
        default_branch=default_branch,
        untrusted=untrusted,
    )


def publishing_trust(event_name: str, github_ref: str, default_branch: str) -> str:
    """Empty when GitHub took this run's workflow definition from the default branch; otherwise why not.

    ``pull_request_target`` uses the PR's base branch; ``workflow_run`` and ``check_run`` always use
    the default branch; ``workflow_dispatch`` uses the ref the person chose. Any other event, review
    events included, runs a definition the candidate can edit, so it may evaluate but never publish.
    """
    if event_name not in TRUSTED_EVENTS:
        return (f"`{event_name}` runs the pull request's own copy of the workflow, so it never publishes. "
                f"Install {REVIEW_NOTICE_PATH} to recalculate after reviews")
    if github_ref != f"refs/heads/{default_branch}":
        return (f"this run's workflow definition came from `{github_ref or 'an unknown ref'}`; only the default "
                f"branch `{default_branch}` may publish")
    return ""


def resolve_trigger(event_name: str, event: dict[str, Any], client: GitHubClient,
                    trusted_config: GitHubConfig | None, *, github_ref: str) -> Trigger:
    """Event values are pointers only; every PR is re-read from the API before use."""
    repo = event.get("repository") or {}
    if str(repo.get("full_name", "")).casefold() != client.repository.casefold():
        raise GateError(f"Event is for {repo.get('full_name', '')!r}, not {client.repository}")
    default_branch = repo.get("default_branch")
    if not isinstance(default_branch, str) or not default_branch:
        raise GateError("Event does not name the repository's default branch")
    untrusted = publishing_trust(event_name, github_ref, default_branch)
    if event_name in ("pull_request_target", "pull_request_review"):
        pr = event["pull_request"]
        number = int(pr["number"])
        head = (pr.get("head") or {}).get("sha")
        return Trigger(
            reason=f"{event_name} ({event.get('action', '')})",
            numbers=[number],
            heads={number: head} if isinstance(head, str) and SHA.fullmatch(head) else {},
            default_branch=default_branch,
            untrusted=untrusted,
        )
    if event_name == "workflow_dispatch":
        raw = str((event.get("inputs") or {}).get("pull_request", "")).strip()
        if not raw.isdigit():
            raise GateError("workflow_dispatch needs a numeric pull_request input")
        return Trigger(
            reason=f"manual workflow_dispatch for #{raw}",
            numbers=[int(raw)],
            default_branch=default_branch,
            untrusted=untrusted,
        )
    if event_name == "check_run":
        run = event["check_run"]
        app_id, name = (run.get("app") or {}).get("id"), str(run.get("name", ""))
        head = _event_sha(run.get("head_sha"))
        if name == GATE_CHECK_NAME:
            return Trigger(
                reason="the gate's own check run completed; nothing to do",
                default_branch=default_branch,
                untrusted=untrusted,
            )
        if trusted_config is not None and not trusted_config.watches(app_id, name):
            return Trigger(
                reason=f"check run `{name}` (app {app_id}) is not declared evidence; nothing to do",
                default_branch=default_branch,
                untrusted=untrusted,
            )
        return _for_head(
            f"check run `{name}` (app {app_id}) completed on `{head[:12]}`",
            client,
            head,
            default_branch=default_branch,
            untrusted=untrusted,
        )
    if event_name == "workflow_run":
        run = event["workflow_run"]
        head = _event_sha(run.get("head_sha"))
        return _for_head(
            f"workflow run `{run.get('name', '')}` ({run.get('event', '')}) completed on `{head[:12]}`",
            client,
            head,
            default_branch=default_branch,
            untrusted=untrusted,
        )
    raise GateError(f"Unsupported event {event_name!r}")


# --------------------------------------------------------------------------- presentation


def _cell(text: Any) -> str:
    return (str(text).replace("\\", "\\\\").replace("|", "\\|").replace("`", "'")
            .replace("\r", " ").replace("\n", " "))


def _code(text: str) -> str:
    return "`" + _cell(text) + "`"


def render(result: GateResult, trigger: Trigger) -> str:
    lines = [f"### Phactory · PR #{result.number}" + (f" · head {_code(result.head[:12])}" if result.head else ""), ""]
    if result.not_published:
        lines += [f"Not evaluated here: {_cell(result.not_published)}.", ""]
    elif result.error or result.decision is None:
        lines += [f"**Could not evaluate.** {_cell(result.error)}", "",
                  "Nothing was treated as satisfied. Fix the cause, then re-run this workflow.", ""]
    else:
        d = result.decision
        mode = "advisory — this check never blocks" if result.mode == "advisory" else "enforce"
        lines += [
            f"**Merge: {d.merge_status}** · Delivery: {d.delivery_status} · Mode: {mode}",
            "",
            (
                f"Policy and check sources from {_code(result.base_ref)} at {_code(result.base[:12])}, run by the "
                f"protected branch's runtime; diff from merge base {_code(d.base[:12])}. "
                "The candidate was read as Git objects only."
            ),
            "",
        ]
        if d.obligations:
            lines += ["| Status | Rule | Kind · stage | Question | Why | Next |", "|---|---|---|---|---|---|"]
            for o in d.obligations:
                lines.append(f"| **{o.status}** | {_code(o.rule_id)} | {o.kind} · {o.stage} | {_cell(o.question)} "
                             f"| {_cell(o.reason)} | {_cell(' '.join(result.notes.get(o.rule_id, [])))} |")
        else:
            lines.append("No rule in the base policy applies to this change.")
        lines.append("")
        if d.unowned_paths:
            shown = ", ".join(_code(p) for p in d.unowned_paths[:20])
            more = f" and {len(d.unowned_paths) - 20} more" if len(d.unowned_paths) > 20 else ""
            lines += [f"Unowned paths keep merge pending until the policy models them: {shown}{more}.", ""]
        if d.rejected_observations:
            lines += ["Not counted:"] + [f"- {_code(r.observation.rule_id)} from {_cell(r.observation.actor)}: "
                                         f"{r.reason} — {_cell(r.detail)}" for r in d.rejected_observations] + [""]
        if result.review_requests:
            lines += [
                (
                    "**To approve a review rule,** an owner listed below submits an *Approve* review on this "
                    "head whose body contains the rule's line. One review may carry several lines; an approval "
                    "without a rule's line does not count for it. A change request from an owner fails every "
                    "rule that owner answers for until they approve again."
                ),
                "",
            ]
            for rule_id, (marker, logins) in result.review_requests.items():
                who = ", ".join(logins) or "no eligible owner (see Next)"
                lines += [f"{_code(rule_id)} · {_cell(who)}", "", "```text", marker, "```", ""]
    if not trigger.can_publish:
        lines += [f"**Check not updated:** {_cell(trigger.untrusted)}.", ""]
    lines += [f"Recalculated because: {_cell(trigger.reason)}.", "", f"Recalculates on: {RECALCULATES_ON}", ""]
    return "\n".join(lines)


def conclusion(results: list[GateResult]) -> tuple[str, str]:
    """Check-run conclusion and title for one head, which several PRs may share."""
    advisory = all(r.mode == "advisory" for r in results)
    if any(r.error or r.decision is None for r in results):
        return ("neutral" if advisory else "failure"), "Phactory could not evaluate this head"
    decisions = [r.decision for r in results if r.decision]
    statuses = {d.merge_status for d in decisions}
    worst = "blocked" if "blocked" in statuses else "pending" if "pending" in statuses else "ready"
    counts: dict[str, int] = {}
    for d in decisions:
        for o in d.obligations:
            counts[o.status] = counts.get(o.status, 0) + 1
    title = f"Merge {worst}" + (" · " + ", ".join(f"{n} {s}" for s, n in sorted(counts.items())) if counts else "")
    if advisory:
        return "neutral", "Advisory · " + title
    return {"ready": "success", "pending": "action_required", "blocked": "failure"}[worst], title


def check_run_payloads(results: list[GateResult], trigger: Trigger, details_url: str) -> list[dict[str, Any]]:
    """Request bodies for POST /repos/{repo}/check-runs, one per exact head."""
    if not trigger.can_publish:
        return []
    by_head: dict[str, list[GateResult]] = {}
    for result in results:
        if result.not_published is None and SHA.fullmatch(result.head):
            by_head.setdefault(result.head, []).append(result)
    payloads = []
    for head, group in by_head.items():
        verdict, title = conclusion(group)
        summary = "\n".join(render(r, trigger) for r in group)
        if len(summary) > SUMMARY_LIMIT:
            summary = summary[:SUMMARY_LIMIT] + "\n\n… truncated; the workflow run summary has the full table."
        payloads.append({
            "name": GATE_CHECK_NAME, "head_sha": head, "status": "completed", "conclusion": verdict,
            "details_url": details_url, "output": {"title": title[:255], "summary": summary},
        })
    return payloads


# --------------------------------------------------------------------------- entry point


def gate(root: Path, event_name: str, event: dict[str, Any], client: GitHubClient, *, github_ref: str,
         details_url: str = "", fetcher: Fetcher | None = None,
         ) -> tuple[Trigger, list[GateResult], list[dict[str, Any]]]:
    try:
        trusted: GitHubConfig | None = read_config(root, "HEAD")
    except GateError:
        trusted = None  # do not filter events on a broken config; evaluation reports the error
    trigger = resolve_trigger(event_name, event, client, trusted, github_ref=github_ref)
    results: list[GateResult] = []
    for number in trigger.numbers:
        try:
            results.append(evaluate_pull_request(root, client, number, fetcher=fetcher,
                                                 expected_head=trigger.heads.get(number),
                                                 default_branch=trigger.default_branch))
        except GateError as exc:
            results.append(GateResult(number=number, head=trigger.heads.get(number, ""),
                                      error=f"{type(exc).__name__}: {exc}"))
    return trigger, results, check_run_payloads(results, trigger, details_url)


def _write_output(name: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        delimiter = f"phactory_{secrets.token_hex(16)}"
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}<<{delimiter}\n{value}\n{delimiter}\n")


def _append_summary(text: str) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(text + "\n")
    else:
        print(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m phactory.github",
                                     description="Evaluate a pull request inside the Phactory workflow.")
    parser.add_argument("command", choices=["gate"])
    parser.add_argument("--root", type=Path, default=Path.cwd(), help="Trusted base checkout")
    args = parser.parse_args(argv)
    try:
        repository = os.environ.get("GITHUB_REPOSITORY", "")
        client = GitHubClient(repository, os.environ.get("GITHUB_TOKEN", ""), transport=urllib_transport,
                              api_url=os.environ.get("GITHUB_API_URL", "https://api.github.com"),
                              graphql_url=os.environ.get("GITHUB_GRAPHQL_URL") or None)
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text(encoding="utf-8"))
        details_url = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/{repository}"
                       f"/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}")
        trigger, results, payloads = gate(args.root, os.environ.get("GITHUB_EVENT_NAME", ""), event, client,
                                          github_ref=os.environ.get("GITHUB_REF", ""), details_url=details_url)
    except (GateError, KeyError, ValueError, OSError) as exc:
        _append_summary(f"### Phactory could not start\n\n{_cell(exc)}\n")
        print(f"phactory: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    for result in results:
        _append_summary(render(result, trigger))
    if not results:
        _append_summary(f"### Phactory\n\nRecalculated because: {_cell(trigger.reason)}. No open PR to evaluate.\n")
    _write_output("check_runs", json.dumps(payloads))
    for result in results:
        if result.not_published:
            print(f"phactory: PR #{result.number}: not evaluated: {result.not_published}")
        elif result.error:
            print(f"phactory: PR #{result.number}: {result.error}", file=sys.stderr)
        elif result.decision:
            print(f"phactory: PR #{result.number} {result.head}: merge {result.decision.merge_status}, "
                  f"delivery {result.decision.delivery_status} ({result.mode})")
    return 1 if any(r.error for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
