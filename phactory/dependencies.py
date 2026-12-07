"""Declared local dependencies between tracked Cargo packages, read from Git objects only.

A record says that one tracked ``Cargo.toml`` declares, in its direct normal ``[dependencies]`` table, an
explicit local ``path`` to the directory of another tracked ``Cargo.toml`` whose package name is the one the
declaration asks for. It is evidence for a maintainer, never policy: nothing here infers ownership, review
or enforcement.

Only what the tracked tree proves is reported. A declaration is left out when any part cannot be settled
from it: registry, git and workspace-inherited dependencies; ``[dev-dependencies]``, ``[build-dependencies]``
and ``[target.*]`` tables; a path that leaves the repository, starts at a configured ``base``, crosses a
symbolic link, submodule or untracked directory (``link/..`` is never collapsed to a false match), or does not
name a tracked regular ``Cargo.toml``; a provider whose ``[package].name`` differs from the dependency key or
its ``package`` rename; and any value of the wrong type. Cargo is never run and the network is never used.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import PurePosixPath

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from .core import validate_path

__all__ = ["MANIFEST_NAME", "DeclaredDependency", "declared_dependencies"]

MANIFEST_NAME = "Cargo.toml"
_REGULAR_MODES = {"100644", "100755"}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_DRIVE = re.compile(r"[A-Za-z]:")


class DeclaredDependency(BaseModel):
    """``consumer_manifest`` declares ``[dependencies].<dependency_key>`` with a local path to ``provider_manifest``."""

    model_config = ConfigDict(extra="forbid", strict=True)
    consumer_manifest: str
    provider_manifest: str
    dependency_key: str = Field(min_length=1)
    optional: bool

    @field_validator("consumer_manifest", "provider_manifest")
    @classmethod
    def _manifest_path(cls, value: str) -> str:
        validate_path(value)
        if PurePosixPath(value).name != MANIFEST_NAME:
            raise ValueError(f"{value!r} is not a {MANIFEST_NAME} path")
        return value

    @field_validator("dependency_key")
    @classmethod
    def _key(cls, value: str) -> str:
        if not value.strip() or not value.isprintable():
            raise ValueError("a dependency key must be nonempty printable text")
        return value

    @model_validator(mode="after")
    def _distinct(self) -> DeclaredDependency:
        if self.consumer_manifest == self.provider_manifest:
            raise ValueError("a manifest cannot declare a dependency on itself")
        return self


def _directories(entries: Mapping[str, tuple[str, str]]) -> set[str]:
    """Directories the tree really contains: every proper prefix of a tracked path.

    Git cannot track a path beneath a symbolic link or submodule, so none of these crosses one.
    """
    found = set()
    for path in entries:
        parts = path.split("/")[:-1]
        for i in range(1, len(parts) + 1):
            found.add("/".join(parts[:i]))
    return found


def _resolve(consumer: str, value: object, entries: Mapping[str, tuple[str, str]],
             directories: set[str]) -> str | None:
    """The tracked provider manifest a ``path`` value names, relative to the consumer's directory, or None."""
    if not isinstance(value, str) or not value or _CONTROL.search(value) or "\\" in value:
        return None
    if value.startswith("/") or _WINDOWS_DRIVE.match(value):
        return None
    stack = list(PurePosixPath(consumer).parent.parts)
    for part in value.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            # Step out only of a directory the tree contains; `link/..` or `missing/..` stays unresolved.
            if not stack or "/".join(stack) not in directories:
                return None
            stack.pop()
            continue
        stack.append(part)
    provider = "/".join([*stack, MANIFEST_NAME])
    if entries.get(provider, ("", ""))[0] not in _REGULAR_MODES:
        return None
    try:
        validate_path(provider)
    except ValueError:
        return None
    return provider


def declared_dependencies(manifests: Mapping[str, object], entries: Mapping[str, tuple[str, str]]
                          ) -> list[DeclaredDependency]:
    """Local path dependencies proven by tracked manifests.

    ``manifests`` maps each tracked regular ``Cargo.toml`` that was read and parsed to its TOML document;
    ``entries`` is the tracked tree (path -> (mode, object id)). Both come from Git objects at the discovery
    basis. Results are sorted by consumer manifest, then dependency key.
    """
    if not manifests:
        return []
    directories = _directories(entries)
    found: list[DeclaredDependency] = []
    for consumer in sorted(manifests):
        document = manifests[consumer]
        if PurePosixPath(consumer).name != MANIFEST_NAME or not isinstance(document, dict):
            continue
        if not isinstance(document.get("package"), dict):
            continue  # a virtual workspace manifest cannot declare [dependencies]
        table = document.get("dependencies")
        if not isinstance(table, dict):
            continue
        for key in sorted(table):
            spec = table[key]
            if not key or not isinstance(spec, dict) or "path" not in spec:
                continue  # a version string, or a registry/git table without a local path
            if "workspace" in spec or "git" in spec or "base" in spec:
                continue  # inherited, ambiguous, or relative to a configured base rather than this manifest
            optional = spec.get("optional", False)
            expected = spec.get("package", key)
            if not isinstance(optional, bool) or not isinstance(expected, str) or not expected:
                continue
            provider = _resolve(consumer, spec["path"], entries, directories)
            if provider is None or provider == consumer:
                continue
            target = manifests.get(provider)
            package = target.get("package") if isinstance(target, dict) else None
            if not isinstance(package, dict) or package.get("name") != expected:
                continue
            try:
                record = DeclaredDependency(consumer_manifest=consumer, provider_manifest=provider,
                                            dependency_key=key, optional=optional)
            except ValidationError:
                continue  # The manifest cannot be represented by a safe discovery record.
            found.append(record)
    return found
