"""Phactory policy and decision engine.

The engine answers, for one change under one approved policy: who directly owns
the changed paths, which rules the change triggers and why, what each triggered
obligation still needs, and whether the merge and delivery stages are ready,
pending (incomplete) or blocked (a required observation failed).

Records (persisted format version 1, canonical JSON via :func:`canonical_json`):

* ``Policy``      surfaces (owner, owned path globs, expertise, provenance) and
                  rules (trigger globs, responsible surfaces, kind, stage, question).
* ``Change``      repository identity, base and head commits, and one entry per
                  changed path (both endpoints of a rename).
* ``Observation`` one result for one obligation fingerprint, from one actor.
* ``Decision``    the computed outcome. ``decide`` is pure and deterministic.

Semantics that callers rely on
------------------------------
Globs are repository-relative, ``/``-separated and case-sensitive. ``*`` matches
any run of characters inside one segment, ``?`` exactly one character inside one
segment, and ``**`` (only as a whole segment) zero or more segments; a trailing
``/**`` matches one or more segments, i.e. everything below a directory but not
a file of that name. A rule's ``paths`` are OR-ed: one rule spanning several
directories expresses a cross-surface invariant. Character classes, negation and
escapes are rejected rather than silently treated as literals.

Ownership precedence: a changed path belongs to the surface(s) whose best
matching pattern is most specific (more literal segments, then more literal
characters, then fewer ``**`` segments, then fewer wildcards). Equally specific
matches from different surfaces co-own the path; the decision lists every owner
and every overridden match. A path no surface matches is reported in
``unowned_paths`` and keeps both stages pending until the policy models it.
Ownership alone never creates a review obligation; only rules do.

Fingerprints bind an observation to exactly what was judged: the repository,
the rule's material fields (id, kind, stage, question), for review rules the
id/owner/expertise of every surface the rule names (who judges, and on what
expertise), the matched paths with their Git change representation and, for a
rule with ``evidence_paths``, the identity of each evidence file at the
candidate head. Rule title/source, trigger globs, surface paths, other rules
and other surfaces, unmatched files and commit ids are not inputs, so an
unrelated commit or policy edit carries an earlier observation forward (its
original ``head`` is kept as provenance) while a material change reopens only
the affected obligations. Check and destination results do not depend on who is
responsible for them, so a surface owner or expertise edit reopens reviews only.
A destination rule's ``verifier`` is part of its fingerprint only when set, so
setting, changing or clearing it reopens that destination obligation alone.

Two fingerprint schemes exist. ``phactory.obligation.v1`` is used, unchanged,
for review rules without ``evidence_paths`` so that earlier review evidence
stays bound. Every other rule uses ``phactory.obligation.v2``.

Evidence files ("triggered by X, judged using Y"): a rule's ``paths`` decide
whether it applies; its optional ``evidence_paths`` name exact files the
judgment also reads. ``Change.evidence`` carries each file's state at the
candidate head: ``present`` (Git mode and object id), ``absent`` (positively
verified not in the head tree) or ``planned`` (no commit exists yet). A path
the change does not carry is *unresolved*: the obligation stays pending and no
observation can satisfy it, because an unobserved input is never a pass.

Observation sequences are order-independent. Per responsible party, among
observations on the current fingerprint: any ``failed`` makes the result failed
(a later ``passed`` on identical inputs is a conflicting result and does not
clear it; change the material inputs to obtain a fresh obligation); otherwise
any ``passed`` passes; otherwise ``skipped``; with none, pending. Skipped is
never a pass. Review rules require a passing result from every distinct owner
of the surfaces they name, and review observations from anyone else are
rejected. A destination rule may name one ``verifier`` role; then only that
role's observations count and others are rejected as ``unauthorized_actor``.
Otherwise check and destination observations may come from any actor. Actor
names are role labels the caller asserts: the engine does not authenticate
observations, and a named verifier is not deployment authority or hosted
evidence. Evidence produced locally is only a local claim; in CI the caller
must supply observations from a trusted source.

The policy contains no commands and the engine never executes anything.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from functools import cache, lru_cache
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    field_validator,
    model_serializer,
    model_validator,
)

__all__ = [
    "FINGERPRINT_SCHEME",
    "PLANNED",
    "SCHEMA_VERSION",
    "AbsentEvidence",
    "Change",
    "Decision",
    "Evidence",
    "EvidenceFileState",
    "EvidenceInput",
    "FileChange",
    "Obligation",
    "Observation",
    "PathOwner",
    "PathOwnership",
    "PlannedEvidence",
    "Policy",
    "PresentEvidence",
    "RejectedObservation",
    "Rule",
    "Surface",
    "Trigger",
    "canonical_json",
    "decide",
    "load_change",
    "load_observations",
    "load_policy",
    "match_path",
    "parse_file_change",
    "parse_json",
    "pattern_specificity",
    "policy_digest",
    "required_evidence_paths",
    "validate_evidence_path",
    "validate_path",
    "validate_pattern",
]

SCHEMA_VERSION = 1
FINGERPRINT_SCHEME = "phactory.obligation.v1"
FINGERPRINT_SCHEME_V2 = "phactory.obligation.v2"

Kind = Literal["review", "check", "destination"]
Stage = Literal["merge", "delivery"]
ObservationStatus = Literal["passed", "failed", "skipped"]
ObligationStatus = Literal["pending", "passed", "failed", "skipped"]
StageStatus = Literal["ready", "pending", "blocked"]
RejectionReason = Literal[
    "unknown_rule", "not_triggered", "unauthorized_actor", "fingerprint_mismatch", "unresolved_evidence"
]
EvidenceInputState = Literal["present", "absent", "planned", "unresolved"]
# Every Git tree entry mode: regular, executable, symlink, directory, submodule.
TreeMode = Literal["100644", "100755", "120000", "040000", "160000"]

# --------------------------------------------------------------------------- #
# Scalar validation
# --------------------------------------------------------------------------- #

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def _identifier(value: str) -> str:
    if not _IDENTIFIER.fullmatch(value):
        raise ValueError(
            f"invalid identifier {value!r}: use 1-128 letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    return value


def _name(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    if value != value.strip():
        raise ValueError(f"{value!r} has leading or trailing whitespace")
    if _CONTROL.search(value):
        raise ValueError(f"{value!r} contains control characters")
    return value


def _text(value: str) -> str:
    if not value.strip():
        raise ValueError("must not be blank")
    if "\x00" in value:
        raise ValueError("must not contain NUL")
    return value


def _sha(value: str) -> str:
    if not _SHA.fullmatch(value):
        raise ValueError(f"{value!r} is not a full lowercase Git object id (40 or 64 hex characters)")
    return value


def _digest(value: str) -> str:
    if not _DIGEST.fullmatch(value):
        raise ValueError(f"{value!r} is not a lowercase SHA-256 hex digest")
    return value


def _unique(values: list[str]) -> list[str]:
    seen: set[str] = set()
    for value in values:
        if value in seen:
            raise ValueError(f"duplicate entry {value!r}")
        seen.add(value)
    return values


def _structural_path_errors(value: str, what: str) -> str:
    if not value:
        raise ValueError(f"{what} must not be empty")
    if _CONTROL.search(value):
        raise ValueError(f"{what} {value!r} contains control characters")
    if "\\" in value:
        raise ValueError(f"{what} {value!r} must use '/' separators and no backslashes")
    if value.startswith("/"):
        raise ValueError(f"{what} {value!r} must be repository-relative")
    for segment in value.split("/"):
        if segment == "":
            raise ValueError(f"{what} {value!r} has an empty segment (leading, trailing or doubled '/')")
        if segment in (".", ".."):
            raise ValueError(f"{what} {value!r} must not contain '.' or '..' segments")
        if segment == ".git":
            raise ValueError(f"{what} {value!r} must not address the .git directory")
    return value


def validate_path(value: str) -> str:
    """Validate a canonical repository-relative path as Git reports it."""
    return _structural_path_errors(value, "path")


def validate_evidence_path(value: str) -> str:
    """Validate an exact evidence file path: a safe path with no glob characters."""
    _structural_path_errors(value, "evidence path")
    if value != value.strip():
        raise ValueError(f"evidence path {value!r} has leading or trailing whitespace")
    if any(ch in value for ch in "*?[]"):
        raise ValueError(f"evidence path {value!r} must name one exact file; globs are not supported")
    return value


def validate_pattern(value: str) -> str:
    """Validate a supported repository-relative glob (see module docs)."""
    if value != value.strip():
        raise ValueError(f"pattern {value!r} has leading or trailing whitespace")
    _structural_path_errors(value, "pattern")
    if value.startswith("!"):
        raise ValueError(f"pattern {value!r}: negation is not supported")
    if "[" in value or "]" in value:
        raise ValueError(f"pattern {value!r}: character classes are not supported")
    previous = None
    for segment in value.split("/"):
        if "**" in segment and segment != "**":
            raise ValueError(f"pattern {value!r}: '**' must be a whole path segment")
        if segment == "**" and previous == "**":
            raise ValueError(f"pattern {value!r}: repeated '**' segments are not canonical")
        previous = segment
    return value


Identifier = Annotated[str, AfterValidator(_identifier)]
Name = Annotated[str, AfterValidator(_name)]
Text = Annotated[str, AfterValidator(_text)]
Sha = Annotated[str, AfterValidator(_sha)]
Digest = Annotated[str, AfterValidator(_digest)]
Pattern = Annotated[str, AfterValidator(validate_pattern)]
RepoPath = Annotated[str, AfterValidator(validate_path)]
EvidencePath = Annotated[str, AfterValidator(validate_evidence_path)]
EvidencePathList = Annotated[list[EvidencePath], AfterValidator(_unique)]
PatternList = Annotated[list[Pattern], Field(min_length=1), AfterValidator(_unique)]
IdentifierList = Annotated[list[Identifier], Field(min_length=1), AfterValidator(_unique)]

_INPUT = ConfigDict(extra="forbid", strict=True, frozen=True)
_OUTPUT = ConfigDict(extra="forbid", strict=True, frozen=True)

# --------------------------------------------------------------------------- #
# Glob matching
# --------------------------------------------------------------------------- #

_DOUBLE = "**"


@lru_cache(maxsize=4096)
def _compile_segment(segment: str) -> re.Pattern[str]:
    regex = "".join(
        ".*" if ch == "*" else "." if ch == "?" else re.escape(ch) for ch in segment
    )
    return re.compile(regex, re.DOTALL)


@lru_cache(maxsize=4096)
def _compile_pattern(pattern: str) -> tuple[str | re.Pattern[str], ...]:
    validate_pattern(pattern)
    return tuple(
        _DOUBLE if segment == _DOUBLE else _compile_segment(segment)
        for segment in pattern.split("/")
    )


def match_path(pattern: str, path: str) -> bool:
    """Return whether a repository-relative path matches a supported glob."""
    parts = _compile_pattern(pattern)
    segments = path.split("/")
    last = len(parts) - 1

    @cache
    def matches(i: int, j: int) -> bool:
        if i == len(parts):
            return j == len(segments)
        part = parts[i]
        if part == _DOUBLE:
            if i == last:
                return j < len(segments)  # trailing '/**': one or more segments
            return any(matches(i + 1, k) for k in range(j, len(segments) + 1))
        assert isinstance(part, re.Pattern)
        return j < len(segments) and part.fullmatch(segments[j]) is not None and matches(i + 1, j + 1)

    return matches(0, 0)


def pattern_specificity(pattern: str) -> tuple[int, int, int, int]:
    """Sort key for ownership precedence; a larger tuple is more specific."""
    segments = validate_pattern(pattern).split("/")
    plain = [s for s in segments if s != _DOUBLE]
    literal_segments = sum(1 for s in plain if "*" not in s and "?" not in s)
    literal_chars = sum(len(s) - s.count("*") - s.count("?") for s in plain)
    wildcards = sum(s.count("*") + s.count("?") for s in plain)
    return (literal_segments, literal_chars, -segments.count(_DOUBLE), -wildcards)


# --------------------------------------------------------------------------- #
# Git change representation
# --------------------------------------------------------------------------- #

_RAW = re.compile(
    r":(?P<src_mode>[0-7]{6}) (?P<dst_mode>[0-7]{6}) "
    r"(?P<src>[0-9a-f]{40}|[0-9a-f]{64}) (?P<dst>[0-9a-f]{40}|[0-9a-f]{64}) "
    r"(?P<status>[AMDT]|[RC][0-9]{1,3})"
)
_NO_MODE = "000000"
PLANNED = "planned"


@dataclass(frozen=True)
class FileChange:
    """Parsed form of one ``Change.files`` value.

    Accepted values:
    * ``git diff --raw --no-abbrev`` header:
      ``:<src mode> <dst mode> <src oid> <dst oid> <status>`` with status
      A (added), M (modified), D (deleted), T (type change), or R/C plus a
      0-100 similarity score for a rename/copy endpoint. Absent sides use the
      all-zero id and mode 000000, as Git reports them.
    * a bare object id: the path's content at ``head``, previous state unstated.
    * ``planned``: declared intent before any commit exists. It has no object, so
      a fingerprint over it can never equal one over an observed diff.
    """

    status: str
    src_oid: str | None
    dst_oid: str | None

    @property
    def oid_length(self) -> int:
        return len(self.dst_oid or self.src_oid or "")


def parse_file_change(value: str) -> FileChange:
    if value == PLANNED:
        return FileChange(PLANNED, None, None)
    if _SHA.fullmatch(value):
        if set(value) == {"0"}:
            raise ValueError("object id is all zeros; the content was not hashed")
        return FileChange("present", None, value)
    match = _RAW.fullmatch(value)
    if not match:
        raise ValueError(
            f"{value!r} is neither a full object id, 'planned', nor a 'git diff --raw --no-abbrev' "
            "header (':<mode> <mode> <oid> <oid> <status>')"
        )
    src, dst = match["src"], match["dst"]
    src_mode, dst_mode, status = match["src_mode"], match["dst_mode"], match["status"]
    if len(src) != len(dst):
        raise ValueError(f"{value!r} mixes object id lengths")
    src_zero, dst_zero = set(src) == {"0"}, set(dst) == {"0"}
    letter = status[0]
    if letter == "A":
        if not (src_zero and src_mode == _NO_MODE) or dst_zero or dst_mode == _NO_MODE:
            raise ValueError(f"{value!r}: an addition has only a destination object")
        return FileChange("A", None, dst)
    if letter == "D":
        if not (dst_zero and dst_mode == _NO_MODE) or src_zero or src_mode == _NO_MODE:
            raise ValueError(f"{value!r}: a deletion has only a source object")
        return FileChange("D", src, None)
    if src_zero or dst_zero or _NO_MODE in (src_mode, dst_mode):
        raise ValueError(
            f"{value!r}: {letter} needs hashed source and destination objects "
            "(compare committed revisions, not the working tree)"
        )
    if letter in "RC" and int(status[1:]) > 100:
        raise ValueError(f"{value!r}: similarity score above 100")
    if letter in "MT" and src == dst and src_mode == dst_mode:
        raise ValueError(f"{value!r} records no change")
    return FileChange(status, src, dst)


# --------------------------------------------------------------------------- #
# Input records
# --------------------------------------------------------------------------- #


class Surface(BaseModel):
    """A product area with an accountable owner role and its local expertise."""

    model_config = _INPUT

    id: Identifier
    owner: Name
    paths: PatternList
    expertise: Text
    source: Text


class Rule(BaseModel):
    """A trigger (OR of globs) that obliges the named surfaces at one stage."""

    model_config = _INPUT

    id: Identifier
    title: Text
    paths: PatternList
    surfaces: IdentifierList
    kind: Kind
    stage: Stage
    question: Text
    source: Text
    # Exact files the judgment reads in addition to the triggering paths. They
    # never trigger the rule; they bind its fingerprint (see module docs).
    evidence_paths: EvidencePathList = Field(default_factory=list)
    # The one role whose result counts for a destination rule. A label the
    # caller asserts, not an authenticated identity. None keeps the legacy
    # model in which any actor's destination result counts.
    verifier: Name | None = None

    @model_validator(mode="after")
    def _verifier_for_destination_only(self) -> Rule:
        if self.verifier is not None and self.kind != "destination":
            raise ValueError(f"rule {self.id!r}: verifier applies only to destination rules, not {self.kind}")
        return self

    @model_serializer(mode="wrap")
    def _omit_empty_evidence(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        # A policy without evidence files or a verifier serializes exactly as
        # before those fields existed, so its policy digest and stored manifests
        # stay unchanged.
        data = handler(self)
        if not data.get("evidence_paths"):
            data.pop("evidence_paths", None)
        if data.get("verifier") is None:
            data.pop("verifier", None)
        return data


class Policy(BaseModel):
    model_config = _INPUT

    version: Literal[1]
    surfaces: list[Surface]
    rules: list[Rule]

    @field_validator("version", mode="before")
    @classmethod
    def _integer_version(cls, value: Any) -> Any:
        # Literal[1] alone accepts True and 1.0 because they compare equal to 1.
        if type(value) is not int:
            raise ValueError("version must be the integer 1")
        return value

    @model_validator(mode="after")
    def _cross_references(self) -> Policy:
        surface_ids = [s.id for s in self.surfaces]
        rule_ids = [r.id for r in self.rules]
        for label, ids in (("surface", surface_ids), ("rule", rule_ids)):
            duplicates = sorted({i for i in ids if ids.count(i) > 1})
            if duplicates:
                raise ValueError(f"duplicate {label} id(s): {', '.join(duplicates)}")
        known = set(surface_ids)
        for rule in self.rules:
            missing = [s for s in rule.surfaces if s not in known]
            if missing:
                raise ValueError(f"rule {rule.id!r} names unknown surface(s): {', '.join(missing)}")
        return self


class PresentEvidence(BaseModel):
    """An evidence path exists in the candidate head tree with this mode and object."""

    model_config = _INPUT

    state: Literal["present"]
    mode: TreeMode
    oid: Sha


class AbsentEvidence(BaseModel):
    """An evidence path was looked up in the candidate head tree and is not there."""

    model_config = _INPUT

    state: Literal["absent"]


class PlannedEvidence(BaseModel):
    """No candidate commit exists yet; the file's state cannot be observed."""

    model_config = _INPUT

    state: Literal["planned"]


EvidenceFileState = Annotated[
    PresentEvidence | AbsentEvidence | PlannedEvidence, Field(discriminator="state")
]


class Change(BaseModel):
    """Observed difference between two commits of one repository.

    ``evidence`` maps evidence file paths to their state at ``head``. It need
    only cover the ``evidence_paths`` of rules this change triggers; a needed
    path it omits is unresolved (pending, never passable).
    """

    model_config = _INPUT

    repository: Name
    base: Sha
    head: Sha
    files: dict[str, str]
    evidence: dict[EvidencePath, EvidenceFileState] = Field(default_factory=dict)

    @model_serializer(mode="wrap")
    def _omit_empty_evidence(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data = handler(self)
        if not data.get("evidence"):
            data.pop("evidence", None)
        return data

    @model_validator(mode="after")
    def _files(self) -> Change:
        if len(self.base) != len(self.head):
            raise ValueError("base and head use different object id lengths")
        for path, value in self.files.items():
            try:
                validate_path(path)
                parsed = parse_file_change(value)
            except ValueError as exc:
                raise ValueError(f"files[{path!r}]: {exc}") from None
            if parsed.status != PLANNED and parsed.oid_length != len(self.head):
                raise ValueError(f"files[{path!r}]: object id length differs from head")
        for path, state in self.evidence.items():
            if isinstance(state, PresentEvidence) and len(state.oid) != len(self.head):
                raise ValueError(f"evidence[{path!r}]: object id length differs from head")
        return self


class Observation(BaseModel):
    """One actor's result for one obligation fingerprint."""

    model_config = _INPUT

    rule_id: Identifier
    fingerprint: Digest
    head: Sha
    actor: Name
    status: ObservationStatus
    evidence: Text


# --------------------------------------------------------------------------- #
# Decision records
# --------------------------------------------------------------------------- #


class Trigger(BaseModel):
    model_config = _OUTPUT

    path: str
    pattern: str


class Evidence(BaseModel):
    model_config = _OUTPUT

    actor: str
    status: ObservationStatus
    evidence: str
    head: str
    carried_forward: bool


class EvidenceInput(BaseModel):
    """One evidence file an obligation is judged on, as observed for this decision."""

    model_config = _OUTPUT

    path: str
    state: EvidenceInputState
    mode: str | None = None
    oid: str | None = None


class Obligation(BaseModel):
    model_config = _OUTPUT

    rule_id: str
    title: str
    kind: Kind
    stage: Stage
    question: str
    surfaces: list[str]
    required_actors: list[str]
    paths: list[str]
    triggers: list[Trigger]
    fingerprint: str
    status: ObligationStatus
    reason: str
    evidence: list[Evidence]
    evidence_files: list[EvidenceInput] = Field(default_factory=list)


class PathOwner(BaseModel):
    model_config = _OUTPUT

    surface: str
    pattern: str


class PathOwnership(BaseModel):
    model_config = _OUTPUT

    path: str
    change: str
    owners: list[PathOwner]
    overridden: list[PathOwner]


class RejectedObservation(BaseModel):
    model_config = _OUTPUT

    observation: Observation
    reason: RejectionReason
    detail: str


class Decision(BaseModel):
    model_config = _OUTPUT

    version: Literal[1] = 1
    repository: str
    base: str
    head: str
    policy_digest: str
    direct_surfaces: list[str]
    affected_surfaces: list[str]
    paths: list[PathOwnership]
    unowned_paths: list[str]
    obligations: list[Obligation]
    merge_status: StageStatus
    delivery_status: StageStatus
    merge_reasons: list[str]
    delivery_reasons: list[str]
    rejected_observations: list[RejectedObservation]


# --------------------------------------------------------------------------- #
# JSON helpers
# --------------------------------------------------------------------------- #


def canonical_json(value: BaseModel | Any) -> str:
    """Sorted keys, no insignificant whitespace, UTF-8 text, no NaN/Infinity."""
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key {key!r}")
        result[key] = value
    return result


def _reject_constant(name: str) -> Any:
    raise ValueError(f"non-standard JSON constant {name}")


def parse_json(data: str | bytes) -> Any:
    """Parse JSON, rejecting duplicate object keys and NaN/Infinity.

    ``model_validate_json`` keeps the last of duplicated keys silently; use this
    (or the ``load_*`` helpers) for files a person edits.
    """
    if isinstance(data, bytes):
        data = data.decode("utf-8")
    return json.loads(data, object_pairs_hook=_reject_duplicate_keys, parse_constant=_reject_constant)


def load_policy(data: str | bytes) -> Policy:
    return Policy.model_validate(parse_json(data))


def load_change(data: str | bytes) -> Change:
    return Change.model_validate(parse_json(data))


def load_observations(data: str | bytes) -> list[Observation]:
    items = parse_json(data)
    if not isinstance(items, list):
        raise ValueError("observations must be a JSON array")
    return [Observation.model_validate(item) for item in items]


def policy_digest(policy: Policy) -> str:
    return hashlib.sha256(canonical_json(policy).encode("utf-8")).hexdigest()


# --------------------------------------------------------------------------- #
# Decision
# --------------------------------------------------------------------------- #


def _fingerprint(
    policy_surfaces: dict[str, Surface],
    change: Change,
    rule: Rule,
    paths: list[str],
    evidence: list[EvidenceInput],
) -> str:
    rule_material = {"id": rule.id, "kind": rule.kind, "stage": rule.stage, "question": rule.question}
    surfaces = [
        {"id": s.id, "owner": s.owner, "expertise": s.expertise}
        for s in sorted((policy_surfaces[i] for i in rule.surfaces), key=lambda s: s.id)
    ]
    files = [[path, change.files[path]] for path in paths]
    material: dict[str, Any]
    if rule.kind == "review" and not rule.evidence_paths:
        # Scheme v1, byte-for-byte as before evidence files existed.
        material = {
            "scheme": FINGERPRINT_SCHEME,
            "repository": change.repository,
            "rule": rule_material,
            "surfaces": surfaces,
            "files": files,
        }
    else:
        material = {
            "scheme": FINGERPRINT_SCHEME_V2,
            "repository": change.repository,
            "rule": rule_material,
            "files": files,
            "evidence": [e.model_dump(mode="json") for e in evidence],
        }
        if rule.kind == "review":
            material["surfaces"] = surfaces
        if rule.verifier is not None:
            material["verifier"] = rule.verifier
    return hashlib.sha256(canonical_json(material).encode("utf-8")).hexdigest()


def _rule_triggers(rule: Rule, paths: list[str]) -> list[Trigger]:
    return [Trigger(path=p, pattern=g) for p in paths for g in rule.paths if match_path(g, p)]


def required_evidence_paths(policy: Policy, paths: list[str]) -> list[str]:
    """Evidence files needed by the rules that ``paths`` trigger, sorted and unique.

    A caller building a ``Change`` resolves exactly these at the candidate head.
    """
    ordered = sorted(paths)
    return sorted({e for rule in policy.rules if _rule_triggers(rule, ordered) for e in rule.evidence_paths})


def _evidence_inputs(rule: Rule, change: Change) -> list[EvidenceInput]:
    inputs: list[EvidenceInput] = []
    for path in sorted(rule.evidence_paths):
        state = change.evidence.get(path)
        if state is None:
            inputs.append(EvidenceInput(path=path, state="unresolved"))
        elif isinstance(state, PresentEvidence):
            inputs.append(EvidenceInput(path=path, state="present", mode=state.mode, oid=state.oid))
        else:
            inputs.append(EvidenceInput(path=path, state=state.state))
    return inputs


def _describe_evidence(item: EvidenceInput) -> str:
    if item.state == "present":
        assert item.mode is not None and item.oid is not None
        return f"{item.path} ({item.mode} {item.oid[:12]})"
    if item.state == "absent":
        return f"{item.path} (absent at head)"
    return f"{item.path} ({item.state})"


def _ownership(policy: Policy, path: str, value: str) -> PathOwnership:
    best: list[tuple[tuple[int, int, int, int], PathOwner]] = []
    for surface in policy.surfaces:
        matching = [p for p in surface.paths if match_path(p, path)]
        if matching:
            pattern = max(matching, key=lambda p: (pattern_specificity(p), p))
            best.append((pattern_specificity(pattern), PathOwner(surface=surface.id, pattern=pattern)))
    if not best:
        return PathOwnership(path=path, change=value, owners=[], overridden=[])
    top = max(key for key, _ in best)
    owners = sorted((o for k, o in best if k == top), key=lambda o: o.surface)
    overridden = sorted((o for k, o in best if k != top), key=lambda o: o.surface)
    return PathOwnership(path=path, change=value, owners=owners, overridden=overridden)


def _combine(statuses: list[ObligationStatus]) -> ObligationStatus:
    for status in ("failed", "pending", "skipped"):
        if status in statuses:
            return status
    return "passed"


def _resolve(observations: list[Observation]) -> ObligationStatus:
    statuses = {o.status for o in observations}
    if "failed" in statuses:
        return "failed"
    if "passed" in statuses:
        return "passed"
    if "skipped" in statuses:
        return "skipped"
    return "pending"


def _plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


@dataclass
class _Pending:
    rule: Rule
    triggers: list[Trigger]
    paths: list[str]
    fingerprint: str
    required_actors: list[str]
    accepted: list[Observation]
    evidence_files: list[EvidenceInput]
    stale: int = 0

    @property
    def unresolved(self) -> list[str]:
        return [e.path for e in self.evidence_files if e.state == "unresolved"]


def _obligation(item: _Pending, head: str) -> Obligation:
    rule = item.rule
    by_trigger = "; ".join(f"{t.path} matches {t.pattern}" for t in item.triggers)
    parts = [f"Triggered because {by_trigger}."]
    if item.evidence_files:
        parts.append("Judged using " + "; ".join(_describe_evidence(e) for e in item.evidence_files) + ".")
    if item.required_actors:
        parts.append(f"Needs a {rule.kind} result from {', '.join(item.required_actors)}.")
        groups = {actor: [o for o in item.accepted if o.actor == actor] for actor in item.required_actors}
    else:
        parts.append(f"Needs a {rule.kind} result from a trusted source.")
        groups = {"*": list(item.accepted)}
    resolved = {actor: _resolve(obs) for actor, obs in groups.items()}
    status = _combine(list(resolved.values()))

    if item.unresolved:
        # Never decided on an input nobody observed; ``decide`` accepts no
        # observation for such an obligation, so this is always pending.
        status = "pending"
        parts.append(
            "Evidence not resolved at the candidate head: " + ", ".join(item.unresolved)
            + ". Resolve it from the candidate Git tree before any result can count."
        )
    elif status == "failed":
        findings = [o for o in item.accepted if o.status == "failed"]
        parts.append(
            f"Failed with {_plural(len(findings), 'finding')}: "
            + "; ".join(f"{o.actor}: {o.evidence}" for o in findings)
            + "."
        )
        conflicted = [a for a, obs in groups.items() if {"failed", "passed"} <= {o.status for o in obs}]
        if conflicted:
            parts.append(
                "Conflicting passed and failed results on identical inputs; the failure stands "
                "until the matched files or the rule's material policy change."
            )
    elif status == "pending":
        missing = [a for a, s in resolved.items() if s == "pending"]
        if item.required_actors:
            parts.append(f"No current result from {', '.join(missing)}.")
        else:
            parts.append("No current result.")
    elif status == "skipped":
        skippers = sorted({o.actor for o in item.accepted if o.status == "skipped"})
        parts.append(f"Skipped by {', '.join(skippers)}; a skip is not a pass.")
    else:
        passers = sorted({o.actor for o in item.accepted if o.status == "passed"})
        parts.append(f"Passed by {', '.join(passers)}.")
        carried = sorted({o.head for o in item.accepted if o.status == "passed" and o.head != head})
        if carried:
            parts.append(
                "Carried forward unchanged from " + ", ".join(h[:12] for h in carried) + "."
            )
    if item.stale:
        verb = "matches" if item.stale == 1 else "match"
        parts.append(f"{_plural(item.stale, 'earlier observation')} no longer {verb} the current inputs.")

    return Obligation(
        rule_id=rule.id,
        title=rule.title,
        kind=rule.kind,
        stage=rule.stage,
        question=rule.question,
        surfaces=sorted(rule.surfaces),
        required_actors=item.required_actors,
        paths=item.paths,
        triggers=item.triggers,
        fingerprint=item.fingerprint,
        status=status,
        reason=" ".join(parts),
        evidence_files=item.evidence_files,
        evidence=[
            Evidence(
                actor=o.actor,
                status=o.status,
                evidence=o.evidence,
                head=o.head,
                carried_forward=o.head != head,
            )
            for o in item.accepted
        ],
    )


def _stage(
    obligations: list[Obligation], extra_pending: list[str]
) -> tuple[StageStatus, list[str]]:
    reasons = [f"{o.rule_id} ({o.kind}) {o.status}: {o.reason}" for o in obligations if o.status != "passed"]
    reasons.extend(extra_pending)
    if any(o.status == "failed" for o in obligations):
        return "blocked", reasons
    if reasons:
        return "pending", reasons
    return "ready", []


def decide(policy: Policy, change: Change, observations: list[Observation]) -> Decision:
    """Compute the decision for ``change`` under ``policy`` given ``observations``."""
    for value, model, label in ((policy, Policy, "policy"), (change, Change, "change")):
        if not isinstance(value, model):
            raise TypeError(f"{label} must be a {model.__name__}, got {type(value).__name__}")
    if not isinstance(observations, list) or not all(isinstance(o, Observation) for o in observations):
        raise TypeError("observations must be a list of Observation")

    surfaces = {s.id: s for s in policy.surfaces}
    rules = {r.id: r for r in policy.rules}
    paths = sorted(change.files)

    ownership = [_ownership(policy, p, change.files[p]) for p in paths]
    unowned = [o.path for o in ownership if not o.owners]
    direct = sorted({owner.surface for o in ownership for owner in o.owners})

    triggered: dict[str, _Pending] = {}
    for rule in policy.rules:
        triggers = _rule_triggers(rule, paths)
        if not triggers:
            continue
        matched = sorted({t.path for t in triggers})
        if rule.kind == "review":
            actors = sorted({surfaces[s].owner for s in rule.surfaces})
        else:
            actors = [rule.verifier] if rule.verifier is not None else []
        evidence_files = _evidence_inputs(rule, change)
        triggered[rule.id] = _Pending(
            rule=rule,
            triggers=triggers,
            paths=matched,
            fingerprint=_fingerprint(surfaces, change, rule, matched, evidence_files),
            required_actors=actors,
            accepted=[],
            evidence_files=evidence_files,
        )

    rejected: list[RejectedObservation] = []
    seen: set[str] = set()

    def reject(obs: Observation, reason: RejectionReason, detail: str) -> None:
        rejected.append(RejectedObservation(observation=obs, reason=reason, detail=detail))

    for observation in observations:
        key = canonical_json(observation)
        if key in seen:
            continue
        seen.add(key)

        item = triggered.get(observation.rule_id)
        if observation.rule_id not in rules:
            reject(observation, "unknown_rule", f"policy has no rule {observation.rule_id!r}")
        elif item is None:
            reject(observation, "not_triggered", f"rule {observation.rule_id!r} does not apply to this change")
        elif item.required_actors and observation.actor not in item.required_actors:
            role = "an owner" if item.rule.kind == "review" else "the verifier"
            reject(
                observation,
                "unauthorized_actor",
                f"{observation.actor!r} is not {role} named by rule {observation.rule_id!r} "
                f"(authorized: {', '.join(item.required_actors)})",
            )
        elif observation.fingerprint != item.fingerprint:
            item.stale += 1
            if observation.head == change.head:
                detail = "fingerprint differs at the current head: different repository, rule or policy"
            else:
                detail = f"assessed different material at {observation.head[:12]}; inputs have changed"
            reject(observation, "fingerprint_mismatch", detail)
        elif item.unresolved:
            reject(
                observation,
                "unresolved_evidence",
                "evidence not resolved at the candidate head: " + ", ".join(item.unresolved),
            )
        else:
            item.accepted.append(observation)

    obligations = sorted(
        (_obligation(item, change.head) for item in triggered.values()),
        key=lambda o: (o.stage != "merge", o.rule_id),
    )
    affected = sorted({s for o in obligations for s in o.surfaces})

    unowned_reasons = [
        f"{p} is not owned by any surface; it stays pending until the policy models it" for p in unowned
    ]
    merge_status, merge_reasons = _stage([o for o in obligations if o.stage == "merge"], unowned_reasons)
    if merge_status == "ready":
        if not paths:
            merge_reasons = ["No files changed."]
        elif not any(o.stage == "merge" for o in obligations):
            merge_reasons = ["All changed paths are owned and no merge rule applies."]
        else:
            merge_reasons = ["Every merge obligation passed."]

    delivery_obligations = [o for o in obligations if o.stage == "delivery"]
    delivery_status, delivery_reasons = _stage(delivery_obligations, [])
    if merge_status != "ready":
        delivery_reasons.insert(0, f"Merge stage is {merge_status}.")
        if delivery_status != "blocked":
            delivery_status = "blocked" if merge_status == "blocked" else "pending"
    elif delivery_status == "ready":
        delivery_reasons = (
            ["Every delivery obligation passed."] if delivery_obligations
            else ["Merge stage is ready and no delivery rule applies."]
        )

    return Decision(
        repository=change.repository,
        base=change.base,
        head=change.head,
        policy_digest=policy_digest(policy),
        direct_surfaces=direct,
        affected_surfaces=affected,
        paths=ownership,
        unowned_paths=unowned,
        obligations=obligations,
        merge_status=merge_status,
        delivery_status=delivery_status,
        merge_reasons=merge_reasons,
        delivery_reasons=delivery_reasons,
        rejected_observations=rejected,
    )
