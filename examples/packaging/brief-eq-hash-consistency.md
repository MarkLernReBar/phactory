# Owner brief — eq-hash-consistency

For every changed __eq__, __hash__ or canonicalization step, do objects that compare equal still produce equal hashes, and which test asserts it?

Scope: committed
Outcome: Requirement equality and hashing agree for trailing-zero-equivalent specifiers (pypa/packaging#1232, dry run)
Repository: pypa/packaging
Base: d0e98fffe9fd5c5258dbcb24f09e5583c1355618
Review head: 70b88af3af7126af7a3778862eeea0e6e15e3a80
Fingerprint: 6dd3749944d0cf88002380f148e4b3da1899013b67b1d28b7c6b354176bc0be3
Stage: merge

## operator-placeholder-core (core)
Requirement, Specifier, SpecifierSet, Version, Marker and Tag are public value objects; CI runs downstream suites for pip, build, setuptools, pyproject_metadata and packaging_legacy. docs/requirements.rst promises that sets of Requirements compare equal. Objects that compare equal must hash equal, so any canonicalization used by __eq__ must also be used by __hash__. Name the test that pins the behavior.
Authority: Operator draft for a dry run, not a maintainer statement: docs/requirements.rst:51-58 and docs/development/reviewing-patches.rst at b34d12acb28c9ad3a6b0b3cc82f03a4b0b98c8c0; Python data model, object.__hash__.
Owns: src/**, tests/**

## Changed paths
src/packaging/requirements.py

Inspect the specified revision. Answer the question with concrete findings and evidence. If a correction is needed, cite its location and consequence. Identify unobserved behavior. Return the review head and obligation fingerprint with the verdict.

Review binding:
Phactory-Review: eq-hash-consistency 6dd3749944d0cf88002380f148e4b3da1899013b67b1d28b7c6b354176bc0be3
