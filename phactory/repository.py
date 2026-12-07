"""Read revision-bound policy and changes from Git without checking out the candidate."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from .core import (
    AbsentEvidence,
    Change,
    EvidenceFileState,
    Policy,
    PresentEvidence,
    load_policy,
    required_evidence_paths,
    validate_evidence_path,
)

POLICY_PATH = ".phactory/policy.json"


class RepositoryError(ValueError):
    """A required Git fact could not be established."""


def git(root: Path, *args: str) -> bytes:
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        env.pop(name, None)
    result = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, env=env, check=False,
    )
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        raise RepositoryError(message or f"Git {args[0]} failed ({result.returncode})")
    return result.stdout


def repo_root(path: Path, *, allow_bare: bool = False) -> Path:
    if allow_bare and git(path, "rev-parse", "--is-bare-repository").strip() == b"true":
        return Path(os.fsdecode(git(path, "rev-parse", "--absolute-git-dir").rstrip(b"\n")))
    return Path(os.fsdecode(git(path, "rev-parse", "--show-toplevel").rstrip(b"\n")))


def revision(root: Path, ref: str) -> str:
    if not ref or ref.startswith("-"):
        raise RepositoryError("Specify a Git commit, branch, or tag.")
    return git(root, "rev-parse", "--verify", "--end-of-options", ref + "^{commit}").decode().strip()


def repository_id(root: Path) -> str:
    if b"origin" not in git(root, "remote").splitlines():
        return repo_root(root, allow_bare=True).as_uri()
    origin = git(root, "remote", "get-url", "origin").decode().strip()
    scp = re.fullmatch(r"(?:[^/@:]+@)?([^/:]+):(.+)", origin) if "://" not in origin else None
    if scp:
        host, path = scp.groups()
    else:
        parsed = urlsplit(origin)
        host, path = parsed.hostname or "", parsed.path
    path = path.strip("/").removesuffix(".git")
    if host.lower() == "github.com":
        return path.lower()
    if host:
        return host.lower() + "/" + path
    return repo_root(root, allow_bare=True).as_uri()


def read_policy(root: Path, rev: str | None = None) -> Policy:
    if rev is None:
        data = (root / POLICY_PATH).read_bytes()
    else:
        commit = revision(root, rev)
        try:
            data = git(root, "show", f"{commit}:{POLICY_PATH}")
        except RepositoryError as exc:
            raise RepositoryError(
                f"No trusted {POLICY_PATH} at {commit[:12]}. "
                "Preview a maintainer proposal with --policy PATH."
            ) from exc
    return load_policy(data)


_TREE_ENTRY = re.compile(
    rb"(?P<mode>[0-7]{6}) (?P<type>blob|tree|commit) (?P<oid>[0-9a-f]{40}|[0-9a-f]{64})\t(?P<path>.+)",
    re.DOTALL,
)


def evidence_at(root: Path, commit: str, paths: list[str]) -> dict[str, PresentEvidence | AbsentEvidence]:
    """State of each exact path in ``commit``'s tree, from Git tree metadata only.

    A listed path is ``present`` with its tree mode and object id (file content
    is never read). A path the tree lookup does not list is ``absent``: the
    lookup succeeded and positively found nothing. Any Git failure (unknown
    commit, missing or corrupt tree object) raises ``RepositoryError`` instead,
    so an unreadable tree is never reported as an absent file.
    """
    wanted = sorted(set(paths))
    for path in wanted:
        validate_evidence_path(path)
    found: dict[str, PresentEvidence | AbsentEvidence] = {}
    for path in wanted:
        # One exact lookup per path: with several pathspecs, a directory spec
        # makes ls-tree recurse and list siblings of the other specs.
        raw = git(root, "--literal-pathspecs", "ls-tree", "-z", "--full-tree", commit, "--", path)
        entries = raw.split(b"\0")
        if entries.pop():
            raise RepositoryError("Git returned an incomplete tree listing.")
        if not entries:
            found[path] = AbsentEvidence(state="absent")
            continue
        match = _TREE_ENTRY.fullmatch(entries[0])
        if len(entries) != 1 or not match or match["path"].decode("utf-8") != path:
            raise RepositoryError(f"Git listed {entries!r} for evidence path {path!r} at {commit[:12]}.")
        found[path] = PresentEvidence.model_validate({"state": "present", "mode": match["mode"].decode("ascii"),
                                                      "oid": match["oid"].decode("ascii")})
    return dict(sorted(found.items()))


def make_change(root: Path, base: str, head: str, repository: str | None = None, *,
                policy: Policy | None = None) -> Change:
    """Committed change ``merge-base(base, head)..head``.

    With ``policy``, also resolves at ``head`` every evidence file named by a
    rule the change triggers. Without it, such rules stay unresolved (pending).
    """
    base_sha, head_sha = revision(root, base), revision(root, head)
    ancestor = git(root, "merge-base", base_sha, head_sha).decode().strip()
    raw = git(root, "diff", "--raw", "-z", "--no-abbrev", "--no-renames",
              "--no-ext-diff", "--no-textconv", ancestor, head_sha, "--")
    fields = raw.split(b"\0")
    if fields.pop() or len(fields) % 2:
        raise RepositoryError("Git returned an incomplete change inventory.")
    files: dict[str, str] = {}
    for header, name in zip(fields[::2], fields[1::2], strict=True):
        # Includes modes and before/after object IDs (including zero IDs on delete/add).
        files[name.decode("utf-8")] = header.decode("ascii")
    evidence: dict[str, EvidenceFileState] = (
        {
            path: state
            for path, state in evidence_at(
                root, head_sha, required_evidence_paths(policy, list(files))
            ).items()
        }
        if policy
        else {}
    )
    return Change(repository=repository or repository_id(root), base=ancestor, head=head_sha, files=files,
                  evidence=evidence)
