"""Standalone Markdown review packet for one committed review obligation.

``write_packet`` turns a review obligation into one self-contained, deterministic
Markdown document an independent reviewer can judge without repository access:
the governing brief and its binding (owner, exact revisions, question, review
marker, policy digest), the literal Git diff ``base..head`` for exactly the
obligation's paths, the reviewed candidate text, and the exact content of every
evidence file the rule declares.

Sources and trust boundary
--------------------------
* Every byte comes from immutable Git objects addressed by full object id. The
  working tree, the index and the candidate's ``.gitattributes`` are never read
  (Git runs with an empty attribute source), so a dirty checkout or a
  candidate-supplied ``-diff`` attribute cannot change or hide the material.
* No candidate code runs: external diff drivers and textconv filters are
  disabled, replacement objects are ignored, and lazy fetching from promisor
  remotes is off, so no network service is contacted.
* Pathspec magic is disabled; every path is matched literally.
* Inputs are re-verified against the repository before anything is written: the
  obligation must be the one ``decide`` derives from ``policy`` and ``change``,
  the change's recorded entries must equal Git's own ``base..head`` listing,
  and every evidence file's mode and object id (or verified absence) must equal
  the head tree. A mismatch raises; nothing is guessed.
* Symlinks are shown as their target text and never followed. Submodules,
  directories, binary, non-UTF-8 and oversized blobs are reported as explicit
  metadata (mode, object id, size and reason) instead of content.

Markdown safety: untrusted text (paths, policy text, file content, the brief)
appears only in code spans, backslash-escaped inline text, or fences longer than
any backtick run inside them. Control, format and line-separator characters are
rendered visibly as ``⟨U+XXXX⟩`` and counted.

Output: written to a temporary file next to ``out`` and published by a hard
link, which fails if ``out`` exists. The file is never overwritten and no
partial file is left on error. The returned ``sha256`` digests the exact file
bytes (``shasum -a 256 <path>`` reproduces it); it is an integrity check, not
a signature.
"""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from .artifacts import write_new_file
from .core import Change, Obligation, Policy, decide, parse_file_change, policy_digest
from .repository import RepositoryError

__all__ = ["PacketLimits", "PacketTooLarge", "write_packet"]


@dataclass(frozen=True)
class PacketLimits:
    """Size bounds. A blob above ``max_blob_bytes`` is never read."""

    max_blob_bytes: int = 1_000_000
    max_total_read_bytes: int = 16_000_000
    max_full_text_bytes: int = 128_000
    max_full_text_lines: int = 2_000
    max_diff_bytes: int = 256_000
    max_packet_bytes: int = 4_000_000
    excerpt_context: int = 20


class PacketTooLarge(ValueError):
    """The packet's inputs or the finished document exceed a configured bound."""


_REGULAR = ("100644", "100755")
_SYMLINK = "120000"
_SUBMODULE = "160000"
_TREE = "040000"
_NO_MODE = "000000"

_COMMITTED_STATUSES = {"A", "M", "D", "T"}

# Settings that would otherwise let local or global Git configuration change the
# bytes of the diff. Attribute and textconv influence is removed separately.
_GIT_CONFIG = (
    "core.quotePath=true",
    f"core.attributesFile={os.devnull}",
    "core.bigFileThreshold=512m",
    "diff.noprefix=false",
    "diff.mnemonicPrefix=false",
    "diff.suppressBlankEmpty=false",
)


# --------------------------------------------------------------------------- #
# Git access (immutable objects only)
# --------------------------------------------------------------------------- #


def _git(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update(
        GIT_NO_REPLACE_OBJECTS="1",  # an object id always names its own content
        GIT_ALLOW_PROTOCOL="",
        GIT_NO_LAZY_FETCH="1",  # never contact a promisor remote
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
        GIT_ATTR_NOSYSTEM="1",
        GIT_LITERAL_PATHSPECS="1",
        LC_ALL="C",
    )
    command = ["git", "-C", str(root), "--literal-pathspecs", "--no-replace-objects"]
    for setting in _GIT_CONFIG:
        command += ["-c", setting]
    result = subprocess.run([*command, *args], input=stdin, capture_output=True, env=env, check=False)
    if result.returncode:
        message = result.stderr.decode("utf-8", errors="replace").strip()
        if "attr-source" in message:
            message += " (review packets require Git with --attr-source, introduced in Git 2.41)"
        raise RepositoryError(message or f"Git {args[0]} failed ({result.returncode})")
    return result.stdout


def _verify_commit(root: Path, sha: str, label: str) -> None:
    try:
        found = _git(root, "rev-parse", "--verify", "--quiet", "--end-of-options", sha + "^{commit}")
    except RepositoryError:
        found = b""
    if found.decode("ascii", errors="replace").strip() != sha:
        raise RepositoryError(f"The change's {label} commit {sha} is not in this repository. "
                              "Fetch it or rebuild the change from this checkout.")


def _empty_tree(root: Path) -> str:
    return _git(root, "hash-object", "-t", "tree", "--stdin", stdin=b"").decode("ascii").strip()


def _raw_entries(root: Path, base: str, head: str, paths: list[str]) -> list[tuple[str, str]]:
    raw = _git(root, "diff", "--raw", "-z", "--no-abbrev", "--no-renames", "--no-ext-diff",
               "--no-textconv", "--ignore-submodules=none", base, head, "--", *paths)
    fields = raw.split(b"\0")
    if fields.pop() or len(fields) % 2:
        raise RepositoryError("Git returned an incomplete change listing.")
    try:
        return [
            (name.decode("utf-8"), header.decode("ascii"))
            for header, name in zip(fields[::2], fields[1::2], strict=True)
        ]
    except UnicodeDecodeError as exc:
        raise RepositoryError("Git listed a path that is not valid UTF-8.") from exc


_TREE_ENTRY = re.compile(
    rb"(?P<mode>[0-7]{6}) (?P<type>blob|tree|commit) (?P<oid>[0-9a-f]{40}|[0-9a-f]{64})\t(?P<path>.+)",
    re.DOTALL,
)


def _tree_entry(root: Path, commit: str, path: str) -> tuple[str, str] | None:
    raw = _git(root, "ls-tree", "-z", "--full-tree", commit, "--", path)
    entries = raw.split(b"\0")
    if entries.pop():
        raise RepositoryError("Git returned an incomplete tree listing.")
    if not entries:
        return None
    match = _TREE_ENTRY.fullmatch(entries[0])
    if len(entries) != 1 or not match or match["path"] != path.encode("utf-8"):
        raise RepositoryError(f"Git listed an unexpected tree entry for {path!r} at {commit[:12]}.")
    return match["mode"].decode("ascii"), match["oid"].decode("ascii")


def _object_sizes(root: Path, oids: set[str]) -> dict[str, int]:
    if not oids:
        return {}
    ordered = sorted(oids)
    out = _git(root, "cat-file", "--batch-check=%(objectname) %(objecttype) %(objectsize)",
               stdin=("\n".join(ordered) + "\n").encode("ascii"))
    sizes: dict[str, int] = {}
    for line in out.decode("ascii", errors="replace").splitlines():
        parts = line.split(" ")
        if len(parts) != 3 or parts[1] != "blob":
            raise RepositoryError(f"Git object {parts[0]} is missing or not a file blob ({line.strip()}).")
        sizes[parts[0]] = int(parts[2])
    if set(sizes) != oids:
        raise RepositoryError("Git did not report every requested object.")
    return sizes


# --------------------------------------------------------------------------- #
# Markdown rendering of untrusted text
# --------------------------------------------------------------------------- #

_MAYBE_HAZARD = re.compile(r"[^\t\n\x20-\x7e]")
_HAZARD_CATEGORIES = {"Cc", "Cf", "Zl", "Zp", "Cs", "Co", "Cn"}


def _visible(text: str) -> tuple[str, int]:
    """Render control/format/separator characters as ``⟨U+XXXX⟩``; return the count."""
    count = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal count
        char = match.group()
        if unicodedata.category(char) in _HAZARD_CATEGORIES:
            count += 1
            return f"⟨U+{ord(char):04X}⟩"
        return char

    return _MAYBE_HAZARD.sub(replace, text), count


_BACKTICKS = re.compile(r"`+")
_MARKDOWN_PUNCT = re.compile(r"([!-/:-@\[-`{-~])")
_DIFF_HEADER = re.compile(r"^diff --git ", re.MULTILINE)


def _code(text: str) -> str:
    """An inline code span showing ``text`` exactly (after control escaping)."""
    shown, _ = _visible(text)
    longest = max((len(run) for run in _BACKTICKS.findall(shown)), default=0)
    ticks = "`" * (longest + 1)
    pad = " " if shown.strip(" ") and (shown[0] in "` " or shown[-1] in "` ") else ""
    return f"{ticks}{pad}{shown}{pad}{ticks}"


def _inline(text: str) -> str:
    """Single-line prose with every ASCII punctuation character escaped."""
    shown, _ = _visible(text.replace("\n", " "))
    return _MARKDOWN_PUNCT.sub(r"\\\1", shown)


def _fence(body: str, info: str = "") -> str:
    longest = max((len(run) for run in _BACKTICKS.findall(body)), default=0)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}{info}\n{body}\n{ticks}"


def _escaped_note(count: int) -> list[str]:
    if not count:
        return []
    return [f"{count} control, format or separator character(s) shown as ⟨U+XXXX⟩."]


def _text_block(text: str) -> list[str]:
    shown, count = _visible(text.rstrip("\n"))
    return [_fence(shown), *_escaped_note(count)]


# --------------------------------------------------------------------------- #
# Blob classification
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Side:
    """One endpoint of a path: its Git mode/object and, if readable, its text."""

    mode: str
    oid: str | None
    size: int | None = None
    text: str | None = None
    reason: str | None = None  # why content is not shown, when it is not

    @property
    def absent(self) -> bool:
        return self.mode == _NO_MODE

    @property
    def diffable(self) -> bool:
        return self.absent or self.text is not None


def _describe_kind(mode: str) -> str:
    return {"100644": "regular file", "100755": "executable file", _SYMLINK: "symbolic link",
            _SUBMODULE: "submodule (gitlink)", _TREE: "directory (tree)", _NO_MODE: "absent"}.get(mode, mode)


def _classify(mode: str, oid: str | None, data: dict[str, bytes], sizes: dict[str, int],
              limits: PacketLimits) -> _Side:
    if mode == _NO_MODE or oid is None:
        return _Side(_NO_MODE, None)
    if mode == _SUBMODULE:
        return _Side(mode, oid, reason="a submodule commit; its content lives in another repository")
    if mode == _TREE:
        return _Side(mode, oid, reason="a directory, not a file")
    size = sizes[oid]
    if size > limits.max_blob_bytes:
        return _Side(mode, oid, size, reason=f"{size} bytes exceeds the {limits.max_blob_bytes}-byte read limit; "
                                             "the object was not read")
    raw = data[oid]
    if b"\0" in raw:
        return _Side(mode, oid, size, reason="binary content (contains NUL bytes)")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return _Side(mode, oid, size, reason="not valid UTF-8 text")
    return _Side(mode, oid, size, text=text)


def _metadata(side: _Side) -> str:
    if side.absent:
        return "absent"
    parts = [_describe_kind(side.mode), f"mode {side.mode}", f"object {_code(side.oid or '')}"]
    if side.size is not None:
        parts.append(f"{side.size} bytes")
    return ", ".join(parts)


def _lines(text: str) -> tuple[list[str], list[str]]:
    """Split text into display lines plus notes on line endings."""
    notes: list[str] = []
    if text == "":
        return [], ["Empty file."]
    body = text.removesuffix("\n")
    if not text.endswith("\n"):
        notes.append("No newline at end of file.")
    lines = body.split("\n")
    if len(lines) > 0 and all(line.endswith("\r") for line in lines) and text.endswith("\n"):
        lines = [line[:-1] for line in lines]
        notes.append("Line endings are CRLF; shown as plain line breaks.")
    return lines, notes


def _numbered(lines: list[str], start: int, stop: int, width: int) -> tuple[str, int]:
    rendered, total = [], 0
    for number in range(start, stop + 1):
        shown, count = _visible(lines[number - 1])
        total += count
        rendered.append(f"{number:>{width}} | {shown}")
    return "\n".join(rendered), total


# --------------------------------------------------------------------------- #
# Packet assembly
# --------------------------------------------------------------------------- #

_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", re.MULTILINE)


def _check_inputs(policy: Policy, change: Change, obligation: Obligation, brief: str) -> None:
    for value, model, label in ((policy, Policy, "policy"), (change, Change, "change"),
                                (obligation, Obligation, "obligation")):
        if not isinstance(value, model):
            raise TypeError(f"{label} must be a {model.__name__}, got {type(value).__name__}")
    if not isinstance(brief, str) or not brief.strip():
        raise ValueError("The brief is empty. Pass the plain-text brief generated for this obligation.")
    if "\0" in brief:
        raise ValueError("The brief contains a NUL character.")
    if obligation.kind != "review":
        raise ValueError(f"Rule {obligation.rule_id!r} is a {obligation.kind} obligation; "
                         "review packets are only produced for review obligations.")
    current = next((o for o in decide(policy, change, []).obligations if o.rule_id == obligation.rule_id), None)
    if current is None:
        raise ValueError(f"Rule {obligation.rule_id!r} does not apply to change {change.head[:12]} "
                         "under this policy.")
    material = ("title", "kind", "stage", "question", "surfaces", "required_actors", "paths", "triggers",
                "fingerprint", "evidence_files")
    differing = [f for f in material if getattr(current, f) != getattr(obligation, f)]
    if differing:
        raise ValueError(f"The obligation for {obligation.rule_id!r} does not match this policy and change "
                         f"({', '.join(differing)} differ). Recompute the decision and regenerate the brief.")
    unready = [e.path for e in obligation.evidence_files if e.state in ("unresolved", "planned")]
    if unready:
        raise ValueError("Evidence files are not resolved at a committed head: " + ", ".join(unready)
                         + ". Build the change from committed revisions with the policy so each file is resolved.")
    for path in obligation.paths:
        if parse_file_change(change.files[path]).status[0] not in _COMMITTED_STATUSES:
            raise ValueError(f"{path!r} is not recorded as a committed Git change ({change.files[path]!r}). "
                             "Packets need a change built from committed base and head revisions.")
    if obligation.fingerprint not in brief or change.head not in brief:
        raise ValueError("The brief does not name this obligation's fingerprint and review head; "
                         "it was generated for different material.")


def _sides(header: str) -> tuple[tuple[str, str | None], tuple[str, str | None], str]:
    src_mode, dst_mode, src_oid, dst_oid, status = header[1:].split(" ")
    zero = set("0")
    return ((src_mode, None if set(src_oid) == zero else src_oid),
            (dst_mode, None if set(dst_oid) == zero else dst_oid), status)


def _patch_sections(root: Path, base: str, head: str, path: str, empty_tree: str) -> str:
    """The literal ``git diff`` text for exactly ``path`` (not paths below it)."""
    entries = _raw_entries(root, base, head, [path])
    patch = _git(root, f"--attr-source={empty_tree}", "diff", "--patch", "--text", "--no-color",
                 "--no-ext-diff", "--no-textconv", "--no-renames", "--full-index", "--src-prefix=a/",
                 "--dst-prefix=b/", "--no-relative", "--unified=3", "--inter-hunk-context=0",
                 "--diff-algorithm=myers", "--no-indent-heuristic", "--submodule=short",
                 "--ignore-submodules=none", f"-O{os.devnull}", base, head, "--", path)
    text = patch.decode("utf-8")
    # Patch sections start at "diff --git "; content lines always carry a
    # one-character prefix, so this split is exact. Git emits sections in the
    # same order as the raw listing, two for a type change.
    starts = [m.start() for m in _DIFF_HEADER.finditer(text)]
    sections = [text[a:b] for a, b in zip(starts, [*starts[1:], len(text)], strict=True)]
    expected = [name for name, header in entries for _ in range(2 if header.split(" ")[-1] == "T" else 1)]
    if text[: starts[0] if starts else len(text)] or len(sections) != len(expected):
        raise RepositoryError(f"Git's patch for {path!r} did not match its change listing.")
    return "".join(s for s, name in zip(sections, expected, strict=True) if name == path).rstrip("\n")


def _excerpt_ranges(diff: str | None, total: int, context: int) -> list[tuple[int, int]]:
    if not diff:
        return []
    spans = []
    for match in _HUNK.finditer(diff):
        start, length = int(match.group(1)), int(match.group(2) or "1")
        if start == 0:  # the head side is empty (a deletion section)
            continue
        first, last = (start, start + length - 1) if length else (start, start)
        spans.append((max(1, first - context), min(total, last + context)))
    merged: list[tuple[int, int]] = []
    for first, last in sorted(spans):
        if merged and first <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return [(a, b) for a, b in merged if a <= b]


def _candidate_text(side: _Side, status: str, diff: str | None, limits: PacketLimits) -> list[str]:
    if side.absent:
        where = "as removed lines in the diff above" if diff else "only at the base revision (see the metadata above)"
        return ["Deleted at the review head. Its base content appears " + where + "."]
    if side.text is None:
        command = f"git cat-file -p {side.oid}"
        return [f"Content not included: {side.reason}. Metadata: {_metadata(side)}.",
                *([f"Inspect it in a clone with {_code(command)}."] if side.mode not in (_SUBMODULE, _TREE) else [])]
    if side.mode == _SYMLINK:
        return ["Symbolic link; the target below is shown as text and was not followed.", *_text_block(side.text)]
    lines, notes = _lines(side.text)
    width = max(1, len(str(len(lines))))
    if status == "A" and diff and len(lines) <= limits.max_full_text_lines:
        return [f"Added file: its complete text is the diff above (lines 1\u2013{len(lines)})." if lines
                else "Added empty file.", *notes]
    if len(side.text.encode("utf-8")) <= limits.max_full_text_bytes and len(lines) <= limits.max_full_text_lines:
        if not lines:
            return notes
        body, count = _numbered(lines, 1, len(lines), width)
        return [f"Complete text, {len(lines)} lines.", _fence(body), *notes, *_escaped_note(count)]
    out = [
        (
            f"Long file ({len(lines)} lines, {side.size} bytes): the complete text is not included. "
            f"Excerpts below show the changed regions with {limits.excerpt_context} lines of context. "
            f"Read the whole file in a clone with {_code(f'git cat-file -p {side.oid}')}."
        )
    ]
    ranges = _excerpt_ranges(diff, len(lines), limits.excerpt_context)
    if not ranges:
        out.append("No excerpt is available because the diff was omitted.")
    previous = 0
    for first, last in ranges:
        if first > previous + 1:
            out.append(f"… lines {previous + 1}\u2013{first - 1} omitted …")
        body, count = _numbered(lines, first, last, width)
        out += [f"Lines {first}\u2013{last} of {len(lines)}:", _fence(body), *_escaped_note(count)]
        previous = last
    if ranges and previous < len(lines):
        out.append(f"… lines {previous + 1}\u2013{len(lines)} omitted …")
    return out + notes


def _evidence_text(side: _Side, limits: PacketLimits) -> list[str]:
    if side.text is None:
        lines = [f"Content not included: {side.reason}."]
        if side.mode not in (_SUBMODULE, _TREE):
            lines.append(f"Inspect it in a clone with {_code(f'git cat-file -p {side.oid}')}.")
        return lines
    if side.mode == _SYMLINK:
        return ["Symbolic link; the target below is shown as text and was not followed.", *_text_block(side.text)]
    lines, notes = _lines(side.text)
    if len(side.text.encode("utf-8")) > limits.max_full_text_bytes or len(lines) > limits.max_full_text_lines:
        return [
            (
                f"Content omitted: {len(lines)} lines, {side.size} bytes exceeds the packet's full-text limit "
                f"({limits.max_full_text_lines} lines or {limits.max_full_text_bytes} bytes). "
                f"Read it in a clone with {_code(f'git cat-file -p {side.oid}')}."
            )
        ]
    if not lines:
        return notes
    body, count = _numbered(lines, 1, len(lines), len(str(len(lines))))
    return [f"Exact content, {len(lines)} lines.", _fence(body), *notes, *_escaped_note(count)]


def _render(policy: Policy, change: Change, obligation: Obligation, brief: str, root: Path,
            limits: PacketLimits) -> str:
    base, head = change.base, change.head
    _verify_commit(root, base, "base")
    _verify_commit(root, head, "head")

    listed = dict(_raw_entries(root, base, head, list(obligation.paths)))
    for path in obligation.paths:
        if listed.get(path) != change.files[path]:
            raise RepositoryError(
                f"The change records {path!r} as {change.files[path]!r}, but Git reports "
                f"{listed.get(path, 'no change')!r} for {base[:12]}..{head[:12]}. Rebuild the change.")

    evidence_entries: dict[str, tuple[str, str] | None] = {}
    for item in obligation.evidence_files:
        entry = _tree_entry(root, head, item.path)
        recorded = (item.mode, item.oid) if item.state == "present" else None
        if entry != recorded:
            raise RepositoryError(
                f"Evidence file {item.path!r} is recorded as {item.state} but the head tree has "
                f"{'no entry' if entry is None else ' '.join(entry)}. Rebuild the change.")
        evidence_entries[item.path] = entry

    endpoints = {path: _sides(change.files[path]) for path in obligation.paths}
    readable = {oid for src, dst, _ in endpoints.values() for mode, oid in (src, dst)
                if oid and mode in (*_REGULAR, _SYMLINK)}
    readable |= {e[1] for e in evidence_entries.values() if e and e[0] in (*_REGULAR, _SYMLINK)}
    sizes = _object_sizes(root, readable)
    to_read = sorted(oid for oid in readable if sizes[oid] <= limits.max_blob_bytes)
    planned = sum(sizes[oid] for oid in to_read)
    if planned > limits.max_total_read_bytes:
        raise PacketTooLarge(
            f"Rule {obligation.rule_id!r} needs {planned} bytes of file content, over the "
            f"{limits.max_total_read_bytes}-byte limit. Narrow the rule's paths or evidence files, split the "
            "change, or raise PacketLimits.max_total_read_bytes.")
    data = {oid: _git(root, "cat-file", "blob", oid) for oid in to_read}
    for oid in to_read:
        if len(data[oid]) != sizes[oid]:
            raise RepositoryError(f"Git returned {len(data[oid])} bytes for object {oid}, expected {sizes[oid]}.")

    empty_tree = _empty_tree(root)
    owners = sorted((s for s in policy.surfaces if s.id in obligation.surfaces), key=lambda s: s.id)
    marker = f"Phactory-Review: {obligation.rule_id} {obligation.fingerprint}"
    excluded = len(change.files) - len(obligation.paths)

    out: list[str] = [
        f"# Phactory review packet: {_inline(obligation.rule_id)}",
        "",
        (
            "This document is the complete review material for one obligation. Every file below was read from "
            "immutable Git objects at the named commits; no working-tree file, network service or candidate code "
            "was used. Judge only what it contains and name anything you could not assess."
        ),
        "",
        "## Binding",
        "",
        f"- Repository: {_code(change.repository)}",
        f"- Rule: {_code(obligation.rule_id)} ({obligation.kind}, {obligation.stage} stage)",
        f"- Title: {_inline(obligation.title)}",
        f"- Base commit: {_code(base)}",
        f"- Review head: {_code(head)}",
        f"- Obligation fingerprint: {_code(obligation.fingerprint)}",
        f"- Policy digest (SHA-256 of the canonical policy JSON): {_code(policy_digest(policy))}",
        "- Owners whose verdict is required: " + ", ".join(_inline(a) for a in obligation.required_actors),
        "",
        "Review marker (return it exactly with the verdict):",
        "",
        _fence(marker),
        "",
        "## Question",
        "",
        *_text_block(obligation.question),
        "",
        "## Owners",
        "",
    ]
    for surface in owners:
        out += [f"### {_inline(surface.owner)} (surface {_code(surface.id)})", "", "Expertise:", "",
                *_text_block(surface.expertise), "", "Authority:", "", *_text_block(surface.source), "",
                "Owned patterns: " + ", ".join(_code(p) for p in surface.paths), ""]
    out += ["## Governing brief", "", "The brief as issued, verbatim:", "", *_text_block(brief), "",
            "## Scope", "",
            f"Reviewed paths ({len(obligation.paths)}), each triggered by the rule pattern shown:", ""]
    for path in obligation.paths:
        patterns = sorted({t.pattern for t in obligation.triggers if t.path == path})
        out.append(f"- {_code(path)} matches " + ", ".join(_code(p) for p in patterns))
    out += ["", f"{excluded} other changed path(s) in this candidate are outside this obligation and are not "
            "part of this packet." if excluded else "The candidate changes no other paths.", ""]

    sides: dict[str, tuple[_Side, _Side, str]] = {}
    out += [
        "## Diff (base → review head)",
        "",
        (
            "Literal `git diff` output for each reviewed path, without renames, external drivers, textconv "
            "or repository attributes."
        ),
        "",
    ]
    diffs: dict[str, str | None] = {}
    for path in obligation.paths:
        (src_mode, src_oid), (dst_mode, dst_oid), status = endpoints[path]
        src = _classify(src_mode, src_oid, data, sizes, limits)
        dst = _classify(dst_mode, dst_oid, data, sizes, limits)
        sides[path] = (src, dst, status)
        out += [f"### {_code(path)}", "", f"- Change: {status}", f"- Base: {_metadata(src)}",
                f"- Head: {_metadata(dst)}", ""]
        diff: str | None = None
        if src.diffable and dst.diffable:
            diff = _patch_sections(root, base, head, path, empty_tree)
            if len(diff.encode("utf-8")) > limits.max_diff_bytes:
                out += [f"Diff omitted: {len(diff.encode('utf-8'))} bytes exceeds the {limits.max_diff_bytes}-byte "
                        "per-file limit. Reproduce it in a clone with "
                        + _code(f"git diff --no-ext-diff --no-textconv {base} {head}") + " for this path.", ""]
                diff = None
            else:
                shown, count = _visible(diff)
                out += [_fence(shown, "diff"), *_escaped_note(count), ""]
        else:
            reasons = [f"{label} side is {side.reason}" for label, side in (("base", src), ("head", dst))
                       if side.reason]
            out += ["Diff not shown: " + "; ".join(reasons) + ". The metadata above is the complete record.", ""]
        diffs[path] = diff

    out += ["## Candidate text at the review head", ""]
    for path in obligation.paths:
        src, dst, status = sides[path]
        out += [f"### {_code(path)}", "", *_candidate_text(dst, status, diffs[path], limits), ""]

    out += ["## Supporting evidence files", ""]
    if not obligation.evidence_files:
        out += ["The rule declares no supporting evidence files.", ""]
    for item in obligation.evidence_files:
        entry = evidence_entries[item.path]
        out += [f"### {_code(item.path)}", ""]
        if entry is None:
            out += [f"Verified absent: the tree of {_code(head)} has no entry at this path.", ""]
            continue
        side = _classify(entry[0], entry[1], data, sizes, limits)
        out += [f"Present at the review head: {_metadata(side)}.", "", *_evidence_text(side, limits), ""]

    out += [
        "## Reading this packet",
        "",
        "- Numbered lines use the form `line | text`; the number and separator are not file content.",
        (
            "- Characters that could alter rendering (controls, bidirectional and zero-width formatting, line "
            "separators) are shown as ⟨U+XXXX⟩ and counted where they occur."
        ),
        (
            "- Omitted content is always marked with its reason and a command that reproduces it from the "
            "object id."
        ),
        (
            "- The SHA-256 issued with this file covers its exact bytes. Verify it with `shasum -a 256`. It "
            "detects alteration; it is not a signature."
        ),
        "",
    ]
    return "\n".join(out)


def write_packet(root: Path, policy: Policy, change: Change, obligation: Obligation, brief: str, out: Path,
                 *, limits: PacketLimits | None = None) -> dict[str, str]:
    """Write the review packet for ``obligation`` to the new file ``out``.

    Returns ``path`` (absolute), ``sha256`` (of the file bytes), ``rule_id``,
    ``head`` and ``fingerprint``. Raises ``ValueError`` (including
    ``RepositoryError`` and ``PacketTooLarge``) for inputs that do not describe
    this repository's committed change, and ``FileExistsError`` if ``out``
    exists. On any error no file is created at ``out``.
    """
    limits = limits or PacketLimits()
    _check_inputs(policy, change, obligation, brief)
    target = Path(os.path.abspath(out))
    if os.path.lexists(target):
        raise FileExistsError(f"{target} already exists; review packets are never overwritten. "
                              "Choose a new output path.")
    if not target.parent.is_dir():
        raise FileNotFoundError(f"Output directory {target.parent} does not exist.")
    data = _render(policy, change, obligation, brief, Path(root), limits).encode("utf-8")
    if len(data) > limits.max_packet_bytes:
        raise PacketTooLarge(
            f"The packet for rule {obligation.rule_id!r} would be {len(data)} bytes, over the "
            f"{limits.max_packet_bytes}-byte limit. Narrow the rule's paths, split the change, or raise "
            "PacketLimits.max_packet_bytes.")
    write_new_file(target, data)
    return {"path": str(target), "sha256": hashlib.sha256(data).hexdigest(), "rule_id": obligation.rule_id,
            "head": change.head, "fingerprint": obligation.fingerprint}
