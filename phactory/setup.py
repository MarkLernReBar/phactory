"""Maintainer onboarding: read-only discovery and an explicit, reversible installation.

``discover`` reads only Git objects the repository tracks (``HEAD``, or the index of
a repository with no commits). It never reads the working tree, never follows a
tracked symbolic link, never contacts a network service and never writes. Every
proposed surface and rule cites the tracked file and line it came from. An owner
the repository does not name is left as ``<unassigned>`` with a question, and the
proposal carries the conflicts and unknowns a maintainer still has to settle.

``configure`` previews, and with ``apply=True`` performs, the installation for an
approved policy, or with ``disable=True`` its removal:

* ``.phactory/policy.json``             the maintainer-owned policy (never removed);
* ``.github/workflows/phactory.yml``    the packaged pull-request gate;
* ``.phactory/runtime/phactory/*.py``   the runtime that gate runs (Pydantic v2 only);
* ``.bb/skills/phactory-*/SKILL.md``    a BB coordinator and one specialist per surface;
* ``.phactory/install.json``            the manifest of what was generated.

A generated skill keeps its generated text between two marker lines. Text outside
the markers, including a SKILL.md that existed before installation, belongs to
the maintainer and is preserved by updates and by ``disable``. A generated file
that was edited after installation, or an unrecorded file at a generated path, is
reported. Activation refuses to proceed rather than overwrite it; ``disable``
leaves it in place. Writes happen under an exclusive lock in Git metadata, are
staged before any target is replaced and are rolled back if replacement fails,
so an interrupted run cannot leave a half-written installation behind. Nothing
is committed, pushed or published: activation takes effect when the team merges
the generated files through its ordinary review path.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .core import (
    Policy,
    Rule,
    Surface,
    load_policy,
    match_path,
    pattern_specificity,
    policy_digest,
    validate_path,
    validate_pattern,
)
from .dependencies import MANIFEST_NAME as CARGO_MANIFEST
from .dependencies import DeclaredDependency, declared_dependencies
from .github import (
    REVIEW_NOTICE_NAME,
    REVIEW_NOTICE_PATH,
    REVIEW_NOTICE_WORKFLOW,
    GateError,
    GitHubConfig,
    validate_config,
)
from .repository import POLICY_PATH, RepositoryError, git, repo_root, repository_id, revision

__all__ = [
    "BEGIN_MARKER",
    "COORDINATOR_SKILL",
    "END_MARKER",
    "MANIFEST_PATH",
    "RUNTIME_DIR",
    "SKILLS_DIR",
    "UNASSIGNED",
    "WORKFLOW_PATH",
    "configure",
    "discover",
]

UNASSIGNED = "<unassigned>"
MANIFEST_PATH = ".phactory/install.json"
WORKFLOW_PATH = ".github/workflows/phactory.yml"
RUNTIME_DIR = ".phactory/runtime/phactory"
RUNTIME_MODULES = ("__init__.py", "core.py", "repository.py", "github.py", "merge_queue.py")
SKILLS_DIR = ".bb/skills"
COORDINATOR_SKILL = "phactory-coordinator"
GITHUB_CONFIG_PATH = ".phactory/github.json"
BEGIN_MARKER = ("<!-- phactory:generated:begin - `phactory activate` rewrites this block from "
                ".phactory/policy.json; add your own instructions above or below it -->")
END_MARKER = "<!-- phactory:generated:end -->"
GATE_CHECK = "phactory/merge"
ACTIONS_APP_ID = 15368

PACKAGE_DIR = Path(__file__).resolve().parent
GATE_ASSET = PACKAGE_DIR / "assets" / "github-gate.yml"
# The gate's one `workflow_run.workflows` line; `phactory activate` renders it from .phactory/github.json.
_GATE_WORKFLOWS = re.compile(r"^    workflows: (.*)$", re.MULTILINE)
_GATE_WORKFLOWS_BASELINE = f"    workflows: {json.dumps([REVIEW_NOTICE_NAME])}"

_MAX_BLOB = 512 * 1024
_REGULAR_MODES = {"100644", "100755"}
_CODEOWNERS_LOCATIONS = (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS")  # GitHub's search order
_MANIFESTS = {"package.json", "pyproject.toml", "setup.py", "setup.cfg", "Cargo.toml", "go.mod", "pom.xml",
              "build.gradle", "build.gradle.kts", "Gemfile", "composer.json", "mix.exs", "Package.swift",
              "pubspec.yaml"}
_NOT_A_PRODUCT_AREA = {"node_modules", "vendor", "third_party", "fixtures", "testdata", "test", "tests",
                       "__tests__", "examples", "example", "samples", "sample"}
_TEST_FILE = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)test_[^/]*\.py$|_test\.(py|go|rb|exs)$"
                        r"|\.(test|spec)\.[A-Za-z0-9]+$")
_TEST_COMMAND = re.compile(
    r"\b(pytest|tox|nox|python3? -m (pytest|unittest)|(npm|pnpm|yarn|bun)( run)? test|go test|cargo test"
    r"|mvn\b[^\n]*\b(test|verify)|gradlew? [^\n]*\btest|make test|rspec|rake test|phpunit|jest|vitest"
    r"|ctest|dotnet test|mix test|swift test|flutter test)\b")
_EVENTS = {"pull_request", "pull_request_target", "push", "release", "workflow_dispatch", "schedule",
           "workflow_run", "merge_group", "check_run", "pull_request_review"}
_EXPRESSION = re.compile(r"\$\{\{")
_READS_NEEDS = re.compile(r"\$\{\{[^}]*\bneeds\b|\bneeds\.[A-Za-z_]")
_RUNS_ALWAYS = re.compile(r"\balways\s*\(\s*\)|!\s*cancelled\s*\(\s*\)")
_PULL_REQUEST_EVENT = re.compile(r"\bpull_request(_target)?\b")
_RELEASE_EVENT = re.compile(r"\b(release|tags)\b")
_DOUBLE_STAR_PREFIX = re.compile(r"(^|/)\*\*(?=[^/])")
_WORKFLOW_FILE = re.compile(r"\.github/workflows/[^/]+\.ya?ml")
_DELIVERY_WORKFLOW = re.compile(r"deploy|release|publish", re.IGNORECASE)
_QUOTED_NAME = re.compile(r"'([^']+)'")
_PROPOSAL_PLACEHOLDER = re.compile(r"<(what|maintainer)[^>]*>")
_SKILL_MANIFEST_PATH = re.compile(r"\.bb/skills/phactory-[A-Za-z0-9._-]+/SKILL\.md")
_PINNED_PYDANTIC = re.compile(r"pydantic==([0-9][0-9A-Za-z.]*)")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_FACTORY_PATHS = [".phactory/**", WORKFLOW_PATH, REVIEW_NOTICE_PATH, ".bb/skills/phactory-*/**"]

# --------------------------------------------------------------------------- #
# Discovery records
# --------------------------------------------------------------------------- #

_OUT = ConfigDict(extra="forbid", strict=True)


class Evidence(BaseModel):
    model_config = _OUT
    id: str
    kind: Literal["layout", "codeowners", "manifest", "ci", "tests", "history", "policy"]
    source: str
    detail: str


class Question(BaseModel):
    model_config = _OUT
    id: str
    topic: Literal["owner", "expertise", "rule", "coverage", "conflict", "destination", "authority"]
    subject: str
    question: str
    evidence: list[str] = Field(default_factory=list)
    proposed: dict | None = None


class Finding(BaseModel):
    model_config = _OUT
    subject: str
    detail: str
    evidence: list[str] = Field(default_factory=list)


class Discovery(BaseModel):
    model_config = _OUT
    repository: str
    basis: str
    policy: dict
    policy_valid: bool
    policy_error: str | None
    activation_blockers: list[str]
    evidence: list[Evidence]
    questions: list[Question]
    conflicts: list[Finding]
    unknowns: list[Finding]
    inferred_policy: dict | None
    reads: dict[str, str]
    dependencies: list[DeclaredDependency] = Field(default_factory=list)  # serialized only when nonempty


@dataclass
class _Tree:
    basis: str
    entries: dict[str, tuple[str, str]]  # path -> (mode, object id)

    @property
    def files(self) -> list[str]:
        return sorted(p for p, (mode, _) in self.entries.items() if mode in _REGULAR_MODES)


@dataclass
class _Notes:
    evidence: list[Evidence] = field(default_factory=list)
    questions: list[Question] = field(default_factory=list)
    conflicts: list[Finding] = field(default_factory=list)
    unknowns: list[Finding] = field(default_factory=list)

    def cite(self, kind, source, detail) -> str:
        item = Evidence(id=f"E{len(self.evidence) + 1}", kind=kind, source=source, detail=detail)
        self.evidence.append(item)
        return item.id

    def ask(self, topic, subject, question, evidence=(), proposed=None) -> None:
        self.questions.append(Question(id=f"Q{len(self.questions) + 1}", topic=topic, subject=subject,
                                       question=question, evidence=list(evidence), proposed=proposed))


def _tracked(root: Path) -> _Tree:
    try:
        head = revision(root, "HEAD")
    except RepositoryError:
        raw = git(root, "ls-files", "--stage", "-z")
        entries = {}
        for record in filter(None, raw.split(b"\0")):
            meta, name = record.split(b"\t", 1)
            mode, oid, _stage = meta.decode().split()
            entries[name.decode("utf-8", "surrogateescape")] = (mode, oid)
        return _Tree("index (no commits yet)", entries)
    raw = git(root, "ls-tree", "-r", "-z", "--full-tree", head)
    entries = {}
    for record in filter(None, raw.split(b"\0")):
        meta, name = record.split(b"\t", 1)
        mode, _kind, oid = meta.decode().split()
        entries[name.decode("utf-8", "surrogateescape")] = (mode, oid)
    return _Tree(f"HEAD {head}", entries)


def _blob(root: Path, tree: _Tree, path: str) -> str | None:
    """Text of a tracked regular file; symlinks, submodules and oversized blobs are not read."""
    mode, oid = tree.entries.get(path, ("", ""))
    if mode not in _REGULAR_MODES:
        return None
    if int(git(root, "cat-file", "-s", oid)) > _MAX_BLOB:
        return None
    return git(root, "cat-file", "blob", oid).decode("utf-8", "replace")


def _slug(text: str, taken: set[str], fallback: str = "area") -> str:
    base = _NON_ALNUM.sub("-", text.lower()).strip("-")[:60] or fallback
    candidate, n = base, 2
    while candidate in taken:
        candidate, n = f"{base}-{n}", n + 1
    taken.add(candidate)
    return candidate


def _owned(patterns: list[str], files: list[str]) -> list[str]:
    return [f for f in files if any(match_path(p, f) for p in patterns)]


def _owners_of(path: str, surfaces: list[dict]) -> list[str]:
    """Surface ids that own ``path`` under Phactory precedence (most specific pattern wins; ties co-own)."""
    ranked = [(max(scores), s["id"]) for s in surfaces
              if (scores := [pattern_specificity(p) for p in s["paths"] if match_path(p, path)])]
    if not ranked:
        return []
    top = max(score for score, _ in ranked)
    return sorted(i for score, i in ranked if score == top)


def _codeowners_globs(pattern: str) -> list[str] | None:
    """Translate a CODEOWNERS (gitignore-style) pattern; None when Phactory cannot express it."""
    if any(c in pattern for c in "[]!\\") or pattern.startswith("#"):
        return None
    directory = pattern.endswith("/")
    anchored = pattern.startswith("/") or "/" in pattern.rstrip("/")
    body = pattern.strip("/")
    if body in ("*", "**"):
        return ["**"]
    if not body:
        return None
    base = body if anchored or body.startswith("**/") else "**/" + body
    last = base.rsplit("/", 1)[-1]
    if directory or last == "**":
        globs = [base if last == "**" else base + "/**"]
    elif "*" in last or "?" in last:
        globs = [base]
    else:
        globs = [base, base + "/**"]
    try:
        return [validate_pattern(g) for g in globs]
    except ValueError:
        return None


def _surface_from_codeowners(root, tree, notes, taken) -> tuple[list[dict], list[tuple[int, list[str]]]]:
    present = [p for p in _CODEOWNERS_LOCATIONS if p in tree.entries]
    if not present:
        notes.unknowns.append(Finding(subject="ownership", detail="No CODEOWNERS file is tracked."))
        return [], []
    chosen = present[0]
    for ignored in present[1:]:
        ref = notes.cite("codeowners", ignored, f"GitHub uses {chosen} and ignores this file.")
        notes.conflicts.append(Finding(subject="ownership", evidence=[ref],
                                       detail=f"{ignored} is ignored by GitHub because {chosen} exists."))
    text = _blob(root, tree, chosen)
    if text is None:
        notes.unknowns.append(Finding(subject="ownership",
                                      detail=f"{chosen} is not a readable regular file (symlink or too large)."))
        return [], []
    by_globs: dict[tuple[str, ...], dict] = {}
    order: list[tuple[int, list[str]]] = []
    for number, line in enumerate(text.splitlines(), 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        pattern, *owners = stripped.split("#", 1)[0].split()
        source = f"{chosen}:{number}"
        ref = notes.cite("codeowners", source, stripped)
        globs = _codeowners_globs(pattern)
        if globs is None:
            notes.unknowns.append(Finding(subject=f"{chosen}:{number}", evidence=[ref],
                                          detail=f"Pattern {pattern!r} uses syntax Phactory globs cannot express."))
            continue
        order.append((number, globs))
        users = [o[1:] for o in owners if o.startswith("@") and "/" not in o]
        teams = [o for o in owners if o.startswith("@") and "/" in o]
        emails = [o for o in owners if not o.startswith("@")]
        key = tuple(globs)
        if key in by_globs:
            earlier = by_globs[key]
            notes.conflicts.append(Finding(
                subject=f"surface:{earlier['id']}", evidence=[*earlier["_refs"], ref],
                detail=f"{earlier['source']} and {source} both assign {pattern!r}; GitHub applies the later line."))
            taken.discard(earlier["id"])
            del by_globs[key]
        label = pattern.strip("/").replace("*", "") or "default"
        surface = {"id": _slug(label, taken, "default"), "owner": UNASSIGNED, "paths": globs,
                   "source": f"{source} `{stripped}`", "_refs": [ref], "_line": number}
        if not owners:
            notes.unknowns.append(Finding(subject=f"surface:{surface['id']}", evidence=[ref],
                                          detail=f"{source} explicitly leaves {pattern!r} without an owner."))
        elif len(users) == 1 and not teams and not emails:
            surface["owner"] = users[0]
        else:
            notes.ask("owner", f"surface:{surface['id']}", evidence=[ref], question=(
                f"{source} lists {' '.join(owners)} for {pattern!r}. Phactory needs one accountable GitHub "
                "login per surface (the PR gate matches individual reviewer logins, not teams or emails). "
                "Who is accountable, or should this area be split?"))
        by_globs[key] = surface
    return list(by_globs.values()), order


def _ordering_conflicts(surfaces, order, files, notes) -> None:
    """Files whose CODEOWNERS owner (last matching line) differs from Phactory's most specific match."""
    if len(order) < 2:
        return
    line_to_surface = {s["_line"]: s for s in surfaces}
    diverging: dict[tuple[str, str], list[str]] = {}
    for path in files:
        github = next((n for n, globs in reversed(order) if any(match_path(g, path) for g in globs)), None)
        if github is None or github not in line_to_surface:
            continue
        best = _owners_of(path, surfaces)
        if best and best != [line_to_surface[github]["id"]]:
            diverging.setdefault((line_to_surface[github]["id"], ", ".join(best)), []).append(path)
    for (github_id, phactory_ids), paths in sorted(diverging.items()):
        involved = {github_id, *phactory_ids.split(", ")}
        refs = [r for s in surfaces if s["id"] in involved for r in s["_refs"]]
        notes.conflicts.append(Finding(subject=f"surface:{github_id}", evidence=refs, detail=(
            f"{len(paths)} file(s), e.g. {paths[0]}: CODEOWNERS (last match wins) gives them to {github_id}; "
            f"Phactory (most specific pattern wins) gives them to {phactory_ids}. Adjust the paths so both agree.")))


def _manifest_facts(root, tree, path, parsed: dict[str, dict] | None = None) -> str:
    """One-line facts about a manifest; a parsed Cargo.toml is kept in ``parsed`` so it is read only once."""
    name = PurePosixPath(path).name
    text = _blob(root, tree, path)
    if text is None:
        return f"{name} (not read: symlink or too large)"
    try:
        if name == "package.json":
            data = json.loads(text)
            parts = [f"npm package {data.get('name', '(unnamed)')!r}"]
            if isinstance(data.get("workspaces"), (list, dict)):
                parts.append("declares workspaces")
            scripts = data.get("scripts") if isinstance(data.get("scripts"), dict) else {}
            parts += [f"script {k}: {scripts[k]}" for k in ("test", "lint", "build") if k in scripts]
            return "; ".join(parts)
        if name in ("pyproject.toml", "Cargo.toml"):
            data = tomllib.loads(text)
            if name == CARGO_MANIFEST and parsed is not None:
                parsed[path] = data
            if name == "pyproject.toml":
                project = data.get("project", {})
                return f"Python project {project.get('name', '(unnamed)')!r}" + (
                    f"; requires-python {project['requires-python']}" if "requires-python" in project else "")
            package = data.get("package", {})
            members = data.get("workspace", {}).get("members")
            return f"Rust crate {package.get('name', '(workspace)')!r}" + (
                f"; workspace members {members}" if members else "")
        if name == "go.mod":
            module = next((line.split()[1] for line in text.splitlines() if line.startswith("module ")), "(unknown)")
            return f"Go module {module}"
    except (ValueError, tomllib.TOMLDecodeError, IndexError, AttributeError) as exc:
        return f"{name} could not be parsed: {exc}"
    return f"{name} present"


def _package_surfaces(root, tree, notes, surfaces, taken, parsed: dict[str, dict] | None = None) -> dict[str, str]:
    """Record every manifest; propose a surface for a product package no CODEOWNERS line covers."""
    facts: dict[str, str] = {}
    for path in tree.files:
        if PurePosixPath(path).name not in _MANIFESTS:
            continue
        detail = _manifest_facts(root, tree, path, parsed)
        ref = notes.cite("manifest", path, detail)
        facts[path] = ref
        directory = str(PurePosixPath(path).parent)
        if directory == ".":
            continue
        if _NOT_A_PRODUCT_AREA.intersection(directory.split("/")) or directory.startswith("."):
            continue
        if any(match_path(g, path) for s in surfaces for g in s["paths"]):
            continue
        glob = directory + "/**"
        try:
            validate_pattern(glob)
        except ValueError:
            continue
        surface = {"id": _slug(directory, taken), "owner": UNASSIGNED, "paths": [glob],
                   "source": f"{path}: {detail}", "_refs": [ref], "_line": None}
        surfaces.append(surface)
        notes.ask("owner", f"surface:{surface['id']}", evidence=[ref], question=(
            f"{path} defines a separate package under {directory}/ and no CODEOWNERS line covers it. "
            "Who is accountable for it (GitHub login), or should it merge into another surface?"))
    return facts


def _committers(root, tree, globs) -> str:
    if not tree.basis.startswith("HEAD"):
        return ""
    prefixes = set()
    for g in globs:
        literal = []
        for segment in g.split("/"):
            if "*" in segment or "?" in segment:
                break
            literal.append(segment)
        prefixes.add("/".join(literal))
    specs = ["."] if "" in prefixes else [f":(literal){p}" for p in sorted(prefixes)]
    try:
        names = git(root, "log", "-n", "300", "--format=%aN", "HEAD", "--", *specs).decode("utf-8", "replace")
    except RepositoryError:
        return ""
    counts: dict[str, int] = {}
    for name in filter(None, names.splitlines()):
        counts[name] = counts.get(name, 0) + 1
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:3]
    return ", ".join(f"{n} ({c})" for n, c in top)


def _workflow_facts(text: str) -> dict[str, Any]:
    """Line-level reading of a GitHub Actions workflow: triggers, PR path filters, jobs and run steps."""
    paths: list[str] = []
    jobs: dict[str, dict[str, Any]] = {}
    facts: dict[str, Any] = {
        "name": None,
        "pull_request": False,
        "release": False,
        "paths": paths,
        "unsupported_filter": None,
        "jobs": jobs,
    }
    top = event = job = child_key = None
    job_indent = child_indent = None
    in_paths = in_run = False
    run_indent = paths_indent = 0
    on_text: list[str] = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split(" #", 1)[0].rstrip() if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        content = line.strip()
        if indent == 0:
            key, _, rest = content.partition(":")
            top = key.strip().strip("'\"")
            if top == "name":
                facts["name"] = rest.strip().strip("'\"") or None
            if top in ("on", "true"):
                on_text.append(rest)
            job = None
            in_paths = in_run = False
            continue
        if top in ("on", "true"):
            on_text.append(content)
            if in_paths and indent > paths_indent and content.startswith("- "):
                if event in ("pull_request", "pull_request_target"):
                    paths.append(content[2:].strip().strip("'\""))
                continue
            in_paths = False
            key, _, rest = content.partition(":")
            key, rest = key.strip().strip("'\""), rest.strip()
            if key in _EVENTS:
                event = key
            if key in ("paths", "paths-ignore") and event in ("pull_request", "pull_request_target"):
                if key == "paths-ignore":
                    facts["unsupported_filter"] = f"paths-ignore at line {number}"
                elif rest.startswith("["):
                    paths.extend(p.strip().strip("'\"") for p in rest.strip("[]").split(",") if p.strip())
                else:
                    in_paths, paths_indent = True, indent
            continue
        if top != "jobs":
            continue
        if job_indent is None:
            job_indent = indent
        if indent == job_indent and content.endswith(":"):
            job = content[:-1].strip().strip("'\"")
            jobs[job] = {
                "line": number,
                "name": None,
                "runs": [],
                "working_directory": None,
                "needs": [],
                "if": None,
                "matrix": None,
                "reads_needs": None,
            }
            child_indent, child_key, in_run = None, None, False
            continue
        if job is None:
            continue
        job_data = jobs[job]
        if child_key == "steps" and _READS_NEEDS.search(content) and not job_data["reads_needs"]:
            job_data["reads_needs"] = number
        if in_run and indent > run_indent:
            job_data["runs"].append((number, content))
            continue
        in_run = False
        if child_indent is None:
            child_indent = indent
        body = content.removeprefix("- ")
        key, _, rest = body.partition(":")
        key, rest = key.strip(), rest.strip()
        if indent == child_indent and not content.startswith("- "):
            child_key = key
            if key == "needs":
                job_data["needs"] = _yaml_names(rest)
            elif key == "if":
                job_data["if"] = rest
        elif child_key == "needs" and content.startswith("- "):
            job_data["needs"].append(body.strip().strip("'\""))
            continue
        elif child_key == "strategy" and key == "matrix" and not job_data["matrix"]:
            job_data["matrix"] = number
        if indent == child_indent and key == "name" and not content.startswith("- "):
            job_data["name"] = rest.strip("'\"")
        elif key == "working-directory" and not job_data["working_directory"]:
            job_data["working_directory"] = rest.strip("'\"")
        elif key == "run":
            if rest in ("|", ">", "|-", ">-", "|+", ">+"):
                in_run, run_indent = True, indent if not content.startswith("- ") else indent + 2
            else:
                job_data["runs"].append((number, rest))
    joined = " ".join(on_text)
    facts["pull_request"] = bool(_PULL_REQUEST_EVENT.search(joined))
    facts["release"] = bool(_RELEASE_EVENT.search(joined))
    return facts


def _yaml_names(value: str) -> list[str]:
    """Job ids from an inline YAML ``needs`` value: ``[a, b]`` or a single name; empty for a block list."""
    value = value.strip()
    if not value:
        return []
    if value.startswith("["):
        value = value.strip("[]")
    return [v.strip().strip("'\"") for v in value.split(",") if v.strip()]


def _filter_glob(value: str) -> str | None:
    if value.startswith("!"):
        return None
    value = _DOUBLE_STAR_PREFIX.sub(r"\1**/*", value)
    try:
        return validate_pattern(value)
    except ValueError:
        return None


def _unresolved_name(job: dict, check_name: str) -> str | None:
    """Why ``check_name`` is not the name GitHub gives the job's check runs, or None when it is."""
    if _EXPRESSION.search(check_name):
        return (f"its name `{check_name}` is an expression GitHub resolves per run"
                + (" (one check run per matrix combination)" if job["matrix"] else ""))
    if job["matrix"]:
        return (f"it has a strategy matrix (line {job['matrix']}), so GitHub appends the matrix values to "
                f"`{check_name}` in each check run's name")
    return None


def _aggregates(job: dict) -> bool:
    """The job runs whatever its needed jobs concluded and a step reads their results.

    An aggregator without both fails open: a job skipped because a needed job failed reports a check GitHub
    treats as passing, and a job that never reads ``needs`` passes regardless.
    """
    return bool(job["if"] and _RUNS_ALWAYS.search(job["if"]) and job["reads_needs"])


def _ci_rules(root, tree, notes, surfaces, files, taken_rules) -> list[dict[str, Any]]:
    """Merge checks mirrored from pull-request CI.

    A rule binds one check run by name, so it is proposed only when the name in the workflow is the name GitHub
    reports. A job whose name is an expression or that fans out over a matrix is flagged for the maintainer to name
    the resolved checks; a job that aggregates other jobs' results (``needs`` plus ``if: always()`` and a step that
    reads ``needs``) is proposed as the concrete check it is.
    """
    rules: list[dict[str, Any]] = []
    product = [s for s in surfaces if s["id"] != "phactory"]

    def globs_for(
        workflow_path: str, workflow_facts: dict[str, Any], job_id: str, ref: str
    ) -> tuple[list[str], list[str]]:
        globs = [g for g in (_filter_glob(p) for p in workflow_facts["paths"]) if g]
        if workflow_facts["unsupported_filter"] or len(globs) != len(workflow_facts["paths"]):
            notes.unknowns.append(Finding(subject=f"{workflow_path} job {job_id}", evidence=[ref], detail=(
                "The workflow's pull-request path filter uses negation or paths-ignore; the proposed rule "
                "triggers on every path. Narrow it if the job does not run on every change.")))
            globs = []
        globs = globs or ["**"]
        touched = _owned(globs, files)
        owners = {i for f in touched for i in _owners_of(f, surfaces)}
        responsible = [s["id"] for s in product if s["id"] in owners]
        if not responsible:
            notes.unknowns.append(Finding(subject=f"{workflow_path} job {job_id}", evidence=[ref],
                                          detail="No proposed surface owns the files this job covers."))
        return globs, responsible

    def propose(
        workflow_path: str,
        workflow_title: str,
        job_id: str,
        check_name: str,
        globs: list[str],
        responsible: list[str],
        question: str,
        source: str,
        ref: str,
        note: str = "",
    ) -> None:
        rule_id = _slug(f"ci-{PurePosixPath(workflow_path).stem}-{job_id}", taken_rules)
        rules.append({"id": rule_id, "title": f"CI: {workflow_title} / {check_name}", "paths": globs,
                      "surfaces": responsible, "kind": "check", "stage": "merge",
                      "question": question, "source": source})
        notes.ask("rule", f"rule:{rule_id}", evidence=[ref], question=(
            f"Rule {rule_id} mirrors CI the repository already runs on pull requests.{note} Keep it, and bind "
            f"its check run in {GITHUB_CONFIG_PATH}, or remove it? Until bound, the gate shows it pending."),
            proposed={"github_binding": {"rule_id": rule_id, "app_id": ACTIONS_APP_ID, "check_name": check_name}})

    for path in tree.files:
        if not _WORKFLOW_FILE.fullmatch(path) or path in {WORKFLOW_PATH, REVIEW_NOTICE_PATH}:
            continue
        text = _blob(root, tree, path)
        if text is None:
            continue
        facts = _workflow_facts(text)
        title = facts["name"] or PurePosixPath(path).stem
        if facts["release"] or _DELIVERY_WORKFLOW.search(title):
            ref = notes.cite("ci", path, f"Workflow {title!r} runs on release, tag or deployment triggers.")
            notes.ask("destination", "delivery", evidence=[ref], question=(
                f"{path} looks like a delivery path. What observation proves a change reached its destination "
                "(for example a clean install of the published package, or a user completing a workflow in "
                "staging), and who may operate that destination? No delivery rule is proposed without your answer."))
        testing = {job_id for job_id, job in facts["jobs"].items()
                   if any(_TEST_COMMAND.search(cmd) for _, cmd in job["runs"])}
        aggregators = {job_id: [n for n in job["needs"] if n in testing] for job_id, job in facts["jobs"].items()
                       if job_id not in testing and any(n in testing for n in job["needs"])
                       and (job["reads_needs"] or (job["if"] and _RUNS_ALWAYS.search(job["if"])))}
        covered_by = {n: [facts["jobs"][a]["name"] or a for a, needs in aggregators.items()
                          if n in needs and _aggregates(facts["jobs"][a])
                          and not _unresolved_name(facts["jobs"][a], facts["jobs"][a]["name"] or a)]
                      for n in testing}

        for job_id, job in facts["jobs"].items():
            check_name = job["name"] or job_id
            if job_id in testing:
                number, command = next((n, c) for n, c in job["runs"] if _TEST_COMMAND.search(c))
                ref = notes.cite("ci", f"{path}:{number}", f"job {job_id} runs `{command}`")
            elif job_id in aggregators and facts["pull_request"]:
                needs = ", ".join(aggregators[job_id])
                ref = notes.cite("ci", f"{path}:{job['line']}", f"job {job_id} (`{check_name}`) needs {needs}")
            else:
                continue
            if not facts["pull_request"]:
                if job_id in testing:
                    notes.unknowns.append(Finding(subject=f"{path} job {job_id}", evidence=[ref], detail=(
                        "Runs tests but not on pull requests, so it cannot serve as merge evidence.")))
                continue
            unresolved = _unresolved_name(job, check_name)
            if unresolved:
                aggregate = covered_by.get(job_id) or []
                notes.ask("rule", f"check:{path}:{job_id}", evidence=[ref], question=(
                    f"{path} job {job_id} runs on pull requests, but {unresolved}. A rule bound to that text would "
                    "wait for a check run that never appears, so none is proposed. "
                    + (f"Its result is aggregated by `{aggregate[0]}`, which is proposed as its own check. "
                       if aggregate else "")
                    + "To require it, add one rule per resolved check name exactly as a pull request shows it, "
                    "or leave it out."),
                    proposed={"unresolved_check": {"workflow": path, "job": job_id, "check_name": check_name,
                                                   "requires": "resolved check names", "aggregated_by": aggregate}})
                continue
            globs, responsible = globs_for(path, facts, job_id, ref)
            if not responsible:
                continue
            if job_id in testing:
                aggregate = covered_by.get(job_id) or []
                propose(path, title, job_id, check_name, globs, responsible,
                        f"Does the `{check_name}` job ({path}) pass on the candidate head?",
                        f"{path}:{number} runs `{command}` on pull requests.", ref,
                        f" `{aggregate[0]}` also aggregates it." if aggregate else "")
                continue
            if _aggregates(job):
                propose(path, title, job_id, check_name, globs, responsible,
                        f"Does the `{check_name}` job ({path}, aggregating {needs}) pass on the candidate head?",
                        f"{path}:{job['line']}-{job['reads_needs']} runs on pull requests and aggregates {needs}: "
                        f"`if: {job['if']}`, and line {job['reads_needs']} evaluates the needed jobs' results.", ref)
                continue
            notes.ask("rule", f"check:{path}:{job_id}", evidence=[ref], question=(
                f"{path} job {job_id} (`{check_name}`) needs {needs} but "
                + ("does not run with `if: always()`" if not (job["if"] and _RUNS_ALWAYS.search(job["if"]))
                   else "no step reads the needed jobs' results")
                + ". When a needed job fails, this job is skipped or passes anyway, and GitHub treats a skipped "
                "required check as passing. Confirm it fails when they fail before requiring it."),
                proposed={"rule": {"id": _slug(f"ci-{PurePosixPath(path).stem}-{job_id}", set(taken_rules)),
                                   "title": f"CI: {title} / {check_name}",
                                   "paths": globs, "surfaces": responsible, "kind": "check", "stage": "merge",
                                   "question": f"Does the `{check_name}` job ({path}) pass on the candidate head?",
                                   "source": f"{path}:{job['line']} needs {needs}; aggregation unconfirmed."},
                          "github_binding": {"app_id": ACTIONS_APP_ID, "check_name": check_name}})
    return rules


def _existing_policy(root, tree, notes) -> Policy | None:
    if POLICY_PATH not in tree.entries:
        return None
    text = _blob(root, tree, POLICY_PATH)
    try:
        if text is None:
            raise ValueError("not a readable regular file")
        policy = load_policy(text)
    except ValueError as exc:
        ref = notes.cite("policy", POLICY_PATH, f"invalid: {exc}")
        notes.conflicts.append(Finding(subject="policy", evidence=[ref], detail=(
            f"The tracked {POLICY_PATH} is invalid; the proposal below is inferred from scratch.")))
        return None
    notes.cite("policy", POLICY_PATH, f"approved policy with {len(policy.surfaces)} surface(s) and "
                                      f"{len(policy.rules)} rule(s); kept as the proposal")
    return policy


def discover(root: Path) -> dict:
    """Propose a policy from tracked repository evidence. Reads Git objects only; writes nothing."""
    root = Path(root)
    tree = _tracked(root)
    files = [f for f in tree.files if not f.startswith(RUNTIME_DIR + "/")]
    notes = _Notes()
    notes.cite("layout", tree.basis, f"{len(files)} tracked regular file(s); top-level entries: "
               + ", ".join(sorted({f.split('/')[0] for f in files})[:40]))
    skipped = sorted(p for p, (mode, _) in tree.entries.items() if mode not in _REGULAR_MODES)
    if skipped:
        notes.cite("layout", tree.basis, f"not read (symbolic links or submodules): {', '.join(skipped[:20])}")

    taken: set[str] = {"phactory"}
    surfaces, order = _surface_from_codeowners(root, tree, notes, taken)
    _ordering_conflicts(surfaces, order, files, notes)
    cargo: dict[str, dict] = {}
    _package_surfaces(root, tree, notes, surfaces, taken, cargo)

    product_files = [f for f in files if not any(match_path(p, f) for p in _FACTORY_PATHS)]
    if not surfaces and product_files:
        root_manifest = next((p for p in sorted(_MANIFESTS) if p in tree.entries), None)
        name = "repository"
        source = f"{tree.basis}: no CODEOWNERS or package boundary divides the repository"
        if root_manifest:
            detail = next(e.detail for e in notes.evidence if e.source == root_manifest)
            match = _QUOTED_NAME.search(detail)
            name = match.group(1) if match else name
            source = f"{root_manifest}: {detail}"
        surfaces.append({"id": _slug(name, taken, "repository"), "owner": UNASSIGNED, "paths": ["**"],
                         "source": source, "_refs": [], "_line": None})
        notes.ask("owner", f"surface:{surfaces[-1]['id']}", question=(
            "The repository shows no ownership boundary. Who is accountable for it (GitHub login)? "
            "Split it into product areas if different people judge different parts."))

    surfaces.append({"id": "phactory", "owner": UNASSIGNED, "paths": list(_FACTORY_PATHS),
                     "source": "Phactory installation paths written by `phactory activate`.",
                     "_refs": [], "_line": None})
    notes.ask("authority", "surface:phactory", question=(
        "Who approves changes to the Factory policy and its generated files? Giving these paths their own owner "
        "keeps a policy-only change from pulling product owners into review."))

    for s in surfaces:
        owned = _owned(s["paths"], files)
        tests = [f for f in owned if _TEST_FILE.search(f)]
        tops = sorted({f.split("/")[0] for f in owned})[:8]
        lines = [f"Inferred from repository evidence; replace with what a reviewer of this area must know. "
                 f"Owns {len(owned)} tracked file(s)" + (f" under {', '.join(tops)}." if tops else ".")]
        if tests:
            ref = notes.cite("tests", s["paths"][0], f"{len(tests)} test file(s), e.g. {tests[0]}")
            s["_refs"].append(ref)
            lines.append(f"Tests: {len(tests)} file(s), e.g. {', '.join(tests[:3])}.")
        s["expertise"] = " ".join(lines)
        if s["id"] != "phactory" and not owned:
            notes.unknowns.append(Finding(subject=f"surface:{s['id']}", evidence=s["_refs"],
                                          detail="Its patterns match no tracked file."))
        if s["owner"] == UNASSIGNED and s["id"] != "phactory":
            hint = _committers(root, tree, s["paths"])
            if hint:
                ref = notes.cite("history", f"git log HEAD -- {', '.join(s['paths'])}",
                                 f"most frequent recent authors (not owners): {hint}")
                s["_refs"].append(ref)
        if s["id"] != "phactory":
            notes.ask("expertise", f"surface:{s['id']}", evidence=s["_refs"], question=(
                f"What must a reviewer of {s['id']} know that the repository does not show: invariants, "
                "compatibility promises, protected user journeys or past incidents?"))
            if s["owner"] != UNASSIGNED:
                notes.ask("rule", f"surface:{s['id']}", evidence=s["_refs"], question=(
                    f"Should changes to {s['id']} require {s['owner']}'s review before merge? Phactory adds no "
                    "review rule without your decision; answer with the specific question the owner must settle."),
                    proposed={"rule": {"id": f"{s['id']}-review", "title": f"{s['id']} owner review",
                                       "paths": s["paths"], "surfaces": [s["id"]], "kind": "review",
                                       "stage": "merge", "question": "<what must the owner establish?>",
                                       "source": "<maintainer decision or incident>"}})

    unowned = [f for f in product_files if not any(match_path(p, f) for s in surfaces for p in s["paths"])]
    if unowned:
        tops = sorted({f.split("/")[0] for f in unowned})
        notes.unknowns.append(Finding(subject="coverage", detail=(
            f"{len(unowned)} tracked file(s) have no proposed owner, under: {', '.join(tops[:20])}. "
            "Changes there stay pending until a surface owns them.")))
        notes.ask("coverage", "coverage", question=(
            f"Who owns {', '.join(tops[:10])}? Add them to an existing surface or create one."))

    taken_rules: set[str] = set()
    rules = _ci_rules(root, tree, notes, surfaces, files, taken_rules)
    if not any(q.topic == "destination" for q in notes.questions):
        notes.ask("destination", "delivery", question=(
            "What proves a change is delivered, beyond merge readiness (a published package installing cleanly, "
            "an authorized user completing a workflow in staging, a persisted result read back)? Who may operate "
            "that destination? No delivery rule is proposed without your answer."))

    inferred_surfaces: list[dict[str, Any]] = [
        {k: s[k] for k in ("id", "owner", "paths", "expertise", "source")} for s in surfaces
    ]
    inferred: dict[str, Any] = {
        "version": 1,
        "surfaces": inferred_surfaces,
        "rules": rules,
    }
    existing = _existing_policy(root, tree, notes)
    proposal = existing.model_dump(mode="json") if existing else inferred
    if existing:
        known = {s.id for s in existing.surfaces} | {r.id for r in existing.rules}
        extra = [i["id"] for i in [*inferred_surfaces, *rules] if i["id"] not in known]
        if extra:
            notes.ask("conflict", "policy", question=(
                f"The approved policy is kept as the proposal. Discovery also inferred {', '.join(extra)} "
                "(see inferred_policy). Add any that belong, or leave them out."))
    try:
        Policy.model_validate(proposal)
        valid, error = True, None
    except ValidationError as exc:
        valid, error = False, str(exc)
    try:
        repo = repository_id(root)
    except RepositoryError:
        repo = root.resolve().as_uri()
    dependencies = declared_dependencies(cargo, tree.entries)
    return Discovery(
        repository=repo, basis=tree.basis, policy=proposal, policy_valid=valid, policy_error=error,
        activation_blockers=_blockers_from_dict(proposal), evidence=notes.evidence, questions=notes.questions,
        conflicts=notes.conflicts, unknowns=notes.unknowns, inferred_policy=inferred if existing else None,
        reads={"source": f"tracked Git objects at {tree.basis}", "working_tree": "not read",
               "network": "none", "writes": "none"},
        dependencies=dependencies,
    ).model_dump(mode="json", exclude=None if dependencies else {"dependencies"})


def _blockers_from_dict(policy: dict[str, Any]) -> list[str]:
    found = []
    for s in policy.get("surfaces", []):
        if isinstance(s, dict) and s.get("owner") == UNASSIGNED:
            found.append(f"surface {s.get('id')!r} has no accountable owner")
    for item in [*policy.get("surfaces", []), *policy.get("rules", [])]:
        if isinstance(item, dict) and any(
            isinstance(v, str) and _PROPOSAL_PLACEHOLDER.search(v) for v in item.values()
        ):
            found.append(f"{item.get('id')!r} still contains a proposal placeholder")
    return found


# --------------------------------------------------------------------------- #
# Installation
# --------------------------------------------------------------------------- #

Action = Literal["create", "update", "unchanged", "remove", "strip", "keep", "conflict"]
FileKind = Literal["policy", "workflow", "runtime", "skill", "manifest"]


class ManifestEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str
    kind: Literal["workflow", "runtime", "skill"]
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    frontmatter_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    generator: str
    policy_digest: str | None
    files: list[ManifestEntry]


class PlannedFile(BaseModel):
    model_config = _OUT
    path: str
    kind: FileKind
    action: Action
    reason: str


class Installation(BaseModel):
    model_config = _OUT
    operation: Literal["activate", "disable"]
    applied: bool
    repository: str
    policy_digest: str | None
    files: list[PlannedFile]
    conflicts: list[str]
    blockers: list[str]
    policy_changes: list[str]
    services: list[dict[str, str]]
    authority: list[str]
    next: list[str]


@dataclass
class _Op:
    path: str
    kind: str
    action: str
    reason: str
    content: bytes | None = None  # bytes to write; None with action remove
    entry: ManifestEntry | None = None  # manifest record after this run


def _sha(data: bytes | str) -> str:
    return hashlib.sha256(data.encode("utf-8") if isinstance(data, str) else data).hexdigest()


def _guard(root: Path, rel: str) -> Path:
    """Resolve a generated path inside the checkout without crossing a symbolic link."""
    validate_path(rel)
    current = root
    parts = rel.split("/")
    for i, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            return root / rel
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"Refusing to write through symbolic link {'/'.join(parts[:i + 1])}.")
        if i < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"{'/'.join(parts[:i + 1])} is not a directory.")
        if i == len(parts) - 1 and not stat.S_ISREG(info.st_mode):
            raise ValueError(f"{rel} exists and is not a regular file.")
    return root / rel


def _read(root: Path, rel: str) -> bytes | None:
    path = _guard(root, rel)
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _skill_name(surface_id: str, taken: set[str]) -> str:
    base = "phactory-" + (_NON_ALNUM.sub("-", surface_id.lower()).strip("-") or "surface")
    if base in taken:
        base = f"{base}-{_sha(surface_id)[:6]}"
    taken.add(base)
    return base


def _frontmatter(name: str, description: str) -> str:
    return f"---\nname: {name}\ndescription: {json.dumps(description)}\n---\n\n"


def _block(body: str) -> str:
    return f"{BEGIN_MARKER}\n{body.rstrip()}\n{END_MARKER}\n"


def _md(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def _rules_table(rules: list[Rule]) -> list[str]:
    if not rules:
        return ["No rules yet. Ownership alone creates no review obligation."]
    lines = ["| Rule | Kind | Stage | Surfaces | Triggered by | Question | Source |", "|---|---|---|---|---|---|---|"]
    lines += [f"| `{r.id}` | {r.kind} | {r.stage} | {', '.join(r.surfaces)} | {', '.join(f'`{p}`' for p in r.paths)}"
              f" | {_md(r.question)} | {_md(r.source)} |" for r in rules]
    for r in rules:
        if r.verifier is not None:
            lines += ["", f"Collect the destination observation for `{r.id}` from its named verifier, `{r.verifier}`."]
    return lines


def _coordinator_body(policy: Policy, repo: str, digest: str, skills: dict[str, str]) -> str:
    surfaces = ["| Surface | Owner | Paths | Specialist skill |", "|---|---|---|---|"]
    surfaces += [f"| `{s.id}` | {s.owner} | {', '.join(f'`{p}`' for p in s.paths)} | `/{skills[s.id]}` |"
                 for s in policy.surfaces]
    return "\n".join([
        f"# Phactory coordinator - {repo}",
        "",
        (
            f"Generated from `.phactory/policy.json` (digest `{digest[:12]}`). The policy on the base revision is the "
            "authority; if this skill disagrees with it, the policy wins and `phactory activate --policy "
            ".phactory/policy.json --apply` regenerates this file."
        ),
        "",
        (
            "You take one requested outcome through this repository's delivery process: scope it, involve the owners "
            "the policy names, integrate their work, and report what is proven and what is still pending. You "
            "coordinate. You do not hold release authority."
        ),
        "",
        "## Factory",
        "",
        *surfaces,
        "",
        *_rules_table(policy.rules),
        "",
        "## Preconditions",
        "",
        "- `phactory --help` works in this checkout (install the Phactory CLI if it does not).",
        "- The trusted base revision (for example `origin/main`) contains `.phactory/policy.json`.",
        "- Work happens on a feature branch, never on the protected branch.",
        "",
        "## Procedure",
        "",
        (
            "1. **Resume first.** Run `phactory work status`. An active task in this worktree is the work to "
            "continue; its outcome, base, scope and recorded evidence live in `.git/phactory/work.sqlite3`, so a new "
            "session resumes with every earlier decision intact. Use `phactory work history` for finished tasks."
        ),
        (
            "2. **Start the task.** Restate the requested outcome in one sentence. Before implementation, declare the "
            "intended paths: `phactory work start \"<outcome>\" --base <trusted base> --head <feature branch> --path "
            "<path> [--path <path> ...]`. For a change that is already committed, omit `--path`; the actual diff "
            "becomes the declared scope."
        ),
        (
            "3. **Show the plan.** `phactory work next` names the direct owners and next action; `phactory explain` "
            "lists every triggered rule, the reason it triggered, and its status. Share the intended result, owners "
            "and next action with the contributor. Resolve any unowned path before assigning work."
        ),
        (
            "4. **Assign implementation.** For each direct surface run `phactory brief --surface <surface>` and start "
            "one BB child thread with that assignment. Run implementers one at a time in this checkout (or give each "
            "its own worktree with `--new-environment worktree --base-branch <feature branch>` and integrate their "
            "commits yourself); never let two children write the same files or worktree:"
        ),
        "",
        "   ```sh",
        "   bb thread spawn --project \"$BB_PROJECT_ID\" --parent-self --environment \"$PWD\" \\",
        "     --title \"<surface>: <outcome>\" --prompt-file - <<'EOF'",
        "   Use the /<specialist skill> skill in implementer mode.",
        "   Repository: <absolute checkout path> (<repository id>), branch <feature branch>, base <base sha>.",
        "   Outcome: <outcome>.",
        "   Permitted paths: <assigned_paths from the brief>. Anything else goes back to the coordinator.",
        "   Applicable rules and expected proof: <obligations from the brief>.",
        "   Commit on the branch; do not push, merge or edit .phactory/.",
        "   Report: Done / Evidence / Not tested / Blockers, plus any scope you needed but did not take.",
        "   EOF",
        "   ```",
        "",
        (
            "5. **Integrate and hold the scope.** When an implementer returns, inspect its commits and run "
            "`phactory work status`. If `outside_plan` lists paths, the diff has expanded: either reject it (send the "
            "implementer back to remove the out-of-scope edits) or, when the expansion is needed, tell the contributor "
            "what changed, declare it with `phactory work scope --path <path>`, and rerun `phactory explain` to see "
            "the additional owner or check. Evidence whose inputs did not change carries forward; changed inputs "
            "reopen only the affected obligations."
        ),
        (
            "6. **Review.** For each pending review rule, run `phactory brief <rule> --packet <new-file.md>`. "
            "Use a new file outside the checkout. Give the owner's reviewer thread the packet and its SHA-256. "
            "It contains the review brief, scoped change and declared supporting files at the reviewed revision. "
            "Keep prior verdicts out of the review. If the reviewer needs additional material, identify the file "
            "and revision before collecting it. Route a requested correction back to the implementer (step 4), then "
            "brief the review again on the new head."
        ),
        (
            "7. **Record evidence honestly.** Record each returned verdict with the values from its brief: "
            "`phactory record <rule> --actor \"<owner from the brief>\" --status passed|failed|skipped --evidence "
            "\"<finding with file:line, and the reviewer thread>\" --reviewed-head <head> --fingerprint "
            "<fingerprint>`. A local record is an agent attestation for the owner role. It does not satisfy the "
            "GitHub gate, which counts only the named owner's own pull-request review. An absent reviewer stays "
            "pending; never record a pass you did not observe, and never record skipped as passed."
        ),
        (
            "8. **Checks and destinations.** Check rules are satisfied by the repository's own checks. Destination "
            "rules need an observation in the named environment by someone authorized to operate it. Collect that "
            "evidence or report it as outstanding; do not deploy or operate a destination yourself unless the "
            "contributor explicitly authorizes that specific action."
        ),
        (
            "9. **Close.** `phactory work close` succeeds only when the committed change stays inside its declared "
            "scope and both merge and delivery are ready. Otherwise report exactly what is pending and who owes it. "
            "Use `phactory work abandon --reason <text>` for discontinued work."
        ),
        "",
        "## Authority",
        "",
        (
            "- Never merge, push to a protected branch, approve a pull request, deploy, publish or perform a live "
            "external action. A passing decision is technical advice, not permission."
        ),
        (
            "- Never edit `.phactory/policy.json` or generated Factory files in the change being evaluated; a policy "
            "revision goes through its own reviewed pull request."
        ),
        "- Human decisions named by the policy stay with humans: ask the contributor, do not decide for them.",
        "",
        "## Report to the contributor",
        "",
        (
            "Outcome, branch and head; owners involved and why; findings with evidence; obligations passed, failed, "
            "skipped and pending; scope changes; and the next human action (open or update the PR, owner review, "
            "destination proof)."
        ),
    ])


def _specialist_body(policy: Policy, surface: Surface, repo: str, digest: str) -> str:
    rules = [r for r in policy.rules if surface.id in r.surfaces]
    return "\n".join([
        f"# Phactory specialist - {surface.id} ({repo})",
        "",
        (
            f"Generated from `.phactory/policy.json` (digest `{digest[:12]}`); the policy on the base revision wins "
            "over this copy."
        ),
        "",
        f"- **Owner role:** {surface.owner}",
        f"- **Owned paths:** {', '.join(f'`{p}`' for p in surface.paths)}",
        f"- **Responsibility source:** {surface.source}",
        "",
        "## Expertise",
        "",
        surface.expertise,
        "",
        "## Rules this surface answers for",
        "",
        *_rules_table(rules),
        "",
        "## Implementer mode",
        "",
        (
            f"Run `phactory brief --surface {surface.id}` (the coordinator usually supplies it). Edit only the "
            "assigned paths, on the named branch. If the outcome needs any other path, stop and return the path and "
            "reason to the coordinator instead of editing it. Commit, run the tests that cover your change, and "
            "report Done / Evidence / Not tested / Blockers with the commit id."
        ),
        "",
        "## Reviewer mode",
        "",
        (
            "Read the coordinator's packet for the requested rule. Match its SHA-256 to the value the coordinator "
            "supplied and identify the review head and fingerprint in the brief. Use the diff and supporting files "
            "as review material. Request missing evidence before drawing a conclusion that depends on it. Answer the rule's "
            "question with concrete findings: cite file:line, state the consequence, and name a specific correction "
            "when one is needed. Say what you could not observe. Return: rule id, reviewed head, fingerprint, verdict "
            "(passed, failed or skipped), and the evidence. Judge from the code and your expertise, not from the "
            "author's description."
        ),
        "",
        "## Authority",
        "",
        (
            "Your verdict is advice to the coordinator and the human owner. You never merge, push, approve a pull "
            "request, deploy or change `.phactory/`."
        ),
    ])


def _skill_documents(policy: Policy, repo: str, digest: str) -> dict[str, tuple[str, str]]:
    """Skill path -> (frontmatter, generated block)."""
    taken = {COORDINATOR_SKILL}
    names = {s.id: _skill_name(s.id, taken) for s in policy.surfaces}
    docs = {f"{SKILLS_DIR}/{COORDINATOR_SKILL}/SKILL.md": (
        _frontmatter(COORDINATOR_SKILL, f"Take a requested outcome in {repo} through its Phactory process: scope "
                     "it, brief surface owners as BB child threads, hold the declared scope, and track evidence. "
                     "Never merges or deploys."),
        _block(_coordinator_body(policy, repo, digest, names)))}
    for s in policy.surfaces:
        docs[f"{SKILLS_DIR}/{names[s.id]}/SKILL.md"] = (
            _frontmatter(names[s.id], f"Phactory specialist for the {s.id} surface ({s.owner}) in {repo}: "
                         "implement inside its paths or review the rules it answers for."),
            _block(_specialist_body(policy, s, repo, digest)))
    return docs


def _split_skill(text: str) -> tuple[str, str | None, str]:
    """(before, generated block, after); raises when the markers are damaged."""
    begins, ends = text.count(BEGIN_MARKER), text.count(END_MARKER)
    if begins == ends == 0:
        return text, None, ""
    start, stop = text.find(BEGIN_MARKER), text.find(END_MARKER)
    if begins != 1 or ends != 1 or stop < start:
        raise ValueError("generated markers are damaged")
    stop += len(END_MARKER)
    if text[stop:stop + 1] == "\n":
        stop += 1
    return text[:start], text[start:stop], text[stop:]


def _split_frontmatter(text: str) -> tuple[str, str]:
    if text.startswith("---\n"):
        end = text.find("\n---\n", 4)
        if end != -1:
            return text[:end + 5], text[end + 5:]
    return "", text


def _plan_skill(root, rel, frontmatter, block, recorded: ManifestEntry | None, disable) -> _Op:
    raw = _read(root, rel)
    if raw is None:
        if disable:
            return _Op(rel, "skill", "unchanged", "not present")
        entry = ManifestEntry(path=rel, kind="skill", sha256=_sha(block), frontmatter_sha256=_sha(frontmatter))
        return _Op(rel, "skill", "create", "restored (recorded but missing)" if recorded else "new skill",
                   (frontmatter + block).encode(), entry)
    text = raw.decode("utf-8", "replace")
    try:
        before, current, after = _split_skill(text)
    except ValueError as exc:
        return _Op(rel, "skill", "keep" if disable else "conflict", f"{exc}; edit or move the file")
    if current is None:
        if recorded:
            return _Op(rel, "skill", "keep" if disable else "conflict",
                       "the generated block was removed by hand; restore it or delete the file")
        if disable:
            return _Op(rel, "skill", "unchanged", "maintainer file without a generated block")
        user_front, body = _split_frontmatter(text)
        if user_front:
            content = user_front + "\n" + block + ("\n" + body.lstrip("\n") if body.strip() else "")
            fm_sha = None
        else:
            content = frontmatter + block + ("\n" + text if text.strip() else "")
            fm_sha = _sha(frontmatter)
        return _Op(rel, "skill", "update", "existing SKILL.md kept; generated block added", content.encode(),
                   ManifestEntry(path=rel, kind="skill", sha256=_sha(block), frontmatter_sha256=fm_sha))
    ours = (recorded is not None and _sha(current) == recorded.sha256) or (not disable and current == block)
    if not ours:
        reason = ("the generated block was edited after installation" if recorded
                  else "a Phactory block the install manifest does not record")
        return _Op(rel, "skill", "keep" if disable else "conflict", reason + "; move your edits outside the markers")
    fm_sha = recorded.frontmatter_sha256 if recorded else (_sha(frontmatter) if before == frontmatter else None)
    generated_front = fm_sha is not None and _sha(before) == fm_sha
    if disable:
        user = ("" if generated_front else before) + after
        if not user.strip():
            return _Op(rel, "skill", "remove", "generated skill")
        remaining = before + after.lstrip("\n")
        return _Op(rel, "skill", "strip", "generated block removed; maintainer text kept", remaining.encode())
    new_before = frontmatter if generated_front else before
    content = new_before + block + after
    entry = ManifestEntry(path=rel, kind="skill", sha256=_sha(block),
                          frontmatter_sha256=_sha(frontmatter) if generated_front else None)
    if content == text:
        return _Op(rel, "skill", "unchanged", "up to date", None, entry)
    reason = "regenerated; maintainer text outside the block kept" if (after.strip() or not generated_front) \
        else "regenerated from the policy"
    return _Op(rel, "skill", "update", reason, content.encode(), entry)


def _plan_file(root, rel, kind, content: bytes | None, recorded: ManifestEntry | None, disable) -> _Op:
    raw = _read(root, rel)
    if disable:
        if raw is None:
            return _Op(rel, kind, "unchanged", "not present")
        if (recorded and _sha(raw) == recorded.sha256) or (recorded is None and raw == content):
            return _Op(rel, kind, "remove", "generated file")
        return _Op(rel, kind, "keep", "edited after installation" if recorded else "not generated by Phactory")
    assert content is not None
    entry = ManifestEntry(path=rel, kind=kind, sha256=_sha(content))
    if raw is None:
        return _Op(rel, kind, "create", "restored (recorded but missing)" if recorded else "new file", content, entry)
    if raw == content:
        return _Op(rel, kind, "unchanged", "up to date", None, entry)
    if recorded and _sha(raw) == recorded.sha256:
        return _Op(rel, kind, "update", "regenerated", content, entry)
    return _Op(rel, kind, "conflict", "edited after installation; restore it or move your edits elsewhere"
               if recorded else "an existing file Phactory did not generate occupies this path")


def _plan_policy(root, policy: Policy) -> tuple[_Op, list[str]]:
    content = (json.dumps(policy.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n").encode()
    raw = _read(root, POLICY_PATH)
    if raw is None:
        return _Op(POLICY_PATH, "policy", "create", "approved policy", content), [
            f"new policy: {len(policy.surfaces)} surface(s), {len(policy.rules)} rule(s)"]
    try:
        current = load_policy(raw)
    except ValueError as exc:
        return _Op(POLICY_PATH, "policy", "update", f"replaces an invalid policy ({exc})", content), [
            "the existing policy is invalid and is replaced"]
    if current == policy:
        return _Op(POLICY_PATH, "policy", "unchanged", "matches the approved policy (formatting kept)"), []
    changes = []
    for label, old, new in (("surface", current.surfaces, policy.surfaces), ("rule", current.rules, policy.rules)):
        before, after = {i.id: i for i in old}, {i.id: i for i in new}
        changes += [f"{label} {i} added" for i in sorted(after.keys() - before.keys())]
        changes += [f"{label} {i} removed" for i in sorted(before.keys() - after.keys())]
        for i in sorted(before.keys() & after.keys()):
            fields = [k for k in type(after[i]).model_fields if getattr(before[i], k) != getattr(after[i], k)]
            if fields:
                changes.append(f"{label} {i} changes {', '.join(fields)}")
    return _Op(POLICY_PATH, "policy", "update", "policy revision", content), changes


def _read_manifest(root) -> tuple[Manifest | None, str | None]:
    raw = _read(root, MANIFEST_PATH)
    if raw is None:
        return None, None
    try:
        from .core import parse_json
        manifest = Manifest.model_validate(parse_json(raw))
        seen = set()
        allowed_workflows = {WORKFLOW_PATH, REVIEW_NOTICE_PATH}
        allowed_runtime = {f"{RUNTIME_DIR}/{module}" for module in RUNTIME_MODULES}
        for entry in manifest.files:
            valid = ((entry.kind == "workflow" and entry.path in allowed_workflows)
                     or (entry.kind == "runtime" and entry.path in allowed_runtime)
                     or (entry.kind == "skill" and _SKILL_MANIFEST_PATH.fullmatch(entry.path)))
            if not valid or entry.path in seen:
                raise ValueError(f"unexpected or duplicate managed path {entry.path!r}")
            seen.add(entry.path)
        return manifest, None
    except ValueError as exc:
        return None, f"{MANIFEST_PATH} is unreadable ({exc}); repair the installation manifest"


def _generator() -> str:
    from importlib.metadata import PackageNotFoundError, version
    try:
        return f"phactory {version('phactory')}"
    except PackageNotFoundError:
        return "phactory (source checkout)"


def _refresh_workflows(root: Path, policy: Policy) -> list[str]:
    """Validated ``refresh_workflows`` from the maintainer's .phactory/github.json (absent file: none)."""
    from .core import parse_json
    raw = _read(root, GITHUB_CONFIG_PATH)
    if raw is None:
        return []
    try:
        config = GitHubConfig.model_validate(parse_json(raw))
    except ValueError as exc:  # includes ValidationError and duplicate JSON keys
        raise ValueError(f"{GITHUB_CONFIG_PATH} is invalid ({exc}). Nothing was written.") from None
    try:
        validate_config(config, policy)
    except GateError as exc:
        raise ValueError(f"{exc}. Update the GitHub configuration or the proposed policy and preview again. "
                         "Nothing was written.") from None
    return config.refresh_workflows


def _gate_workflow(names: list[str]) -> bytes:
    """The packaged gate with the review notice and ``names`` as its workflow_run list (literal, quoted)."""
    text = GATE_ASSET.read_text(encoding="utf-8")
    if text.count(_GATE_WORKFLOWS_BASELINE + "\n") != 1:
        raise ValueError(f"{GATE_ASSET} lost its workflow_run list; reinstall Phactory.")
    line = f"    workflows: {json.dumps([REVIEW_NOTICE_NAME, *names], ensure_ascii=False)}"
    return text.replace(_GATE_WORKFLOWS_BASELINE + "\n", line + "\n").encode("utf-8")


def _adopt_gate(root: Path, op: _Op, recorded: ManifestEntry, names: list[str], content: bytes) -> _Op:
    """Take over a recorded gate whose only edit is a hand-written workflow_run list now declared in config.

    The file must be exactly the recorded bytes apart from that one line, and the line must list exactly the
    review notice plus ``refresh_workflows``. Any other edit stays a conflict.
    """
    raw = _read(root, op.path)
    if raw is None:
        return op
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return op
    found = _GATE_WORKFLOWS.findall(text)
    if len(found) != 1 or _sha(_GATE_WORKFLOWS.sub(lambda _: _GATE_WORKFLOWS_BASELINE, text)) != recorded.sha256:
        return op
    try:
        listed = json.loads(found[0])
    except ValueError:
        listed = None
    if not (isinstance(listed, list) and all(isinstance(n, str) for n in listed)):
        return _Op(op.path, op.kind, "conflict", "its workflow_run list was edited by hand in a form Phactory "
                   "cannot read; restore it and list the workflow names in "
                   f"{GITHUB_CONFIG_PATH} \"refresh_workflows\"")
    wanted = [REVIEW_NOTICE_NAME, *names]
    if len(listed) == len(set(listed)) and sorted(listed) == sorted(wanted):
        return _Op(op.path, op.kind, "update", f"regenerated; the hand-edited workflow_run list matches "
                   f"{GITHUB_CONFIG_PATH} \"refresh_workflows\"", content,
                   ManifestEntry(path=op.path, kind="workflow", sha256=_sha(content)))
    missing = [n for n in listed if n not in wanted]
    return _Op(op.path, op.kind, "conflict", "its workflow_run list was edited by hand"
               + (f" ({json.dumps(missing, ensure_ascii=False)} not declared)" if missing else "")
               + f"; declare the workflow names in {GITHUB_CONFIG_PATH} \"refresh_workflows\" and preview again")


def _plan(root: Path, policy: Policy | None, disable: bool):
    manifest, manifest_error = _read_manifest(root)
    recorded = {e.path: e for e in manifest.files} if manifest else {}
    ops: list[_Op] = []
    changes: list[str] = []
    conflicts: list[str] = [manifest_error] if manifest_error else []
    desired: dict[str, tuple[str, object]] = {
        REVIEW_NOTICE_PATH: ("workflow", REVIEW_NOTICE_WORKFLOW.encode("utf-8")),
    }
    digest = None
    refresh: list[str] = []
    repo = repository_id(root)
    # Generated files are tracked: name the repository the same way on every clone, never by a local path.
    label = root.name if repo.startswith("file:") else repo
    if not disable:
        assert policy is not None
        digest = policy_digest(policy)
        refresh = _refresh_workflows(root, policy)
        policy_op, changes = _plan_policy(root, policy)
        ops.append(policy_op)
        desired[WORKFLOW_PATH] = ("workflow", _gate_workflow(refresh))
        for module in RUNTIME_MODULES:
            desired[f"{RUNTIME_DIR}/{module}"] = ("runtime", (PACKAGE_DIR / module).read_bytes())
        for rel, doc in _skill_documents(policy, label, digest).items():
            desired[rel] = ("skill", doc)
    else:
        desired[WORKFLOW_PATH] = ("workflow", GATE_ASSET.read_bytes())
        for module in RUNTIME_MODULES:
            desired[f"{RUNTIME_DIR}/{module}"] = ("runtime", (PACKAGE_DIR / module).read_bytes())
        if manifest is None:
            skills = root / SKILLS_DIR
            if skills.is_dir() and not skills.is_symlink():
                for child in sorted(skills.glob("phactory-*/SKILL.md")):
                    desired[child.relative_to(root).as_posix()] = ("skill", None)
    for rel, rec_entry in recorded.items():
        if rel not in desired:
            desired[rel] = (rec_entry.kind, None)
    for rel, (kind, raw_content) in sorted(desired.items()):
        entry: ManifestEntry | None = recorded.get(rel)
        stale = not disable and raw_content is None
        if kind == "skill":
            if isinstance(raw_content, tuple):
                front, block = raw_content
            else:
                front, block = "", ""
            op = _plan_skill(root, rel, front, block, entry, disable or stale)
        else:
            file_bytes = raw_content if isinstance(raw_content, bytes) else None
            op = _plan_file(root, rel, kind, file_bytes, entry, disable or stale)
            if (
                not disable
                and rel == WORKFLOW_PATH
                and op.action == "conflict"
                and entry is not None
                and file_bytes is not None
            ):
                op = _adopt_gate(root, op, entry, refresh, file_bytes)
        if stale and op.action == "remove":
            op.reason = "no longer generated by this policy"
        if stale and op.action == "keep":
            op.entry = entry  # still ours to track, but edited
        if disable and op.action == "keep" and entry:
            op.entry = entry
        ops.append(op)
    workflow_kept = any(o.path == WORKFLOW_PATH and o.action == "keep" for o in ops)
    if disable and workflow_kept:
        for o in ops:
            if o.kind == "runtime" and o.action == "remove":
                o.action, o.reason, o.entry = "keep", "the kept workflow still runs it", recorded.get(o.path)
    conflicts += [f"{o.path}: {o.reason}" for o in ops if o.action == "conflict"]
    entries = [o.entry for o in ops if o.entry is not None and o.action not in ("remove", "conflict")]
    if disable:
        entries = [o.entry for o in ops if o.action == "keep" and o.entry is not None]
    if entries:
        body = Manifest(version=1, generator=_generator(), policy_digest=digest if not disable else None,
                        files=sorted(entries, key=lambda e: e.path))
        manifest_bytes = (json.dumps(body.model_dump(mode="json"), indent=2) + "\n").encode()
        if manifest is not None and not disable and manifest.policy_digest == digest and manifest.files == body.files:
            existing_manifest = _read(root, MANIFEST_PATH)
            if existing_manifest is not None:
                manifest_bytes = existing_manifest  # unchanged: keep generator string and bytes
        ops.append(_manifest_op(root, manifest_bytes))
    elif manifest is not None or manifest_error:
        ops.append(_Op(MANIFEST_PATH, "manifest", "remove", "nothing generated remains"))
    return ops, conflicts, changes, digest, repo


def _manifest_op(root, content: bytes) -> _Op:
    raw = _read(root, MANIFEST_PATH)
    if raw == content:
        return _Op(MANIFEST_PATH, "manifest", "unchanged", "up to date")
    return _Op(MANIFEST_PATH, "manifest", "create" if raw is None else "update", "records generated files", content)


@contextmanager
def _exclusive(root: Path) -> Iterator[None]:
    import fcntl
    folder = Path(git(root, "rev-parse", "--absolute-git-dir").decode().strip()) / "phactory"
    folder.mkdir(parents=True, exist_ok=True)
    with open(folder / "install.lock", "a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError("Another `phactory activate` or `disable` is running in this checkout.") from None
        yield


def _commit(root: Path, ops: list[_Op]) -> None:
    """Stage every new file, then replace targets in order; restore all of them if any step fails."""
    writes: list[tuple[_Op, bytes]] = [
        (o, o.content) for o in ops if o.action in ("create", "update", "strip") and o.content is not None
    ]
    removals = [o for o in ops if o.action == "remove"]
    writes.sort(key=lambda pair: pair[0].kind == "manifest")  # manifest last
    staged: list[tuple[_Op, str]] = []
    created_dirs: list[Path] = []
    replaced: list[tuple[Path, bytes | None]] = []
    try:
        for op, content in writes:
            target = _guard(root, op.path)
            missing = []
            parent = target.parent
            while not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for directory in reversed(missing):
                directory.mkdir()
                created_dirs.append(directory)
            _guard(root, op.path)
            fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".phactory-", suffix=".tmp")
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(tmp, 0o644)
            staged.append((op, tmp))
        for op, tmp in staged:
            target = _guard(root, op.path)
            replaced.append((target, target.read_bytes() if target.exists() else None))
            os.replace(tmp, target)
        for op in removals:
            target = _guard(root, op.path)
            if target.exists():
                replaced.append((target, target.read_bytes()))
                target.unlink()
    except BaseException:
        for target, previous in reversed(replaced):
            if previous is None:
                target.unlink(missing_ok=True)
            else:
                target.write_bytes(previous)
        for _, tmp in staged:
            Path(tmp).unlink(missing_ok=True)
        for directory in reversed(created_dirs):
            with suppress(OSError):
                directory.rmdir()
        raise
    for op in removals:
        parent = (root / op.path).parent
        while parent != root and parent.name and not parent.is_symlink():
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


def _pinned_pydantic() -> str:
    match = _PINNED_PYDANTIC.search(GATE_ASSET.read_text(encoding="utf-8"))
    return f"pydantic=={match.group(1)}" if match else "pydantic"


def _services() -> list[dict[str, str]]:
    return [
        {"service": "GitHub Actions (this repository)",
         "receives": "the protected base branch and the pull request's Git objects, which are diffed but never "
                     "checked out or executed; pull-request reviews and check runs read with a read-only token",
         "writes": f"one `{GATE_CHECK}` check run per evaluated head (checks: write); nothing else"},
        {"service": "PyPI via pip (in the workflow)",
         "receives": f"a download request for {_pinned_pydantic()}; no repository content", "writes": "nothing"},
        {"service": "BB agent threads (the generated skills)",
         "receives": "repository content in the checkout a coordinator or specialist thread reads, sent to the "
                     "model provider that BB thread is configured to use",
         "writes": "the feature branch in that checkout and local task state in .git/phactory/; no push, merge or "
                   "deploy"},
    ]


def _authority(disable: bool) -> list[str]:
    if disable:
        return [
            (
                "Applying removes only files Phactory generated and recorded, unless they were edited; the policy "
                "and .phactory/github.json stay. Nothing is committed or pushed."
            ),
            (
                f"Remove `{GATE_CHECK}` from any branch ruleset that requires it before merging the removal, or "
                "pull requests will wait for a check that no longer runs."
            ),
        ]
    return [
        (
            "Applying writes only the files listed here, in this checkout. It does not commit, push, open a pull "
            "request, or change repository settings."
        ),
        "The Factory takes effect only when a reviewed pull request merges these files into the protected branch.",
        (
            f"The gate starts in advisory mode (neutral check). Enforcement needs a maintainer-reviewed "
            f"{GITHUB_CONFIG_PATH} with \"mode\": \"enforce\" and an administrator requiring `{GATE_CHECK}`."
        ),
        (
            "No generated component can merge, deploy, publish or approve on a person's behalf; local evidence is "
            "an attestation and does not count as a GitHub review."
        ),
    ]


def _next(disable: bool, applied: bool, conflicts, blockers, paths) -> list[str]:
    if conflicts or blockers:
        return ["Resolve the conflicts and blockers listed above, then preview again."]
    listed = " ".join(sorted(paths)) or "(no changes)"
    if not applied:
        return [f"Rerun with --apply to write these files ({'disable' if disable else 'activate --policy PATH'})."]
    if disable:
        return ["Review `git status`, commit the removal on a branch and merge it through your normal review."]
    return ["git switch -c phactory/activate",
            f"git add -A -- {listed}",
            "Commit, open a pull request, and have the maintainers review the policy and generated files.",
            "After it merges, start work with the /phactory-coordinator skill in BB."]


def configure(root: Path, policy: Policy | None, *, apply: bool = False, disable: bool = False) -> dict:
    """Preview (default) or apply the installation for ``policy``, or its removal with ``disable``."""
    root = Path(root).resolve()
    if repo_root(root).resolve() != root:
        raise ValueError(f"{root} is not the top level of a Git working tree.")
    if disable:
        if policy is not None:
            raise ValueError("Supply a policy to activate, or disable=True without a policy.")
        blockers: list[str] = []
    else:
        if policy is None:
            raise ValueError("Supply a policy to activate, or disable=True without a policy.")
        blockers = _blockers_from_dict(policy.model_dump(mode="json"))

    def build():
        return _plan(root, policy, disable)

    ops, conflicts, changes, digest, repo = build()
    applied = False
    if apply:
        if blockers:
            raise ValueError("Cannot activate: " + "; ".join(blockers) + ". Nothing was written.")
        if conflicts:
            raise ValueError("Cannot " + ("disable" if disable else "activate") + ": " + "; ".join(conflicts)
                             + ". Nothing was written.")
        with _exclusive(root):
            ops, conflicts, changes, digest, repo = build()  # re-read under the lock
            if conflicts:
                raise ValueError("Files changed during installation: " + "; ".join(conflicts) + ". Nothing was written.")
            _commit(root, ops)
        applied = True
    touched = [o.path for o in ops if o.action in ("create", "update", "strip", "remove", "unchanged")
               and not (o.action == "unchanged" and o.reason == "not present")]
    return Installation(
        operation="disable" if disable else "activate", applied=applied, repository=repo, policy_digest=digest,
        files=[PlannedFile(path=o.path, kind=o.kind, action=o.action, reason=o.reason) for o in ops],
        conflicts=conflicts, blockers=blockers, policy_changes=changes,
        services=[] if disable else _services(), authority=_authority(disable),
        next=_next(disable, applied, conflicts, blockers, touched),
    ).model_dump(mode="json")
