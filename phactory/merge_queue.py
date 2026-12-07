"""Fail-closed merge-queue verification, two-phase intent journal, and behavioral-claim conflicts.

This module adds three offline, deterministic controls that compose with :mod:`phactory.core`:

1. **Exact-head CI reuse verification** (:func:`verify_exact_head_reuse`): binds check-run
   provenance strictly to ``(app_id, workflow_id, head_sha, policy_closure_digest)`` plus the
   transitive ``input_closure_digest``. A green check from a PR head may be reused across a
   ``main`` advance only when policy files and transitive job inputs are unchanged.
2. **Two-phase merge-queue intent journal** (:class:`IntentJournal`): append-only journal of
   ``INTENT_PREPARE``, ``INTENT_CANCEL``, ``TRANSITION_PREPARE``, and ``TRANSITION_COMPLETION``
   entries with deterministic FIFO candidate selection and crash-safe reconciliation.
3. **Cross-PR behavioral-claims conflict detector** (:class:`BehavioralClaim`,
   :func:`detect_claim_conflicts`): parses ``behavioral_claims.yaml`` path-scoped invariants
   and blocks parallel pull requests claiming contradictory or overlapping invariants.

No network calls or working-tree reads occur anywhere in this module.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .core import canonical_json, match_path, parse_json, validate_path, validate_pattern
from .repository import RepositoryError, git

__all__ = [
    "GITHUB_ACTIONS_APP_ID",
    "GITHUB_ACTIONS_APP_SLUG",
    "INTENT_CANCEL",
    "INTENT_PREPARE",
    "TRANSITION_COMPLETION",
    "TRANSITION_PREPARE",
    "BehavioralClaim",
    "CheckProvenance",
    "ClaimConflict",
    "ClaimIssue",
    "ClaimsRegistry",
    "IntentJournal",
    "IntentRecord",
    "JournalEntry",
    "LivePullRequest",
    "MergeQueueAuthorityError",
    "PullRequestClaims",
    "QueueDecision",
    "ReuseDecision",
    "TransitionRecord",
    "TrustedCheckAuthority",
    "compute_git_closure_digest",
    "compute_tree_closure_digest",
    "detect_claim_conflicts",
    "intent_id",
    "load_behavioral_claims",
    "required_claims_for_paths",
    "transition_id",
    "validate_pr_claims",
    "verify_exact_head_reuse",
]

GITHUB_ACTIONS_APP_ID = 15368
GITHUB_ACTIONS_APP_SLUG = "github-actions"

INTENT_PREPARE: Literal["INTENT_PREPARE"] = "INTENT_PREPARE"
INTENT_CANCEL: Literal["INTENT_CANCEL"] = "INTENT_CANCEL"
TRANSITION_PREPARE: Literal["TRANSITION_PREPARE"] = "TRANSITION_PREPARE"
TRANSITION_COMPLETION: Literal["TRANSITION_COMPLETION"] = "TRANSITION_COMPLETION"

JournalKind = Literal[
    "INTENT_PREPARE",
    "INTENT_CANCEL",
    "TRANSITION_PREPARE",
    "TRANSITION_COMPLETION",
]
ProofState = Literal["eligible", "pending", "failed", "ambiguous", "malformed"]
QueueAction = Literal[
    "IDLE",
    "EVICT_INVALID",
    "WAIT_EVIDENCE",
    "WAIT_SAME",
    "SKIP_PENDING",
    "SKIP_RETRYABLE",
    "PREPARE_HEAD_UPDATE",
    "PREPARE_REBIND_TRANSITION",
    "PUSH_PREPARED_HEAD",
    "AWAIT_FRESH_PROOF",
    "COMPLETE_TRANSITION",
    "PROMOTE_READY",
]
ConflictKind = Literal[
    "claim_value_conflict",
    "undeclared_claim_overlap",
    "concurrent_claim_overlap",
]
ClaimIssueCode = Literal[
    "unknown_claim",
    "noncanonical_claim",
    "missing_required_claim",
]

_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_DIGEST = re.compile(r"[0-9a-f]{64}")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_DETAILS_URL = re.compile(r"/actions/runs/(?P<run>[0-9]+)/job/(?P<job>[0-9]+)(?:\?.*)?\Z")
_REGULAR_MODES = frozenset({"100644", "100755"})
_SAFE_TREE_MODES = frozenset({("blob", "100644"), ("blob", "100755"), ("tree", "040000")})

_STRICT = ConfigDict(extra="forbid", strict=True, frozen=True)


class MergeQueueAuthorityError(ValueError):
    """Raised when merge-queue provenance, journal state, or claims fail verification."""


def _require_sha(value: str, label: str) -> str:
    if not isinstance(value, str) or _SHA.fullmatch(value) is None:
        raise MergeQueueAuthorityError(f"{label} must be a full lowercase Git SHA")
    return value


def _require_digest(value: str, label: str) -> str:
    if not isinstance(value, str) or _DIGEST.fullmatch(value) is None:
        raise MergeQueueAuthorityError(f"{label} must be a lowercase SHA-256 hex digest")
    return value


def _require_repo(value: str) -> str:
    if not isinstance(value, str) or _REPO.fullmatch(value) is None:
        raise MergeQueueAuthorityError(f"repository must be owner/name, got {value!r}")
    return value


def _require_identifier(value: str, label: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise MergeQueueAuthorityError(f"{label} is invalid: {value!r}")
    return value


def _require_utc_timestamp(value: str, label: str) -> str:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise MergeQueueAuthorityError(f"{label} must be a UTC ISO-8601 timestamp ending in Z")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise MergeQueueAuthorityError(f"{label} is not a valid ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed.utcoffset() != UTC.utcoffset(parsed):
        raise MergeQueueAuthorityError(f"{label} must be UTC")
    return value


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# 1. Exact-head CI reuse verification
# --------------------------------------------------------------------------- #


class CheckProvenance(BaseModel):
    """Observed check-run and workflow-run metadata for one candidate head."""

    model_config = _STRICT

    repository: str
    check_name: str = Field(min_length=1, max_length=255)
    app_id: int = Field(gt=0)
    app_slug: str = Field(min_length=1, max_length=128)
    workflow_id: int = Field(gt=0)
    workflow_path: str = Field(min_length=1, max_length=500)
    run_id: int = Field(gt=0)
    job_id: int = Field(gt=0)
    head_sha: str
    status: str = Field(min_length=1)
    conclusion: str = Field(min_length=1)
    policy_closure_digest: str
    input_closure_digest: str
    details_url: str = ""
    required_jobs: dict[str, str] = Field(default_factory=dict)

    @field_validator("repository")
    @classmethod
    def _v_repo(cls, value: str) -> str:
        return _require_repo(value)

    @field_validator("head_sha")
    @classmethod
    def _v_head(cls, value: str) -> str:
        return _require_sha(value, "head_sha")

    @field_validator("policy_closure_digest")
    @classmethod
    def _v_policy(cls, value: str) -> str:
        return _require_digest(value, "policy_closure_digest")

    @field_validator("input_closure_digest")
    @classmethod
    def _v_input(cls, value: str) -> str:
        return _require_digest(value, "input_closure_digest")


class TrustedCheckAuthority(BaseModel):
    """Expected trusted provenance for a protected CI check."""

    model_config = _STRICT

    repository: str
    check_name: str = Field(min_length=1, max_length=255)
    app_id: int = Field(default=GITHUB_ACTIONS_APP_ID, gt=0)
    app_slug: str = Field(default=GITHUB_ACTIONS_APP_SLUG, min_length=1, max_length=128)
    workflow_id: int = Field(gt=0)
    workflow_path: str = Field(min_length=1, max_length=500)
    required_jobs: dict[str, tuple[str, ...]] = Field(default_factory=dict)

    @field_validator("repository")
    @classmethod
    def _v_repo(cls, value: str) -> str:
        return _require_repo(value)


class ReuseDecision(BaseModel):
    """Deterministic verdict on whether a green PR check may be reused after main moves."""

    model_config = _STRICT

    reusable: bool
    reason: str
    bound_key: tuple[int, int, str, str]
    provenance_digest: str
    pr_head_sha: str
    merge_head_sha: str
    policy_closure_digest: str
    input_closure_digest: str


def compute_tree_closure_digest(
    tree_entries: Mapping[str, tuple[str, str]],
    patterns: Sequence[str],
    *,
    files_only: bool = True,
) -> str:
    """Hash matching ``path -> (mode, oid)`` tree entries fail-closed.

    Rejects empty pattern lists, unsafe modes (such as symlinks ``120000``), and
    patterns that select zero entries.
    """
    if not patterns:
        raise MergeQueueAuthorityError("closure patterns must not be empty")
    normalized = tuple(sorted(set(patterns)))
    for pattern in normalized:
        validate_pattern(pattern)
    digest = hashlib.sha256()
    digest.update(canonical_json({"schema": "phactory.closure.v1", "patterns": list(normalized)}).encode("utf-8"))
    digest.update(b"\0")
    selected = 0
    for path in sorted(tree_entries):
        validate_path(path)
        if not any(match_path(pattern, path) for pattern in normalized):
            continue
        mode, oid = tree_entries[path]
        _require_sha(oid, f"object id for {path}")
        if files_only:
            if mode not in _REGULAR_MODES:
                raise MergeQueueAuthorityError(f"closure path {path!r} has unsafe mode {mode!r}")
        elif mode not in _REGULAR_MODES and mode != "040000":
            raise MergeQueueAuthorityError(f"closure path {path!r} has unsafe mode {mode!r}")
        selected += 1
        digest.update(f"{path}\0{mode}\0{oid}\0".encode())
    if selected == 0:
        raise MergeQueueAuthorityError("closure patterns matched no tracked entries")
    return digest.hexdigest()


def compute_git_closure_digest(
    repo_root: Path,
    revision: str,
    patterns: Sequence[str],
    *,
    files_only: bool = True,
) -> str:
    """Compute a deterministic closure digest directly from Git tree entries at ``revision``."""
    commit = _require_sha(revision, "closure revision")
    try:
        raw = git(repo_root, "ls-tree", "-r", "-z", "--full-tree", commit)
    except RepositoryError as exc:
        raise MergeQueueAuthorityError(f"cannot inspect tree at {commit}: {exc}") from exc
    entries: dict[str, tuple[str, str]] = {}
    for row in raw.split(b"\0"):
        if not row:
            continue
        try:
            meta, raw_path = row.split(b"\t", 1)
            mode, kind, oid = meta.decode("ascii").split(" ", 2)
            path = raw_path.decode("utf-8")
        except (UnicodeDecodeError, ValueError) as exc:
            raise MergeQueueAuthorityError(f"malformed ls-tree entry at {commit}") from exc
        if any(match_path(pattern, path) for pattern in patterns):
            if files_only and (kind != "blob" or mode not in _REGULAR_MODES):
                raise MergeQueueAuthorityError(f"unsafe closure entry at {commit}: {path} ({mode} {kind})")
            if not files_only and (kind, mode) not in _SAFE_TREE_MODES:
                raise MergeQueueAuthorityError(f"unsafe closure entry at {commit}: {path} ({mode} {kind})")
        entries[path] = (mode, oid)
    return compute_tree_closure_digest(entries, patterns, files_only=files_only)


def verify_exact_head_reuse(
    check: CheckProvenance,
    authority: TrustedCheckAuthority,
    *,
    expected_head_sha: str,
    merge_head_sha: str,
    current_policy_closure_digest: str,
    current_input_closure_digest: str,
    raise_on_reject: bool = False,
) -> ReuseDecision:
    """Verify whether a green PR check run can be reused safely after ``main`` advances.

    Binds check-run provenance strictly to ``(app_id, workflow_id, head_sha,
    policy_closure_digest)`` and refuses reuse whenever any provenance field,
    policy file, or transitive input closure differs.
    """
    expected_head = _require_sha(expected_head_sha, "expected_head_sha")
    merge_head = _require_sha(merge_head_sha, "merge_head_sha")
    current_policy = _require_digest(current_policy_closure_digest, "current_policy_closure_digest")
    current_input = _require_digest(current_input_closure_digest, "current_input_closure_digest")

    bound_key = (
        check.app_id,
        check.workflow_id,
        check.head_sha,
        check.policy_closure_digest,
    )
    provenance_digest = _sha256_text(
        canonical_json(
            {
                "app_id": check.app_id,
                "app_slug": check.app_slug,
                "check_name": check.check_name,
                "head_sha": check.head_sha,
                "input_closure_digest": check.input_closure_digest,
                "job_id": check.job_id,
                "policy_closure_digest": check.policy_closure_digest,
                "repository": check.repository,
                "run_id": check.run_id,
                "workflow_id": check.workflow_id,
                "workflow_path": check.workflow_path,
            }
        )
    )

    def reject(reason: str) -> ReuseDecision:
        if raise_on_reject:
            raise MergeQueueAuthorityError(reason)
        return ReuseDecision(
            reusable=False,
            reason=reason,
            bound_key=bound_key,
            provenance_digest=provenance_digest,
            pr_head_sha=expected_head,
            merge_head_sha=merge_head,
            policy_closure_digest=current_policy,
            input_closure_digest=current_input,
        )

    if check.repository.casefold() != authority.repository.casefold():
        return reject("repository_mismatch")
    if check.check_name != authority.check_name:
        return reject("check_name_mismatch")
    if check.app_id != authority.app_id:
        return reject("spoofed_app_id")
    if check.app_slug != authority.app_slug:
        return reject("spoofed_app_slug")
    if check.workflow_id != authority.workflow_id:
        return reject("spoofed_workflow_id")
    if check.workflow_path != authority.workflow_path:
        return reject("spoofed_workflow_path")
    if check.details_url:
        match = _DETAILS_URL.search(check.details_url)
        if (
            match is None
            or f"github.com/{authority.repository}/".casefold() not in check.details_url.casefold()
            or int(match.group("run")) != check.run_id
            or int(match.group("job")) != check.job_id
        ):
            return reject("details_url_mismatch")
    if check.status != "completed" or check.conclusion != "success":
        return reject("check_not_green")
    for job_name, allowed_conclusions in sorted(authority.required_jobs.items()):
        observed = check.required_jobs.get(job_name)
        if observed is None or observed not in allowed_conclusions:
            return reject(f"required_job_not_green:{job_name}")
    if check.head_sha != expected_head:
        return reject("head_sha_mismatch")
    if check.policy_closure_digest != current_policy:
        return reject("policy_closure_changed")
    if check.input_closure_digest != current_input:
        return reject("input_closure_changed")

    return ReuseDecision(
        reusable=True,
        reason="exact_head_and_closure_match",
        bound_key=bound_key,
        provenance_digest=provenance_digest,
        pr_head_sha=expected_head,
        merge_head_sha=merge_head,
        policy_closure_digest=current_policy,
        input_closure_digest=current_input,
    )


# --------------------------------------------------------------------------- #
# 2. Two-phase merge-queue intent journal
# --------------------------------------------------------------------------- #


def intent_id(repository: str, pr_number: int, head_sha: str) -> str:
    """Deterministic identifier for one PR head admission intent."""
    repo = _require_repo(repository)
    if type(pr_number) is not int or pr_number < 1:
        raise MergeQueueAuthorityError("pr_number must be a positive integer")
    head = _require_sha(head_sha, "head_sha")
    return "intent-" + _sha256_text(f"v1\0{repo}\0{pr_number}\0{head}")


def transition_id(intent_key: str, target_main_sha: str) -> str:
    """Deterministic identifier for one two-phase integration transition."""
    key = _require_identifier(intent_key, "intent_id")
    target = _require_sha(target_main_sha, "target_main_sha")
    return "transition-" + _sha256_text(f"v1\0{key}\0{target}")


class JournalEntry(BaseModel):
    """One immutable append-only record in :class:`IntentJournal`."""

    model_config = _STRICT

    seq: int = Field(gt=0)
    kind: JournalKind
    actor: str = Field(min_length=1)
    created_at: str
    payload: dict[str, Any]
    integrity_sha256: str

    @field_validator("created_at")
    @classmethod
    def _v_ts(cls, value: str) -> str:
        return _require_utc_timestamp(value, "created_at")

    @field_validator("integrity_sha256")
    @classmethod
    def _v_integrity(cls, value: str) -> str:
        return _require_digest(value, "integrity_sha256")


class IntentRecord(BaseModel):
    """Durable merge-queue intent reconstructed from journal entries."""

    model_config = _STRICT

    intent_id: str
    repository: str
    pr_number: int = Field(gt=0)
    head_sha: str
    base_sha: str
    receipt_id: str
    receipt_digest: str
    prepare_seq: int = Field(gt=0)
    created_at: str
    cancelled: bool = False
    cancel_reason: str = ""


class TransitionRecord(BaseModel):
    """Two-phase branch integration record (prepare -> push -> fresh proof -> completion)."""

    model_config = _STRICT

    transition_id: str
    intent_id: str
    repository: str
    pr_number: int = Field(gt=0)
    original_head_sha: str
    original_base_sha: str
    target_main_sha: str
    result_head_sha: str
    result_tree_sha: str
    previous_transition_id: str = ""
    prepare_seq: int = Field(gt=0)
    prepare_created_at: str
    completion_seq: int | None = None
    completion_created_at: str | None = None
    completion_run_id: int | None = None
    completion_receipt_id: str | None = None
    completion_receipt_digest: str | None = None

    @property
    def complete(self) -> bool:
        return self.completion_seq is not None


class LivePullRequest(BaseModel):
    """Current repository snapshot of one candidate pull request during reconciliation."""

    model_config = _STRICT

    pr_number: int = Field(gt=0)
    repository: str
    open: bool = True
    draft: bool = False
    head_sha: str
    base_sha: str
    mergeable_state: str = "clean"
    mergeable: bool | None = True
    contains_current_main: bool | None = True
    proof_state: ProofState = "eligible"
    receipt_id: str = ""
    fresh_proof: bool = False

    @field_validator("repository")
    @classmethod
    def _v_repo(cls, value: str) -> str:
        return _require_repo(value)


class QueueDecision(BaseModel):
    """Single deterministic next action produced by crash-safe reconciliation."""

    model_config = _STRICT

    action: QueueAction
    intent_id: str = ""
    transition_id: str = ""
    reason: str = ""


def _entry_integrity(kind: JournalKind, payload: Mapping[str, Any]) -> str:
    return _sha256_text(canonical_json({"kind": kind, "payload": dict(payload)}))


def _accepted_receipts_for_head(
    intent: IntentRecord,
    transitions: Sequence[TransitionRecord],
    live_head_sha: str,
) -> frozenset[str]:
    head = _require_sha(live_head_sha, "live_head_sha")
    receipts_by_head: dict[str, frozenset[str]] = {intent.head_sha: frozenset({intent.receipt_id})}
    ordered = sorted(
        (row for row in transitions if row.intent_id == intent.intent_id),
        key=lambda row: row.prepare_seq,
    )
    for row in ordered:
        source_receipts = receipts_by_head.get(row.original_head_sha)
        if not source_receipts:
            raise MergeQueueAuthorityError("transition source head has no preceding receipt authority")
        if row.complete:
            if not row.completion_receipt_id:
                raise MergeQueueAuthorityError("completed transition has no receipt authority")
            receipts_by_head[row.result_head_sha] = frozenset({row.completion_receipt_id})
        else:
            receipts_by_head[row.result_head_sha] = source_receipts
    return receipts_by_head.get(head, frozenset())


class IntentJournal:
    """Append-only two-phase merge-queue journal with deterministic crash recovery."""

    def __init__(
        self,
        *,
        repository: str,
        expected_actor: str,
        entries: Sequence[JournalEntry] = (),
        path: Path | None = None,
    ) -> None:
        self.repository = _require_repo(repository)
        self.expected_actor = _require_identifier(expected_actor, "expected_actor")
        self.path = path
        self._entries: list[JournalEntry] = list(entries)
        if self._entries:
            self.replay()

    @property
    def entries(self) -> tuple[JournalEntry, ...]:
        return tuple(self._entries)

    def _append(
        self,
        kind: JournalKind,
        payload: dict[str, Any],
        *,
        actor: str | None = None,
        created_at: str | None = None,
    ) -> JournalEntry:
        next_seq = (self._entries[-1].seq + 1) if self._entries else 1
        timestamp = created_at or _utc_now()
        if self._entries and timestamp < self._entries[-1].created_at:
            raise MergeQueueAuthorityError("journal timestamp regressed below previous entry")
        entry = JournalEntry(
            seq=next_seq,
            kind=kind,
            actor=actor or self.expected_actor,
            created_at=timestamp,
            payload=payload,
            integrity_sha256=_entry_integrity(kind, payload),
        )
        candidate_entries = [*self._entries, entry]
        self._validate_entries(candidate_entries)
        self._entries = candidate_entries
        if self.path is not None:
            self.save(self.path)
        return entry

    def save(self, path: Path | None = None) -> Path:
        target = path or self.path
        if target is None:
            raise MergeQueueAuthorityError("no path configured to persist journal")
        target.parent.mkdir(parents=True, exist_ok=True)
        lines = [canonical_json(entry) for entry in self._entries]
        target.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")
        return target

    @classmethod
    def load(cls, path: Path, *, repository: str, expected_actor: str) -> IntentJournal:
        if not path.exists():
            return cls(repository=repository, expected_actor=expected_actor, path=path)
        entries: list[JournalEntry] = []
        for line_number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not raw.strip():
                continue
            try:
                parsed = parse_json(raw)
                entry = JournalEntry.model_validate(parsed)
            except ValueError as exc:
                raise MergeQueueAuthorityError(f"corrupt journal entry at line {line_number}: {exc}") from exc
            entries.append(entry)
        return cls(repository=repository, expected_actor=expected_actor, entries=entries, path=path)

    def prepare_intent(
        self,
        *,
        pr_number: int,
        head_sha: str,
        base_sha: str,
        receipt_id: str,
        receipt_digest: str,
        actor: str | None = None,
        created_at: str | None = None,
    ) -> IntentRecord:
        iid = intent_id(self.repository, pr_number, head_sha)
        payload = {
            "schema_version": 1,
            "intent_id": iid,
            "repository": self.repository,
            "pr_number": pr_number,
            "head_sha": _require_sha(head_sha, "head_sha"),
            "base_sha": _require_sha(base_sha, "base_sha"),
            "receipt_id": _require_identifier(receipt_id, "receipt_id"),
            "receipt_digest": _require_digest(receipt_digest, "receipt_digest"),
        }
        self._append(INTENT_PREPARE, payload, actor=actor, created_at=created_at)
        intents, _ = self.replay()
        return next(row for row in intents if row.intent_id == iid)

    def cancel_intent(
        self,
        intent_key: str,
        *,
        reason: str,
        actor: str | None = None,
        created_at: str | None = None,
    ) -> IntentRecord:
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise MergeQueueAuthorityError("cancel reason must be non-empty text <= 500 chars")
        intents, _ = self.replay()
        target = next((row for row in intents if row.intent_id == intent_key), None)
        if target is None:
            raise MergeQueueAuthorityError(f"unknown intent_id {intent_key!r}")
        payload = {
            "schema_version": 1,
            "intent_id": target.intent_id,
            "repository": target.repository,
            "pr_number": target.pr_number,
            "head_sha": target.head_sha,
            "reason": reason.strip(),
        }
        self._append(INTENT_CANCEL, payload, actor=actor, created_at=created_at)
        updated_intents, _ = self.replay()
        return next(row for row in updated_intents if row.intent_id == intent_key)

    def prepare_transition(
        self,
        *,
        intent_key: str,
        target_main_sha: str,
        result_head_sha: str,
        result_tree_sha: str,
        previous_transition_id: str = "",
        source_head_sha: str | None = None,
        source_base_sha: str | None = None,
        actor: str | None = None,
        created_at: str | None = None,
    ) -> TransitionRecord:
        intents, transitions = self.replay()
        intent = next((row for row in intents if row.intent_id == intent_key), None)
        if intent is None:
            raise MergeQueueAuthorityError(f"unknown intent_id {intent_key!r}")
        if intent.cancelled:
            raise MergeQueueAuthorityError(f"cannot prepare transition for cancelled intent {intent_key!r}")
        prev: TransitionRecord | None = None
        if previous_transition_id:
            prev = next((row for row in transitions if row.transition_id == previous_transition_id), None)
            if prev is None or prev.intent_id != intent.intent_id:
                raise MergeQueueAuthorityError("previous_transition_id does not match intent")
        src_head = _require_sha(
            source_head_sha or (prev.result_head_sha if prev is not None else intent.head_sha),
            "source_head_sha",
        )
        src_base = _require_sha(
            source_base_sha or (prev.target_main_sha if prev is not None else intent.base_sha),
            "source_base_sha",
        )
        tid = transition_id(intent.intent_id, target_main_sha)
        payload = {
            "schema_version": 1,
            "transition_id": tid,
            "intent_id": intent.intent_id,
            "repository": intent.repository,
            "pr_number": intent.pr_number,
            "original_head_sha": src_head,
            "original_base_sha": src_base,
            "target_main_sha": _require_sha(target_main_sha, "target_main_sha"),
            "result_head_sha": _require_sha(result_head_sha, "result_head_sha"),
            "result_tree_sha": _require_sha(result_tree_sha, "result_tree_sha"),
            "previous_transition_id": previous_transition_id,
        }
        self._append(TRANSITION_PREPARE, payload, actor=actor, created_at=created_at)
        _, updated_transitions = self.replay()
        return next(row for row in updated_transitions if row.transition_id == tid)

    def complete_transition(
        self,
        *,
        transition_key: str,
        run_id: int,
        receipt_id: str,
        receipt_digest: str,
        actor: str | None = None,
        created_at: str | None = None,
    ) -> TransitionRecord:
        if type(run_id) is not int or run_id < 1:
            raise MergeQueueAuthorityError("run_id must be a positive integer")
        _, transitions = self.replay()
        prepared = next((row for row in transitions if row.transition_id == transition_key), None)
        if prepared is None:
            raise MergeQueueAuthorityError(f"unknown transition_id {transition_key!r}")
        payload = {
            "schema_version": 1,
            "transition_id": prepared.transition_id,
            "intent_id": prepared.intent_id,
            "repository": prepared.repository,
            "pr_number": prepared.pr_number,
            "prepare_seq": prepared.prepare_seq,
            "original_head_sha": prepared.original_head_sha,
            "original_base_sha": prepared.original_base_sha,
            "target_main_sha": prepared.target_main_sha,
            "result_head_sha": prepared.result_head_sha,
            "result_tree_sha": prepared.result_tree_sha,
            "previous_transition_id": prepared.previous_transition_id,
            "run_id": run_id,
            "receipt_id": _require_identifier(receipt_id, "receipt_id"),
            "receipt_digest": _require_digest(receipt_digest, "receipt_digest"),
        }
        self._append(TRANSITION_COMPLETION, payload, actor=actor, created_at=created_at)
        _, updated_transitions = self.replay()
        return next(row for row in updated_transitions if row.transition_id == transition_key)

    def _validate_entries(
        self, entries: Sequence[JournalEntry]
    ) -> tuple[tuple[IntentRecord, ...], tuple[TransitionRecord, ...]]:
        prev_seq = 0
        prev_ts = ""
        intent_prepares: dict[str, tuple[dict[str, Any], int, str]] = {}
        intent_cancels: dict[str, tuple[dict[str, Any], int, str]] = {}
        trans_prepares: dict[str, tuple[dict[str, Any], int, str]] = {}
        trans_completions: dict[str, tuple[dict[str, Any], int, str]] = {}

        for entry in entries:
            if entry.actor != self.expected_actor:
                raise MergeQueueAuthorityError(
                    f"journal entry {entry.seq} authored by unauthorized actor {entry.actor!r}"
                )
            if entry.seq != prev_seq + 1:
                raise MergeQueueAuthorityError(
                    f"journal sequence gap or reorder: expected {prev_seq + 1}, got {entry.seq}"
                )
            if prev_ts and entry.created_at < prev_ts:
                raise MergeQueueAuthorityError(f"journal timestamp regressed at seq {entry.seq}")
            if entry.integrity_sha256 != _entry_integrity(entry.kind, entry.payload):
                raise MergeQueueAuthorityError(f"journal integrity mismatch at seq {entry.seq}")
            prev_seq = entry.seq
            prev_ts = entry.created_at

            payload = entry.payload
            if payload.get("schema_version") != 1 or payload.get("repository") != self.repository:
                raise MergeQueueAuthorityError(f"journal entry {entry.seq} repository or schema mismatch")

            if entry.kind == INTENT_PREPARE:
                pr_number = payload.get("pr_number")
                if type(pr_number) is not int or pr_number < 1:
                    raise MergeQueueAuthorityError("INTENT_PREPARE pr_number must be positive int")
                head_sha = _require_sha(str(payload.get("head_sha") or ""), "head_sha")
                _require_sha(str(payload.get("base_sha") or ""), "base_sha")
                _require_identifier(str(payload.get("receipt_id") or ""), "receipt_id")
                _require_digest(str(payload.get("receipt_digest") or ""), "receipt_digest")
                expected_iid = intent_id(self.repository, pr_number, head_sha)
                if payload.get("intent_id") != expected_iid:
                    raise MergeQueueAuthorityError("intent_id is not deterministic")
                if expected_iid in intent_prepares:
                    raise MergeQueueAuthorityError(f"duplicate INTENT_PREPARE for {expected_iid}")
                intent_prepares[expected_iid] = (payload, entry.seq, entry.created_at)

            elif entry.kind == INTENT_CANCEL:
                iid = _require_identifier(str(payload.get("intent_id") or ""), "intent_id")
                prepared = intent_prepares.get(iid)
                if prepared is None:
                    raise MergeQueueAuthorityError(f"INTENT_CANCEL without prior prepare for {iid}")
                prep_payload, _, _ = prepared
                if (
                    payload.get("pr_number") != prep_payload["pr_number"]
                    or payload.get("head_sha") != prep_payload["head_sha"]
                ):
                    raise MergeQueueAuthorityError("INTENT_CANCEL binding mismatch")
                if iid in intent_cancels:
                    raise MergeQueueAuthorityError(f"duplicate INTENT_CANCEL for {iid}")
                intent_cancels[iid] = (payload, entry.seq, entry.created_at)

            elif entry.kind == TRANSITION_PREPARE:
                iid = _require_identifier(str(payload.get("intent_id") or ""), "intent_id")
                if iid not in intent_prepares:
                    raise MergeQueueAuthorityError(f"TRANSITION_PREPARE references unknown intent {iid}")
                target_main = _require_sha(str(payload.get("target_main_sha") or ""), "target_main_sha")
                _require_sha(str(payload.get("original_head_sha") or ""), "original_head_sha")
                _require_sha(str(payload.get("original_base_sha") or ""), "original_base_sha")
                _require_sha(str(payload.get("result_head_sha") or ""), "result_head_sha")
                _require_sha(str(payload.get("result_tree_sha") or ""), "result_tree_sha")
                expected_tid = transition_id(iid, target_main)
                if payload.get("transition_id") != expected_tid:
                    raise MergeQueueAuthorityError("transition_id is not deterministic")
                if expected_tid in trans_prepares:
                    raise MergeQueueAuthorityError(f"duplicate TRANSITION_PREPARE for {expected_tid}")
                if payload.get("pr_number") != intent_prepares[iid][0]["pr_number"]:
                    raise MergeQueueAuthorityError("TRANSITION_PREPARE PR number mismatch")
                trans_prepares[expected_tid] = (payload, entry.seq, entry.created_at)

            elif entry.kind == TRANSITION_COMPLETION:
                tid = _require_identifier(str(payload.get("transition_id") or ""), "transition_id")
                prepared_t = trans_prepares.get(tid)
                if prepared_t is None:
                    raise MergeQueueAuthorityError(f"TRANSITION_COMPLETION without prepare for {tid}")
                if tid in trans_completions:
                    raise MergeQueueAuthorityError(f"duplicate TRANSITION_COMPLETION for {tid}")
                prep_payload, prep_seq, _ = prepared_t
                if payload.get("prepare_seq") != prep_seq:
                    raise MergeQueueAuthorityError("TRANSITION_COMPLETION prepare_seq mismatch")
                for key in (
                    "intent_id",
                    "repository",
                    "pr_number",
                    "original_head_sha",
                    "original_base_sha",
                    "target_main_sha",
                    "result_head_sha",
                    "result_tree_sha",
                    "previous_transition_id",
                ):
                    if payload.get(key) != prep_payload.get(key):
                        raise MergeQueueAuthorityError(f"TRANSITION_COMPLETION field {key!r} mismatches prepare")
                run_id = payload.get("run_id")
                if type(run_id) is not int or run_id < 1:
                    raise MergeQueueAuthorityError("TRANSITION_COMPLETION run_id must be positive int")
                _require_identifier(str(payload.get("receipt_id") or ""), "receipt_id")
                _require_digest(str(payload.get("receipt_digest") or ""), "receipt_digest")
                trans_completions[tid] = (payload, entry.seq, entry.created_at)

        intents: list[IntentRecord] = []
        for iid, (payload, seq, created_at) in sorted(intent_prepares.items(), key=lambda kv: kv[1][1]):
            cancel = intent_cancels.get(iid)
            intents.append(
                IntentRecord(
                    intent_id=iid,
                    repository=self.repository,
                    pr_number=int(payload["pr_number"]),
                    head_sha=str(payload["head_sha"]),
                    base_sha=str(payload["base_sha"]),
                    receipt_id=str(payload["receipt_id"]),
                    receipt_digest=str(payload["receipt_digest"]),
                    prepare_seq=seq,
                    created_at=created_at,
                    cancelled=cancel is not None,
                    cancel_reason=str(cancel[0]["reason"]) if cancel is not None else "",
                )
            )

        transitions: list[TransitionRecord] = []
        for tid, (payload, seq, created_at) in sorted(trans_prepares.items(), key=lambda kv: kv[1][1]):
            comp = trans_completions.get(tid)
            transitions.append(
                TransitionRecord(
                    transition_id=tid,
                    intent_id=str(payload["intent_id"]),
                    repository=self.repository,
                    pr_number=int(payload["pr_number"]),
                    original_head_sha=str(payload["original_head_sha"]),
                    original_base_sha=str(payload["original_base_sha"]),
                    target_main_sha=str(payload["target_main_sha"]),
                    result_head_sha=str(payload["result_head_sha"]),
                    result_tree_sha=str(payload["result_tree_sha"]),
                    previous_transition_id=str(payload.get("previous_transition_id") or ""),
                    prepare_seq=seq,
                    prepare_created_at=created_at,
                    completion_seq=comp[1] if comp is not None else None,
                    completion_created_at=comp[2] if comp is not None else None,
                    completion_run_id=int(comp[0]["run_id"]) if comp is not None else None,
                    completion_receipt_id=str(comp[0]["receipt_id"]) if comp is not None else None,
                    completion_receipt_digest=str(comp[0]["receipt_digest"]) if comp is not None else None,
                )
            )

        # Verify every intent's transition chain is linear and non-forking.
        by_id = {row.transition_id: row for row in transitions}
        roots_by_intent: dict[str, int] = {}
        children_by_id: dict[str, int] = {}
        for row in transitions:
            if not row.previous_transition_id:
                roots_by_intent[row.intent_id] = roots_by_intent.get(row.intent_id, 0) + 1
                if roots_by_intent[row.intent_id] > 1:
                    raise MergeQueueAuthorityError(f"intent {row.intent_id} has multiple transition roots")
                continue
            prev = by_id.get(row.previous_transition_id)
            if prev is None or prev.intent_id != row.intent_id:
                raise MergeQueueAuthorityError("transition predecessor missing or belongs to another intent")
            if (
                prev.prepare_seq >= row.prepare_seq
                or prev.target_main_sha == row.target_main_sha
                or row.original_head_sha not in {prev.original_head_sha, prev.result_head_sha}
            ):
                raise MergeQueueAuthorityError("transition revision chain binding is invalid")
            children_by_id[prev.transition_id] = children_by_id.get(prev.transition_id, 0) + 1
            if children_by_id[prev.transition_id] > 1:
                raise MergeQueueAuthorityError(f"transition revision chain forks at {prev.transition_id}")

        return tuple(intents), tuple(transitions)

    def replay(self) -> tuple[tuple[IntentRecord, ...], tuple[TransitionRecord, ...]]:
        """Validate and reconstruct durable intents and transitions from the append-only log."""
        return self._validate_entries(self._entries)

    def select_candidate(
        self,
        live_prs: Sequence[LivePullRequest],
        *,
        skip_intent_ids: Sequence[str] = (),
    ) -> tuple[IntentRecord | None, LivePullRequest | None, TransitionRecord | None, str]:
        """Select the oldest active intent in FIFO journal order without starvation."""
        intents, transitions = self.replay()
        live_by_pr: dict[int, LivePullRequest] = {}
        for pr in live_prs:
            if pr.pr_number in live_by_pr:
                raise MergeQueueAuthorityError(f"duplicate live snapshot for PR #{pr.pr_number}")
            live_by_pr[pr.pr_number] = pr

        transitions_by_intent: dict[str, list[TransitionRecord]] = {}
        for tr in transitions:
            transitions_by_intent.setdefault(tr.intent_id, []).append(tr)
        latest_transition = {
            iid: max(rows, key=lambda r: r.prepare_seq) for iid, rows in transitions_by_intent.items()
        }
        skipped = frozenset(skip_intent_ids)

        for intent in intents:
            if intent.cancelled or intent.intent_id in skipped:
                continue
            live = live_by_pr.get(intent.pr_number)
            active_tr: TransitionRecord | None = latest_transition.get(intent.intent_id)
            if live is None:
                return intent, None, active_tr, "intent PR is missing or closed"
            accepted_heads = {intent.head_sha}
            if active_tr is not None:
                accepted_heads.add(active_tr.original_head_sha)
                accepted_heads.add(active_tr.result_head_sha)
            accepted_receipts = (
                _accepted_receipts_for_head(intent, transitions_by_intent.get(intent.intent_id, ()), live.head_sha)
                if _SHA.fullmatch(live.head_sha)
                else frozenset()
            )
            reasons: list[str] = []
            if not live.open:
                reasons.append("PR is closed")
            if live.draft:
                reasons.append("PR is draft")
            if live.repository != intent.repository:
                reasons.append("repository moved")
            if live.head_sha not in accepted_heads:
                reasons.append("head moved outside accepted transition")
            if _SHA.fullmatch(live.base_sha) is None:
                reasons.append("base SHA is malformed")
            if live.receipt_id and live.receipt_id not in accepted_receipts:
                reasons.append("candidate receipt moved")
            if not reasons and live.proof_state == "malformed":
                reasons.append("candidate proof is permanently malformed")
            return intent, live, active_tr, "; ".join(reasons)
        return None, None, None, ""

    def reconcile(
        self,
        live_prs: Sequence[LivePullRequest],
        *,
        current_main_sha: str,
        active_ready_intent_id: str = "",
        active_ready_head_sha: str = "",
        skip_intent_ids: Sequence[str] = (),
    ) -> QueueDecision:
        """Compute the exact next crash-safe queue action for the current repository snapshot."""
        current_main = _require_sha(current_main_sha, "current_main_sha")
        intent, live, transition, invalid_reason = self.select_candidate(
            live_prs, skip_intent_ids=skip_intent_ids
        )
        if intent is None:
            return QueueDecision(action="IDLE", reason="no active intent is pending")
        tid = transition.transition_id if transition is not None else ""
        if live is None or invalid_reason:
            return QueueDecision(
                action="EVICT_INVALID",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason=invalid_reason or "intent PR is missing",
            )

        state = live.mergeable_state.lower()

        def proven_mergeable() -> bool:
            return state == "clean" or (state in {"blocked", "unstable"} and live.mergeable is True)

        def can_integrate() -> bool:
            return state in {"behind", "dirty"} or proven_mergeable()

        def ready_for_merge() -> bool:
            return live.contains_current_main is True and proven_mergeable()

        if live.proof_state == "ambiguous":
            return QueueDecision(
                action="WAIT_EVIDENCE",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason="candidate proof is ambiguous",
            )
        if active_ready_intent_id:
            if active_ready_intent_id == intent.intent_id and active_ready_head_sha == live.head_sha:
                return QueueDecision(
                    action="WAIT_SAME",
                    intent_id=intent.intent_id,
                    transition_id=tid,
                    reason="same candidate already holds ready lease",
                )
            return QueueDecision(
                action="WAIT_SAME",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason="another ready lease drains first",
            )
        if state == "dirty" and live.contains_current_main is True:
            return QueueDecision(
                action="EVICT_INVALID",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason="candidate conflicts with current main",
            )
        if live.proof_state == "pending":
            if transition is not None and not transition.complete:
                return QueueDecision(
                    action="WAIT_EVIDENCE",
                    intent_id=intent.intent_id,
                    transition_id=tid,
                    reason="incomplete transition is waiting for exact receipt evidence",
                )
            return QueueDecision(
                action="SKIP_PENDING",
                intent_id=intent.intent_id,
                reason="pending proof is skipped for this pass",
            )
        if live.proof_state == "failed":
            if (
                transition is not None
                and transition.target_main_sha == current_main
                and live.head_sha == transition.original_head_sha
                and can_integrate()
            ):
                return QueueDecision(
                    action="PUSH_PREPARED_HEAD",
                    intent_id=intent.intent_id,
                    transition_id=tid,
                    reason="prepared retry is CAS-bound to original head",
                )
            return QueueDecision(
                action="SKIP_RETRYABLE",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason="candidate proof failed on current head",
            )
        if live.head_sha == current_main:
            return QueueDecision(
                action="EVICT_INVALID",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason="candidate head already equals main",
            )
        if transition is None:
            if live.contains_current_main is False and can_integrate():
                return QueueDecision(
                    action="PREPARE_HEAD_UPDATE",
                    intent_id=intent.intent_id,
                    reason="candidate is behind current main",
                )
            if ready_for_merge():
                return QueueDecision(
                    action="PROMOTE_READY",
                    intent_id=intent.intent_id,
                    reason="exact candidate contains current main",
                )
            return QueueDecision(
                action="WAIT_EVIDENCE",
                intent_id=intent.intent_id,
                reason="candidate ancestry or mergeability is unsettled",
            )
        if live.head_sha == transition.result_head_sha and not transition.complete:
            if not live.fresh_proof:
                return QueueDecision(
                    action="AWAIT_FRESH_PROOF",
                    intent_id=intent.intent_id,
                    transition_id=tid,
                    reason="pushed transition head awaits fresh exact proof",
                )
            return QueueDecision(
                action="COMPLETE_TRANSITION",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason="fresh exact proof settles prepared transition",
            )
        if transition.target_main_sha != current_main:
            return QueueDecision(
                action="PREPARE_REBIND_TRANSITION",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason="main advanced past prepared target; append deterministic revision",
            )
        if live.head_sha == transition.original_head_sha:
            if not can_integrate():
                return QueueDecision(
                    action="WAIT_EVIDENCE",
                    intent_id=intent.intent_id,
                    transition_id=tid,
                    reason="prepared push waits for stable mergeability",
                )
            return QueueDecision(
                action="PUSH_PREPARED_HEAD",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason="prepared transition head is ready for CAS push",
            )
        if live.head_sha != transition.result_head_sha:
            return QueueDecision(
                action="EVICT_INVALID",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason="live head matches neither original nor prepared head",
            )
        if not ready_for_merge():
            return QueueDecision(
                action="WAIT_EVIDENCE",
                intent_id=intent.intent_id,
                transition_id=tid,
                reason="completed transition ancestry or mergeability is unsettled",
            )
        return QueueDecision(
            action="PROMOTE_READY",
            intent_id=intent.intent_id,
            transition_id=tid,
            reason="completed transition is eligible to merge",
        )


# --------------------------------------------------------------------------- #
# 3. Cross-PR behavioral-claims conflict detector
# --------------------------------------------------------------------------- #


class BehavioralClaim(BaseModel):
    """One path-scoped invariant declared in canonical ``behavioral_claims.yaml``."""

    model_config = _STRICT

    key: str = Field(min_length=1, max_length=128)
    canonical_value: str = Field(min_length=1)
    affected_paths: tuple[str, ...] = Field(min_length=1)
    owner_surface: str = ""
    description: str = ""

    @field_validator("affected_paths")
    @classmethod
    def _v_patterns(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for pattern in value:
            validate_pattern(pattern)
        return value


class ClaimsRegistry(BaseModel):
    """Canonical registry of behavioral invariants for a repository."""

    model_config = _STRICT

    version: Literal[1] = 1
    claims: dict[str, BehavioralClaim]

    @model_validator(mode="after")
    def _keys_match(self) -> ClaimsRegistry:
        for map_key, claim in self.claims.items():
            if map_key != claim.key:
                raise ValueError(f"claim map key {map_key!r} does not match claim.key {claim.key!r}")
        return self


class PullRequestClaims(BaseModel):
    """One open pull request's changed files, declared behavioral claims, and peer dispositions."""

    model_config = _STRICT

    pr_number: int = Field(gt=0)
    head_sha: str
    changed_files: tuple[str, ...] = ()
    declared_claims: dict[str, str] = Field(default_factory=dict)
    title: str = ""
    dispositions: dict[int, str] = Field(default_factory=dict)

    @field_validator("head_sha")
    @classmethod
    def _v_head(cls, value: str) -> str:
        return _require_sha(value, "head_sha")

    @field_validator("changed_files")
    @classmethod
    def _v_paths(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        for path in value:
            validate_path(path)
        return value

    @field_validator("dispositions")
    @classmethod
    def _v_dispositions(cls, value: dict[int, str]) -> dict[int, str]:
        for peer_pr, peer_head in value.items():
            if type(peer_pr) is not int or peer_pr < 1:
                raise ValueError("disposition PR number must be positive int")
            _require_sha(peer_head, f"disposition head_sha for PR #{peer_pr}")
        return value


class ClaimIssue(BaseModel):
    """Single-PR validation finding against canonical ``behavioral_claims.yaml``."""

    model_config = _STRICT

    code: ClaimIssueCode
    claim: str
    message: str


class ClaimConflict(BaseModel):
    """Cross-PR conflict detected between two parallel pull requests."""

    model_config = _STRICT

    pr_a: int = Field(gt=0)
    pr_b: int = Field(gt=0)
    claim: str
    kind: ConflictKind
    value_a: str | None
    value_b: str | None
    overlapping_paths: tuple[str, ...] = ()
    dispositioned: bool = False
    detail: str


def _parse_yaml_scalar(raw: str) -> Any:
    text = raw.strip()
    if not text:
        return ""
    if text[0] in {'"', "'"}:
        if len(text) >= 2 and text[-1] == text[0]:
            if text[0] == '"':
                return json.loads(text)
            return text[1:-1].replace("''", "'")
        raise MergeQueueAuthorityError(f"unterminated quoted string in YAML: {raw!r}")
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        if not inner:
            return []
        return [_parse_yaml_scalar(part) for part in inner.split(",")]
    if text.isdigit():
        return int(text)
    if text in {"true", "True"}:
        return True
    if text in {"false", "False"}:
        return False
    if text in {"null", "Null", "~"}:
        return None
    return text


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double and (idx == 0 or line[idx - 1].isspace()):
            return line[:idx].rstrip()
    return line.rstrip()


def _parse_simple_yaml(text: str) -> dict[str, Any]:
    """Minimal strict parser for ``behavioral_claims.yaml`` when PyYAML is not installed."""
    stripped = text.lstrip()
    if stripped.startswith("{"):
        parsed = parse_json(text)
        if not isinstance(parsed, dict):
            raise MergeQueueAuthorityError("behavioral_claims.yaml root must be a mapping")
        return parsed

    raw_lines: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_yaml_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        raw_lines.append((indent, cleaned.strip()))

    def parse_block(index: int, min_indent: int) -> tuple[Any, int]:
        if index >= len(raw_lines):
            return {}, index
        indent, first = raw_lines[index]
        if first.startswith("- "):
            items: list[Any] = []
            while index < len(raw_lines) and raw_lines[index][0] == indent and raw_lines[index][1].startswith("- "):
                item_text = raw_lines[index][1][2:].strip()
                items.append(_parse_yaml_scalar(item_text))
                index += 1
            return items, index
        mapping: dict[str, Any] = {}
        while index < len(raw_lines):
            cur_indent, content = raw_lines[index]
            if cur_indent < min_indent:
                break
            if cur_indent != indent:
                raise MergeQueueAuthorityError(f"unexpected indentation in YAML near {content!r}")
            if ":" not in content:
                raise MergeQueueAuthorityError(f"expected key: value in YAML near {content!r}")
            key_raw, _, rest = content.partition(":")
            key = str(_parse_yaml_scalar(key_raw))
            if key in mapping:
                raise MergeQueueAuthorityError(f"duplicate YAML key {key!r}")
            rest = rest.strip()
            index += 1
            if rest:
                mapping[key] = _parse_yaml_scalar(rest)
            elif index < len(raw_lines) and raw_lines[index][0] > indent:
                nested, index = parse_block(index, raw_lines[index][0])
                mapping[key] = nested
            else:
                mapping[key] = {}
        return mapping, index

    result, end_index = parse_block(0, 0)
    if end_index != len(raw_lines) or not isinstance(result, dict):
        raise MergeQueueAuthorityError("behavioral_claims.yaml root must be a mapping")
    return result


def load_behavioral_claims(source: str | bytes | Path) -> ClaimsRegistry:
    """Parse canonical ``behavioral_claims.yaml`` (YAML or JSON) into :class:`ClaimsRegistry`."""
    if isinstance(source, Path):
        text = source.read_text(encoding="utf-8")
    elif isinstance(source, bytes):
        text = source.decode("utf-8")
    else:
        text = source

    raw_doc = _parse_simple_yaml(text)
    version = raw_doc.get("version", 1)
    if type(version) is not int or version != 1:
        raise MergeQueueAuthorityError(f"unsupported behavioral_claims version: {version!r}")
    raw_claims = raw_doc.get("claims")
    if not isinstance(raw_claims, Mapping):
        raise MergeQueueAuthorityError("behavioral_claims.yaml must define a 'claims' mapping")

    claims: dict[str, BehavioralClaim] = {}
    for key, row in raw_claims.items():
        if not isinstance(row, Mapping):
            raise MergeQueueAuthorityError(f"claim {key!r} must be a mapping")
        paths = row.get("affected_paths")
        if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
            raise MergeQueueAuthorityError(f"claim {key!r} must define a list of affected_paths")
        try:
            claims[str(key)] = BehavioralClaim(
                key=str(key),
                canonical_value=str(row.get("canonical_value") or "").strip(),
                affected_paths=tuple(paths),
                owner_surface=str(row.get("owner_surface") or "").strip(),
                description=str(row.get("description") or "").strip(),
            )
        except ValueError as exc:
            raise MergeQueueAuthorityError(f"invalid claim {key!r}: {exc}") from exc
    return ClaimsRegistry(version=1, claims=claims)


def required_claims_for_paths(
    changed_files: Iterable[str],
    registry: ClaimsRegistry,
) -> dict[str, str]:
    """Return canonical claims whose ``affected_paths`` match any file in ``changed_files``."""
    files = tuple(changed_files)
    required: dict[str, str] = {}
    for key in sorted(registry.claims):
        claim = registry.claims[key]
        if any(match_path(pattern, path) for pattern in claim.affected_paths for path in files):
            required[key] = claim.canonical_value
    return required


def validate_pr_claims(
    pr: PullRequestClaims,
    registry: ClaimsRegistry,
) -> list[ClaimIssue]:
    """Validate one PR's declared behavioral claims against the canonical registry."""
    issues: list[ClaimIssue] = []
    for key, value in sorted(pr.declared_claims.items()):
        claim = registry.claims.get(key)
        if claim is None:
            issues.append(
                ClaimIssue(
                    code="unknown_claim",
                    claim=key,
                    message=f"PR #{pr.pr_number} declares unknown behavioral claim {key!r}",
                )
            )
        elif value.strip() != claim.canonical_value:
            issues.append(
                ClaimIssue(
                    code="noncanonical_claim",
                    claim=key,
                    message=(
                        f"PR #{pr.pr_number} declares {key!r}={value!r}; "
                        f"canonical value is {claim.canonical_value!r}"
                    ),
                )
            )
    for key, canonical in required_claims_for_paths(pr.changed_files, registry).items():
        if key not in pr.declared_claims:
            owner = registry.claims[key].owner_surface or "owning surface"
            issues.append(
                ClaimIssue(
                    code="missing_required_claim",
                    claim=key,
                    message=(
                        f"PR #{pr.pr_number} touches paths governed by {key!r}={canonical!r} "
                        f"({owner}) without declaring it"
                    ),
                )
            )
    return issues


def detect_claim_conflicts(
    pull_requests: Sequence[PullRequestClaims],
    registry: ClaimsRegistry,
) -> list[ClaimConflict]:
    """Detect contradictory or uncoordinated behavioral claims across parallel PRs."""
    ordered = sorted(pull_requests, key=lambda pr: pr.pr_number)
    seen_numbers: set[int] = set()
    for pr in ordered:
        if pr.pr_number in seen_numbers:
            raise MergeQueueAuthorityError(f"duplicate pull request #{pr.pr_number}")
        seen_numbers.add(pr.pr_number)

    conflicts: list[ClaimConflict] = []
    for idx, pr_a in enumerate(ordered):
        for pr_b in ordered[idx + 1 :]:
            candidate_keys = sorted(
                set(pr_a.declared_claims)
                | set(pr_b.declared_claims)
                | set(required_claims_for_paths(pr_a.changed_files, registry))
                | set(required_claims_for_paths(pr_b.changed_files, registry))
            )
            for key in candidate_keys:
                claim = registry.claims.get(key)
                patterns = claim.affected_paths if claim is not None else ()
                paths_a = {p for p in pr_a.changed_files if any(match_path(g, p) for g in patterns)}
                paths_b = {p for p in pr_b.changed_files if any(match_path(g, p) for g in patterns)}
                direct_overlap = tuple(sorted((set(pr_a.changed_files) & set(pr_b.changed_files)) | (paths_a & paths_b)))

                val_a = pr_a.declared_claims.get(key)
                val_b = pr_b.declared_claims.get(key)
                in_a = val_a is not None or bool(paths_a)
                in_b = val_b is not None or bool(paths_b)
                if not (in_a and in_b):
                    continue

                if val_a is not None and val_b is not None and val_a != val_b:
                    conflicts.append(
                        ClaimConflict(
                            pr_a=pr_a.pr_number,
                            pr_b=pr_b.pr_number,
                            claim=key,
                            kind="claim_value_conflict",
                            value_a=val_a,
                            value_b=val_b,
                            overlapping_paths=direct_overlap or tuple(sorted(paths_a | paths_b)),
                            dispositioned=False,
                            detail=(
                                f"PR #{pr_a.pr_number} claims {key}={val_a!r} while "
                                f"PR #{pr_b.pr_number} claims {key}={val_b!r}"
                            ),
                        )
                    )
                    continue

                if (val_a is None) != (val_b is None):
                    missing_pr = pr_a.pr_number if val_a is None else pr_b.pr_number
                    declaring_pr = pr_b.pr_number if val_a is None else pr_a.pr_number
                    conflicts.append(
                        ClaimConflict(
                            pr_a=pr_a.pr_number,
                            pr_b=pr_b.pr_number,
                            claim=key,
                            kind="undeclared_claim_overlap",
                            value_a=val_a,
                            value_b=val_b,
                            overlapping_paths=direct_overlap or tuple(sorted(paths_a | paths_b)),
                            dispositioned=False,
                            detail=(
                                f"PR #{missing_pr} modifies paths governed by {key!r} without declaring "
                                f"the claim declared by PR #{declaring_pr}"
                            ),
                        )
                    )
                    continue

                # Both PRs touch or declare the same claim with the same value (or both undeclared on overlapping paths).
                dispositioned = (
                    pr_a.dispositions.get(pr_b.pr_number) == pr_b.head_sha
                    or pr_b.dispositions.get(pr_a.pr_number) == pr_a.head_sha
                )
                conflicts.append(
                    ClaimConflict(
                        pr_a=pr_a.pr_number,
                        pr_b=pr_b.pr_number,
                        claim=key,
                        kind="concurrent_claim_overlap",
                        value_a=val_a,
                        value_b=val_b,
                        overlapping_paths=direct_overlap or tuple(sorted(paths_a | paths_b)),
                        dispositioned=dispositioned,
                        detail=(
                            f"PR #{pr_a.pr_number} and PR #{pr_b.pr_number} concurrently affect "
                            f"claim {key!r}"
                            + (" (dispositioned at exact head)" if dispositioned else "")
                        ),
                    )
                )
    return conflicts
